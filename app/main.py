"""Monitor DeFi: read-only dashboard, REST API and MCP server."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, db, flows, lightwatch, nft, ntfy, security, switches, webhook
from .config import APP_NAME, APP_VERSION
from .mcp_server import router as mcp_router
from .portfolio import cached_snapshot, failed_view, invalidate, refresh_status, snapshot, watch_loop
from .validation import RejectedSecretError, normalize_eth, normalize_owner, prepare_address_import

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
_log = logging.getLogger("app")

app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url="/api/docs", redoc_url=None)
app.include_router(mcp_router)


def prepare_runtime() -> None:
    """Open the database. A failure here must not stop the HTTP server."""
    try:
        config.ensure_data_dir()
        db.init_db()
        _log.info("Database ready at %s (persistent=%s)", config.DB_PATH, config.DATA_PERSISTENT)
    except Exception:
        _log.exception(
            "Database startup failed. The server will stay up so Umbrel can open the UI, "
            "but saved wallets and settings are unavailable."
        )


@app.on_event("startup")
async def _startup() -> None:
    prepare_runtime()
    security.reset_scan_state()
    try:
        security.migrate_security_cache()
    except Exception:
        _log.exception("Security cache was left unchanged")
    asyncio.create_task(security.daily_loop())
    asyncio.create_task(security.hack_loop())
    asyncio.create_task(watch_loop())
    asyncio.create_task(ntfy.heartbeat_loop())
    asyncio.create_task(lightwatch.loop())
    try:
        ntfy.install_redactor()
    except Exception:
        _log.warning("Redattore dei log non preparato.")


class EvmIn(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    address: str
    owner: str


class SettingsIn(BaseModel):
    eth_rpc_url: str | None = None
    currency: str | None = None
    fx_thb: float | None = None
    gas_estimate_usd: float | None = None
    nft_api_provider: str | None = None
    nft_api_key: str | None = None
    outflow_drop_pct: float | None = None
    outflow_usd: float | None = None
    positions_open: bool | None = None
    alert_dismissed: list[str] | None = None
    protocol_cap_pct: float | None = None
    issuer_cap_pct: float | None = None
    rotate_token: bool = False


class NtfyIn(BaseModel):
    fund_exit: bool | None = None
    health: bool | None = None
    depeg: bool | None = None
    hack: bool | None = None
    market: bool | None = None
    click_url: str | None = None
    heartbeat_enabled: bool | None = None
    heartbeat_url: str | None = None


def _looks_like_wallet_secret(text: str) -> bool:
    from .validation import looks_like_secret
    # A 64-hex API key is not a wallet secret in this field; mnemonics and xprv are.
    if looks_like_secret(text) and not __import__("re").fullmatch(r"(0x)?[0-9a-fA-F]{64}", text.strip()):
        return True
    return False


def _mask_secret(token: str) -> str:
    if len(token) > 8:
        return token[:4] + "…" + token[-4:]
    return "…" if token else ""


def _http_secret(exc: Exception) -> HTTPException:
    if isinstance(exc, RejectedSecretError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "name": APP_NAME,
        "version": APP_VERSION,
        "readonly": True,
        "data_persistent": config.DATA_PERSISTENT,
    }


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    raw = db.all_settings()
    token = raw.get("mcp_token") or ""
    masked = (token[:4] + "…" + token[-4:]) if len(token) > 8 else "…"
    return {
        "eth_rpc_url": raw.get("eth_rpc_url") or "",
        "outflow_drop_pct": float(raw.get("outflow_drop_pct") or 5),
        "outflow_usd": float(raw.get("outflow_usd") or 500),
        "currency": raw.get("currency") if raw.get("currency") in {"USD", "THB"} else "USD",
        "fx_thb": float(raw["fx_thb"]) if raw.get("fx_thb") else None,
        "gas_estimate_usd": raw.get("gas_estimate_usd") or "",
        "nft_api_provider": raw.get("nft_api_provider") or "",
        "nft_api_key_set": bool(raw.get("nft_api_key")),
        "nft_api_key_masked": _mask_secret(raw.get("nft_api_key") or ""),
        "mcp_token_masked": masked,
        "has_token": bool(token),
        "positions_open": (raw.get("positions_open") or "1") != "0",
        "protocol_cap_pct": switches.clamp_cap(raw.get("protocol_cap_pct") or 25, 25),
        "issuer_cap_pct": switches.clamp_cap(raw.get("issuer_cap_pct") or 40, 40),
        "readonly": True,
    }


@app.put("/api/settings")
async def put_settings(body: SettingsIn) -> dict[str, Any]:
    if body.eth_rpc_url is not None:
        db.set_setting("eth_rpc_url", body.eth_rpc_url.strip())
    if body.outflow_drop_pct is not None:
        drop = float(body.outflow_drop_pct)
        if drop <= 0 or drop > 100:
            raise HTTPException(400, "La soglia di calo deve essere tra 0 e 100.")
        db.set_setting("outflow_drop_pct", str(drop))
    if body.outflow_usd is not None:
        if body.outflow_usd < 0:
            raise HTTPException(400, "La soglia in dollari non può essere negativa.")
        db.set_setting("outflow_usd", str(body.outflow_usd))
    if body.positions_open is not None:
        db.set_setting("positions_open", "1" if body.positions_open else "0")
    if body.alert_dismissed is not None:
        keys = []
        for item in body.alert_dismissed[:200]:
            text = str(item or "").strip().lower()
            parts = text.split("|")
            if len(parts) != 4 or any(len(part) > 80 for part in parts):
                continue
            keys.append("|".join(parts))
        db.set_setting("alert_dismissed", json.dumps(keys))
    if body.currency is not None:
        cur = body.currency.upper()
        if cur not in {"USD", "THB"}:
            raise HTTPException(400, "Valuta non valida")
        db.set_setting("currency", cur)
    if body.fx_thb is not None and body.fx_thb > 0:
        db.set_setting("fx_thb", str(body.fx_thb))
    if body.protocol_cap_pct is not None:
        db.set_setting("protocol_cap_pct", str(switches.clamp_cap(body.protocol_cap_pct, 25)))
    if body.issuer_cap_pct is not None:
        db.set_setting("issuer_cap_pct", str(switches.clamp_cap(body.issuer_cap_pct, 40)))
    if body.gas_estimate_usd is not None:
        db.set_setting("gas_estimate_usd", "" if body.gas_estimate_usd <= 0 else str(body.gas_estimate_usd))
    if body.nft_api_provider is not None:
        provider = body.nft_api_provider.strip().lower()
        if provider not in {"", "alchemy", "opensea"}:
            raise HTTPException(400, "Fonte NFT non valida")
        db.set_setting("nft_api_provider", provider)
    if body.nft_api_key is not None:
        key = body.nft_api_key.strip()
        if key and _looks_like_wallet_secret(key):
            raise HTTPException(400, "La chiave API non può essere una seed o una chiave privata.")
        db.set_setting("nft_api_key", key)
    token = None
    if body.rotate_token:
        token = db.rotate_mcp_token()
    out = await get_settings()
    if token:
        out["mcp_token"] = token
        out["note"] = "Copia il token ora: verrà mostrato solo questa volta."
    return out


@app.get("/api/ntfy")
async def get_ntfy() -> dict[str, Any]:
    return ntfy.public_view()


@app.put("/api/ntfy")
async def put_ntfy(body: NtfyIn) -> dict[str, Any]:
    try:
        ntfy.update_settings(
            fund_exit=body.fund_exit,
            health=body.health,
            depeg=body.depeg,
            hack=body.hack,
            market=body.market,
            click_url_value=body.click_url,
            heartbeat_on=body.heartbeat_enabled,
            heartbeat_url_value=body.heartbeat_url,
        )
    except ntfy.NtfyUserError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return ntfy.public_view()


@app.post("/api/ntfy/test")
async def post_ntfy_test() -> dict[str, Any]:
    try:
        await ntfy.send_test()
    except ntfy.NtfyUserError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"ok": True}


@app.post("/api/ntfy/rotate")
async def post_ntfy_rotate() -> dict[str, Any]:
    ntfy.rotate_topic()
    return ntfy.public_view()


@app.post("/api/ntfy/heartbeat")
async def post_ntfy_heartbeat() -> dict[str, Any]:
    try:
        sent = await ntfy.send_heartbeat(manual=True)
    except ntfy.NtfyUserError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if not sent:
        raise HTTPException(502, "Segnale non inviato. Riprova tra poco.")
    return ntfy.public_view()


class WebhookIn(BaseModel):
    url: str | None = None
    secret: str | None = None
    enabled: bool | None = None
    clear_secret: bool = False


@app.get("/api/webhook")
async def get_webhook() -> dict[str, Any]:
    return webhook.public_view()


@app.put("/api/webhook")
async def put_webhook(body: WebhookIn) -> dict[str, Any]:
    try:
        webhook.update_settings(url_value=body.url, secret_value=body.secret, on=body.enabled)
        if body.clear_secret:
            webhook.clear_secret()
    except webhook.WebhookUserError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return webhook.public_view()


@app.post("/api/webhook/test")
async def post_webhook_test() -> dict[str, Any]:
    try:
        await webhook.send_test()
    except webhook.WebhookUserError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"ok": True}


class NftHideIn(BaseModel):
    chain: str
    contract: str
    token_id: str = ""
    kind: str = "token"


def _nft_hide_target(body: NftHideIn) -> tuple[str, str, str, str]:
    chain = body.chain.strip().lower()
    if chain not in nft.NFT_CHAINS:
        raise ValueError("Catena NFT non prevista.")
    contract = body.contract.strip()
    if not contract.lower().startswith("0x") or len(contract) != 42:
        raise ValueError("Contratto NFT non valido.")
    kind = "collection" if body.kind == "collection" else "token"
    token_id = "" if kind == "collection" else str(body.token_id or "").strip()
    if kind == "token" and not token_id:
        raise ValueError("Manca l'identificativo del pezzo.")
    return chain, contract.lower(), token_id, kind


@app.get("/api/nfts")
async def get_nfts(owner: str = Query("tutti"), refresh: bool = Query(False)) -> dict[str, Any]:
    try:
        return await nft.collect_nfts(owner, force=refresh)
    except Exception as exc:
        raise _http_secret(exc) from exc


@app.post("/api/nfts/hide")
async def hide_nft(body: NftHideIn) -> dict[str, Any]:
    try:
        chain, contract, token_id, kind = _nft_hide_target(body)
        db.hide_nft(chain, contract, token_id, kind)
        db.cache_delete_prefix("nfts:")
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True}


@app.post("/api/nfts/unhide")
async def unhide_nft(body: NftHideIn) -> dict[str, Any]:
    try:
        chain, contract, token_id, kind = _nft_hide_target(body)
        db.unhide_nft(chain, contract, token_id, kind)
        db.cache_delete_prefix("nfts:")
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True}


@app.get("/api/backup")
async def download_backup() -> dict[str, Any]:
    return db.export_backup()


@app.post("/api/backup")
async def upload_backup(body: dict[str, Any]) -> dict[str, Any]:
    try:
        cleaned = _clean_backup(body)
        result = db.import_backup(cleaned)
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True, **result}


def _clean_backup(body: dict[str, Any]) -> dict[str, Any]:
    from .validation import normalize_eth, normalize_owner

    if not isinstance(body, dict):
        raise ValueError("Il file non è un oggetto JSON.")
    evm_rows = []
    for row in body.get("evm") or []:
        if not isinstance(row, dict):
            continue
        evm_rows.append(
            {
                "label": str(row.get("label") or "Importato")[:80],
                "address": normalize_eth(str(row.get("address") or "")),
                "owner": normalize_owner(str(row.get("owner") or "")),
            }
        )
    settings = body.get("settings") if isinstance(body.get("settings"), dict) else {}
    return {"evm": evm_rows, "settings": settings}


@app.get("/api/wallets")
async def wallets() -> dict[str, Any]:
    return {"evm": db.list_evm()}


@app.post("/api/wallets/evm")
async def add_evm_wallet(body: EvmIn) -> dict[str, Any]:
    try:
        owner = normalize_owner(body.owner)
        address = normalize_eth(body.address)
    except Exception as exc:
        raise _http_secret(exc) from exc
    try:
        wid = db.add_evm(body.label.strip(), address, owner)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"Non aggiunto: {exc}") from exc
    invalidate()
    return {"id": wid, "ok": True}


@app.put("/api/wallets/evm/{wallet_id}")
async def edit_evm_wallet(wallet_id: int, body: EvmIn) -> dict[str, Any]:
    try:
        owner = normalize_owner(body.owner)
        address = normalize_eth(body.address)
        label = body.label.strip()
        if not label:
            raise ValueError("Scrivi un'etichetta.")
        ok = db.update_evm(wallet_id, label, address, owner)
    except ValueError as exc:
        status = 409 if "già salvato" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except Exception as exc:
        raise _http_secret(exc) from exc
    if not ok:
        raise HTTPException(404, "Indirizzo non trovato")
    invalidate()
    return {"ok": True}


@app.delete("/api/wallets/evm/{wallet_id}")
async def remove_evm(wallet_id: int) -> dict[str, Any]:
    if not db.delete_evm(wallet_id):
        raise HTTPException(404, "Portafoglio non trovato")
    invalidate()
    return {"ok": True}


@app.get("/api/portfolio")
async def get_portfolio(
    owner: str = Query("tutti"),
    refresh: bool = Query(False),
) -> dict[str, Any]:
    try:
        return await snapshot(owner, force=refresh)
    except Exception as exc:
        raise _http_secret(exc) from exc


@app.get("/api/balances")
async def get_balances(owner: str = Query("tutti")) -> dict[str, Any]:
    data = await snapshot(owner)
    return {"owner": owner, "positions": data["positions"], "totals": data["totals"]}


@app.get("/api/apys")
async def get_apys(owner: str = Query("tutti")) -> dict[str, Any]:
    data = await snapshot(owner)
    return {
        "owner": owner,
        "apys": [
            {
                "owner": p["owner"],
                "protocol": p["protocol"],
                "asset": p["asset"],
                "usd": p.get("usd"),
                "apy": p.get("apy"),
                "apy30": p.get("apy30"),
                "risk": p.get("risk"),
            }
            for p in data["positions"]
        ],
    }


@app.get("/api/check_switch")
async def check_switch(owner: str = Query("tutti")) -> dict[str, Any]:
    data = await snapshot(owner)
    return {
        "owner": owner,
        "gas_usd": data.get("gas_usd"),
        "switches": [item for item in data["switches"] if not item.get("hidden")],
        "advice": data.get("advice") or switches.empty_advice(),
        "note": "Al massimo un consiglio per tutto il portafoglio. Nessuna transazione parte da qui.",
    }


class SwitchHideIn(BaseModel):
    owner: str
    from_position: str
    to_target: str
    spread: float | None = None


def _switch_target(body: SwitchHideIn) -> tuple[str, str, str]:
    owner = normalize_owner(body.owner)
    source = (body.from_position or "").strip()
    target = (body.to_target or "").strip()
    if not source or not target or len(source) > 80 or len(target) > 80:
        raise ValueError("Suggerimento non valido.")
    return owner, source, target


def _switch_spread(owner: str, source: str, target: str, fallback: float | None) -> float:
    data = cached_snapshot() or {}
    for idea in data.get("switches") or []:
        if idea.get("owner") == owner and idea.get("from") == source and idea.get("to") == target:
            return float(idea["to_apy"]) - float(idea["from_apy"])
    if fallback is None:
        raise ValueError("Suggerimento non trovato.")
    return float(fallback)


@app.post("/api/switches/hide")
async def hide_switch(body: SwitchHideIn) -> dict[str, Any]:
    try:
        owner, source, target = _switch_target(body)
        db.hide_switch(owner, source, target, _switch_spread(owner, source, target, body.spread))
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True}


@app.post("/api/switches/unhide")
async def unhide_switch(body: SwitchHideIn) -> dict[str, Any]:
    try:
        owner, source, target = _switch_target(body)
        db.unhide_switch(owner, source, target)
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True}


@app.get("/api/alerts")
async def get_alerts(owner: str = Query("tutti")) -> dict[str, Any]:
    """Always 200. Does not start a scan; open it in the browser after Aggiorna."""
    if cached_snapshot() is None:
        status = refresh_status()
        return {
            "ok": True,
            "owner": owner,
            "errors": status.get("errors") or ["Nessun ricalcolo ancora. Premi Aggiorna sulla dashboard."],
            "protocol_security": [],
            "ens": [],
            "outflows": flows.list_public_flows(owner),
            "security_summary": security.security_summary(owner),
        }
    try:
        data = await snapshot(owner, force=False)
    except Exception as exc:  # noqa: BLE001
        _log.exception("alerts failed")
        return {
            "ok": False,
            "owner": owner,
            "errors": [f"Avvisi non calcolati: {exc}"],
            "protocol_security": [],
            "ens": [],
            "outflows": [],
            "security_summary": {"approvals": 0, "hidden": 0, "incidents": 0, "outflows": 0, "visible": 0},
        }
    return {
        "ok": True,
        "owner": owner,
        "errors": data.get("errors") or [],
        "protocol_security": data.get("security") or [],
        "ens": data.get("ens_alerts") or [],
        "outflows": data.get("fund_flows") or flows.list_public_flows(owner),
        "security_summary": data.get("security_summary") or security.security_summary(owner),
    }


class OutflowAnswerIn(BaseModel):
    status: str


@app.post("/api/outflows/{flow_id}")
async def answer_outflow(flow_id: int, body: OutflowAnswerIn) -> dict[str, Any]:
    try:
        if not db.set_fund_flow_status(flow_id, body.status):
            raise HTTPException(404, "Uscita non trovata")
    except HTTPException:
        raise
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True, "outflows": flows.list_public_flows("tutti")}


def _history_scope(owner: str) -> str:
    value = (owner or "combinato").strip().lower()
    if value in {"tutti", "combinato", "all"}:
        return "combinato"
    if value in {"io", "moglie"}:
        return value
    raise ValueError("Titolare non valido: usa io, moglie o combinato.")


@app.get("/api/history")
async def get_history(
    owner: str = Query("combinato"),
    days: int = Query(30, ge=1, le=730),
    wallet: str = Query(""),
) -> dict[str, Any]:
    """Net-worth points from portfolio_snapshots, plus the older history rows."""
    try:
        scope = _history_scope(owner)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    label = (wallet or "").strip()
    points = db.portfolio_history(scope, wallet=label, days=days)
    legacy_owner = "tutti" if scope == "combinato" else scope
    data = await snapshot(legacy_owner)
    cutoff = int(data["ts"]) - days * 86400
    legacy = [h for h in data["history"] if int(h.get("ts") or 0) >= cutoff]
    return {
        "owner": scope,
        "wallet": label or None,
        "days": days,
        "points": points,
        "history": legacy,
    }


@app.get("/api/security")
async def get_security(owner: str = Query("tutti"), refresh: bool = Query(False)) -> dict[str, Any]:
    """Cached checks. refresh runs them now; the dashboard does not call this on startup."""
    if refresh:
        return security.begin_refresh(owner)
    return security.public_report(owner)


class ApprovalHideIn(BaseModel):
    wallet: str
    chain: str
    token: str
    spender: str
    allowance: str | None = None


def _approval_target(body: ApprovalHideIn) -> tuple[str, str, str, str, str]:
    wallet = (body.wallet or "").strip().lower()
    token = (body.token or "").strip().lower()
    spender = (body.spender or "").strip().lower()
    chain = (body.chain or "").strip().lower()
    if chain not in security.WATCH_CHAINS:
        raise ValueError("Rete non riconosciuta.")
    if not all(len(item) == 42 and item.startswith("0x") for item in (wallet, token, spender)):
        raise ValueError("Indirizzo non valido.")
    return wallet, chain, token, spender, str(body.allowance if body.allowance is not None else "")


@app.post("/api/security/hide")
async def hide_approval(body: ApprovalHideIn) -> dict[str, Any]:
    try:
        wallet, chain, token, spender, allowance = _approval_target(body)
        db.hide_approval(wallet, chain, token, spender, allowance)
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True, "summary": security.security_summary("tutti")}


@app.post("/api/security/unhide")
async def unhide_approval(body: ApprovalHideIn) -> dict[str, Any]:
    try:
        wallet, chain, token, spender, _allowance = _approval_target(body)
        db.unhide_approval(wallet, chain, token, spender)
    except Exception as exc:
        raise _http_secret(exc) from exc
    return {"ok": True, "summary": security.security_summary("tutti")}


@app.post("/api/security/refresh")
async def refresh_security() -> dict[str, Any]:
    security.start_scan()
    return {"ok": True, "running": True, "readonly": True}


@app.post("/api/refresh")
async def refresh_now(owner: str = Query("tutti"), full: bool = Query(False)) -> dict[str, Any]:
    """Force a portfolio read. full=1 also drops the lazy NFT cache."""
    try:
        data = await snapshot(owner, force=True, fresh_nfts=full)
    except Exception as exc:  # noqa: BLE001
        _log.exception("refresh failed")
        return failed_view(owner, [f"Ricalcolo non riuscito: {exc}"])
    data["ok"] = not data.get("errors")
    return data


# Routes a browser can open. Kept in sync with the decorators below.
API_ROUTES = [
    "GET /api",
    "GET /api/health",
    "GET /api/settings",
    "PUT /api/settings",
    "GET /api/ntfy",
    "PUT /api/ntfy",
    "POST /api/ntfy/test",
    "POST /api/ntfy/rotate",
    "POST /api/ntfy/heartbeat",
    "GET /api/webhook",
    "PUT /api/webhook",
    "POST /api/webhook/test",
    "GET /api/wallets",
    "POST /api/wallets/evm",
    "PUT /api/wallets/evm/{id}",
    "DELETE /api/wallets/evm/{id}",
    "GET /api/portfolio?owner=tutti&refresh=true",
    "POST /api/refresh?owner=tutti",
    "GET /api/alerts",
    "GET /api/security",
    "POST /api/security/refresh",
    "POST /api/security/hide",
    "POST /api/security/unhide",
    "GET /api/debug/refresh-status",
    "GET /api/balances",
    "GET /api/apys",
    "GET /api/check_switch",
    "POST /api/switches/hide",
    "POST /api/switches/unhide",
    "GET /api/history",
    "GET /api/nfts",
    "POST /api/nfts/hide",
    "POST /api/nfts/unhide",
    "GET /api/backup",
    "POST /api/backup",
    "GET /api/addresses/export",
    "POST /api/addresses/import",
    "POST /mcp",
]


_STATIC_REF = re.compile(r'((?:href|src)=")/static/([^"?]+)(?:\?[^"]*)?"')


def versioned_index() -> str:
    """Every static URL carries the app version so a new release is a new URL."""
    raw = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    version = APP_VERSION
    return _STATIC_REF.sub(lambda match: f'{match.group(1)}/static/{match.group(2)}?v={version}"', raw)


@app.middleware("http")
async def cache_headers(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith("/index.html"):
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/api/addresses/export")
async def download_addresses() -> dict[str, Any]:
    return db.export_addresses()


@app.post("/api/addresses/import")
async def upload_addresses(body: dict[str, Any]) -> dict[str, Any]:
    try:
        rows, errors = prepare_address_import(body)
        result = db.import_addresses(rows)
    except Exception as exc:
        raise _http_secret(exc) from exc
    if result["added"]:
        invalidate()
    return {"ok": True, "added": result["added"], "skipped": result["skipped"], "invalid": len(errors), "errors": errors[:8]}


@app.get("/api")
async def api_index() -> dict[str, Any]:
    return {
        "name": APP_NAME,
        "version": APP_VERSION,
        "readonly": True,
        "routes": API_ROUTES,
        "note": "GET /api/alerts risponde subito con l'ultimo ricalcolo. POST /api/refresh forza la lettura. GET /api/debug/refresh-status mostra RPC e errori per indirizzo.",
    }


@app.get("/api/debug/refresh-status")
async def debug_refresh_status() -> dict[str, Any]:
    """Last refresh only. Does not start a new scan."""
    return refresh_status()


if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/")
async def index() -> HTMLResponse:
    return HTMLResponse(versioned_index(), headers={"Cache-Control": "no-store"})
