"""Tokens a wallet holds that are not on the fixed list.

Blockscout is queried at most every few hours. A token is promoted to a real
position only when its address is exactly a DefiLlama pool or underlying for a
major protocol and a price or ERC-4626 rate is reliable. Everything else stays
in the unrecognized list, with no dollar value and no phone alert.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any

import httpx

from .config import APP_VERSION
from .majors import LLAMA_PROJECTS, llama_chain

log = logging.getLogger("monitor.discover")

DISCOVER_TTL = 6 * 3600
_SPAM = re.compile(r"https?://|www\.|\.com|\.io|\.xyz|telegram|airdrop|\bclaim\b|visit", re.I)
_EXPLORERS = {
    "ethereum": "https://eth.blockscout.com",
    "bsc": "https://bnb.blockscout.com",
}
_KNOWN_UNDERLYING = {
    "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": ("WETH", 18),
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": ("USDC", 6),
    "0xdac17f958d2ee523a2206206994597c13d831ec7": ("USDT", 6),
    "0x6b175474e89094c44da98b954eedeac495271d0f": ("DAI", 18),
    "0xdc035d45d973e3ec169d2276ddab16f1e407384f": ("USDS", 18),
    "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599": ("WBTC", 8),
    "0xae7ab96520de3a18e5e111b5eaab095312d7fe84": ("stETH", 18),
    "0xcd5fe23c85820f7b72d0926fc9b05b43e359b7ee": ("weETH", 18),
    "0x35fa164735182de50811e8e2e824cfb9b6118ac2": ("eETH", 18),
}


def is_spam(symbol: str, name: str = "") -> bool:
    text = (symbol or "").strip()
    if not text or len(text) > 12:
        return True
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,11}", text):
        return True
    blob = f"{text} {name or ''}"
    if _SPAM.search(blob):
        return True
    if name and len(name) > 48:
        return True
    return False


def _addr(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("0x") and len(text) == 42:
        return text
    return ""


def receipt_index(pools: list[dict[str, Any]] | None) -> dict[tuple[str, str], dict[str, str]]:
    """Map (chain, token) to a major protocol when the address is on that pool."""
    found: dict[tuple[str, str], dict[str, str]] = {}
    for pool in pools or []:
        project = str(pool.get("project") or "").strip().lower()
        protocol = LLAMA_PROJECTS.get(project)
        chain = llama_chain(str(pool.get("chain") or ""))
        if not protocol or not chain:
            continue
        addresses = [_addr(pool.get("pool"))]
        for item in pool.get("underlyingTokens") or []:
            addresses.append(_addr(item))
        for token in addresses:
            if not token:
                continue
            found.setdefault((chain, token), {"protocol": protocol, "project": project})
    return found


def reliable_price(price: float | None) -> bool:
    try:
        value = float(price)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return value > 0 and value < 10_000_000


def classify(
    *,
    chain: str,
    token: str,
    symbol: str,
    decimals: int,
    index: dict[tuple[str, str], dict[str, str]],
    price: float | None = None,
) -> dict[str, Any] | None:
    """Priced receipt of a major protocol, or None."""
    hit = index.get((chain, token.lower()))
    if not hit or not reliable_price(price):
        return None
    asset = symbol or hit["protocol"]
    return {
        "chain": chain,
        "token": token.lower(),
        "protocol": hit["protocol"],
        "asset": asset,
        "symbol": symbol or asset,
        "kind": "erc20",
        "decimals": int(decimals),
        "underlying": "",
        "underlying_decimals": int(decimals),
        "price": token.lower(),
        "price_chain": chain,
        "price_token": f"{chain}:{token.lower()}",
        "llama_project": hit["project"],
        "llama_symbol": asset,
    }


def classify_with_underlying(
    *,
    chain: str,
    token: str,
    symbol: str,
    decimals: int,
    index: dict[tuple[str, str], dict[str, str]],
    underlying: str | None,
    underlying_decimals: int | None,
    underlying_symbol: str | None,
    price: float | None = None,
) -> dict[str, Any] | None:
    """ERC-4626 whose vault address is on a major pool, valued in the underlying."""
    hit = index.get((chain, token.lower()))
    if not hit:
        return None
    if underlying and underlying_symbol:
        return {
            "chain": chain,
            "token": token.lower(),
            "protocol": hit["protocol"],
            "asset": underlying_symbol,
            "symbol": symbol or underlying_symbol,
            "kind": "erc4626",
            "decimals": int(decimals),
            "underlying": underlying.lower(),
            "underlying_decimals": int(underlying_decimals or 18),
            "price": underlying.lower(),
            "price_chain": chain,
            "price_token": f"{chain}:{underlying.lower()}",
            "llama_project": hit["project"],
            "llama_symbol": underlying_symbol,
        }
    return classify(
        chain=chain, token=token, symbol=symbol, decimals=decimals,
        index=index, price=price,
    )


def public_unknown() -> list[dict[str, Any]]:
    from . import db

    payload = db.cache_get("unknown_tokens") or {}
    rows = payload.get("rows") if isinstance(payload, dict) else None
    return [row for row in (rows or []) if isinstance(row, dict)]


def _stamp_key(owner: str, label: str) -> str:
    return hashlib.sha256(f"{owner}|{label}".encode()).hexdigest()[:16]


def _fresh(owner: str, label: str) -> bool:
    from . import db

    payload = db.cache_get("unknown_tokens") or {}
    stamp = float((payload.get("stamps") or {}).get(_stamp_key(owner, label)) or 0)
    return time.time() - stamp < DISCOVER_TTL


def _store(owner: str, label: str, rows: list[dict[str, Any]]) -> None:
    from . import db

    payload = db.cache_get("unknown_tokens") or {}
    kept = [
        row for row in (payload.get("rows") or [])
        if not (row.get("owner") == owner and row.get("label") == label)
    ]
    kept.extend(rows)
    stamps = dict(payload.get("stamps") or {})
    stamps[_stamp_key(owner, label)] = time.time()
    db.cache_set("unknown_tokens", {"rows": kept[:80], "stamps": stamps})


async def observe(
    address: str,
    owner: str,
    label: str,
    known: list[dict[str, Any]],
    chains_ok: dict[str, bool] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return newly learned positions and refresh the unrecognized list."""
    if _fresh(owner, label):
        return [], public_unknown()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    known_addr = {
        (str(spec.get("chain") or ""), str(spec.get("token") or "").lower())
        for spec in known
    }
    learned_rows: list[dict[str, Any]] = []
    unknown_rows: list[dict[str, Any]] = []
    try:
        from . import markets

        pools = await markets.llama_pools()
    except Exception:
        pools = []
    index = receipt_index(pools if isinstance(pools, list) else [])
    for chain, host in _EXPLORERS.items():
        if chains_ok is not None and not chains_ok.get(chain, False):
            continue
        for item in await _token_balances(host, address):
            token = _addr((item.get("token") or {}).get("address") if isinstance(item.get("token"), dict) else "")
            if not token or (chain, token) in known_addr:
                continue
            meta = item.get("token") if isinstance(item.get("token"), dict) else {}
            if str(meta.get("type") or "ERC-20").upper() not in {"ERC-20", ""}:
                continue
            symbol = str(meta.get("symbol") or "").strip()
            name = str(meta.get("name") or "").strip()
            try:
                decimals = int(meta.get("decimals"))
            except (TypeError, ValueError):
                continue
            if decimals < 0 or decimals > 18:
                continue
            try:
                raw = int(item.get("value") or 0)
            except (TypeError, ValueError):
                continue
            if raw <= 0:
                continue
            amount = raw / float(10 ** decimals)
            if amount <= 0:
                continue
            hit = index.get((chain, token))
            spec = None
            if hit:
                if is_spam(symbol, name):
                    symbol = hit["protocol"]
                spec = await _spec_for(chain, token, symbol, decimals, raw, index)
            if spec:
                from . import db

                db.save_learned_token(spec)
                row = _position_from_balance(spec, raw, owner, label)
                if row:
                    learned_rows.append(row)
                continue
            if is_spam(symbol, name):
                continue
            from .protocols import CHAINS
            unknown_rows.append({
                "owner": owner,
                "label": label,
                "chain": CHAINS.get(chain, {}).get("label", chain),
                "symbol": symbol,
                "amount": amount,
                "unknown": True,
            })
            if len(unknown_rows) >= 25:
                break
    try:
        _store(owner, label, unknown_rows)
    except Exception:
        pass
    return learned_rows, unknown_rows


