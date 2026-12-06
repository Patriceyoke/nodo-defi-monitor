"""Classifying unknown tokens. Addresses here are protocol contracts, not wallets."""
from __future__ import annotations

import pytest

from app import db, discover, evm
from app.protocols import EETH, ETHERFI_LIQUID, WEETH, share_value


def test_share_rate_matches_the_on_chain_scaling():
    # 1 liquidETH share at the rate read from its accountant, in WETH units.
    assert share_value(10**18, 1113694915919178238, 18, 18) == pytest.approx(1.113694915919178238)
    # 1 liquidUSD share, 6-decimal rate, in USDC units.
    assert share_value(10**6, 1191368, 6, 6) == pytest.approx(1.191368)
    # 1 weETH -> eETH raw amount from getEETHByWeETH(1e18), then human units.
    assert (1109826233546474570) / 1e18 == pytest.approx(1.1098262335464746)


def test_etherfi_contracts_are_on_the_scan_list():
    from app.protocols import BSC_WEETH, TOKENS

    by = {(row["chain"], row["symbol"]): row for row in TOKENS}
    eeth = by[("ethereum", "eETH")]
    assert eeth["token"] == EETH
    assert eeth["protocol"] == "Ether.fi"
    assert eeth["kind"] == "erc20"
    weeth = by[("ethereum", "weETH")]
    assert weeth["token"] == WEETH
    assert weeth["kind"] == "share_rate"
    assert weeth["rate_mode"] == "convert"
    assert weeth["rate_selector"] == "94626044"
    liquid = {row["symbol"]: row for row in TOKENS if row["symbol"] in {"liquidETH", "liquidUSD", "liquidBTC"}}
    assert set(liquid) == {"liquidETH", "liquidUSD", "liquidBTC"}
    for row in ETHERFI_LIQUID:
        spec = liquid[row["name"]]
        assert spec["protocol"] == "Ether.fi"
        assert spec["token"] == row["vault"]
        assert spec["rate_target"] == row["accountant"]
        assert spec["kind"] == "share_rate"
        assert spec["rate_mode"] == "per_share"
    assert by[("bsc", "weETH")]["token"] == BSC_WEETH
    assert by[("bsc", "weETH")]["protocol"] == "Ether.fi"


def test_exact_pool_address_is_required():
    vault = "0x" + "aa" * 20
    underlying = "0x" + "bb" * 20
    pools = [
        {
            "chain": "Ethereum",
            "project": "morpho-blue",
            "pool": vault,
            "underlyingTokens": [underlying],
            "symbol": "USDC",
        },
        {
            "chain": "Ethereum",
            "project": "some-fork",
            "pool": "0x" + "cc" * 20,
            "underlyingTokens": [],
        },
        {
            "chain": "Ethereum",
            "project": "yearn-finance",
            "pool": "not-an-address",
            "underlyingTokens": ["0x" + "dd" * 20],
        },
    ]
    index = discover.receipt_index(pools)
    hit = discover.classify(
        chain="ethereum", token=vault, symbol="mUSDC", decimals=18,
        index=index, price=1.01,
    )
    assert hit is not None
    assert hit["protocol"] == "Morpho"
    assert hit["kind"] == "erc20"
    via_underlying = discover.classify(
        chain="ethereum", token=underlying, symbol="mUSDC", decimals=18,
        index=index, price=1.0,
    )
    assert via_underlying["protocol"] == "Morpho"
    assert discover.classify(
        chain="ethereum", token="0x" + "cc" * 20, symbol="FORK", decimals=18,
        index=index, price=2,
    ) is None
    # A uuid pool id is not a receipt address, so the underlying still matches exactly.
    assert discover.classify(
        chain="ethereum", token="0x" + "dd" * 20, symbol="yv", decimals=18,
        index=index, price=1,
    )["protocol"] == "Yearn"
    assert discover.classify(
        chain="ethereum", token=vault, symbol="mUSDC", decimals=18,
        index=index, price=0,
    ) is None
    valued = discover.classify_with_underlying(
        chain="ethereum", token=vault, symbol="mUSDC", decimals=18, index=index,
        underlying="0x" + "11" * 20, underlying_decimals=6, underlying_symbol="USDC",
    )
    assert valued["kind"] == "erc4626"
    assert valued["asset"] == "USDC"
    assert valued["protocol"] == "Morpho"


def test_spam_is_dropped_and_not_alerted(tmp_path, monkeypatch):
    from app import config
    from app.flows import observe_positions

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "monitor.db")
    monkeypatch.setattr(config, "_READY", True)
    db.init_db()
    assert discover.is_spam("VISIT-CLAIM", "airdrop http://evil.example")
    assert discover.is_spam("", "")
    assert not discover.is_spam("mUSDC", "Morpho USDC")
    wallet = "0x" + "11" * 20
    base = {
        "owner": "io", "protocol": "Sconosciuto", "asset": "FOO", "chain": "ethereum",
        "address": wallet, "unknown": True,
    }
    observe_positions([{**base, "amount": 1000, "usd": 1000}], now=1)
    created = observe_positions([{**base, "amount": 100, "usd": 100}], now=2)
    assert created == []


def test_learned_mapping_is_stored_without_a_wallet(tmp_path, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "monitor.db")
    monkeypatch.setattr(config, "_READY", True)
    db.init_db()
    token = "0x" + "ab" * 20
    db.save_learned_token({
        "chain": "ethereum",
        "token": token,
        "protocol": "Yearn",
        "asset": "USDC",
        "symbol": "yvUSDC",
        "kind": "erc4626",
        "decimals": 6,
        "underlying": "0x" + "cd" * 20,
        "underlying_decimals": 6,
        "price_token": "ethereum:" + "0x" + "cd" * 20,
        "llama_project": "yearn-finance",
    })
    specs = db.learned_token_specs()
    assert len(specs) == 1
    assert specs[0]["protocol"] == "Yearn"
    assert specs[0]["kind"] == "erc4626"
    assert "address" not in specs[0]
    assert "yearn-finance" not in str(db.export_backup().get("settings"))


def test_yearn_registry_words_decode():
    vault = "11" * 20
    raw = "0x" + "0" * 62 + "20" + "0" * 63 + "1" + vault.rjust(64, "0")
    assert evm.decode_address_list(raw) == ["0x" + vault]
