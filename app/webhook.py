"""Webhook towards the Grok Bot routine.

When Monitor DeFi raises a risk alert it also tells the Grok Bot routine, so the
bot can look into it and write to the owner. The body carries labels only:
alert type, severity, protocol, wallet label, a short Italian sentence and a
timestamp. Never an address, an exact amount or a seed. The URL and the secret
live in settings (never in the repository), are left out of backups and logs,
and a failed call never touches the ntfy alert.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .config import APP_VERSION
from .db import get_setting, set_setting

log = logging.getLogger("monitor.webhook")

_BANGKOK = ZoneInfo("Asia/Bangkok")
DEDUPE_SECONDS = 6 * 60 * 60
_KEEP_SECONDS = 12 * 60 * 60
TIMEOUT = 8.0
RETRY_PAUSES = (0.0, 3.0, 10.0)
_TEST_GAP = 15
_SECRET_RE = re.compile(r"[-A-Za-z0-9._~+/=:]{8,200}")
_SEEDISH_RE = re.compile(r"\b(seed|mnemonic|xprv|xpub|private key|chiave privata)\b", re.I)
_SEVERITIES = {"info", "watch", "high", "urgent"}

captured: list[dict[str, Any]] = []
queued: list[tuple[dict[str, Any], str]] = []
_override = None
_LOCK: asyncio.Lock | None = None
_tasks: set[asyncio.Task] = set()


class WebhookUserError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# ---- settings -------------------------------------------------------------

def clean_url(value: str) -> str:
    """Empty clears it. Anything else must be a plain https address."""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) > 300 or "@" in text or not re.fullmatch(r"https://[^\s]+", text):
        raise WebhookUserError("L'indirizzo deve iniziare con https:// e non avere spazi.")
    if "0x" in text.lower() or _SEEDISH_RE.search(text):
        raise WebhookUserError("Questo indirizzo non si può usare.")
    return text


def clean_secret(value: str) -> str:
    text = (value or "").strip()
    if text.lower().startswith("bearer "):
        text = text[7:].strip()
    if not text:
        return ""
    if not _SECRET_RE.fullmatch(text) or _SEEDISH_RE.search(text):
        raise WebhookUserError("La chiave non è valida: niente spazi, da 8 a 200 caratteri.")
    return text


def url() -> str:
    try:
        return clean_url(get_setting("webhook_url", "") or "")
    except WebhookUserError:
        return ""


def secret() -> str:
    try:
        return clean_secret(get_setting("webhook_secret", "") or "")
    except WebhookUserError:
        return ""


def enabled() -> bool:
    return (get_setting("webhook_enabled", "1") or "1") != "0"


def configured() -> bool:
    return bool(url() and secret())


def _remember_hidden() -> None:
    from . import ntfy

    ntfy.install_redactor()
    ntfy.hide_values(url(), secret())


def update_settings(
    *,
    url_value: str | None = None,
    secret_value: str | None = None,
    on: bool | None = None,
) -> None:
    if url_value is not None:
        set_setting("webhook_url", clean_url(url_value))
    if secret_value is not None and secret_value.strip():
        # An empty secret field means "keep the saved one". Use clear_secret() to remove it.
        set_setting("webhook_secret", clean_secret(secret_value))
    if on is not None:
        set_setting("webhook_enabled", "1" if on else "0")
    _remember_hidden()


def clear_secret() -> None:
    set_setting("webhook_secret", "")
    _remember_hidden()


def _label_time(key: str) -> str:
    raw = get_setting(key, "") or ""
    if not raw:
        return "mai"
    from .ntfy import format_bangkok

    try:
        return format_bangkok(int(raw))
    except (TypeError, ValueError, OSError):
        return "mai"


def public_view() -> dict[str, Any]:
    _remember_hidden()
    return {
        "url": url(),
        "secret_set": bool(secret()),
        "enabled": enabled(),
        "last_ok": _label_time("webhook_sent_at"),
        "last_result": get_setting("webhook_last_result", "") or "",
    }


# ---- payload --------------------------------------------------------------

def _now_iso(now: int | None = None) -> str:
    moment = datetime.fromtimestamp(int(time.time() if now is None else now), _BANGKOK)
    return moment.isoformat(timespec="seconds")


def build_payload(alert: dict[str, Any], text: str, now: int | None = None) -> dict[str, Any] | None:
    """Labels only. Returns None when the sentence would not be safe to send."""
    from . import ntfy

    kind = str(alert.get("type") or "").strip()
    if not kind or not re.fullmatch(r"[a-z0-9_]{2,40}", kind):
        return None
    severity = str(alert.get("severity") or "watch")
    if severity not in _SEVERITIES:
        severity = "watch"
    sentence = re.sub(r"\s+", " ", str(text or "")).strip()
    if not ntfy.message_is_public(sentence):
        return None
    protocol = str(alert.get("protocol") or "").strip()
    if protocol and not ntfy.message_is_public(protocol):
        protocol = ""
    wallet = alert.get("wallet")
    wallet = ntfy.safe_label(str(wallet)) if wallet else None
    return {
        "source": "monitor-defi",
        "version": APP_VERSION,
        "type": kind,
        "severity": severity,
        "protocol": protocol or None,
        "wallet": wallet,
        "text": sentence,
        "timestamp": _now_iso(now),
    }


def dedupe_key(alert: dict[str, Any]) -> str:
    parts = (
        alert.get("type"), alert.get("protocol"), alert.get("wallet"),
        alert.get("severity"), alert.get("detail"),
    )
    return "|".join(str(item or "").lower() for item in parts)[:200]


def _load_dedupe() -> dict[str, int]:
    raw = get_setting("webhook_dedupe", "") or ""
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, int] = {}
    for key, value in parsed.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def _save_dedupe(state: dict[str, int], now: int) -> None:
    fresh = {k: v for k, v in state.items() if now - v < _KEEP_SECONDS}
    set_setting("webhook_dedupe", json.dumps(fresh, separators=(",", ":")))


def _reserve(key: str, now: int) -> bool:
    """True when this alert has not gone out in the last 6 hours. Reserves the slot."""
    state = _load_dedupe()
    last = state.get(key)
    if last is not None and 0 <= now - last < DEDUPE_SECONDS:
        return False
    state[key] = now
    _save_dedupe(state, now)
    return True


def _release(key: str, now: int) -> None:
    state = _load_dedupe()
    if state.get(key) == now:
        state.pop(key, None)
        _save_dedupe(state, now)


# ---- sending --------------------------------------------------------------

def _lock() -> asyncio.Lock:
    global _LOCK
    if _LOCK is None:
        _LOCK = asyncio.Lock()
    return _LOCK


async def _http_post(target: str, key: str, body: dict[str, Any]) -> int:
    """One POST. Returns the HTTP status, or 0 when it could not be made."""
    from . import ntfy

    ntfy.install_redactor()
    _remember_hidden()
    if _override is not None:
        result = _override(target, body)
        if asyncio.iscoroutine(result):
            result = await result
        return int(result)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        captured.append(dict(body))
        return 200
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
            response = await client.post(
                target,
                content=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "User-Agent": f"monitor-defi/{APP_VERSION}",
                },
            )
        return int(response.status_code)
    except Exception:
        return 0


def _note_result(status: int, now: int) -> None:
    if 200 <= status < 300:
        set_setting("webhook_sent_at", str(now))
        set_setting("webhook_last_result", "ok")
    elif status == 0:
        set_setting("webhook_last_result", "non raggiungibile")
    else:
        set_setting("webhook_last_result", f"errore {status}")


async def send_alert(alert: dict[str, Any], text: str, *, now: int | None = None) -> bool:
    """Send one alert, deduplicated. Never raises."""
    try:
        if not enabled() or not configured():
            return False
        moment = int(time.time() if now is None else now)
        body = build_payload(alert, text, moment)
        if body is None:
            log.warning("Avviso webhook scartato: il testo non è solo qualitativo.")
            return False
        key = dedupe_key(alert)
        if not _reserve(key, moment):
            return False
        target, token = url(), secret()
        status = 0
        for pause in RETRY_PAUSES:
            if pause:
                await asyncio.sleep(pause)
            try:
                status = await _http_post(target, token, body)
            except Exception:  # noqa: BLE001
                status = 0
            if 200 <= status < 300:
                break
            if 400 <= status < 500 and status not in (408, 429):
                break
        _note_result(status, moment)
        if not 200 <= status < 300:
            _release(key, moment)
            log.warning("Webhook Grok Bot non consegnato (%s).", status or "rete")
            return False
        return True
    except Exception:  # noqa: BLE001
        log.warning("Webhook Grok Bot non inviato.")
        return False


async def send_test() -> None:
    """POST {"type":"test"}. Raises WebhookUserError with a plain Italian reason."""
    if not url():
        raise WebhookUserError("Scrivi prima l'indirizzo https del webhook.")
    if not secret():
        raise WebhookUserError("Scrivi prima la chiave del webhook.")
    now = int(time.time())
    try:
        last = int(get_setting("webhook_test_at", "0") or "0")
    except ValueError:
        last = 0
    if last and now - last < _TEST_GAP:
        raise WebhookUserError("Attendi qualche secondo prima di un'altra prova.", status=429)
    set_setting("webhook_test_at", str(now))
    async with _lock():
        status = await _http_post(url(), secret(), {"type": "test"})
    _note_result(status, now)
    if status == 0:
        set_setting("webhook_test_at", "0")
        raise WebhookUserError("Il webhook non risponde. Controlla l'indirizzo e la connessione.", status=502)
    if status in (401, 403):
        raise WebhookUserError("Il webhook ha rifiutato la chiave.", status=502)
    if not 200 <= status < 300:
        raise WebhookUserError(f"Il webhook ha risposto con errore {status}.", status=502)


def schedule(items: list[tuple[dict[str, Any], str]]) -> None:
    """Fire and forget. A failure here must never reach the ntfy path."""
    if not items:
        return
    if os.environ.get("PYTEST_CURRENT_TEST"):
        queued.extend(items)
        return
    try:
        if not enabled() or not configured():
            return
    except Exception:  # noqa: BLE001
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        for alert, text in items:
            await send_alert(alert, text)

    task = loop.create_task(_run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