async def _spec_for(
    chain: str,
    token: str,
    symbol: str,
    decimals: int,
    raw: int,
    index: dict[tuple[str, str], dict[str, str]],
) -> dict[str, Any] | None:
    underlying = await _erc4626_underlying(chain, token, raw)
    price = None
    if underlying is None:
        price = await _coin_price(chain, token)
    return classify_with_underlying(
        chain=chain,
        token=token,
        symbol=symbol,
        decimals=decimals,
        index=index,
        underlying=underlying[0] if underlying else None,
        underlying_decimals=underlying[1] if underlying else None,
        underlying_symbol=underlying[2] if underlying else None,
        price=price,
    )


async def _erc4626_underlying(chain: str, token: str, raw: int) -> tuple[str, int, str] | None:
    from . import evm

    try:
        asset = await evm.eth_call(token, "0x38d52e0f", chain)
    except Exception:
        return None
    # eth_call returns an int. The address is the low 160 bits.
    if not isinstance(asset, int) or asset <= 0:
        return None
    addr = "0x" + format(asset, "040x")[-40:]
    known = _KNOWN_UNDERLYING.get(addr)
    if not known:
        return None
    try:
        sample = await evm.eth_call(
            token, "0x07a2d13a" + int(raw).to_bytes(32, "big").hex(), chain,
        )
    except Exception:
        return None
    if not isinstance(sample, int) or sample <= 0:
        return None
    symbol, dec = known
    return addr, dec, symbol


