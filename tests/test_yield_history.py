"""Hourly snapshots and estimated interest. Addresses here are the usual fakes."""
from datetime import datetime

from app import db, portfolio, yield_history
from app.switches import compare_rates
from app.yield_history import BANGKOK, YEAR_SECONDS, accrual_amount

OWNER = "yield-test"


def _snap(ts, amount, value, apy=5.0, label="Esempio", protocol="Aave", asset="USDC"):
    return {
        "ts": int(ts),
        "owner": OWNER,
        "total_usd": value,
        "wallets": [{"label": label, "owner": "io", "total_usd": value}],
        "positions": [{
            "label": label,
            "owner": "io",
            "protocol": protocol,
            "asset": asset,
            "amount": amount,
            "value_usd": value,
            "apy": apy,
            "chain": "ethereum",
        }],
    }


def _stamp(year, month, day, hour=12):
    return int(datetime(year, month, day, hour, tzinfo=BANGKOK).timestamp())


def test_save_history_is_hourly_and_prunes(tmp_path, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "monitor.db")
    monkeypatch.setattr(config, "_READY", True)
    db.init_db()
    start = 1_700_000_000
    assert db.save_history(OWNER, {"total_usd": 1}, ts=start) is True
    assert db.save_history(OWNER, {"total_usd": 2}, ts=start + 3599) is False
    assert db.save_history(OWNER, {"total_usd": 3}, ts=start + 3600) is True
    assert db.save_history(OWNER, {"total_usd": 4}, ts=start + 3601, force=True) is True
    old = start - 401 * 86400
    assert db.save_history(OWNER, {"total_usd": 0}, ts=old, force=True) is True
    assert db.save_history(OWNER, {"total_usd": 9}, ts=start + 7201) is True
    kept = db.get_history(OWNER, days=4000)
    assert [row["total_usd"] for row in kept] == [1, 3, 4, 9]


def test_price_move_is_not_interest_and_a_deposit_is_excluded():
    start = _stamp(2026, 11, 1)
    later = start + 20 * 86400
    expected = 10_000 * ((1.05) ** ((later - start) / YEAR_SECONDS) - 1)
    rows = [
        _snap(start, 10_000, 10_000),
        _snap(later, 10_000, 12_000),
    ]
    built = yield_history.build(rows, now=later)
    assert built["realized_yield"]["estimate"] is True
    assert built["realized_yield"]["current_month_usd"] == 0
    assert built["wallet_series"]["points"][-1]["total_usd"] == 12_000

    accrued = _snap(later, 10_000 + expected, 10_000 + expected)
    gained = yield_history.build([rows[0], accrued], now=later)
    assert gained["realized_yield"]["current_month_usd"] > 0
    assert abs(gained["realized_yield"]["current_month_usd"] - expected) < 0.05
    assert gained["realized_yield"]["by_wallet"][0]["label"] == "Esempio"
    assert gained["realized_yield"]["months"][0]["month"] == "2026-11"

    deposited = _snap(later, 15_000, 15_000)
    assert yield_history.build([rows[0], deposited], now=later)["realized_yield"]["current_month_usd"] == 0
    withdrawn = _snap(later, 9_000, 9_000)
    assert yield_history.build([rows[0], withdrawn], now=later)["realized_yield"]["current_month_usd"] == 0
    assert accrual_amount(10_000, 9_000, 5, later - start) == 0


def test_interest_lands_in_the_bangkok_month_of_the_later_snapshot():
    before = _stamp(2026, 10, 31, 22)
    after = _stamp(2026, 11, 1, 8)
    expected = 10_000 * ((1.05) ** ((after - before) / YEAR_SECONDS) - 1)
    built = yield_history.build([
        _snap(before, 10_000, 10_000),
        _snap(after, 10_000 + expected, 10_000 + expected),
    ], now=after)
    assert built["realized_yield"]["months"] == [
        {"month": "2026-11", "usd": built["realized_yield"]["current_month_usd"]},
    ]
    october = yield_history.build([
        _snap(before, 10_000, 10_000),
        _snap(after, 10_000 + expected, 10_000 + expected),
    ], now=before)
    assert october["realized_yield"]["current_month_usd"] == 0
    assert october["realized_yield"]["months"][0]["month"] == "2026-11"


