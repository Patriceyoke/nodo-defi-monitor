"""Grok Bot webhook and the light market checks. Examples are fake."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest

from app import config, db, lightwatch, ntfy, webhook
from app.flows import observe_positions

URL = "https://api2.example.test/automations/webhook/00000000-0000-0000-0000-000000000000"
KEY = "s3cr3t-key-ABCDEF123456"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "monitor.db")
    monkeypatch.setattr(config, "_READY", True)
    monkeypatch.setattr(config, "DATA_PERSISTENT", True)
    ntfy._cached_topic = ""
    ntfy.captured.clear()
    webhook.captured.clear()
    webhook.queued.clear()
    monkeypatch.setattr(webhook, "_override", None)
    monkeypatch.setattr(webhook, "RETRY_PAUSES", (0.0, 0.0, 0.0))
    db.init_db()
    yield
    ntfy.captured.clear()
    webhook.captured.clear()
    webhook.queued.clear()
    ntfy.hide_values()


def _configure():
    webhook.update_settings(url_value=URL, secret_value=KEY, on=True)


def _alert(**extra):
    row = {"type": "health_factor", "severity": "high", "protocol": "Aave", "wallet": "Casa"}
    row.update(extra)
    return row


def test_validation_and_defaults(isolated):
    assert webhook.url() == "" and webhook.secret() == ""
    assert webhook.enabled() is True and webhook.configured() is False
    with pytest.raises(webhook.WebhookUserError):
        webhook.clean_url("http://insecure.example")
    with pytest.raises(webhook.WebhookUserError):
        webhook.clean_url("https://user:pw@example.com/x")
    with pytest.raises(webhook.WebhookUserError):
        webhook.clean_secret("two words here")
    assert webhook.clean_secret("Bearer " + KEY) == KEY
    _configure()
    assert webhook.configured()
    # an empty secret field keeps the saved one
    webhook.update_settings(url_value=URL, secret_value="")
    assert webhook.secret() == KEY


def test_payload_is_labels_only(isolated):
    body = webhook.build_payload(_alert(), "Il prestito Aave di Casa è in zona di rischio alto.", 1_700_000_000)
    assert set(body) == {"source", "version", "type", "severity", "protocol", "wallet", "text", "timestamp"}
    assert body["wallet"] == "Casa" and body["protocol"] == "Aave"
    assert body["timestamp"].endswith("+07:00")
    # amounts and addresses never pass
    assert webhook.build_payload(_alert(), "Uscita di 1.500 USD da 0x" + "ab" * 20) is None
    assert webhook.build_payload(_alert(), "Hai perso 500 $ oggi") is None
    # an address used as a wallet label is replaced
    body = webhook.build_payload(_alert(wallet="0x" + "ab" * 20), "Avviso di prova.")
    assert body["wallet"] == "Portafoglio"
    assert webhook.build_payload({"type": "Bad Type!"}, "ok") is None


def test_send_dedupes_for_six_hours_and_skips_when_off(isolated):
    assert _run(webhook.send_alert(_alert(), "Prima.", now=1000)) is False  # not configured
    _configure()
    assert _run(webhook.send_alert(_alert(), "Prima.", now=1000)) is True
    assert _run(webhook.send_alert(_alert(), "Ancora.", now=1000 + 5 * 3600)) is False
    assert _run(webhook.send_alert(_alert(severity="urgent"), "Più grave.", now=1000 + 3600)) is True
    assert _run(webhook.send_alert(_alert(), "Dopo sei ore.", now=1000 + 6 * 3600 + 1)) is True
    assert [item["text"] for item in webhook.captured] == ["Prima.", "Più grave.", "Dopo sei ore."]
    webhook.update_settings(on=False)
    assert _run(webhook.send_alert(_alert(type="exploit"), "Spento.", now=99_999)) is False


def test_failure_never_raises_and_frees_the_slot(isolated):
    _configure()
    calls = []

    def broken(target, body):
        calls.append(body["type"])
        return 500

    webhook._override = broken
    assert _run(webhook.send_alert(_alert(), "Non arriva.", now=5000)) is False
    assert len(calls) == 3
    assert "errore 500" in db.get_setting("webhook_last_result")

    def boom(target, body):
        raise RuntimeError("rete caduta")

    webhook._override = boom
    assert _run(webhook.send_alert(_alert(), "Eccezione.", now=5001)) is False

    webhook._override = lambda target, body: 200
    # the failed attempts did not use up the six hours
    assert _run(webhook.send_alert(_alert(), "Ora sì.", now=5002)) is True
    assert db.get_setting("webhook_last_result") == "ok"


def test_ntfy_alert_also_queues_webhook_and_survives_a_webhook_crash(isolated, monkeypatch):
    _configure()
    notes = ntfy.health_messages([
        {"owner": "io", "label": "Casa", "protocol": "Debito Aave", "market": "Aave V3 Core",
         "health_factor": 1.5, "debt": True},
    ])
    assert notes and notes[0]["alert"]["type"] == "health_factor"
    assert ntfy._enqueue(notes) == 1
    assert len(webhook.queued) == 1
    alert, text = webhook.queued[0]
    assert alert["severity"] == "high" and alert["wallet"] == "Casa"
    assert "0x" not in text
    # same event again: no second ntfy row, no second webhook
    webhook.queued.clear()
    assert ntfy._enqueue(notes) == 0
    assert webhook.queued == []
    # a crash in the webhook path must not stop ntfy
    monkeypatch.setattr(webhook, "schedule", lambda items: (_ for _ in ()).throw(RuntimeError("x")))
    fresh = ntfy.depeg_messages([{"protocol": "USDC", "tone": "danger"}])
    assert ntfy._enqueue(fresh) == 1
    assert _run(ntfy.drain()) == 2


def test_recovery_and_ntfy_only_notes_do_not_call_the_webhook(isolated):
    _configure()
    ntfy._enqueue([{"event_key": "x|1", "title": "Prova", "body": "Solo telefono.", "priority": 3}])
    back = {"event_key": "hf|9|back|k", "title": "Health factor rientrato – Casa",
            "body": "Il prestito Aave di Casa è rientrato.", "priority": 3}
    ntfy._enqueue([back])
    assert webhook.queued == []


def test_fund_exit_alert_carries_wallet_label_not_amount(isolated):
    _configure()
    address = "0x" + "11" * 20
    db.add_evm("Principale", address, "io")
    row = {"owner": "io", "protocol": "Aave", "asset": "USDC", "chain": "ethereum",
           "address": address, "amount": 1000, "usd": 1000}
    observe_positions([row], now=1)
    created = observe_positions([{**row, "amount": 400, "usd": 400}], now=1_700_000_000)
    _run(ntfy.consider_portfolio([], created, []))
    assert len(webhook.queued) == 1
    alert, text = webhook.queued[0]
    assert alert["type"] == "fund_exit" and alert["wallet"] == "Principale"
    body = webhook.build_payload(alert, text)
    blob = json.dumps(body)
    assert address not in blob and "1000" not in blob and "400" not in blob


def test_heartbeat_never_reaches_the_webhook(isolated):
    _configure()
    db.set_setting("heartbeat_enabled", "1")
    db.set_setting("heartbeat_url", "https://hc-ping.example/abc")
    ntfy._heartbeat_override = lambda url: True
    try:
        assert _run(ntfy.send_heartbeat()) is True
    finally:
        ntfy._heartbeat_override = None
    assert webhook.queued == [] and webhook.captured == []


def test_api_card_test_button_and_no_secret_leak(isolated, client, caplog):
    page = client.get("/")
    assert "Grok Bot webhook" in page.text and "Invia test" in page.text
    script = client.get("/static/app.js").text
    assert "/api/webhook/test" in script
    view = client.get("/api/webhook").json()
    assert view["secret_set"] is False
    sent = []

    def fake(target, body):
        sent.append((target, body))
        return 200

    webhook._override = fake
    try:
        client.put("/api/webhook", json={"url": URL, "secret": KEY, "enabled": True})
        view = client.get("/api/webhook").json()
        assert view["url"] == URL and view["secret_set"] is True
        assert KEY not in json.dumps(view)
        assert KEY not in json.dumps(client.get("/api/settings").json())
        assert KEY not in json.dumps(db.export_backup())
        assert URL not in json.dumps(db.export_backup())
        ok = client.post("/api/webhook/test")
        assert ok.status_code == 200
        assert sent == [(URL, {"type": "test"})]
        assert client.post("/api/webhook/test").status_code == 429
        bad = client.put("/api/webhook", json={"url": "http://plain.example"})
        assert bad.status_code == 400
        cleared = client.put("/api/webhook", json={"clear_secret": True}).json()
        assert cleared["secret_set"] is False
        db.set_setting("webhook_test_at", "0")
        assert client.post("/api/webhook/test").status_code == 400
    finally:
        webhook._override = None
    # the key and the address are masked if they ever reach a log line
    _configure()
    caplog.set_level(logging.INFO)
    logging.getLogger("monitor.webhook").warning("errore con %s e %s", KEY, URL)
    assert KEY not in caplog.text and URL not in caplog.text


def test_test_button_reports_unreachable_and_rejected(isolated):
    _configure()
    webhook._override = lambda target, body: 0
    with pytest.raises(webhook.WebhookUserError) as err:
        _run(webhook.send_test())
    assert err.value.status == 502
    db.set_setting("webhook_test_at", "0")
    webhook._override = lambda target, body: 401
    with pytest.raises(webhook.WebhookUserError) as err:
        _run(webhook.send_test())
    assert "rifiutato" in str(err.value)


# ---- light market checks --------------------------------------------------

def _fine(**extra):
    data = {"usdc": 0.9998, "usdt": 0.9995, "steth": 0.998, "eth": 1.0,
            "fluid": {"fUSDC": 26_000_000.0, "fUSDT": 8_000_000.0},
            "v4": {"utilization": 0.76, "halted": False}}
    data.update(extra)
    return data


def test_light_checks_quiet_when_fine_and_once_when_bad():
    state: dict = {}
    assert lightwatch.evaluate(_fine(), state) == []
    bad = lightwatch.evaluate(_fine(usdc=0.99), state)
    assert [n["alert"]["type"] for n in bad] == ["stablecoin_below_peg"]
    assert lightwatch.evaluate(_fine(usdc=0.99), state) == []          # still down: no repeat
    assert lightwatch.evaluate(_fine(usdc=0.996), state) == []         # not yet back
    assert lightwatch.evaluate(_fine(usdc=0.9999), state) == []        # back
    again = lightwatch.evaluate(_fine(usdc=0.98), state)
    assert len(again) == 1 and again[0]["event_key"] != bad[0]["event_key"]


def test_light_checks_each_rule():
    state: dict = {}
    types = lambda data: sorted(n["alert"]["type"] for n in lightwatch.evaluate(data, state))  # noqa: E731
    assert types(_fine(steth=0.975)) == ["steth_discount"]
    assert types(_fine(fluid={"fUSDC": 900_000.0, "fUSDT": 8_000_000.0})) == ["fluid_liquidity"]
    assert types(_fine(v4={"utilization": 0.97, "halted": False})) == ["aave_v4_utilization"]
    halt = lightwatch.evaluate(_fine(v4={"utilization": 0.5, "halted": True}), state)
    assert [n["alert"]["type"] for n in halt] == ["aave_v4_pause"]
    assert halt[0]["priority"] == 5 and halt[0]["alert"]["severity"] == "urgent"


def test_unknown_data_keeps_state_and_says_nothing():
    state: dict = {}
    lightwatch.evaluate(_fine(usdt=0.97), state)
    assert state["peg_USDT"] == "down"
    assert lightwatch.evaluate(_fine(usdt=None, steth=None, fluid={"fUSDC": None}, v4={}), state) == []
    assert state["peg_USDT"] == "down"


def test_spoke_pause_needs_a_live_spoke_first():
    state: dict = {}
    assert lightwatch.spokes_stopped({"Main": (True, False), "Gold": (False, False)}, state) is False
    assert lightwatch.spokes_stopped({"Main": (True, True), "Gold": (False, False)}, state) is True
    assert lightwatch.spokes_stopped({"Main": (True, False)}, state) is False
    assert lightwatch.spokes_stopped({}, state) is None


def test_light_notes_are_public_and_use_the_market_toggle(isolated):
    _configure()
    state: dict = {}
    notes = lightwatch.evaluate(_fine(usdc=0.9, steth=0.9, fluid={"fUSDC": 1.0},
                                      v4={"utilization": 1.0, "halted": True}), state)
    assert len(notes) == 5
    for note in notes:
        assert ntfy.message_is_public(note["title"]) and ntfy.message_is_public(note["body"])
        assert webhook.build_payload(note["alert"], note["body"]) is not None
    db.set_setting("ntfy_market", "0")
    _run(ntfy.consider_light(notes))
    assert webhook.queued == []
    db.set_setting("ntfy_market", "1")
    _run(ntfy.consider_light(notes))
    assert len(webhook.queued) == 5
    assert _run(ntfy.drain()) >= 1


def test_hub_helpers():
    assert lightwatch.core_hub() == "0xcca852bc40e560adc3b1cc58ca5b55638ce826c9"
    assert lightwatch._words("0x" + "00" * 31 + "05" + "00" * 31 + "01") == [5, 1]
    assert len(lightwatch._addr_word("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")) == 64
