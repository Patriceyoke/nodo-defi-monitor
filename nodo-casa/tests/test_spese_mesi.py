"""Spese · Per mese: one series per currency, peak month, cards optional."""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal


def _tx(merchant, amount, currency, category, day):
    return {
        "date": day, "merchant": merchant, "direction": "out", "statement_amount": amount,
        "original_currency": currency, "section": "activity", "category": category,
    }


def _seed(logic):
    today = logic.today_bkk()
    keys = [
        "{:04d}-{:02d}".format(*logic._shift_month(today.year, today.month, -k)) for k in (3, 2, 1)
    ]
    conn = sqlite3.connect(logic.DB_PATH)
    conn.execute(
        "INSERT INTO items (id, external_id, section, payload, created_at, updated_at) VALUES ('luce', 'luce', 'casa', ?, 'x', 'x')",
        (json.dumps({"title": "Luce", "titolo": "Luce", "giorno": 2, "interval": "monthly", "category": "bollette", "status": "pending"}),),
    )
    for key, amount in zip(keys, ("1000", "3000", "500")):
        conn.execute(
            "INSERT INTO history (item_id, kind, period, paid_at, note, amount_thb, created_at) VALUES ('luce', 'pagato', ?, ?, '', ?, ?)",
            (key, key + "-10", amount, key + "-10T00:00:00+07:00"),
        )
    conn.commit()
    conn.close()
    logic.import_items({"cards": [
        {"external_id": "bbl-visa", "name": "Bangkok Bank", "type": "credito", "currency": "THB", "month": keys[0],
         "transactions": [_tx("Lazada", 2000, "THB", "Acquisti", keys[0] + "-12")]},
        {"external_id": "etherfi", "name": "Ether.fi", "type": "debito", "currency": "USD", "month": keys[0],
         "transactions": [_tx("Grab", 100, "USD", "Trasporti", keys[0] + "-12")]},
        {"external_id": "etherfi", "name": "Ether.fi", "type": "debito", "currency": "USD", "month": keys[1],
         "transactions": [_tx("Grab", 400, "USD", "Trasporti", keys[1] + "-12"), _tx("Spotify", 50, "USD", "Abbonamenti", keys[1] + "-13")]},
    ]})
    return keys


def test_monthly_series_are_separate_and_peak_is_found(casa):
    logic, server = casa
    keys = _seed(logic)
    data = logic.monthly_spending(True)
    thb = next(s for s in data["series"] if s["currency"] == "THB")
    usd = next(s for s in data["series"] if s["currency"] == "USD")
    by_month = {row["month"]: row for row in thb["months"]}
    assert by_month[keys[0]]["total"] == Decimal("3000")  # 1000 casa + 2000 card
    assert by_month[keys[1]]["total"] == Decimal("3000")
    assert by_month[keys[2]]["total"] == Decimal("500")
    assert thb["peak"] in (keys[0], keys[1])
    assert thb["total"] == Decimal("6500")
    assert {row["month"]: row["total"] for row in usd["months"] if row["total"]} == {keys[0]: Decimal("100"), keys[1]: Decimal("450")}
    assert usd["peak"] == keys[1]
    assert [item["label"] for item in {row["month"]: row for row in usd["months"]}[keys[1]]["top"]] == ["Trasporti", "Abbonamenti"]
    # baht never contains dollars
    assert by_month[keys[1]]["card_total"] == Decimal("0")


def test_without_cards_only_casa_baht(casa):
    logic, server = casa
    keys = _seed_once(logic)
    data = logic.monthly_spending(False)
    assert [s["currency"] for s in data["series"]] == ["THB"]
    thb = data["series"][0]
    assert thb["total"] == Decimal("4500")
    assert all(row["card_total"] == 0 and not row["cards"] for row in thb["months"])
    page = server.page_spese("mesi", False)
    assert "Dollari" not in page
    assert "Con carte" in page
    assert "Per mese" in page


def _seed_once(logic):
    today = logic.today_bkk()
    return ["{:04d}-{:02d}".format(*logic._shift_month(today.year, today.month, -k)) for k in (3, 2, 1)]


def test_page_and_api_render(casa):
    logic, server = casa
    page = server.page_spese("mesi", True)
    assert page.count("Per mese") >= 1
    assert "Mese per mese · Baht" in page and "Mese per mese · Dollari" in page
    assert "più alto" in page and "<svg class=\"mesi-chart\"" in page
    assert "Mese scorso" in page and "Quest&#x27;anno" in page or "Quest'anno" in page
    other = server.page_spese("mese", True)
    assert "Per mese" in other
    public = logic.monthly_spending_public(logic.monthly_spending(True))
    json.dumps(public)
    assert public["series"][0]["currency"] == "THB"
    for needle in ("••••", "last4"):
        assert needle not in page


def test_empty_state_and_unknown_year(casa, tmp_path):
    logic, server = casa
    data = logic.monthly_spending(True, "1999")
    assert data["anno"] == ""
    assert server.page_spese("mesi", True, "abc")