def test_history_snapshot_keeps_amounts_and_wallet_totals():
    payload = portfolio.history_snapshot([
        {"owner": "io", "label": "Esempio", "protocol": "Aave V4", "asset": "USDC", "amount": 15038, "usd": 15038, "apy": 5.19, "chain": "ethereum"},
        {"owner": "io", "label": "Esempio", "protocol": "Wallet", "asset": "ETH", "amount": 0.1, "usd": 200, "apy": None, "chain": "ethereum"},
    ])
    assert payload["total_usd"] == 15238
    assert payload["wallets"] == [{"label": "Esempio", "owner": "io", "total_usd": 15238}]
    assert payload["positions"][0]["amount"] == 15038
    assert payload["positions"][0]["value_usd"] == 15038
    assert "address" not in payload["positions"][0]


def test_failed_view_has_empty_history_keys():
    view = portfolio.failed_view("tutti", ["rete"])
    assert view["wallet_series"] == {"wallets": [], "points": []}
    assert view["realized_yield"]["estimate"] is True
    assert view["realized_yield"]["months"] == []
    assert view["realized_yield"]["by_wallet"] == []
    assert view["comparisons"] == []


def test_comparison_lists_only_equal_or_lower_risk_after_gas():
    src = {
        "owner": "io", "label": "Esempio", "protocol": "Aave", "asset": "USDC",
        "usd": 20_000, "apy": 3.0, "apy30": 3.0, "alternatives": [
            {"protocol": "Compound", "asset": "USDC", "apy": 5.0, "apy30": 5.0, "owner": None, "tvl_usd": 200_000_000},
            {"protocol": "Sky", "asset": "sUSDS", "apy": 8.0, "apy30": 8.0, "owner": None, "tvl_usd": 200_000_000},
            {"protocol": "Spark", "asset": "USDC", "apy": 7.0, "apy30": 7.0, "owner": None, "tvl_usd": 200_000_000},
            {"protocol": "Sky", "asset": "stUSDS", "apy": 44.0, "apy30": 40.0, "owner": None, "tvl_usd": 80_000_000},
            {"protocol": "Fluid", "asset": "USDC", "apy": 9.0, "apy30": 9.0, "owner": None, "tvl_usd": 200_000_000},
        ],
    }
    cards = compare_rates([src], gas_usd=1)
    assert len(cards) == 1
    assert cards[0]["wallet_label"] == "Esempio"
    assert cards[0]["protocol"] == "Aave"
    assert [item["protocol"] for item in cards[0]["alternatives"]] == ["Compound"]
    assert cards[0]["alternatives"][0]["net_year_usd"] == round(20_000 * (5.0 - 3.0) / 100 - 1, 2)
    assert cards[0]["empty_text"] == ""
    blocked = compare_rates([src], gas_usd=500)
    assert blocked[0]["alternatives"] == []
    assert blocked[0]["empty_text"] == "Nessuna alternativa migliore a pari rischio"


def _multi(ts, positions, eth_usd=None):
    row = {
        "ts": int(ts),
        "owner": OWNER,
        "total_usd": sum(p["value_usd"] for p in positions),
        "wallets": [],
        "positions": positions,
    }
    if eth_usd:
        row["eth_usd"] = eth_usd
    return row


def _pos(asset, amount, value, apy, protocol="Lido", label="Esempio"):
    return {
        "label": label, "owner": "io", "protocol": protocol, "asset": asset,
        "amount": amount, "value_usd": value, "apy": apy, "chain": "ethereum",
    }


def _daily_wsteth(days=10, rate0=1.20, apy=3.0, eth0=3000.0, eth_step=0.0, noise=None, deposit_day=None):
    start = _stamp(2026, 12, 1)
    rows = []
    amount = 10.0
    for d in range(days + 1):
        rate = rate0 * ((1 + apy / 100) ** (d / 365.25))
        if noise:
            rate *= 1 + noise[d % len(noise)]
        if deposit_day is not None and d >= deposit_day:
            amount = 20.0
        eth = eth0 * (1 + eth_step * d)
        positions = [
            _pos("wstETH", amount, amount * rate * eth, apy),
            _pos("ETH", 0.5, 0.5 * eth, None, protocol="Wallet"),
        ]
        rows.append(_multi(start + d * 86400, positions))
    return rows, start + days * 86400


def test_wsteth_exchange_rate_growth_counts_as_yield():
    rows, now = _daily_wsteth(days=10)
    built = yield_history.build(rows, now=now)["realized_yield"]
    # 10 wstETH at rate 1.2 is 12 ETH; 10 days at 3% is about 0.00985 ETH, about 29.6 $ at 3000.
    expected = 12.0 * ((1.03) ** (10 / 365.25) - 1) * 3000
    assert abs(built["current_month_usd"] - expected) < 0.1
    assert built["by_position"][0]["asset"] == "wstETH"