async def _coin_price(chain: str, token: str) -> float | None:
    try:
        from . import markets

        prices = await markets.prices_usd([f"{chain}:{token}"])
    except Exception:
        return None
    value = prices.get(f"{chain}:{token.lower()}") or prices.get(f"{chain}:{token}")
    if not reliable_price(value):
        return None
    return float(value)


def _position_from_balance(spec: dict[str, Any], raw: int, owner: str, label: str) -> dict[str, Any] | None:
    decimals = int(spec.get("underlying_decimals") or spec.get("decimals") or 18)
    if spec.get("kind") == "erc4626":
        # Share count is not the underlying. The saved spec is read on the next
        # pass with convertToAssets. This pass does not invent a dollar value.
        amount = raw / float(10 ** int(spec.get("decimals") or 18))
        price_token = ""
        valuation_ok = False
    else:
        amount = raw / float(10 ** int(spec.get("decimals") or 18))
        price_token = spec.get("price_token") or ""
        valuation_ok = bool(price_token)
    if amount <= 0:
        return None
    return {
        "owner": owner,
        "label": label,
        "chain": spec["chain"],
        "protocol": spec["protocol"],
        "asset": spec["asset"],
        "amount": amount,
        "token": spec["token"],
        "price_token": price_token,
        "decimals": decimals,
        "llama_project": spec.get("llama_project"),
        "llama_symbol": spec.get("llama_symbol"),
        "valuation_ok": valuation_ok,
    }


async def _token_balances(host: str, address: str) -> list[dict[str, Any]]:
    url = f"{host}/api/v2/addresses/{address}/token-balances"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(url, headers={"User-Agent": f"monitor-defi/{APP_VERSION}"})
            response.raise_for_status()
            data = response.json()
    except Exception:
        return []
    return data if isinstance(data, list) else []
