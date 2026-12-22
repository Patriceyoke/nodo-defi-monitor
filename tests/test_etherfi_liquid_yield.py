"""Ether.fi Liquid vaults must resolve their DefiLlama yield."""
from __future__ import annotations

import asyncio

from app import markets
from app.protocols import ETHERFI_LIQUID, TOKENS

# Shape of the live DefiLlama pools (https://yields.llama.fi/pools).
POOLS = [
    {"project": "ether.fi-stake", "symbol": "WEETH", "chain": "Ethereum", "apy": 2.80, "tvlUsd": 3.3e9, "poolMeta": None},
    {"project": "ether.fi-liquid", "symbol": "LIQUIDETH", "chain": "Ethereum", "apy": 3.44, "tvlUsd": 1.98e8, "poolMeta": None},
    {"project": "ether.fi-liquid", "symbol": "LIQUIDUSD", "chain": "Ethereum", "apy": 4.86, "tvlUsd": 1.9e7, "poolMeta": None},
    {"project": "ether.fi-liquid", "symbol": "LIQUIDBTC", "chain": "Ethereum", "apy": 1.11, "tvlUsd": 5.6e6, "poolMeta": None},
    {"project": "ether.fi-liquid", "symbol": "LIQUIDHYPE", "chain": "Hyperliquid L1", "apy": 1.30, "tvlUsd": 1.9e6, "poolMeta": None},
]


def _specs() -> dict[str, dict]:
    names = {row["name"] for row in ETHERFI_LIQUID}
    return {row["symbol"]: row for row in TOKENS if row["symbol"] in names}


def test_liquid_specs_point_at_defillama_symbols():
    specs = _specs()
    assert set(specs) == {"liquidETH", "liquidUSD", "liquidBTC"}
    for name, spec in specs.items():
        assert spec["llama_project"] == "ether.fi-liquid"
        assert spec["llama_symbol"] == name.upper()


def test_liquid_vaults_resolve_apy(monkeypatch):
    async def fake_pools():
        return POOLS

    monkeypatch.setattr(markets, "llama_pools", fake_pools)

    async def run():
        out = {}
        for name, spec in _specs().items():
            apy, _apy30, pool = await markets.apy_for(
                spec["llama_project"], spec["llama_symbol"], spec["chain"], spec.get("llama_meta"),
            )
            out[name] = apy
        weeth = next(r for r in TOKENS if r["symbol"] == "weETH" and r["chain"] == "ethereum")
        out["weETH"] = (await markets.apy_for(weeth["llama_project"], weeth["llama_symbol"], "ethereum"))[0]
        return out

    assert asyncio.run(run()) == {"liquidETH": 3.44, "liquidUSD": 4.86, "liquidBTC": 1.11, "weETH": 2.80}
