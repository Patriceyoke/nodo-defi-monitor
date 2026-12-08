"""Phone alerts through the public ntfy.sh server.

Messages name a wallet label and the kind of alert. They never include an
address, a seed, a balance, or the topic. The topic is a long random id stored
in settings and is not written to the log.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .config import APP_VERSION
from .db import connect, get_setting, set_setting

log = logging.getLogger("monitor.ntfy")

DEFAULT_CLICK = "http://umbrel.local:3847"
_TOPIC_RE = re.compile(r"[-_A-Za-z0-9]{32,64}")
_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{6,}")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_SECRET_RE = re.compile(r"\b(seed|mnemonic|xprv|xpub|private key|chiave privata)\b", re.I)
_MONEY_RE = re.compile(r"(\$|USD|THB|€)\s*\d|\d+(?:[.,]\d+)?\s*(?:USD|THB|\$|€)", re.I)
_BANGKOK = ZoneInfo("Asia/Bangkok")
_MESI = (
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
)
_TOGGLE_KEYS = {
    "fund_exit": "ntfy_fund_exit",
    "health": "ntfy_health",
    "depeg": "ntfy_depeg",
    "hack": "ntfy_hack",
    "market": "ntfy_market",
}
_STABLES = ("USDC", "USDT", "USDS")
_RANK = {"ok": 0, "watch": 1, "high": 2, "urgent": 3}
_RECOVER_AT = 2.05
_WINDOW_SECONDS = 600
_MAX_PER_WINDOW = 6
_MAX_ATTEMPTS = 5
_TEST_GAP = 15
_WATCH = ("Aave", "Compound", "Fluid", "Lido", "Ether.fi", "Yearn")

_cached_topic = ""
_cached_heartbeat = ""
_hidden_extra: set[str] = set()
_redactor_installed = False
captured: list[dict[str, Any]] = []
_override = None
_heartbeat_override = None
_HEARTBEAT_LOCK = None
HEARTBEAT_EVERY = 300
HEARTBEAT_TIMEOUT = 5.0


class NtfyUserError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def fresh_topic() -> str:
    """A url-safe topic of at least 32 characters, accepted by ntfy.sh."""
    for _ in range(8):
        topic = secrets.token_urlsafe(32)
        if valid_topic(topic):
            return topic
    raise RuntimeError("topic ntfy non generato")


def valid_topic(value: str | None) -> bool:
    return bool(value) and bool(_TOPIC_RE.fullmatch(value or ""))


def _remember(topic: str) -> None:
    global _cached_topic
    if valid_topic(topic):
        _cached_topic = topic


def hide_values(*values: str) -> None:
    """Keep these strings out of every log line (webhook address and key)."""
    _hidden_extra.clear()
    for value in values:
        text = (value or "").strip()
        if len(text) >= 8:
            _hidden_extra.add(text)


def _remember_heartbeat(url: str) -> None:
    global _cached_heartbeat
    _cached_heartbeat = url if url.startswith("https://") else ""


class _TopicRedactor(logging.Filter):
    """Drop the topic and the heartbeat URL if a log line ever contains them."""

    def filter(self, record: logging.LogRecord) -> bool:
        topic = _cached_topic
        hidden = _cached_heartbeat
        if not topic and not hidden and not _hidden_extra:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        changed = False
        if topic and (topic in message or f"ntfy.sh/{topic}" in message):
            message = message.replace(topic, "[ntfy]")
            changed = True
        if hidden and hidden in message:
            message = message.replace(hidden, "[segreto]")
            changed = True
        for value in _hidden_extra:
            if value in message:
                message = message.replace(value, "[segreto]")
                changed = True
        if changed:
            record.msg = message
            record.args = ()
        return True


def install_redactor() -> None:
    global _redactor_installed
    if not _redactor_installed:
        redactor = _TopicRedactor()
        for name in ("", "httpx", "httpcore", "monitor.ntfy", "monitor.webhook", "monitor.lightwatch", "app"):
            logger = logging.getLogger(name) if name else logging.getLogger()
            logger.addFilter(redactor)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        _redactor_installed = True
    current = get_setting("ntfy_topic")
    if valid_topic(current):
        _remember(current)
    _remember_heartbeat(get_setting("heartbeat_url", "") or "")
    try:
        hide_values(get_setting("webhook_url", "") or "", get_setting("webhook_secret", "") or "")
    except Exception:  # noqa: BLE001
        pass


def ensure_topic() -> str:
    install_redactor()
    current = get_setting("ntfy_topic")
    if valid_topic(current):
        _remember(current)
        return current
    topic = fresh_topic()
    set_setting("ntfy_topic", topic)
    _remember(topic)
    return topic


def rotate_topic() -> str:
    topic = fresh_topic()
    set_setting("ntfy_topic", topic)
    _remember(topic)
    install_redactor()
    return topic


def enabled(kind: str) -> bool:
    key = _TOGGLE_KEYS.get(kind)
    if not key:
        return False
    return (get_setting(key, "1") or "1") != "0"


def toggles() -> dict[str, bool]:
    return {kind: enabled(kind) for kind in _TOGGLE_KEYS}


def click_url() -> str:
    raw = get_setting("ntfy_click_url", DEFAULT_CLICK) or DEFAULT_CLICK
    try:
        return clean_click_url(raw)
    except NtfyUserError:
        return DEFAULT_CLICK


def clean_click_url(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return DEFAULT_CLICK
    if len(text) > 300 or not re.fullmatch(r"https?://[^\s]+", text):
        raise NtfyUserError("L'indirizzo deve iniziare con http:// o https://.")
    lowered = text.lower()
    if "@" in text or "0x" in lowered or _SECRET_RE.search(text):
        raise NtfyUserError("Questo indirizzo non si può usare per l'avviso.")
    return text


def clean_heartbeat_url(value: str) -> str:
    """Empty clears the check. Anything else must be https, with no secret in the log."""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) > 300 or "@" in text or not re.fullmatch(r"https://[^\s]+", text):
        raise NtfyUserError("Il controllo di casa accetta solo un indirizzo https.")
    lowered = text.lower()
    if "0x" in lowered or _SECRET_RE.search(text):
        raise NtfyUserError("Questo indirizzo non si può usare.")
    return text


def heartbeat_enabled() -> bool:
    return (get_setting("heartbeat_enabled", "0") or "0") == "1"


def heartbeat_url() -> str:
    raw = get_setting("heartbeat_url", "") or ""
    try:
        return clean_heartbeat_url(raw)
    except NtfyUserError:
        return ""


def heartbeat_sent_label() -> str:
    raw = get_setting("heartbeat_sent_at", "") or ""
    if not raw:
        return "mai"
    try:
        return format_bangkok(int(raw))
    except (TypeError, ValueError, OSError):
        return "mai"


def update_settings(
    *,
    fund_exit: bool | None = None,
    health: bool | None = None,
    depeg: bool | None = None,
    hack: bool | None = None,
    market: bool | None = None,
    click_url_value: str | None = None,
    heartbeat_on: bool | None = None,
    heartbeat_url_value: str | None = None,
) -> None:
    chosen = {
        "fund_exit": fund_exit,
        "health": health,
        "depeg": depeg,
        "hack": hack,
        "market": market,
    }
    for kind, value in chosen.items():
        if value is None:
            continue
        set_setting(_TOGGLE_KEYS[kind], "1" if value else "0")
    if click_url_value is not None:
        set_setting("ntfy_click_url", clean_click_url(click_url_value))
    if heartbeat_on is not None:
        set_setting("heartbeat_enabled", "1" if heartbeat_on else "0")
    if heartbeat_url_value is not None:
        cleaned = clean_heartbeat_url(heartbeat_url_value)
        set_setting("heartbeat_url", cleaned)
        _remember_heartbeat(cleaned)


def subscribe_links(topic: str) -> dict[str, str]:
    return {
        "app": f"ntfy://ntfy.sh/{topic}",
        "web": f"https://ntfy.sh/{topic}",
    }


def qr_svg(data: str) -> str:
    """Local QR code. The drawing is paths, not the topic written as text."""
    try:
        import segno
    except Exception:
        log.warning("Codice QR non disponibile.")
        return ""
    try:
        code = segno.make(data, error="m", micro=False)
        raw = code.svg_inline(scale=4, border=2)
    except Exception:
        log.warning("Codice QR non generato.")
        return ""
    return re.sub(r"<!--.*?-->", "", raw or "", flags=re.S)


def public_view() -> dict[str, Any]:
    topic = ensure_topic()
    links = subscribe_links(topic)
    return {
        "subscribe_app": links["app"],
        "subscribe_web": links["web"],
        "qr_svg": qr_svg(links["web"]),
        "click_url": click_url(),
        "toggles": toggles(),
        "heartbeat_url": heartbeat_url(),
        "heartbeat_enabled": heartbeat_enabled(),
        "heartbeat_sent": heartbeat_sent_label(),
    }


def safe_label(label: str | None) -> str:
    text = re.sub(r"\s+", " ", (label or "").strip())
    if not text or not message_is_public(text):
        return "Portafoglio"
    if len(text) > 40:
        text = text[:40].strip()
    return text or "Portafoglio"


def message_is_public(text: str, topic: str = "") -> bool:
    if not text or len(text) > 400:
        return False
    if topic and topic in text:
        return False
    if _ADDRESS_RE.search(text) or _CARD_RE.search(text) or _SECRET_RE.search(text):
        return False
    if _MONEY_RE.search(text):
        return False
    if re.search(r"\d{8,}", text):
        return False
    return True


def format_bangkok(ts: int) -> str:
    moment = datetime.fromtimestamp(int(ts), _BANGKOK)
    return f"{moment.day} {_MESI[moment.month - 1]} {moment.year}, ore {moment:%H:%M} (Bangkok)"


def _labels() -> dict[str, str]:
    from . import db

    found: dict[str, str] = {}
    try:
        rows = db.list_evm()
    except Exception:
        return found
    for row in rows:
        found[str(row.get("address") or "").lower()] = safe_label(str(row.get("label") or ""))
    return found


def _flow_id(flow_key: str) -> int | None:
    from . import db

    for row in db.list_fund_flows():
        if row.get("flow_key") == flow_key:
            return int(row["id"])
    return None


def fund_messages(created: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One note per new outflow already accepted by the existing quantity rule."""
    labels = _labels()
    notes: list[dict[str, Any]] = []
    for row in created or []:
        if str(row.get("direction") or "out") != "out":
            continue
        if str(row.get("status") or "open") not in {"open", "suspicious"}:
            continue
        flow_id = row.get("id")
        if flow_id is None and row.get("flow_key"):
            flow_id = _flow_id(str(row["flow_key"]))
        if flow_id is None:
            continue
        label = labels.get(str(row.get("wallet") or "").lower()) or safe_label(str(row.get("label") or ""))
        when = format_bangkok(int(row.get("detected_at") or time.time()))
        title = f"Uscita fondi – {label}"
        body = f"Possibile uscita di fondi su {label}. Sei stato tu? {when}."
        notes.append({
            "event_key": f"fund|{int(flow_id)}",
            "title": title,
            "body": body,
            "priority": 4,
            "alert": {
                "type": "fund_exit",
                "severity": "high",
                "protocol": str(row.get("protocol") or ""),
                "wallet": label,
                "detail": str(row.get("asset") or ""),
            },
        })
    return notes