def test_wsteth_yield_ignores_the_eth_price_move():
    rows, now = _daily_wsteth(days=10, eth_step=0.03)
    built = yield_history.build(rows, now=now)["realized_yield"]
    latest_eth = 3000 * (1 + 0.03 * 10)
    expected = 12.0 * ((1.03) ** (10 / 365.25) - 1) * latest_eth
    assert abs(built["current_month_usd"] - expected) < 0.1
    flat, now2 = _daily_wsteth(days=10, apy=0.0, eth_step=0.03)
    assert yield_history.build(flat, now=now2)["realized_yield"]["current_month_usd"] == 0


def test_wsteth_deposit_is_not_yield_and_noise_cancels():
    rows, now = _daily_wsteth(days=10, deposit_day=5)
    built = yield_history.build(rows, now=now)["realized_yield"]
    # Only the days without the deposit count: about 9 days of yield on 12 or 24 ETH, never the doubled amount.
    assert 0 < built["current_month_usd"] < 12.0 * 2 * ((1.03) ** (10 / 365.25) - 1) * 3000
    noisy, now3 = _daily_wsteth(days=10, noise=[0.0004, -0.0004])
    clean, _ = _daily_wsteth(days=10)
    a = yield_history.build(noisy, now=now3)["realized_yield"]["current_month_usd"]
    b = yield_history.build(clean, now=now)["realized_yield"]["current_month_usd"]
    assert abs(a - b) < 1.0


def test_saved_eth_price_is_used_when_no_eth_position_exists():
    start = _stamp(2026, 12, 1)
    rows = []
    for d in range(6):
        rate = 1.1 * ((1.03) ** (d / 365.25))
        rows.append(_multi(start + d * 86400, [_pos("rETH", 5.0, 5.0 * rate * 2500, 2.8, protocol="Rocket Pool")], eth_usd=2500))
    built = yield_history.build(rows, now=start + 5 * 86400)["realized_yield"]
    expected = 5.5 * ((1.03) ** (5 / 365.25) - 1) * 2500
    assert abs(built["current_month_usd"] - expected) < 0.05


def test_debt_never_counts_as_yield():
    start = _stamp(2026, 12, 1)
    later = start + 10 * 86400
    grown = 2700 * ((1.04) ** (10 / 365.25) - 1)
    rows = [
        _multi(start, [_pos("USDT", 2700, -2700, 4.0, protocol="Debito Aave")]),
        _multi(later, [_pos("USDT", 2700 + grown, -(2700 + grown), 4.0, protocol="Debito Aave")]),
    ]
    assert yield_history.build(rows, now=later)["realized_yield"]["current_month_usd"] == 0


def test_daily_rebase_in_one_hour_counts_for_steth():
    start = _stamp(2026, 12, 1)
    day = 100 * ((1.03) ** (1 / 365.25) - 1)
    rows = [
        _multi(start, [_pos("stETH", 100, 300000, 3.0)]),
        _multi(start + 3600, [_pos("stETH", 100 + day, (100 + day) * 3000, 3.0)]),
    ]
    built = yield_history.build(rows, now=start + 3600)["realized_yield"]
    assert abs(built["current_month_usd"] - day * 3000) < 0.05


def test_history_snapshot_saves_eth_price_and_debt_flag():
    payload = portfolio.history_snapshot([
        {"owner": "io", "label": "Esempio", "protocol": "Debito Aave", "asset": "USDT", "amount": 2700, "usd": -2700, "apy": 4.0, "chain": "ethereum", "debt": True},
    ], eth_usd=3000.5)
    assert payload["eth_usd"] == 3000.5
    assert payload["positions"][0]["debt"] is True


def test_wsteth_yield_across_month_end_is_split_by_time():
    start = _stamp(2026, 11, 27)
    rows = []
    for d in range(9):
        rate = 1.2 * ((1.03) ** (d / 365.25))
        rows.append(_multi(start + d * 86400, [_pos("wstETH", 10.0, 10.0 * rate * 3000, 3.0)], eth_usd=3000))
    built = yield_history.build(rows, now=start + 8 * 86400)["realized_yield"]
    months = {m["month"]: m["usd"] for m in built["months"]}
    assert set(months) == {"2026-11", "2026-12"}
    # 27 Nov -> 5 Dec: 4 days in November (up to 1 Dec 00:00 is not exact, but November holds 3-4 steps), rest December.
    assert months["2026-11"] > 0 and months["2026-12"] > months["2026-11"]
    total = 12.0 * ((1.03) ** (8 / 365.25) - 1) * 3000
    assert abs(sum(months.values()) - total) < 0.1
