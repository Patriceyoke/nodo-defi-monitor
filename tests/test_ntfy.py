"""Phone alerts. Examples are fake; messages stay qualitative."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import config, db, ntfy
from app.flows import observe_positions


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "monitor.db")
    monkeypatch.setattr(config, "_READY", True)
    monkeypatch.setattr(config, "DATA_PERSISTENT", True)
    ntfy._cached_topic = ""
    ntfy.captured.clear()
    db.init_db()
    db.set_setting("outflow_drop_pct", "2")
    db.set_setting("outflow_usd", "500")
    yield
    ntfy.captured.clear()


def _address() -> str:
    return "0x" + "11" * 20


def _position(amount, usd, **extra):
    row = {
        "owner": "io",
        "protocol": "Aave",
        "asset": "USDC",
        "chain": "ethereum",
        "address": _address(),
        "amount": amount,
        "usd": usd,
    }
    row.update(extra)
    return row


def _loan(health, **extra):
    row = {
        "owner": "io",
        "label": "Casa",
        "protocol": "Debito Aave",
        "market": "Aave V3 Core",
        "health_factor": health,
        "debt": True,
    }
    row.update(extra)
    return row


def _run(coro):
    return asyncio.run(coro)


def test_topic_is_long_stable_and_absent_from_backup(isolated):
    first = db.get_setting("ntfy_topic")
    assert ntfy.valid_topic(first)
    assert len(first) >= 32
    db.init_db()
    assert db.get_setting("ntfy_topic") == first
    backup = db.export_backup()
    assert first not in str(backup)
    assert "ntfy_topic" not in backup["settings"]
    rotated = ntfy.rotate_topic()
    assert rotated != first
    assert ntfy.valid_topic(rotated)
    assert db.get_setting("ntfy_topic") == rotated


def test_topic_is_not_logged(isolated, caplog):
    topic = ntfy.ensure_topic()
    logger = logging.getLogger("monitor.ntfy")
    caplog.set_level(logging.INFO, logger="monitor.ntfy")
    logger.info("connessione %s", topic)
    assert topic not in caplog.text
    assert "ntfy.sh/" not in caplog.text
    assert "[ntfy]" in caplog.text


def test_bangkok_clock_and_qualitative_exit(isolated):
    moment = datetime(2024, 1, 15, 7, 30, tzinfo=ZoneInfo("Asia/Bangkok"))
    assert ntfy.format_bangkok(int(moment.timestamp())) == "15 gennaio 2024, ore 07:30 (Bangkok)"
    db.add_evm("Principale", _address(), "io")
    observe_positions([_position(1000, 1000)], now=1)
    tiny = observe_positions([_position(995, 995)], now=2)
    assert tiny == []
    grown = observe_positions([_position(1000.4, 1000.4)], now=3)
    assert grown == []
    created = observe_positions([_position(700, 700)], now=int(moment.timestamp()))
    assert len(created) == 1
    _run(ntfy.consider_portfolio([], created, []))
    _run(ntfy.consider_portfolio([], created, []))
    sent = _run(ntfy.drain())
    assert sent == 1
    note = ntfy.captured[0]
    assert note["title"] == "Uscita fondi – Principale"
    assert "Sei stato tu?" in note["body"]
    assert "15 gennaio 2024, ore 07:30 (Bangkok)" in note["body"]
    assert note["priority"] == 4
    blob = note["title"] + note["body"]
    assert _address() not in blob
    assert "700" not in blob
    assert "1000" not in blob
    assert note["topic_ok"] is True
    assert note["click"] == "http://umbrel.local:3847"


def test_address_label_is_replaced(isolated):
    secret_label = "0x" + "ab" * 20
    db.add_evm(secret_label, _address(), "io")
    observe_positions([_position(1000, 1000)], now=1)
    created = observe_positions([_position(500, 500)], now=1_700_000_000)
    _run(ntfy.consider_portfolio([], created, []))
    _run(ntfy.drain())
    blob = ntfy.captured[0]["title"] + ntfy.captured[0]["body"]
    assert "Portafoglio" in ntfy.captured[0]["title"]
    assert "0x" not in blob
    assert secret_label not in blob


def test_health_crossings_hysteresis_and_priorities(isolated):
    assert ntfy.health_transition("ok", 2.4) == ("ok", None)
    assert ntfy.health_transition("ok", 1.9) == ("watch", "watch")
    assert ntfy.health_transition("watch", 1.9) == ("watch", None)
    assert ntfy.health_transition("watch", 1.5) == ("high", "high")
    assert ntfy.health_transition("high", 1.2) == ("urgent", "urgent")
    assert ntfy.health_transition("urgent", 1.5) == ("high", None)
    assert ntfy.health_transition("ok", 1.2) == ("urgent", "urgent")
    assert ntfy.health_transition("urgent", 2.02) == ("urgent", None)
    assert ntfy.health_transition("urgent", 2.06) == ("ok", "back")

    async def step(health):
        ntfy.captured.clear()
        await ntfy.consider_portfolio([_loan(health)], [], [])
        await ntfy.drain()
        return list(ntfy.captured)

    assert _run(step(2.4)) == []
    first = _run(step(1.9))
    assert len(first) == 1
    assert first[0]["priority"] == 3
    assert first[0]["title"] == "Health factor sotto 2 – Casa"
    assert "1.9" not in first[0]["body"]
    assert _run(step(1.91)) == []
    high = _run(step(1.5))
    assert high[0]["priority"] == 4
    assert "rischio alto" in high[0]["body"]
    urgent = _run(step(1.2))
    assert urgent[0]["priority"] == 5
    assert "liquidazione" in urgent[0]["body"]
    assert _run(step(1.25)) == []
    assert _run(step(2.02)) == []
    back = _run(step(2.1))
    assert back[0]["title"] == "Health factor rientrato – Casa"
    assert "rientrato" in back[0]["body"]
    again = _run(step(1.2))
    assert again[0]["priority"] == 5


def test_health_ignores_other_protocols_and_respects_the_toggle(isolated):
    rows = [
        _loan(1.1, protocol="Debito SparkLend"),
        {"owner": "io", "label": "Casa", "protocol": "Debito Aave V4", "health_factor": None, "debt": True},
    ]
    _run(ntfy.consider_portfolio(rows, [], []))
    _run(ntfy.drain())
    assert ntfy.captured == []
    db.set_setting("ntfy_health", "0")
    _run(ntfy.consider_portfolio([_loan(1.2)], [], []))
    _run(ntfy.drain())
    assert ntfy.captured == []
    db.set_setting("ntfy_health", "1")
    _run(ntfy.consider_portfolio([_loan(1.2)], [], []))
    _run(ntfy.drain())
    assert len(ntfy.captured) == 1
    assert ntfy.captured[0]["priority"] == 5


def test_same_loan_notifies_once(isolated):
    rows = [_loan(1.7, asset="USDC"), _loan(1.7, asset="USDT")]
    _run(ntfy.consider_portfolio(rows, [], []))
    _run(ntfy.drain())
    assert len(ntfy.captured) == 1


def test_depeg_uses_existing_danger_tone(isolated):
    checks = [
        {"protocol": "USDC", "tone": "success", "detail": "Prezzo osservato 1.0001 $"},
        {"protocol": "USDT", "tone": "warning", "detail": "Prezzo osservato 0.99 $"},
        {"protocol": "USDS", "tone": "danger", "detail": "Prezzo osservato 0.90 $"},
        {"protocol": "DAI", "tone": "danger", "detail": "Prezzo osservato 0.90 $"},
    ]
    _run(ntfy.consider_portfolio([], [], checks))
    _run(ntfy.drain())
    assert len(ntfy.captured) == 1
    assert ntfy.captured[0]["title"] == "Depeg USDS"
    blob = ntfy.captured[0]["body"]
    assert "0.90" not in blob
    assert "$" not in blob
    ntfy.captured.clear()
    _run(ntfy.consider_portfolio([], [], checks))
    _run(ntfy.drain())
    assert ntfy.captured == []
    healed = [{"protocol": "USDS", "tone": "success", "detail": "Nella norma"}]
    _run(ntfy.consider_portfolio([], [], healed))
    again = [
        {"protocol": "USDS", "tone": "danger", "detail": "Prezzo osservato 0.80 $"},
    ]
    ntfy.captured.clear()
    _run(ntfy.consider_portfolio([], [], again))
    _run(ntfy.drain())
    assert len(ntfy.captured) == 1
    assert "0.80" not in ntfy.captured[0]["body"]


def test_hack_baseline_dedup_and_held_protocols_only(isolated):
    now = 1_700_000_000
    positions = [{"protocol": "Aave", "asset": "USDC", "amount": 1}]
    old = [{"name": "Aave exploit", "date": now - 3600, "technique": "exploit", "amount": 12345678}]
    _run(ntfy.consider_hacks(old, positions, now))
    _run(ntfy.drain())
    assert ntfy.captured == []
    compound = old + [{"name": "Compound exploit", "date": now - 50, "technique": "exploit"}]
    _run(ntfy.consider_hacks(compound, positions, now))
    _run(ntfy.drain())
    assert ntfy.captured == []
    fresh = compound + [{"name": "Aave drain", "date": now - 10, "technique": "drain", "amount": 50}]
    _run(ntfy.consider_hacks(fresh, positions, now))
    _run(ntfy.drain())
    assert len(ntfy.captured) == 1
    assert ntfy.captured[0]["title"] == "Possibile exploit su Aave"
    blob = ntfy.captured[0]["title"] + ntfy.captured[0]["body"]
    assert "12345678" not in blob
    assert "50" not in ntfy.captured[0]["body"]
    ntfy.captured.clear()
    _run(ntfy.consider_hacks(fresh, positions, now))
    _run(ntfy.drain())
    assert ntfy.captured == []


def test_etherfi_and_fluid_filters(isolated):
    now = 1_700_000_000
    positions = [
        {"protocol": "Wallet", "asset": "weETH", "amount": 1},
        {"protocol": "Fluid", "asset": "USDT", "amount": 1},
    ]
    noise = [
        {"name": "Fluidkey exploit", "date": now - 20, "technique": "exploit"},
        {"name": "Ether.fi exploit", "date": now - 20, "technique": "exploit"},
    ]
    _run(ntfy.consider_hacks(noise, positions, now))
    _run(ntfy.drain())
    assert ntfy.captured == []
    later = noise + [
        {"name": "Fluid exploit", "date": now - 5, "technique": "exploit"},
        {"name": "Some etherfi drain", "date": now - 4, "technique": "drain"},
    ]
    _run(ntfy.consider_hacks(later, positions, now))
    _run(ntfy.drain())
    titles = {item["title"] for item in ntfy.captured}
    assert titles == {"Possibile exploit su Fluid", "Possibile exploit su Ether.fi"}
    assert all("Fluidkey" not in item["body"] and "Fluidkey" not in item["title"] for item in ntfy.captured)


def test_rate_limit_lets_urgent_through(isolated):
    notes = [
        {
            "event_key": f"rate|{index}",
            "title": f"Nota {index}",
            "body": "Controllo periodico del telefono.",
            "priority": 3,
        }
        for index in range(8)
    ]
    ntfy._enqueue(notes)
    start = 1_700_000_000
    assert _run(ntfy.drain(now=start)) == 6
    assert _run(ntfy.drain(now=start + 30)) == 0
    ntfy._enqueue([{
        "event_key": "rate|urgent",
        "title": "Health factor sotto 1.3 – Casa",
        "body": "Il prestito Aave di Casa è molto vicino alla liquidazione. Controlla subito.",
        "priority": 5,
    }])
    assert _run(ntfy.drain(now=start + 40)) == 1
    assert ntfy.captured[-1]["priority"] == 5
    assert _run(ntfy.drain(now=start + 601)) == 2


def test_unsafe_text_is_dropped(isolated):
    leaked = "0x" + "cd" * 20
    assert ntfy.safe_label(leaked) == "Portafoglio"
    assert ntfy.safe_label("Principale") == "Principale"
    assert ntfy.message_is_public("Uscita fondi – Principale")
    assert not ntfy.message_is_public("vedi " + leaked)
    assert not ntfy.message_is_public("carta " + ("4" * 16))
    assert not ntfy.message_is_public("vale 10 USD")
    added = ntfy._enqueue([{
        "event_key": "bad|1",
        "title": "Uscita fondi – Portafoglio",
        "body": "indirizzo " + leaked,
        "priority": 3,
    }])
    assert added == 0
    _run(ntfy.drain())
    assert ntfy.captured == []


def test_api_card_toggles_test_and_rotate(client):
    page = client.get("/")
    assert page.status_code == 200
    html = page.text
    assert "Avvisi sul telefono (ntfy)" in html
    assert "Apri iscrizione ntfy" in html
    assert "Invia notifica di prova" in html
    assert "Rigenera topic" in html
    assert "Health factor del prestito Aave" in html
    script = client.get("/static/app.js").text
    assert "ntfy:// " not in script
    assert "/api/ntfy" in script
    view = client.get("/api/ntfy")
    assert view.status_code == 200
    body = view.json()
    assert body["subscribe_app"].startswith("ntfy://ntfy.sh/")
    assert body["subscribe_web"].startswith("https://ntfy.sh/")
    topic = body["subscribe_web"].rsplit("/", 1)[-1]
    assert ntfy.valid_topic(topic)
    assert topic not in body["qr_svg"]
    assert body["qr_svg"].startswith("<svg")
    assert body["click_url"] == "http://umbrel.local:3847"
    assert body["toggles"] == {"fund_exit": True, "health": True, "depeg": True, "hack": True, "market": True}
    backup = client.get("/api/backup").text
    assert topic not in backup
    saved = client.put("/api/ntfy", json={"hack": False, "click_url": "http://umbrel.local:3847/app"})
    assert saved.status_code == 200
    assert saved.json()["toggles"]["hack"] is False
    assert saved.json()["click_url"] == "http://umbrel.local:3847/app"
    rejected = client.put("/api/ntfy", json={"click_url": "javascript:alert(1)"})
    assert rejected.status_code == 400
    ntfy.captured.clear()
    trial = client.post("/api/ntfy/test")
    assert trial.status_code == 200
    assert trial.json() == {"ok": True}
    assert ntfy.captured[0]["title"] == "Prova avvisi"
    assert topic not in ntfy.captured[0]["body"]
    assert "0x" not in ntfy.captured[0]["body"]
    again = client.post("/api/ntfy/test")
    assert again.status_code == 429
    rotated = client.post("/api/ntfy/rotate")
    assert rotated.status_code == 200
    new_topic = rotated.json()["subscribe_web"].rsplit("/", 1)[-1]
    assert new_topic != topic
    assert ntfy.valid_topic(new_topic)
    client.put("/api/ntfy", json={"hack": True, "click_url": "http://umbrel.local:3847"})


def test_routes_list_ntfy(client):
    routes = client.get("/api").json()["routes"]
    assert "GET /api/ntfy" in routes
    assert "POST /api/ntfy/test" in routes
    assert "POST /api/ntfy/rotate" in routes
    assert "POST /api/ntfy/heartbeat" in routes


def test_heartbeat_accepts_only_https_and_stays_out_of_backup(isolated):
    assert ntfy.clean_heartbeat_url("") == ""
    assert ntfy.clean_heartbeat_url("https://example.com/casa") == "https://example.com/casa"
    with pytest.raises(ntfy.NtfyUserError):
        ntfy.clean_heartbeat_url("http://example.com/casa")
    with pytest.raises(ntfy.NtfyUserError):
        ntfy.clean_heartbeat_url("https://user:secret@example.com/casa")
    ntfy.update_settings(heartbeat_url_value="https://example.com/casa", heartbeat_on=True)
    assert db.get_setting("heartbeat_url") == "https://example.com/casa"
    assert "example.com/casa" not in str(db.export_backup())
    assert "heartbeat_url" not in db.export_backup()["settings"]


def test_heartbeat_url_is_not_logged(isolated, caplog):
    secret = "https://example.com/casa"
    db.set_setting("heartbeat_url", secret)
    ntfy.install_redactor()
    logger = logging.getLogger("monitor.ntfy")
    caplog.set_level(logging.INFO, logger="monitor.ntfy")
    logger.info("segnale %s", secret)
    assert secret not in caplog.text
    assert "example.com" not in caplog.text
    assert "[segreto]" in caplog.text


def test_heartbeat_pings_once_and_ignores_failure(isolated):
    assert ntfy.HEARTBEAT_EVERY == 300
    assert ntfy.HEARTBEAT_TIMEOUT <= 8
    calls: list[str] = []

    async def ok(url: str) -> bool:
        calls.append(url)
        return True

    ntfy._heartbeat_override = ok
    try:
        assert _run(ntfy.send_heartbeat()) is False
        assert calls == []
        db.set_setting("heartbeat_enabled", "1")
        assert _run(ntfy.send_heartbeat()) is False
        assert calls == []
        db.set_setting("heartbeat_url", "https://example.com/casa")
        assert _run(ntfy.send_heartbeat()) is True
        assert calls == ["https://example.com/casa"]
        sent = ntfy.heartbeat_sent_label()
        assert sent != "mai"
        assert "Bangkok" in sent
        saved = db.get_setting("heartbeat_sent_at")

        async def fail(url: str) -> bool:
            calls.append("fail")
            raise TimeoutError("down")

        ntfy._heartbeat_override = fail
        assert _run(ntfy.send_heartbeat()) is False
        assert calls.count("fail") == 1
        assert db.get_setting("heartbeat_sent_at") == saved
        assert _run(ntfy.heartbeat_loop()) is None
    finally:
        ntfy._heartbeat_override = None


def test_heartbeat_is_independent_of_portfolio_refresh():
    import inspect

    from app import main, portfolio

    assert "heartbeat_loop" in inspect.getsource(main._startup)
    refresh = inspect.getsource(portfolio._refresh_locked)
    assert "send_heartbeat" not in refresh
    assert "heartbeat_loop" not in refresh


def test_heartbeat_api(client):
    page = client.get("/")
    assert "Controllo internet di casa" in page.text
    assert "URL heartbeat (Healthchecks)" in page.text
    assert "Invia segnale ora" in page.text
    assert "Ultimo segnale inviato:" in page.text
    refused = client.put("/api/ntfy", json={"heartbeat_url": "http://example.com/casa", "heartbeat_enabled": True})
    assert refused.status_code == 400
    assert "https" in refused.text
    saved = client.put("/api/ntfy", json={"heartbeat_url": "https://example.com/casa", "heartbeat_enabled": True})
    assert saved.status_code == 200
    body = saved.json()
    assert body["heartbeat_enabled"] is True
    assert body["heartbeat_url"] == "https://example.com/casa"
    assert body["heartbeat_sent"] == "mai"
    assert "example.com/casa" not in client.get("/api/backup").text

    async def fail(url: str) -> bool:
        raise TimeoutError(url)

    ntfy._heartbeat_override = fail
    try:
        missed = client.post("/api/ntfy/heartbeat")
        assert missed.status_code == 502
        assert "example.com" not in missed.text
        assert client.get("/api/ntfy").json()["heartbeat_sent"] == "mai"

        async def ok(url: str) -> bool:
            return url.startswith("https://")

        ntfy._heartbeat_override = ok
        sent = client.post("/api/ntfy/heartbeat")
        assert sent.status_code == 200
        assert "Bangkok" in sent.json()["heartbeat_sent"]
        assert "example.com" not in sent.json()["heartbeat_sent"]
    finally:
        ntfy._heartbeat_override = None
        client.put("/api/ntfy", json={"heartbeat_url": "", "heartbeat_enabled": False})