def band_for(health: float) -> str:
    if health < 1.3:
        return "urgent"
    if health < 1.6:
        return "high"
    if health < 2.0:
        return "watch"
    return "ok"


def health_transition(previous: str, health: float) -> tuple[str, str | None]:
    """One notification per downward crossing. Recovery only above 2.05."""
    previous = previous if previous in _RANK else "ok"
    current = band_for(health)
    if previous == "ok":
        if current == "ok":
            return "ok", None
        return current, current
    if current == "ok":
        if health >= _RECOVER_AT:
            return "ok", "back"
        return previous, None
    if _RANK[current] > _RANK[previous]:
        return current, current
    if _RANK[current] < _RANK[previous]:
        return current, None
    return previous, None


def _is_aave_loan(row: dict[str, Any]) -> bool:
    if "aave" not in str(row.get("protocol") or "").lower():
        return False
    try:
        health = float(row.get("health_factor"))
    except (TypeError, ValueError):
        return False
    return health == health and 0 <= health <= 1000


def _loan_key(row: dict[str, Any]) -> str:
    market = str(row.get("market") or "")
    if market.lower().startswith("0x"):
        market = ""
    return "|".join((
        str(row.get("owner") or ""),
        safe_label(str(row.get("label") or "")),
        str(row.get("protocol") or ""),
        market,
    ))


