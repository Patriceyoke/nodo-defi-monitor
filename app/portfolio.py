"""Assemble the portfolio view: DeFi positions, history, alerts, switches."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from . import config, db, ens, evm, flows, markets, nft, snapshots, switches, yield_history
from .security import annotate_light_alerts
from .validation import normalize_owner

log = logging.getLogger("monitor.portfolio")


def _unknown_rows() -> list[dict[str, Any]]:
    try:
        from . import discover
        return discover.public_unknown()
    except Exception:
        return []

# In-process cache so the UI and MCP can share a recent snapshot.
_SNAPSHOT: dict[str, Any] | None = None
_SNAPSHOT_AT = 0.0
_LOCK = asyncio.Lock()
REFRESH_TTL = 60
# A forced read answers within REFRESH_WAIT_SECONDS. If the chain is slower, the
# request returns the last saved snapshot with refreshing=True and the read goes on
# in the background, so Umbrel's proxy never drops the request.
REFRESH_WAIT_SECONDS = 25.0
# Phone alerts read the portfolio on this clock, not only when the page is open.
WATCH_FIRST = 60
WATCH_EVERY = 15 * 60
WALLET_TIMEOUT = 60.0
WALLET_CONCURRENCY = 4
SOURCE_TIMEOUT = 20.0
ENRICH_TIMEOUT = 45.0
REFRESH_DEADLINE = 240.0
_TASK: asyncio.Task | None = None
_STATUS: dict[str, Any] = {
    "last_started_at": None,
    "last_finished_at": None,
    "last_ok": None,
    "last_error": None,
    "duration_s": None,
    "rpc": {},
    "wallets": [],
    "errors": [],
    "position_count": 0,
    "wallet_count": 0,
}


def cached_snapshot() -> dict[str, Any] | None:
    """Last snapshot in memory, or the one saved on disk after a restart."""
    global _SNAPSHOT, _SNAPSHOT_AT
    if _SNAPSHOT is None:
        stored = db.cache_get("portfolio")
        if isinstance(stored, dict) and "positions" in stored:
            _SNAPSHOT = stored
            _SNAPSHOT_AT = float(stored.get("ts") or stored.get("cached_at") or 0)
    return _SNAPSHOT


def invalidate() -> None:
    """Drop the cached snapshot so the next read scans the wallets just saved."""
    global _SNAPSHOT, _SNAPSHOT_AT
    _SNAPSHOT = None
    _SNAPSHOT_AT = 0.0


def refresh_status() -> dict[str, Any]:
    """Last refresh, without starting a new one. Safe to open in a browser."""
    from .evm import rpc_status

    return {
        "last_started_at": _STATUS.get("last_started_at"),
        "last_finished_at": _STATUS.get("last_finished_at"),
        "last_ok": _STATUS.get("last_ok"),
        "last_error": _STATUS.get("last_error"),
        "duration_s": _STATUS.get("duration_s"),
        "rpc": _STATUS.get("rpc") or rpc_status(),
        "wallets": _STATUS.get("wallets") or [],
        "errors": _STATUS.get("errors") or [],
        "position_count": _STATUS.get("position_count") or 0,
        "wallet_count": _STATUS.get("wallet_count") or 0,
    }


def _zero_total(owner: str) -> dict[str, Any]:
    return {
        "owner": owner,
        "defi_usd": 0.0,
        "btc": 0.0,
        "btc_usd": 0.0,
        "total_usd": 0.0,
        "wapy": 0.0,
        "wapy30": 0.0,
        "year_usd": 0.0,
    }


def failed_view(owner: str, errors: list[str]) -> dict[str, Any]:
    """A complete portfolio payload so the UI can render and show the banner."""
    return {
        "ok": False,
        "owner": owner,
        "ts": int(time.time()),
        "rpc_ok": False,
        "errors": errors,
        "fx_thb": None,
        "currency": "USD",
        "income": {
            "io": {"week_usd": 0.0, "month_usd": 0.0, "year_usd": 0.0, "apy_year": 0.0, "apy_month": 0.0},
            "moglie": {"week_usd": 0.0, "month_usd": 0.0, "year_usd": 0.0, "apy_year": 0.0, "apy_month": 0.0},
            "tutti": {"week_usd": 0.0, "month_usd": 0.0, "year_usd": 0.0, "apy_year": 0.0, "apy_month": 0.0},
            "view": {"week_usd": 0.0, "month_usd": 0.0, "year_usd": 0.0, "apy_year": 0.0, "apy_month": 0.0},
            "by_protocol": {"io": [], "moglie": [], "tutti": []},
        },
        "gas_usd": 0.0,
        "eth_price_usd": 0.0,
        "btc_price_usd": None,
        "node": {"configured": False, "connected": False, "detail": "Ricalcolo non completato."},
        "totals": {
            "io": _zero_total("io"),
            "moglie": _zero_total("moglie"),
            "tutti": _zero_total("tutti"),
            "view": _zero_total(owner),
        },
        "positions": [],
        "switches": [],
        "security": [],
        "btc_wallets": [],
        "btc_security": [],
        "btc_moves": [],
        "history": [],
        "wallet_series": yield_history.empty_wallet_series(),
        "realized_yield": yield_history.empty_realized_yield(),
        "comparisons": [],
        "advice": switches.empty_advice(),
        "ens_alerts": [],
        "ens_names": [],
        "security_summary": {
            "io": {"approvals": 0, "hidden": 0, "incidents": 0, "outflows": 0, "visible": 0},
            "moglie": {"approvals": 0, "hidden": 0, "incidents": 0, "outflows": 0, "visible": 0},
            "tutti": {"approvals": 0, "hidden": 0, "incidents": 0, "outflows": 0, "visible": 0},
            "view": {"approvals": 0, "hidden": 0, "incidents": 0, "outflows": 0, "visible": 0},
        },
        "wallet_count": _STATUS.get("wallet_count") or 0,
        "saved": False,
        "positions_open": _positions_open_setting(),
        "position_summary": {"io": {"count": 0, "usd": 0.0}, "moglie": {"count": 0, "usd": 0.0}},
        "sources": {},
    }


def _dismissed_alerts() -> list[str]:
    raw = db.get_setting("alert_dismissed", "[]") or "[]"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str)]


def _positions_open_setting() -> bool:
    try:
        return (db.get_setting("positions_open", "1") or "1") != "0"
    except Exception:  # noqa: BLE001
        return True


def _security_summary(owner: str) -> dict[str, Any]:
    empty = {"approvals": 0, "hidden": 0, "incidents": 0, "outflows": 0, "visible": 0}
    try:
        from .security import security_summary
        return {
            "io": security_summary("io"),
            "moglie": security_summary("moglie"),
            "tutti": security_summary("tutti"),
            "view": security_summary(owner),
        }
    except Exception:  # noqa: BLE001
        return {"io": empty, "moglie": empty, "tutti": empty, "view": empty}


def filter_owner(owner: str, item_owner: str) -> bool:
    return owner == "tutti" or owner == item_owner


def monthly_yield_pct(apy_pct: float) -> float:
    """Compound monthly rate, in percent: (1+APY)^(1/12)-1."""
    try:
        apy = float(apy_pct)
    except (TypeError, ValueError):
        return 0.0
    if apy <= -100:
        return 0.0
    return ((1.0 + apy / 100.0) ** (1.0 / 12.0) - 1.0) * 100.0


def income_figures(positions: list[dict[str, Any]]) -> dict[str, float]:
    """Dollar income is the annual APY split into a week, a month and a year."""
    st = stats(positions)
    year = float(st["year_usd"])
    apy = float(st["wapy"])
    return {
        "week_usd": year / 52.0,
        "month_usd": year / 12.0,
        "year_usd": year,
        "apy_year": apy,
        "apy_month": monthly_yield_pct(apy),
    }


def income_by_protocol(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, float]] = {}
    for row in positions:
        if row.get("protocol") == "Wallet" or row.get("apy") is None or not row.get("usd"):
            continue
        bucket = grouped.setdefault(str(row["protocol"]), {"usd": 0.0, "year": 0.0})
        usd = float(row["usd"])
        bucket["usd"] += usd
        bucket["year"] += usd * float(row["apy"]) / 100.0
    out = []
    for protocol, bucket in grouped.items():
        apy = (bucket["year"] / bucket["usd"] * 100.0) if bucket["usd"] else 0.0
        out.append({
            "protocol": protocol,
            "usd": bucket["usd"],
            "week_usd": bucket["year"] / 52.0,
            "month_usd": bucket["year"] / 12.0,
            "year_usd": bucket["year"],
            "apy_year": apy,
            "apy_month": monthly_yield_pct(apy),
        })
    out.sort(key=lambda item: item["year_usd"], reverse=True)
    return out


def stats(positions: list[dict[str, Any]]) -> dict[str, float]:
    # Wallet ETH is included in portfolio totals, but not in the APY average.
    # Positions with an unknown APY stay in the total and are left out of the average
    # so a missing rate is not treated as 0%.
    defi = [p for p in positions if p.get("protocol") != "Wallet"]
    defi_usd = sum(float(p.get("usd") or 0) for p in defi)
    known = [p for p in defi if p.get("apy") is not None and p.get("usd")]
    known_usd = sum(float(p.get("usd") or 0) for p in known)
    year = sum(float(p.get("usd") or 0) * float(p["apy"]) / 100.0 for p in known)
    wapy = (year / known_usd * 100.0) if known_usd else 0.0
    known30 = [p for p in defi if p.get("apy30") is not None and p.get("usd")]
    known30_usd = sum(float(p.get("usd") or 0) for p in known30)
    weighted30 = sum(float(p.get("usd") or 0) * float(p["apy30"]) for p in known30)
    wapy30 = (weighted30 / known30_usd) if known30_usd else 0.0
    wallet_usd = sum(float(p.get("usd") or 0) for p in positions if p.get("protocol") == "Wallet")
    return {
        "total_usd": defi_usd + wallet_usd,
        "defi_usd": defi_usd,
        "wallet_usd": wallet_usd,
        "year_usd": year,
        "wapy": wapy,
        "wapy30": wapy30,
    }


def consistency_notes(
    positions: list[dict[str, Any]],
    totals: dict[str, dict[str, Any]],
    income: dict[str, Any],
) -> list[str]:
    """Flag a view whose totals, weighted APY or income do not match the rows."""
    notes: list[str] = []
    io = float(totals["io"]["total_usd"])
    moglie = float(totals["moglie"]["total_usd"])
    tutti = float(totals["tutti"]["total_usd"])
    if abs(io + moglie - tutti) > 0.05:
        notes.append("I totali Io e Moglie non sommano al Combinato.")
    summed = sum(float(p.get("usd") or 0) for p in positions)
    if abs(summed - tutti) > 0.05:
        notes.append("La somma delle posizioni non coincide con il totale.")
    st = stats(positions)
    year = float(income["tutti"]["year_usd"])
    if abs(year - float(st["year_usd"])) > 0.05:
        notes.append("Il reddito annuo non coincide con saldo per APY.")
    if abs(float(income["tutti"]["apy_year"]) - float(st["wapy"])) > 0.01:
        notes.append("L'APY medio non è pesato sul valore.")
    return notes


def history_snapshot(positions: list[dict[str, Any]], eth_usd: float | None = None) -> dict[str, Any]:
    """Hourly row: totals, per wallet, and each position's amount (not only dollars).

    ``eth_usd`` is saved so the yield of exchange-rate staking tokens can be
    measured in ETH even when no ETH-pegged position is held.
    """
    summary = stats(positions)
    wallets: dict[tuple[str, str], dict[str, Any]] = {}
    packed: list[dict[str, Any]] = []
    for row in positions:
        label = str(row.get("label") or "Portafoglio")
        owner = str(row.get("owner") or "")
        slot = wallets.setdefault(owner + "\0" + label, {"label": label, "owner": owner, "total_usd": 0.0})
        usd = row.get("usd")
        if usd is not None:
            slot["total_usd"] += float(usd)
        apy = row.get("apy")
        packed.append({
            "label": label,
            "owner": owner,
            "protocol": row.get("protocol"),
            "asset": row.get("asset"),
            "value_usd": None if usd is None else round(float(usd), 6),
            "apy": None if apy is None else float(apy),
            "amount": float(row.get("amount") or 0),
            "chain": row.get("chain") or "",
        })
        if row.get("debt"):
            packed[-1]["debt"] = True
    snapshot = {
        "defi_usd": summary["defi_usd"] + summary["wallet_usd"],
        "year_usd": summary["year_usd"],
        "wapy": summary["wapy"],
        "total_usd": summary["total_usd"],
        "wallets": [
            {"label": item["label"], "owner": item["owner"], "total_usd": round(item["total_usd"], 6)}
            for item in wallets.values()
        ],
        "positions": packed,
    }
    price = float(eth_usd or 0)
    if price > 0:
        snapshot["eth_usd"] = round(price, 6)
    return snapshot


def position_summary(positions: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for owner in ("io", "moglie"):
        rows = [p for p in positions if p.get("owner") == owner]
        out[owner] = {
            "count": len(rows),
            "usd": sum(float(p.get("usd") or 0) for p in rows),
        }
    return out


def _source_status(rpc_ok: bool, fx: float | None) -> dict[str, Any]:
    def pack(label: str, key: str, ok: bool) -> dict[str, Any]:
        at = markets.fetched_at(key)
        return {"label": label, "at": int(at) if at else None, "ok": bool(ok and at)}

    return {
        "balances": {"label": "Saldi on-chain", "at": int(time.time()), "ok": bool(rpc_ok)},
        "apy": pack("APY DefiLlama", markets.LLAMA_POOLS, True),
        "prices": pack("Prezzi", "source:prices", True),
        "fx": pack("Cambio THB", "source:fx", fx is not None),
    }


def _lookup_price(px: dict[str, float], row: dict[str, Any]) -> float:
    if row.get("valuation_ok") is False:
        return 0.0
    if row.get("asset") == "ETH":
        return float(px.get("ETH") or 0)
    key = row.get("price_token") or ""
    if not key:
        return 0.0
    if key in px:
        return float(px[key])
    return float(px.get(key.lower()) or 0)


async def _enrich(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Attach price and APY. Never drop a position because either lookup failed."""
    alerts: list[str] = []
    tokens = ["ETH"]
    for row in rows:
        token = row.get("price_token")
        if token:
            tokens.append(token)
    try:
        px = await markets.prices_usd(list(dict.fromkeys(tokens)))
    except Exception as exc:  # noqa: BLE001
        log.warning("Price feed failed: %s", exc)
        px = {}
        alerts.append(f"Listino prezzi non disponibile: {exc}. Le posizioni restano in elenco senza dollari.")
    out = []
    missing_price: list[str] = []
    missing_apy: list[str] = []
    lido: tuple[float | None, float | None] | None = None
    for row in rows:
        name = f"{row.get('protocol')} {row.get('asset')}"
        price = _lookup_price(px, row)
        apy, apy30, pool = (None, None, None)
        if row.get("debt"):
            # Borrow cost from the pool's live rate. Applied to a negative value, it lowers income.
            borrow = row.get("borrow_apy")
            apy = None if borrow is None else float(borrow)
            apy30 = apy
        elif row.get("onchain_apy") is not None:
            # Aave V3-style supply: live pool rate, plus the Lido rate for stETH collateral.
            base = (0.0, 0.0)
            if row.get("lido_base"):
                if lido is None:
                    try:
                        got = await markets.apy_for("lido", "STETH", "ethereum")
                        lido = (got[0], got[1])
                    except Exception as exc:  # noqa: BLE001
                        log.warning("APY Lido non disponibile: %s", exc)
                        lido = (None, None)
                base = (float(lido[0] or 0.0), float(lido[1] if lido[1] is not None else (lido[0] or 0.0)))
            apy = float(row["onchain_apy"]) + base[0]
            apy30 = apy
            try:
                _live, avg30, pool = await markets.apy_for(
                    row.get("llama_project"), row.get("llama_symbol") or row.get("asset"), "ethereum", None,
                )
                if avg30 is not None:
                    apy30 = float(avg30) + base[1]
            except Exception as exc:  # noqa: BLE001
                log.info("Media 30 giorni non disponibile per %s: %s", name, exc)
        elif row.get("protocol") != "Wallet":
            try:
                apy, apy30, pool = await markets.apy_for(
                    row.get("llama_project"),
                    row.get("llama_symbol") or row.get("asset"),
                    row.get("chain") or "ethereum",
                    row.get("llama_meta"),
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("APY lookup failed for %s: %s", name, exc)
                apy, apy30, pool = None, None, None
        if price <= 0:
            usd = None
            price_out = None
            if row.get("valuation_ok") is not False:
                missing_price.append(name)
                log.warning("Prezzo non disponibile per %s", name)
        else:
            usd = float(row["amount"]) * float(price)
            price_out = price
            # Hide leftover dust only when we actually know the dollar value.
            if usd < 1:
                continue
            if row.get("debt"):
                usd = -usd
        item = {
            **row,
            "price_usd": price_out,
            "usd": usd,
            "apy": apy,
            "apy30": apy30 if apy30 is not None else apy,
            "apy_available": apy is not None if row.get("protocol") != "Wallet" else None,
            "risk": switches.risk_of(row["protocol"], row.get("asset")),
            "pool_id": (pool or {}).get("pool"),
        }
        if row.get("protocol") != "Wallet" and apy is None:
            missing_apy.append(name)
            log.warning("APY non disponibile per %s", name)
        out.append(item)
    if missing_price:
        alerts.append(
            "Prezzo non disponibile, posizione comunque in elenco: " + ", ".join(missing_price)
        )
    if missing_apy:
        alerts.append(
            "APY non disponibile, posizione comunque in elenco: " + ", ".join(missing_apy)
        )
    return out, alerts


def _empty_raw() -> dict[str, Any]:
    return {
        "ts": int(time.time()),
        "rpc_ok": False,
        "errors": [],
        "positions": [],
        "switches": [],
        "security": [],
        "btc_wallets": [],
        "btc_security": [],
        "btc_price_usd": None,
        "fx_thb": None,
        "gas_usd": 0.0,
        "eth_price_usd": 0.0,
        "node": {"configured": False, "connected": False, "detail": "Nessuno snapshot salvato."},
        "alternatives": [],
        "evm_owners": [],
        "wallet_count": 0,
        "ens_names": [],
        "ens_alerts": [],
        "saved": False,
    }


def refresh_running() -> bool:
    return _TASK is not None and not _TASK.done()


def _task_done(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        # The message can name an RPC URL. The log keeps only the type.
        log.warning("Ricalcolo in background non riuscito (%s).", type(exc).__name__)
        _STATUS["last_ok"] = False
        _STATUS["last_error"] = str(exc)
        _STATUS["last_finished_at"] = time.time()


def _start_refresh(fresh_nfts: bool) -> asyncio.Task:
    global _TASK
    if refresh_running():
        return _TASK  # type: ignore[return-value]
    _TASK = asyncio.create_task(_refresh_with_deadline(fresh_nfts))
    _TASK.add_done_callback(_task_done)
    return _TASK


async def watch_once() -> None:
    """One scheduled read. A refresh that is already running is not started again."""
    try:
        task = _start_refresh(False)
        await task
    except Exception as exc:  # noqa: BLE001
        log.warning("Ricalcolo periodico non riuscito (%s).", type(exc).__name__)


async def watch_loop() -> None:
    """Read positions every 15 minutes so phone alerts do not wait for the browser."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    await asyncio.sleep(WATCH_FIRST)
    while True:
        started = time.monotonic()
        await watch_once()
        wait = WATCH_EVERY - (time.monotonic() - started)
        await asyncio.sleep(max(1.0, wait))


async def _refresh_with_deadline(fresh_nfts: bool) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(_refresh_locked(fresh_nfts), timeout=REFRESH_DEADLINE)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"il ricalcolo ha superato {REFRESH_DEADLINE:.0f} s") from exc


async def refresh(
    force: bool = False,
    *,
    fresh_nfts: bool = False,
    wait: float | None = None,
) -> dict[str, Any]:
    """Cached snapshot, or a forced read that never blocks a request for long."""
    if not force:
        cached = cached_snapshot()
        if cached:
            out = {**cached, "refreshing": refresh_running()}
            failed_at = float(_STATUS.get("last_finished_at") or 0)
            if (
                not out["refreshing"]
                and _STATUS.get("last_ok") is False
                and failed_at >= float(cached.get("ts") or 0)
            ):
                out["errors"] = list(cached.get("errors") or []) + [
                    f"Ricalcolo non riuscito: {_STATUS.get('last_error')}. Resta l'ultimo saldo."
                ]
                out["kept_previous"] = True
            return out
        return {**_empty_raw(), "refreshing": refresh_running()}
    task = _start_refresh(fresh_nfts)
    limit = REFRESH_WAIT_SECONDS if wait is None else wait
    done, _pending = await asyncio.wait({task}, timeout=limit)
    if task in done:
        return {**task.result(), "refreshing": False}
    previous = cached_snapshot()
    if previous:
        return {**previous, "refreshing": True}
    raw = _empty_raw()
    raw["errors"] = ["Primo ricalcolo in corso: i saldi arrivano tra poco."]
    raw["refreshing"] = True
    return raw


def _previous_rows(previous: dict[str, Any] | None, wallet: dict[str, Any]) -> list[dict[str, Any]]:
    """Last saved rows of one wallet, so a slow wallet does not drop to 0 $."""
    rows = []
    for row in (previous or {}).get("positions") or []:
        if (
            row.get("owner") == wallet.get("owner")
            and row.get("label") == wallet.get("label")
            and str(row.get("address") or "").lower() == str(wallet.get("address") or "").lower()
        ):
            keep = {k: v for k, v in row.items() if k not in {"alternatives"}}
            keep["stale"] = True
            rows.append(keep)
    return rows


async def _refresh_locked(fresh_nfts: bool = False) -> dict[str, Any]:
    global _SNAPSHOT, _SNAPSHOT_AT
    async with _LOCK:
        now = time.time()
        previous = cached_snapshot()
        _STATUS["last_started_at"] = time.time()
        _STATUS["last_ok"] = None
        markets.invalidate()
        # NFT inventory is lazy. Only Aggiorna (full) drops it; a startup
        # refresh still re-reads the balances, prices and APYs that are on screen.
        if fresh_nfts:
            nft.invalidate_caches()
        evm_wallets = db.list_evm()
        positions: list[dict[str, Any]] = []
        errors: list[str] = []
        chains_ok: dict[str, bool] = {}
        from .protocols import CHAINS

        async def _probe(chain_id: str, chain: dict[str, Any]) -> tuple[str, bool, str | None]:
            try:
                await evm.eth_rpc("eth_blockNumber", [], chain=chain_id)
                return chain_id, True, None
            except Exception as exc:  # noqa: BLE001
                return chain_id, False, f"RPC {chain['label']} non raggiungibile: {exc}"

        probes = await asyncio.gather(
            *[_probe(chain_id, chain) for chain_id, chain in CHAINS.items() if chain.get("scan_balances", True)]
        )
        for chain_id, ok, message in probes:
            chains_ok[chain_id] = ok
            if message:
                log.warning(message)
                errors.append(message)
        rpc_ok = any(chains_ok.values())

        from .evm import rpc_status

        wallet_reports: list[dict[str, Any]] = []

        gate = asyncio.Semaphore(WALLET_CONCURRENCY)

        async def _scan_evm(w: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
            async with gate:
                return await _scan_one(w)

        async def _scan_one(w: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
            try:
                try:
                    found, notes, reports = await asyncio.wait_for(
                        evm.scan_wallet(w["address"], w["owner"], w["label"], chains_ok),
                        timeout=WALLET_TIMEOUT,
                    )
                except asyncio.TimeoutError as exc:
                    raise RuntimeError(f"nessuna risposta entro {WALLET_TIMEOUT:.0f} s") from exc
                by_chain: dict[str, list[str]] = {}
                for report in reports:
                    by_chain.setdefault(report["chain"], []).append(f"{report['asset']}: {report['error']}")
                return found, notes, {
                    "label": w["label"],
                    "owner": w["owner"],
                    "address": w["address"],
                    "positions": len(found),
                    "chains": [
                        {"chain": chain, "ok": not msgs, "errors": msgs}
                        for chain, msgs in by_chain.items()
                    ],
                }
            except Exception as exc:  # noqa: BLE001
                log.warning("Lettura %s fallita: %s", w["label"], exc)
                kept = _previous_rows(previous, w)
                note = f"Lettura {w['label']}: {exc}."
                if kept:
                    note += " Restano i saldi dell'aggiornamento precedente."
                return kept, [note], {
                    "label": w["label"],
                    "owner": w["owner"],
                    "address": w["address"],
                    "positions": 0,
                    "chains": [{"chain": "ethereum", "ok": False, "errors": [str(exc)]}],
                }

        if rpc_ok and evm_wallets:
            scanned = await asyncio.gather(*[_scan_evm(w) for w in evm_wallets])
            for found, notes, report in scanned:
                positions.extend(found)
                errors.extend(notes)
                wallet_reports.append(report)
        elif evm_wallets:
            for w in evm_wallets:
                wallet_reports.append(
                    {
                        "label": w["label"],
                        "owner": w["owner"],
                        "address": w["address"],
                        "positions": 0,
                        "chains": [
                            {"chain": chain, "ok": False, "errors": ["RPC non raggiungibile"]}
                            for chain, ok in chains_ok.items()
                            if not ok
                        ],
                    }
                )
        nothing_new = not positions or all(p.get("stale") for p in positions)
        if evm_wallets and nothing_new and previous and previous.get("positions"):
            # Nothing read (network down right after a restart, RPC limits). Keep the
            # last saved snapshot and history instead of saving a portfolio at 0 $.
            raise RuntimeError("nessun saldo letto: " + ("; ".join(errors[:3]) or "rete non raggiungibile"))
        if positions:
            try:
                positions, alerts = await asyncio.wait_for(_enrich(positions), timeout=ENRICH_TIMEOUT)
                errors.extend(alerts)
            except Exception as exc:  # noqa: BLE001
                log.warning("Arricchimento prezzi/APY fallito: %s", exc)
                errors.append(f"Prezzi o APY: {exc}. Le posizioni lette restano in elenco.")
                positions = [{**p, "price_usd": None, "usd": None, "apy": None, "apy30": None, "risk": switches.risk_of(p["protocol"], p.get("asset"))} for p in positions]

        if previous and previous.get("positions") and positions:
            known = sum(abs(float(p.get("usd") or 0)) for p in positions)
            if known <= 0:
                raise RuntimeError("prezzi non letti: " + ("; ".join(errors[-2:]) or "listino non raggiungibile"))
        try:
            fx = await asyncio.wait_for(markets.fx_thb(), timeout=SOURCE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            log.warning("Cambio THB non letto: %s", exc)
            fx = None
        if fx is None and previous and previous.get("fx_thb"):
            fx = previous.get("fx_thb")
        eth_price = 0.0
        for p in positions:
            if p.get("asset") == "ETH" and p.get("price_usd"):
                eth_price = float(p["price_usd"])
                break
        if not eth_price:
            try:
                from .protocols import WETH
                px = await markets.prices_usd([WETH])
                eth_price = px.get(f"ethereum:{WETH.lower()}") or px.get("ETH") or 0
            except Exception as exc:  # noqa: BLE001
                log.warning("Prezzo ETH di riserva non disponibile: %s", exc)
                errors.append(f"Prezzo ETH non disponibile: {exc}")
                eth_price = 0

        gas_override = db.get_setting("gas_estimate_usd")
        override = float(gas_override) if gas_override else None
        try:
            gas_usd = await asyncio.wait_for(switches.gas_usd_now(override, eth_price or 0), timeout=SOURCE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            log.warning("Gas non letto: %s", exc)
            gas_usd = float((previous or {}).get("gas_usd") or override or 0)
        try:
            alts = await asyncio.wait_for(switches.market_alternatives(positions), timeout=SOURCE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            alts = []
            errors.append(f"Mercato APY: {exc}")
        pos_with_alts = []
        for p in positions:
            p = dict(p)
            p["alternatives"] = alts
            pos_with_alts.append(p)
        ideas, anomalies = switches.classify_switches(pos_with_alts, gas_usd)

        try:
            health = await asyncio.wait_for(markets.protocol_health(), timeout=SOURCE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            health = []
            errors.append(f"Controlli di sicurezza: {exc}")

        ens_names: list[dict[str, Any]] = []
        if rpc_ok and chains_ok.get("ethereum") and evm_wallets:
            try:
                ens_names = await asyncio.wait_for(ens.scan_wallets(evm_wallets), timeout=12)
            except Exception as exc:  # noqa: BLE001
                log.warning("Scadenze ENS non lette: %s", exc)
                errors.append(f"Scadenze ENS non lette: {exc}")
        ens_alerts = ens.alerts_for(ens_names)

        def hist_payload(owner_name: str) -> dict[str, Any]:
            return history_snapshot(
                [p for p in positions if filter_owner(owner_name, p["owner"])],
                eth_usd=eth_price,
            )

        created_flows: list[dict[str, Any]] = []
        if evm_wallets and not positions:
            errors.append(
                "I portafogli Ethereum sono salvati, ma questo ricalcolo non ha trovato posizioni. "
                "Controlla /api/debug/refresh-status per la rete e l'errore di ogni indirizzo."
            )
        elif positions:
            try:
                created_flows = list(flows.observe_positions(positions) or [])
            except Exception as exc:  # noqa: BLE001
                log.warning("Confronto quantità non salvato: %s", exc)
                errors.append("Non sono riuscito a confrontare le quantità con l'aggiornamento precedente.")

        for owner in ("io", "moglie", "tutti"):
            db.save_history(owner, hist_payload(owner))
        if rpc_ok or positions:
            try:
                db.save_portfolio_snapshots(snapshots.snapshot_rows(positions))
            except Exception as exc:  # noqa: BLE001
                log.warning("Storico del valore non salvato: %s", exc)

        snapshot = {
            "ts": int(time.time()),
            "rpc_ok": rpc_ok,
            "errors": errors,
            "positions": positions,
            "unknown_tokens": _unknown_rows(),
            "switches": ideas,
            "switch_anomalies": anomalies,
            "security": health,
            "fx_thb": fx,
            "gas_usd": gas_usd,
            "eth_price_usd": eth_price,
            "alternatives": alts,
            "evm_owners": [w["owner"] for w in evm_wallets],
            "wallet_count": len(evm_wallets),
            "ens_names": ens_names,
            "ens_alerts": ens_alerts,
            "sources": _source_status(rpc_ok, fx),
            "saved": True,
        }
        _SNAPSHOT = snapshot
        _SNAPSHOT_AT = now
        try:
            db.cache_set("portfolio", snapshot)
        except Exception as exc:  # noqa: BLE001
            log.warning("Snapshot non salvato: %s", exc)
        _STATUS.update(
            {
                "last_finished_at": time.time(),
                "last_ok": True,
                "last_error": None,
                "duration_s": round(time.time() - (_STATUS.get("last_started_at") or time.time()), 3),
                "rpc": rpc_status(),
                "wallets": wallet_reports,
                "errors": list(errors),
                "position_count": len(positions),
                "wallet_count": len(evm_wallets),
            }
        )
        try:
            from . import ntfy

            await ntfy.consider_portfolio(positions, created_flows, health if isinstance(health, list) else [])
        except Exception:  # noqa: BLE001
            log.warning("Avvisi telefono non preparati.")
        return snapshot


async def snapshot(owner: str = "tutti", force: bool = False, *, fresh_nfts: bool = False) -> dict[str, Any]:
    owner = normalize_owner(owner, allow_all=True)
    refreshing = False
    try:
        data = await refresh(force=force, fresh_nfts=fresh_nfts)
        refreshing = bool(data.get("refreshing"))
    except Exception as exc:  # noqa: BLE001
        log.exception("snapshot failed")
        _STATUS["last_ok"] = False
        _STATUS["last_error"] = str(exc)
        _STATUS["last_finished_at"] = time.time()
        message = f"Ricalcolo non riuscito: {exc}. Resta l'ultimo saldo."
        _STATUS["errors"] = [message]
        previous = cached_snapshot()
        if isinstance(previous, dict) and previous.get("positions") is not None:
            data = dict(previous)
            data["errors"] = list(previous.get("errors") or []) + [message]
            data["kept_previous"] = True
            data["saved"] = True
        else:
            data = {
                "ts": int(time.time()),
                "rpc_ok": False,
                "errors": [message],
                "positions": [],
                "switches": [],
                "security": [],
                "btc_wallets": [],
                "btc_security": [],
                "btc_price_usd": None,
                "fx_thb": None,
                "gas_usd": 0.0,
                "eth_price_usd": 0.0,
                "node": {"configured": False, "connected": False, "detail": str(exc)},
                "alternatives": [],
                "evm_owners": [],
                "wallet_count": 0,
                "ens_names": [],
                "ens_alerts": [],
                "saved": False,
                "kept_previous": False,
            }
    positions = [p for p in data["positions"] if filter_owner(owner, p["owner"])]
    ideas, released = switches.mark_switch_hides(
        [s for s in data["switches"] if filter_owner(owner, s["owner"])],
        db.list_switch_hides(),
    )
    for owner_key, source, target in released:
        db.unhide_switch(owner_key, source, target)
    held = {p["protocol"] for p in positions}
    security = [c for c in data["security"] if c.get("protocol") in held or c.get("protocol") in {p.get("asset") for p in positions}]
    # protocol_health tags protocol OR stable name; filter to held protocols mostly
    security = [
        c for c in data["security"]
        if c.get("protocol") in held or (c.get("protocol") in {"USDC", "USDT", "DAI", "USDS"} and any(p.get("asset") == c.get("protocol") for p in positions))
    ]
    def totals(filt: str) -> dict[str, Any]:
        pos = [p for p in data["positions"] if filter_owner(filt, p["owner"])]
        st = stats(pos)
        return {
            "owner": filt,
            "defi_usd": st["defi_usd"] + st["wallet_usd"],
            "total_usd": st["total_usd"],
            "wapy": st["wapy"],
            "wapy30": st["wapy30"],
            "year_usd": st["year_usd"],
        }

    all_positions = data["positions"]
    income = {
        "io": income_figures([p for p in all_positions if filter_owner("io", p["owner"])]),
        "moglie": income_figures([p for p in all_positions if filter_owner("moglie", p["owner"])]),
        "tutti": income_figures(all_positions),
        "view": income_figures(positions),
        "by_protocol": {
            "io": income_by_protocol([p for p in all_positions if filter_owner("io", p["owner"])]),
            "moglie": income_by_protocol([p for p in all_positions if filter_owner("moglie", p["owner"])]),
            "tutti": income_by_protocol(all_positions),
        },
    }
    currency = (db.get_setting("currency") or "USD").upper()
    if currency not in {"USD", "THB"}:
        currency = "USD"

    ens_alerts = [a for a in (data.get("ens_alerts") or []) if filter_owner(owner, a.get("owner"))]
    ens_names = [a for a in (data.get("ens_names") or []) if filter_owner(owner, a.get("owner"))]
    try:
        history = db.get_history(owner, days=config.HISTORY_KEEP_DAYS)
    except Exception as exc:  # noqa: BLE001
        log.warning("Storico non letto: %s", exc)
        history = []
    series_rows = [row for row in history if str(row.get("owner") or "") == owner]
    try:
        history_view = yield_history.build(series_rows, now=data.get("ts"))
    except Exception as exc:  # noqa: BLE001
        log.warning("Rendimento reale non calcolato: %s", exc)
        history_view = {
            "wallet_series": yield_history.empty_wallet_series(),
            "realized_yield": yield_history.empty_realized_yield(),
        }
    try:
        comparisons = switches.compare_rates(positions, float(data.get("gas_usd") or 0))
    except Exception as exc:  # noqa: BLE001
        log.warning("Confronto tassi non calcolato: %s", exc)
        comparisons = []
    try:
        shared = list(data.get("alternatives") or [])
        prepared = []
        for raw in data.get("positions") or []:
            row = dict(raw)
            if shared and not row.get("alternatives"):
                row["alternatives"] = shared
            prepared.append(row)
        protocol_cap = switches.clamp_cap(db.get_setting("protocol_cap_pct", "25"), 25)
        issuer_cap = switches.clamp_cap(db.get_setting("issuer_cap_pct", "40"), 40)
        advice = switches.best_advice(prepared, float(data.get("gas_usd") or 0), protocol_cap, issuer_cap)
    except Exception as exc:  # noqa: BLE001
        log.warning("Consiglio non calcolato: %s", exc)
        advice = switches.empty_advice()

    built_totals = {
        "io": totals("io"),
        "moglie": totals("moglie"),
        "tutti": totals("tutti"),
        "view": totals(owner),
    }
    notes = consistency_notes(data["positions"], built_totals, income)
    summaries = _security_summary(owner)
    annotate_light_alerts(security, ens_alerts, summaries, data["positions"], owner)
    shown = [dict(row) if isinstance(row, dict) else row for row in positions]
    try:
        yield_history.attach_apy7(shown, series_rows, now=data.get("ts"))
    except Exception as exc:  # noqa: BLE001
        log.warning("Media a 7 giorni non calcolata: %s", exc)
        for row in shown:
            if isinstance(row, dict):
                row["apy7"] = None
                row["apy7_days"] = 0
    return {
        "owner": owner,
        "ts": data["ts"],
        "rpc_ok": data["rpc_ok"],
        "errors": list(data["errors"]) + notes,
        "fx_thb": data.get("fx_thb"),
        "currency": currency,
        "income": income,
        "gas_usd": data["gas_usd"],
        "eth_price_usd": data["eth_price_usd"],
        "totals": built_totals,
        "position_summary": position_summary(data["positions"]),
        "positions_open": (db.get_setting("positions_open", "1") or "1") != "0",
        "sources": data.get("sources") or {},
        "positions": shown,
        "unknown_tokens": [
            row for row in (data.get("unknown_tokens") or [])
            if filter_owner(owner, row.get("owner"))
        ],
        "switches": ideas,
        "switch_anomalies": [row for row in (data.get("switch_anomalies") or []) if filter_owner(owner, row.get("owner"))],
        "security": security,
        "history": history,
        "wallet_series": history_view["wallet_series"],
        "realized_yield": history_view["realized_yield"],
        "comparisons": comparisons,
        "advice": advice,
        "ens_alerts": ens_alerts,
        "ens_names": ens_names,
        "security_summary": summaries,
        "alert_dismissed": _dismissed_alerts(),
        "fund_flows": flows.list_public_flows(owner),
        "saved": data.get("saved") is not False,
        "kept_previous": bool(data.get("kept_previous")),
        "wallet_count": sum(1 for item in (data.get("evm_owners") or []) if filter_owner(owner, item)),
        "wallet_names": [
            {"owner": row["owner"], "label": row["label"]}
            for row in db.list_evm()
            if filter_owner(owner, row.get("owner"))
        ],
        "ok": not data.get("errors"),
        "refreshing": refreshing,
    }
