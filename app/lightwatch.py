"""Light background checks that used to run as an hourly routine.

Every 15 minutes, with a few small public reads:
  - USDC and USDT below 0.995 dollars;
  - stETH more than 2% under ETH;
  - Fluid fUSDC and fUSDT instant withdrawable liquidity under about 1 million dollars;
  - Aave V4 Core Hub, USDC: utilization close to 100%, or a spoke paused or frozen.

A check that cannot be read says nothing and keeps its last state. A problem is
announced once when it starts, through the same ntfy queue as every other alert
(which also tells the Grok Bot webhook). Messages carry no number and no address.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import httpx

from . import ntfy
from .db import get_setting, set_setting
from .protocols import AAVE_V4_HUBS, AAVE_V4_SPOKES, STETH, USDC, USDT, WETH

log = logging.getLogger("monitor.lightwatch")

CHECK_FIRST = 150
CHECK_EVERY = 15 * 60
PEG_FLOOR = 0.995
PEG_BACK = 0.997
STETH_DISCOUNT = 0.02
STETH_BACK = 0.015
FLUID_MIN_USD = 1_000_000.0
FLUID_BACK_USD = 1_500_000.0
V4_UTILIZATION = 0.95
V4_BACK = 0.92
FLUID_URL = "https://api.fluid.instadapp.io/v2/lending/1/tokens"
FLUID_SYMBOLS = ("fUSDC", "fUSDT")
STATE_KEY = "ntfy_market_state"

# Aave V4 Hub reads (checked against the Core Hub on Ethereum).
SELECTOR_HUB_ASSET_ID = "d6abe642"      # getAssetId(address)
SELECTOR_HUB_ADDED = "24ba667f"         # getAddedAssets(uint256)
SELECTOR_HUB_OWED = "0752c44c"          # getAssetTotalOwed(uint256)
SELECTOR_HUB_SPOKE_CONFIG = "f701f06e"  # getSpokeConfig(uint256,address)


def core_hub() -> str:
    for address, name in AAVE_V4_HUBS.items():
        if name == "Core":
            return address
    return ""


def _word(value: int) -> str:
    return format(int(value), "064x")


def _addr_word(address: str) -> str:
    return (address or "").lower().replace("0x", "").rjust(64, "0")


def _words(raw: str) -> list[int]:
    text = (raw or "").removeprefix("0x")
    return [int(text[i:i + 64], 16) for i in range(0, len(text) - len(text) % 64, 64)]


# ---- pure rules -----------------------------------------------------------

def _transition(state: dict[str, Any], key: str, bad: bool | None, recovered: bool) -> bool:
    """True once, when a check goes from fine to bad. None means unknown: keep state."""
    if bad is None:
        return False
    previous = str(state.get(key) or "ok")
    if bad and previous != "down":
        state[key] = "down"
        return True
    if not bad and previous == "down" and recovered:
        state[key] = "ok"
    return False


def _note(state: dict[str, Any], key: str, title: str, body: str, kind: str, protocol: str,
          severity: str = "high", priority: int = 4, detail: str = "") -> dict[str, Any]:
    seq = int(state.get("seq") or 0) + 1
    state["seq"] = seq
    return {
        "event_key": f"mkt|{key}|{seq}",
        "title": title,
        "body": body,
        "priority": priority,
        "alert": {"type": kind, "severity": severity, "protocol": protocol, "detail": detail or key},
    }


def evaluate(data: dict[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
    """data: usdc, usdt, steth, eth prices; fluid {symbol: usd}; v4 {...}. Missing means unknown."""
    notes: list[dict[str, Any]] = []

    for symbol in ("USDC", "USDT"):
        price = data.get(symbol.lower())
        key = f"peg_{symbol}"
        bad = None if price is None else float(price) < PEG_FLOOR
        recovered = price is not None and float(price) >= PEG_BACK
        if _transition(state, key, bad, recovered):
            notes.append(_note(
                state, key, f"{symbol} sotto un dollaro",
                f"{symbol} vale meno della soglia di sicurezza di un dollaro. Possibile depeg: controlla.",
                "stablecoin_below_peg", symbol, detail=symbol,
            ))

    steth, eth = data.get("steth"), data.get("eth")
    if steth is not None and eth:
        discount = 1 - float(steth) / float(eth)
        bad = discount > STETH_DISCOUNT
        recovered = discount <= STETH_BACK
    else:
        bad, recovered = None, False
    if _transition(state, "steth_discount", bad, recovered):
        notes.append(_note(
            state, "steth_discount", "stETH sotto ETH",
            "stETH è scambiato con uno sconto marcato rispetto a ETH. Controlla Lido e le posizioni in stETH.",
            "steth_discount", "Lido",
        ))

    for symbol, liquidity in sorted((data.get("fluid") or {}).items()):
        key = f"fluid_{symbol}"
        bad = None if liquidity is None else float(liquidity) < FLUID_MIN_USD
        recovered = liquidity is not None and float(liquidity) >= FLUID_BACK_USD
        if _transition(state, key, bad, recovered):
            notes.append(_note(
                state, key, f"Liquidità bassa su Fluid {symbol}",
                f"Su Fluid {symbol} si può prelevare subito molto poco. Un ritiro grande potrebbe restare in attesa.",
                "fluid_liquidity", "Fluid", detail=symbol,
            ))

    v4 = data.get("v4") or {}
    util = v4.get("utilization")
    bad = None if util is None else float(util) >= V4_UTILIZATION
    recovered = util is not None and float(util) <= V4_BACK
    if _transition(state, "v4_utilization", bad, recovered):
        notes.append(_note(
            state, "v4_utilization", "Aave V4 Core Hub quasi tutto prestato",
            "Sul Core Hub di Aave V4 quasi tutti i dollari digitali USDC sono in prestito. Prelevare potrebbe richiedere attesa.",
            "aave_v4_utilization", "Aave V4", detail="usdc",
        ))

    halted = v4.get("halted")
    if halted is not None:
        bad_now = bool(halted)
        if _transition(state, "v4_halt", bad_now, not bad_now):
            notes.append(_note(
                state, "v4_halt", "Aave V4 Core Hub in pausa",
                "Una parte del Core Hub di Aave V4 risulta in pausa o bloccata per USDC. Controlla subito.",
                "aave_v4_pause", "Aave V4", severity="urgent", priority=5, detail="usdc",
            ))
    return notes


def spokes_stopped(configs: dict[str, tuple[bool, bool]], state: dict[str, Any]) -> bool | None:
    """Spokes that were live and are now inactive or halted. First read only records them."""
    if not configs:
        return None
    known = {str(item) for item in (state.get("v4_live") or [])}
    stopped = False
    for name, (active, halted) in configs.items():
        if active and not halted:
            known.add(name)
        elif name in known:
            stopped = True
    state["v4_live"] = sorted(known)
    return stopped


# ---- reads ----------------------------------------------------------------

async def _get_json(url: str) -> Any:
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.get(url, headers={"User-Agent": "monitor-defi/0.8 (read-only homelab)"})
        resp.raise_for_status()
        return resp.json()


async def read_prices() -> dict[str, float | None]:
    out: dict[str, float | None] = {"usdc": None, "usdt": None, "steth": None, "eth": None}
    try:
        coins = ",".join((f"ethereum:{USDC}", f"ethereum:{USDT}", f"ethereum:{STETH}", f"ethereum:{WETH}"))
        data = await _get_json(f"https://coins.llama.fi/prices/current/{coins}")
        found = {k.lower(): v for k, v in (data.get("coins") or {}).items()}
        for name, token in (("usdc", USDC), ("usdt", USDT), ("steth", STETH), ("eth", WETH)):
            info = found.get(f"ethereum:{token}".lower())
            price = (info or {}).get("price")
            out[name] = float(price) if price else None
    except Exception:  # noqa: BLE001
        log.warning("Prezzi non letti.")
    return out


async def read_fluid() -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    try:
        data = await _get_json(FLUID_URL)
    except Exception:  # noqa: BLE001
        log.warning("Liquidità Fluid non letta.")
        return {symbol: None for symbol in FLUID_SYMBOLS}
    rows = {str(row.get("symbol")): row for row in (data.get("data") or [])}
    for symbol in FLUID_SYMBOLS:
        row = rows.get(symbol)
        try:
            decimals = int(row["decimals"])
            raw = int(row["liquiditySupplyData"]["withdrawable"])
            price = float((row.get("asset") or {}).get("price") or 1.0)
            out[symbol] = raw / (10 ** decimals) * price
        except Exception:  # noqa: BLE001
            out[symbol] = None
    return out


async def read_v4() -> dict[str, Any]:
    from . import evm

    hub = core_hub()
    result: dict[str, Any] = {"utilization": None, "halted": None, "configs": {}}
    if not hub:
        return result
    try:
        asset_id = await evm.eth_call(hub, "0x" + SELECTOR_HUB_ASSET_ID + _addr_word(USDC))
        added = await evm.eth_call(hub, "0x" + SELECTOR_HUB_ADDED + _word(asset_id))
        owed = await evm.eth_call(hub, "0x" + SELECTOR_HUB_OWED + _word(asset_id))
        if added > 0:
            result["utilization"] = min(1.0, owed / added)
        configs: dict[str, tuple[bool, bool]] = {}
        for spoke in AAVE_V4_SPOKES:
            raw = await evm.eth_call_raw(
                hub, "0x" + SELECTOR_HUB_SPOKE_CONFIG + _word(asset_id) + _addr_word(spoke["address"]),
            )
            words = _words(raw)
            if len(words) >= 5:
                configs[spoke["name"]] = (bool(words[3]), bool(words[4]))
        result["configs"] = configs
    except Exception:  # noqa: BLE001
        log.warning("Core Hub Aave V4 non letto.")
    return result


def _held() -> set[str]:
    from . import db

    portfolio = db.cache_get("portfolio") or {}
    return ntfy.exposure(list(portfolio.get("positions") or []))


async def run_once() -> int:
    """One pass. Returns how many alerts were queued. Never raises."""
    if not ntfy.enabled("market"):
        return 0
    try:
        held = _held()
        prices = await read_prices()
        data: dict[str, Any] = dict(prices)
        data["fluid"] = await read_fluid() if "Fluid" in held else {}
        state = ntfy._load_json(STATE_KEY)
        if "Aave" in held:
            v4 = await read_v4()
            v4["halted"] = spokes_stopped(v4.pop("configs", {}), state)
            data["v4"] = v4
        else:
            data["v4"] = {}
        notes = evaluate(data, state)
        ntfy._save_json(STATE_KEY, state)
        if notes:
            await ntfy.consider_light(notes)
        return len(notes)
    except Exception:  # noqa: BLE001
        log.warning("Controlli leggeri non completati.")
        return 0


async def loop() -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    await asyncio.sleep(CHECK_FIRST)
    while True:
        started = time.monotonic()
        await run_once()
        await asyncio.sleep(max(1.0, CHECK_EVERY - (time.monotonic() - started)))