def _health_copy(kind: str, label: str) -> tuple[str, str, int]:
    if kind == "watch":
        return (
            f"Health factor sotto 2 – {label}",
            f"Il prestito Aave di {label} è sceso sotto la soglia di attenzione.",
            3,
        )
    if kind == "high":
        return (
            f"Health factor sotto 1.6 – {label}",
            f"Il prestito Aave di {label} è in zona di rischio alto.",
            4,
        )
    if kind == "urgent":
        return (
            f"Health factor sotto 1.3 – {label}",
            f"Il prestito Aave di {label} è molto vicino alla liquidazione. Controlla subito.",
            5,
        )
    return (
        f"Health factor rientrato – {label}",
        f"Il prestito Aave di {label} è rientrato sopra la soglia di attenzione.",
        3,
    )


def _next_seq(state: dict[str, Any]) -> int:
    seq = int(state.get("seq") or 0) + 1
    state["seq"] = seq
    return seq


def _load_json(key: str) -> dict[str, Any]:
    import json

    raw = get_setting(key, "") or ""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _save_json(key: str, payload: dict[str, Any]) -> None:
    import json

    set_setting(key, json.dumps(payload, separators=(",", ":")))


def health_messages(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for row in positions or []:
        if not _is_aave_loan(row):
            continue
        key = _loan_key(row)
        health = float(row["health_factor"])
        slot = grouped.get(key)
        if slot is None or health < float(slot["health"]):
            grouped[key] = {
                "health": health,
                "label": safe_label(str(row.get("label") or "")),
            }
    state = _load_json("ntfy_hf_bands")
    notes: list[dict[str, Any]] = []
    for key, slot in grouped.items():
        previous = str(state.get(key) or "ok")
        nxt, event = health_transition(previous, float(slot["health"]))
        state[key] = nxt
        if not event:
            continue
        title, body, priority = _health_copy(event, slot["label"])
        note = {
            "event_key": f"hf|{_next_seq(state)}|{event}|{key}",
            "title": title,
            "body": body,
            "priority": priority,
        }
        if event != "back":
            note["alert"] = {
                "type": "health_factor",
                "severity": event,
                "protocol": "Aave",
                "wallet": slot["label"],
                "detail": key,
            }
        notes.append(note)
    _save_json("ntfy_hf_bands", state)
    return notes


def depeg_messages(checks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Danger tone is the existing 2% peg rule from the price check."""
    by_symbol: dict[str, dict[str, Any]] = {}
    for row in checks or []:
        name = str(row.get("protocol") or "")
        if name in _STABLES:
            by_symbol[name] = row
    state = _load_json("ntfy_depeg")
    notes: list[dict[str, Any]] = []
    for symbol in _STABLES:
        row = by_symbol.get(symbol)
        if not row:
            continue
        tone = str(row.get("tone") or "")
        previous = str(state.get(symbol) or "ok")
        if tone == "danger" and previous != "down":
            state[symbol] = "down"
            notes.append({
                "event_key": f"depeg|{symbol}|{_next_seq(state)}",
                "title": f"Depeg {symbol}",
                "body": f"{symbol} si è allontanato dal valore di un dollaro, oltre la soglia già usata dall'app.",
                "priority": 4,
                "alert": {"type": "depeg", "severity": "high", "protocol": symbol},
            })
        elif tone == "success" and previous == "down":
            state[symbol] = "ok"
    _save_json("ntfy_depeg", state)
    return notes


def _open_amount(row: dict[str, Any]) -> bool:
    try:
        return float(row.get("amount") or 0) > 0
    except (TypeError, ValueError):
        return False


def exposure(positions: list[dict[str, Any]] | None) -> set[str]:
    from .majors import DISPLAY_WORDS

    found: set[str] = set()
    for row in positions or []:
        if not _open_amount(row):
            continue
        protocol = str(row.get("protocol") or "")
        lowered = protocol.lower()
        asset = str(row.get("asset") or "").lower()
        if "aave" in lowered:
            found.add("Aave")
        if lowered.startswith("compound") or protocol == "Compound":
            found.add("Compound")
        if "fluid" in lowered:
            found.add("Fluid")
        if protocol == "Lido" or asset in {"steth", "wsteth"}:
            found.add("Lido")
        if "ether.fi" in lowered or "etherfi" in lowered or asset in {"weeth", "eeth"}:
            found.add("Ether.fi")
        if "yearn" in lowered:
            found.add("Yearn")
        if protocol in DISPLAY_WORDS:
            found.add(protocol)
    return {name for name in found if name in _WATCH or name in DISPLAY_WORDS}


def _hack_key(item: dict[str, Any]) -> str:
    protocol = str(item.get("protocol") or "")
    stamp = int(item.get("date") or 0)
    digest = hashlib.sha256(str(item.get("name") or "").encode("utf-8")).hexdigest()[:16]
    return f"hack|{protocol}|{stamp}|{digest}"


def hack_messages(hacks: list[dict[str, Any]] | None, positions: list[dict[str, Any]] | None, now: int) -> list[dict[str, Any]]:
    """Reuse the incident filter. The first successful read only remembers events."""
    if not hacks:
        return []
    from .security import match_hacks

    held = exposure(positions)
    # No positions yet: do not remember an empty book, or the next read would
    # treat every old incident as new.
    if not held:
        return []
    incidents = match_hacks(held, hacks, int(now))
    incidents = [row for row in incidents if str(row.get("protocol") or "") in _WATCH]
    seen_raw = _load_json("ntfy_hack_seen")
    seen = {str(key) for key in seen_raw.get("keys") or []}
    ready = (get_setting("ntfy_hack_ready", "0") or "0") == "1"
    fresh: list[dict[str, Any]] = []
    for item in incidents:
        key = _hack_key(item)
        if ready and key not in seen:
            fresh.append(item)
        seen.add(key)
    trimmed = sorted(seen)[-300:]
    _save_json("ntfy_hack_seen", {"keys": trimmed})
    if not ready:
        set_setting("ntfy_hack_ready", "1")
        return []
    notes: list[dict[str, Any]] = []
    for item in fresh:
        protocol = str(item.get("protocol") or "")
        if protocol not in _WATCH:
            continue
        notes.append({
            "event_key": _hack_key(item),
            "title": f"Possibile exploit su {protocol}",
            "body": f"Un incidente recente riguarda {protocol}, un protocollo dove hai una posizione. Controlla l'app.",
            "priority": 4,
            "alert": {"type": "exploit", "severity": "high", "protocol": protocol},
        })
    return notes


def _enqueue(notes: list[dict[str, Any]]) -> int:
    topic = ensure_topic()
    added = 0
    now = int(time.time())
    hooks: list[tuple[dict[str, Any], str]] = []
    with connect() as conn:
        for note in notes:
            title = str(note.get("title") or "")
            body = str(note.get("body") or "")
            event_key = str(note.get("event_key") or "")
            if not message_is_public(title, topic) or not message_is_public(body, topic):
                log.warning("Avviso telefono scartato: il testo non è solo qualitativo.")
                continue
            if not event_key or len(event_key) > 240 or _ADDRESS_RE.search(event_key):
                continue
            priority = int(note.get("priority") or 3)
            cur = conn.execute(
                """INSERT INTO ntfy_outbox(event_key, title, body, priority, created_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(event_key) DO NOTHING""",
                (event_key, title, body, priority, now),
            )
            inserted = int(cur.rowcount or 0)
            added += inserted
            if inserted and isinstance(note.get("alert"), dict):
                hooks.append((dict(note["alert"]), body))
    if hooks:
        # The webhook is best effort. Nothing in here can stop the ntfy queue.
        try:
            from . import webhook

            webhook.schedule(hooks)
        except Exception:  # noqa: BLE001
            log.warning("Webhook non preparato.")
    return added


def _pending() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, event_key, title, body, priority, attempts
               FROM ntfy_outbox
               WHERE sent_at IS NULL AND attempts < ?
               ORDER BY priority DESC, created_at ASC, id ASC""",
            (_MAX_ATTEMPTS,),
        ).fetchall()
    return [dict(row) for row in rows]


def _recent_non_urgent(now: int) -> int:
    with connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM ntfy_outbox
               WHERE sent_at IS NOT NULL AND sent_at >= ? AND priority < 5""",
            (int(now) - _WINDOW_SECONDS,),
        ).fetchone()
    return int(row["n"] if row else 0)


def _mark_sent(row_id: int, now: int) -> None:
    with connect() as conn:
        conn.execute("UPDATE ntfy_outbox SET sent_at=? WHERE id=?", (int(now), int(row_id)))


def _mark_attempt(row_id: int, force_drop: bool = False) -> None:
    with connect() as conn:
        if force_drop:
            conn.execute(
                "UPDATE ntfy_outbox SET attempts=? WHERE id=?",
                (_MAX_ATTEMPTS, int(row_id)),
            )
            return
        conn.execute(
            "UPDATE ntfy_outbox SET attempts=attempts+1 WHERE id=?",
            (int(row_id),),
        )


async def _post(topic: str, title: str, body: str, priority: int, click: str) -> bool:
    if _override is not None:
        return bool(await _override(topic, title, body, priority, click))
    if os.environ.get("PYTEST_CURRENT_TEST"):
        captured.append({
            "title": title,
            "body": body,
            "priority": int(priority),
            "click": click,
            "topic_ok": valid_topic(topic),
        })
        return True
    return await _http_post(topic, title, body, priority, click)


async def _http_post(topic: str, title: str, body: str, priority: int, click: str) -> bool:
    install_redactor()
    payload = {
        "title": title,
        "message": body,
        "priority": int(priority),
        "click": click,
        "tags": ["rotating_light"] if int(priority) >= 5 else ["warning"],
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(
                "https://ntfy.sh/" + topic,
                json=payload,
                headers={"User-Agent": f"monitor-defi/{APP_VERSION}"},
            )
        return 200 <= response.status_code < 300
    except Exception:
        log.warning("Invio ntfy non riuscito.")
        return False


async def drain(now: int | None = None) -> int:
    """Send queued notes. Urgent health alerts skip the rate limit; others do not."""
    moment = int(time.time() if now is None else now)
    budget = max(0, _MAX_PER_WINDOW - _recent_non_urgent(moment))
    sent = 0
    topic = ensure_topic()
    click = click_url()
    for row in _pending():
        priority = int(row.get("priority") or 3)
        urgent = priority >= 5
        if not urgent and budget <= 0:
            continue
        title = str(row.get("title") or "")
        body = str(row.get("body") or "")
        if not message_is_public(title, topic) or not message_is_public(body, topic):
            _mark_attempt(int(row["id"]), force_drop=True)
            log.warning("Avviso telefono scartato: il testo non è solo qualitativo.")
            continue
        ok = await _post(topic, title, body, priority, click)
        if not ok:
            _mark_attempt(int(row["id"]))
            break
        _mark_sent(int(row["id"]), moment)
        sent += 1
        if not urgent:
            budget -= 1
    return sent


def _schedule_drain() -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        import asyncio

        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        try:
            await drain()
        except Exception:
            log.warning("Coda avvisi telefono non svuotata.")

    loop.create_task(_run())


async def consider_portfolio(
    positions: list[dict[str, Any]] | None,
    created_flows: list[dict[str, Any]] | None,
    peg_checks: list[dict[str, Any]] | None,
) -> None:
    notes: list[dict[str, Any]] = []
    if enabled("fund_exit"):
        notes.extend(fund_messages(created_flows or []))
    if enabled("health"):
        notes.extend(health_messages(positions or []))
    if enabled("depeg"):
        notes.extend(depeg_messages(peg_checks or []))
    if notes:
        _enqueue(notes)
    _schedule_drain()


async def consider_hacks(
    hacks: list[dict[str, Any]] | None,
    positions: list[dict[str, Any]] | None,
    now: int,
) -> None:
    if not enabled("hack"):
        return
    notes = hack_messages(hacks, positions, now)
    if notes:
        _enqueue(notes)
    _schedule_drain()


async def consider_light(notes: list[dict[str, Any]] | None) -> None:
    """Notes from the light market checks (peg, stETH, Fluid, Aave V4 hub)."""
    if not enabled("market") or not notes:
        return
    _enqueue(notes)
    _schedule_drain()


async def send_test() -> None:
    last_raw = get_setting("ntfy_test_at", "0") or "0"
    try:
        last = int(last_raw)
    except ValueError:
        last = 0
    now = int(time.time())
    if last and now - last < _TEST_GAP:
        raise NtfyUserError("Attendi qualche secondo prima di un'altra prova.", status=429)
    set_setting("ntfy_test_at", str(now))
    title = "Prova avvisi"
    body = "Questa è una notifica di prova di Monitor DeFi. Se la leggi, il telefono è collegato."
    topic = ensure_topic()
    if not message_is_public(title, topic) or not message_is_public(body, topic):
        set_setting("ntfy_test_at", "0")
        raise NtfyUserError("Invio non riuscito. Riprova tra poco.", status=502)
    ok = await _post(topic, title, body, 3, click_url())
    if not ok:
        set_setting("ntfy_test_at", "0")
        raise NtfyUserError("Invio non riuscito. Riprova tra poco.", status=502)


def _heartbeat_lock() -> asyncio.Lock:
    global _HEARTBEAT_LOCK
    if _HEARTBEAT_LOCK is None:
        _HEARTBEAT_LOCK = asyncio.Lock()
    return _HEARTBEAT_LOCK


async def _heartbeat_get(url: str) -> bool:
    """One GET. Failures stay here so the address is never written to the log."""
    install_redactor()
    if _heartbeat_override is not None:
        result = _heartbeat_override(url)
        if asyncio.iscoroutine(result):
            result = await result
        return bool(result)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        async with httpx.AsyncClient(timeout=HEARTBEAT_TIMEOUT, follow_redirects=False) as client:
            response = await client.get(url)
        return 200 <= response.status_code < 300
    except Exception:
        return False


async def send_heartbeat(*, manual: bool = False) -> bool:
    """Ping the home check once. A miss is ignored and is not retried."""
    if not heartbeat_enabled():
        if manual:
            raise NtfyUserError("Il controllo è spento.")
        return False
    url = heartbeat_url()
    if not url:
        if manual:
            raise NtfyUserError("Scrivi prima un indirizzo https.")
        return False
    lock = _heartbeat_lock()
    if lock.locked():
        if manual:
            raise NtfyUserError("Un segnale è già in corso.", status=429)
        return False
    async with lock:
        try:
            ok = await _heartbeat_get(url)
        except Exception:
            ok = False
    if not ok:
        return False
    set_setting("heartbeat_sent_at", str(int(time.time())))
    return True


async def heartbeat_loop() -> None:
    """Own clock. A slow portfolio read cannot delay this ping."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    await asyncio.sleep(20)
    while True:
        started = time.monotonic()
        try:
            await send_heartbeat()
        except Exception:
            pass
        wait = HEARTBEAT_EVERY - (time.monotonic() - started)
        await asyncio.sleep(max(1.0, wait))
