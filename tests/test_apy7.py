"""Rolling 7-day APY from the local hourly history. No network, no addresses."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app import db, portfolio, yield_history

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400
NOW = 1_800_000_000


def _pos(owner="io", label="Esempio", protocol="Aave", asset="USDC", apy=5.0, usd=1000.0, chain="ethereum"):
    return {
        "owner": owner,
        "label": label,
        "chain": chain,
        "protocol": protocol,
        "asset": asset,
        "apy": apy,
        "value_usd": usd,
    }


def _rows(start, count, step, positions, owner="tutti"):
    rows = []
    for i in range(count):
        tick = positions(i) if callable(positions) else positions
        rows.append({"ts": start + i * step, "owner": owner, "positions": tick})
    return rows


def _attached(rows, live, now=NOW):
    positions = [dict(row) for row in live]
    yield_history.attach_apy7(positions, rows, now=now)
    return positions


def test_seven_day_window_is_the_mean_of_the_snapshots():
    start = NOW - 7 * DAY
    apys = [4.0, 5.0, 6.0, 5.0, 4.0, 6.0, 5.0, 5.0]
    rows = _rows(start, 8, DAY, lambda i: [_pos(apy=apys[i])])
    found = _attached(rows, [_pos(apy=9.0)])[0]
    assert found["apy"] == 9.0
    assert found["apy7"] == pytest.approx(sum(apys) / len(apys))
    assert found["apy7_days"] == 7


def test_null_apys_are_skipped_and_a_week_of_nulls_stays_null():
    start = NOW - 7 * DAY
    apys = [1.0, None, 3.0, None, 5.0, None, 7.0, None]
    rows = _rows(start, 8, DAY, lambda i: [_pos(apy=apys[i])])
    found = _attached(rows, [_pos()])[0]
    assert found["apy7"] == pytest.approx(4.0)
    assert found["apy7_days"] == 7

    empty = _rows(start, 8, DAY, [_pos(apy=None, protocol="Wallet", asset="ETH")])
    wallet = _attached(empty, [_pos(protocol="Wallet", asset="ETH", apy=None)])[0]
    assert wallet["apy7"] is None
    assert wallet["apy7_days"] == 7


def test_less_than_24_hours_has_no_average():
    rows = _rows(NOW - 10 * 3600, 3, 5 * 3600, lambda i: [_pos(apy=10 + i)])
    found = _attached(rows, [_pos()])[0]
    assert found["apy7"] is None
    assert found["apy7_days"] == 0

    almost = [
        {"ts": NOW - 23 * 3600, "owner": "tutti", "positions": [_pos(apy=4)]},
        {"ts": NOW, "owner": "tutti", "positions": [_pos(apy=6)]},
    ]
    assert _attached(almost, [_pos()])[0]["apy7"] is None


def test_partial_history_averages_the_days_it_has():
    start = NOW - 3 * DAY
    apys = [2.0, 4.0, 6.0, 8.0]
    rows = _rows(start, 4, DAY, lambda i: [_pos(apy=apys[i])])
    found = _attached(rows, [_pos()])[0]
    assert found["apy7"] == pytest.approx(5.0)
    assert found["apy7_days"] == 3

    short = [
        {"ts": NOW - 30 * 3600, "owner": "tutti", "positions": [_pos(apy=2)]},
        {"ts": NOW, "owner": "tutti", "positions": [_pos(apy=4)]},
    ]
    one_day = _attached(short, [_pos()])[0]
    assert one_day["apy7"] == pytest.approx(3.0)
    assert one_day["apy7_days"] == 1


def test_readings_older_than_seven_days_are_ignored():
    rows = [
        {"ts": NOW - 10 * DAY, "owner": "tutti", "positions": [_pos(apy=100)]},
        {"ts": NOW - 6 * DAY, "owner": "tutti", "positions": [_pos(apy=4)]},
        {"ts": NOW - 3 * DAY, "owner": "tutti", "positions": [_pos(apy=6)]},
        {"ts": NOW, "owner": "tutti", "positions": [_pos(apy=8)]},
    ]
    found = _attached(rows, [_pos()])[0]
    assert found["apy7"] == pytest.approx(6.0)
    assert found["apy7_days"] == 6


def test_an_hourly_week_still_counts_as_seven_days():
    start = NOW - 7 * DAY + 3600
    points = (NOW - start) // 3600 + 1
    rows = _rows(start, points, 3600, [_pos(apy=3.25)])
    found = _attached(rows, [_pos()])[0]
    assert found["apy7"] == pytest.approx(3.25)
    assert found["apy7_days"] == 7


def test_two_rows_in_one_hour_count_once_weighted_by_usd():
    start = NOW - 7 * DAY
    mixed = [
        _pos(apy=10, usd=100),
        _pos(apy=2, usd=300),
    ]
    plain = [_pos(apy=6, usd=400)]
    rows = [
        {"ts": start, "owner": "tutti", "positions": mixed},
        {"ts": NOW, "owner": "tutti", "positions": plain},
    ]
    found = _attached(rows, [_pos()])[0]
    assert found["apy7"] == pytest.approx(5.0)
    assert found["apy7_days"] == 7


def test_wallets_keep_their_own_apy7():
    start = NOW - 7 * DAY

    def tick(_i):
        return [
            _pos(owner="io", label="Esempio", apy=4, usd=1000),
            _pos(owner="moglie", label="Altro", apy=8, usd=3000),
        ]

    rows = _rows(start, 8, DAY, tick)
    live = [
        _pos(owner="io", label="Esempio", apy=5, usd=1000),
        _pos(owner="moglie", label="Altro", apy=9, usd=3000),
        _pos(owner="moglie", label="Altro", protocol="Wallet", asset="ETH", apy=None, usd=200),
    ]
    found = _attached(rows, live)
    assert found[0]["apy7"] == pytest.approx(4.0)
    assert found[1]["apy7"] == pytest.approx(8.0)
    assert found[0]["apy7_days"] == 7
    assert found[1]["apy7_days"] == 7
    assert found[2]["apy7"] is None
    missing = _attached([], [_pos()])[0]
    assert missing["apy7"] is None
    assert missing["apy7_days"] == 0


def _node(script: str):
    completed = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout)


def test_multi_wallet_weighted_average():
    result = _node(
        """
        const alloc = require("./web/alloc.js");
        const rows = [
          { owner: "io", label: "Esempio", protocol: "Aave", asset: "USDC", usd: 1000, apy: 5, apy7: 4, apy7_days: 7 },
          { owner: "moglie", label: "Altro", protocol: "Aave", asset: "USDC", usd: 3000, apy: 7, apy7: 6, apy7_days: 3 },
          { owner: "io", label: "Esempio", protocol: "Aave", asset: "USDC", usd: 1000, apy: 9, apy7: null, apy7_days: 0 },
          { owner: "moglie", label: "Altro", protocol: "Wallet", asset: "ETH", usd: 250, apy: null, apy7: null, apy7_days: 0 },
          { owner: "io", label: "Esempio", protocol: "Lido", asset: "wstETH", usd: 0, apy: 50, apy7: 50, apy7_days: 7 }
        ];
        const groups = alloc.groupAllocation(rows);
        const total = alloc.allocationTotal(rows);
        const casa = alloc.groupAllocation(rows.filter((row) => row.owner === "io" && row.label === "Esempio"));
        console.log(JSON.stringify({ groups, total, casa }));
        """
    )
    aave = result["groups"][0]
    assert aave["label"] == "Aave · USDC"
    assert aave["usd"] == 5000
    assert aave["apy"] == pytest.approx((1000 * 5 + 3000 * 7 + 1000 * 9) / 5000)
    assert aave["apy7"] == pytest.approx((1000 * 4 + 3000 * 6) / 4000)
    assert aave["apy7Days"] == 3
    eth = next(row for row in result["groups"] if row["label"] == "Wallet · ETH")
    assert eth["apy"] is None
    assert eth["apy7"] is None
    assert result["total"]["usd"] == 5250
    assert result["total"]["apy"] == pytest.approx(aave["apy"])
    assert result["total"]["apy7"] == pytest.approx(aave["apy7"])
    assert result["total"]["apy7Days"] == 7
    fresh = _node(
        """
        const alloc = require("./web/alloc.js");
        const total = alloc.allocationTotal([
          { protocol: "Aave", asset: "USDC", usd: 100, apy: 4, apy7: 4, apy7_days: 3 },
          { protocol: "Lido", asset: "stETH", usd: 100, apy: 2, apy7: 2, apy7_days: 2 },
        ]);
        console.log(JSON.stringify(total));
        """
    )
    assert fresh["apy7Days"] == 2
    assert [row["label"] for row in result["casa"]] == ["Aave · USDC"]
    assert result["casa"][0]["apy"] == pytest.approx((1000 * 5 + 1000 * 9) / 2000)
    assert result["casa"][0]["apy7"] == pytest.approx(4)


def test_ripartizione_keeps_the_donut_and_names_the_yield_columns():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    script = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
    assert 'id="chart-split"' in html
    assert 'id="chart-owner"' in html
    assert ">Combinato<" in html
    assert ">Io<" in html
    assert ">Moglie<" in html
    assert "/static/alloc.js" in html
    assert "Yield attuale" in script
    assert "Media 7g" in script
    assert "Totale" in script
    assert "font-variant-numeric: tabular-nums" in css
    mobile = css.split("@media (max-width: 720px)", 1)[1]
    assert ".alloc-table .col-value { display: none; }" in mobile
    assert ".alloc-table tr.sum" in css


def test_portfolio_api_attaches_apy7_for_each_owner(client, monkeypatch):
    io = _pos(owner="io", label="Esempio", apy=4)
    moglie = _pos(owner="moglie", label="Altro", apy=8)
    start = NOW - 7 * DAY
    history = {
        "io": _rows(start, 8, DAY, [io], owner="io"),
        "moglie": _rows(start, 8, DAY, [moglie], owner="moglie"),
        "tutti": _rows(start, 8, DAY, [io, moglie], owner="tutti"),
    }
    live = [
        {**io, "usd": 1000, "apy": 5.0, "apy30": 5.0},
        {**moglie, "usd": 3000, "apy": 9.0, "apy30": 9.0},
    ]
    payload = {
        "ts": NOW,
        "rpc_ok": True,
        "errors": [],
        "positions": live,
        "switches": [],
        "security": [],
        "switch_anomalies": [],
        "unknown_tokens": [],
        "fx_thb": None,
        "gas_usd": 1.0,
        "eth_price_usd": 2000.0,
        "alternatives": [],
        "evm_owners": ["io", "moglie"],
        "wallet_count": 2,
        "ens_names": [],
        "ens_alerts": [],
        "saved": True,
        "sources": {},
    }
    previous = db.cache_get("portfolio")
    portfolio.invalidate()

    def fake_history(owner="tutti", days=90):
        return history.get(owner, [])

    monkeypatch.setattr(db, "get_history", fake_history)
    try:
        db.cache_set("portfolio", payload)
        tutti = client.get("/api/portfolio", params={"owner": "tutti"})
        io_view = client.get("/api/portfolio", params={"owner": "io"})
        moglie_view = client.get("/api/portfolio", params={"owner": "moglie"})
    finally:
        portfolio.invalidate()
        if isinstance(previous, dict):
            db.cache_set("portfolio", previous)
        else:
            db.cache_delete_prefix("portfolio")

    assert tutti.status_code == 200
    body = tutti.json()
    by_owner = {row["owner"]: row for row in body["positions"]}
    assert set(by_owner) == {"io", "moglie"}
    assert by_owner["io"]["apy"] == pytest.approx(5.0)
    assert by_owner["io"]["apy7"] == pytest.approx(4.0)
    assert by_owner["io"]["apy7_days"] == 7
    assert by_owner["moglie"]["apy7"] == pytest.approx(8.0)
    assert by_owner["moglie"]["label"] == "Altro"
    assert "address" not in by_owner["io"]
    assert io_view.status_code == 200
    io_rows = io_view.json()["positions"]
    assert [row["owner"] for row in io_rows] == ["io"]
    assert io_rows[0]["apy7"] == pytest.approx(4.0)
    assert moglie_view.json()["positions"][0]["apy7"] == pytest.approx(8.0)
