"""Scheduled reads for phone alerts. They must not overlap or repeat an alert."""
from __future__ import annotations

import asyncio
import logging
import time

import pytest

from app import config, db, ntfy, portfolio, security


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "monitor.db")
    monkeypatch.setattr(config, "_READY", True)
    monkeypatch.setattr(config, "DATA_PERSISTENT", True)
    ntfy.captured.clear()
    db.init_db()
    portfolio._TASK = None
    yield
    portfolio._TASK = None
    ntfy.captured.clear()


def _run(coro):
    return asyncio.run(coro)


def test_intervals():
    assert portfolio.WATCH_FIRST == 60
    assert portfolio.WATCH_EVERY == 15 * 60
    assert security.HACK_EVERY == 3600
    assert security.HACK_FIRST < security.HACK_EVERY
    assert security.CACHE_TTL == 86400


def test_loops_do_not_start_during_tests():
    _run(portfolio.watch_loop())
    _run(security.hack_loop())


def test_startup_starts_the_clocks():
    import inspect

    from app import main

    source = inspect.getsource(main._startup)
    assert "watch_loop" in source
    assert "hack_loop" in source
    assert "daily_loop" in source


def test_watch_once_does_not_overlap(isolated, monkeypatch):
    calls = {"n": 0}

    async def work(fresh_nfts: bool):
        assert fresh_nfts is False
        calls["n"] += 1
        await asyncio.sleep(0.05)
        return {}

    monkeypatch.setattr(portfolio, "_refresh_with_deadline", work)

    async def go():
        first = portfolio._start_refresh(False)
        second = portfolio._start_refresh(False)
        assert first is second
        await portfolio.watch_once()

    _run(go())
    assert calls["n"] == 1


def test_watch_failure_log_has_no_address(isolated, monkeypatch, caplog):
    marker = "0x" + "ab" * 20

    async def work(fresh_nfts: bool):
        raise RuntimeError("lettura " + marker)

    monkeypatch.setattr(portfolio, "_refresh_with_deadline", work)
    with caplog.at_level(logging.WARNING, logger="monitor.portfolio"):
        _run(portfolio.watch_once())
    assert marker not in caplog.text
    assert "0x" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_two_ticks_do_not_repeat_a_health_alert(isolated):
    loan = {
        "owner": "io",
        "label": "Casa",
        "protocol": "Debito Aave",
        "market": "Aave V3 Core",
        "health_factor": 1.5,
        "debt": True,
    }

    async def tick():
        ntfy.captured.clear()
        await ntfy.consider_portfolio([loan], [], [])
        await ntfy.drain()
        return list(ntfy.captured)

    first = _run(tick())
    second = _run(tick())
    assert len(first) == 1
    assert second == []


def test_hourly_hack_poll_skips_approvals_and_old_news(isolated, monkeypatch):
    async def explode():
        raise AssertionError("il controllo approvazioni non deve partire")

    feeds = {"n": 0}

    old_stamp = int(time.time()) - 3600
    new_stamp = int(time.time()) - 30

    async def hacks():
        feeds["n"] += 1
        return [{"name": "Aave exploit", "date": old_stamp, "technique": "exploit", "amount": 999999}]

    monkeypatch.setattr(security, "scan_and_store", explode)
    monkeypatch.setattr(security, "_hacks", hacks)
    db.cache_set("portfolio", {"positions": []})
    _run(security.poll_hacks())
    assert feeds["n"] == 0
    assert db.get_setting("ntfy_hack_ready", "0") != "1"

    db.cache_set("portfolio", {
        "positions": [{"protocol": "Aave", "asset": "USDC", "amount": 1, "owner": "io"}],
    })
    _run(security.poll_hacks())
    _run(ntfy.drain())
    _run(security.poll_hacks())
    _run(ntfy.drain())
    assert feeds["n"] == 2
    assert ntfy.captured == []

    async def newer():
        feeds["n"] += 1
        return [
            {"name": "Aave exploit", "date": old_stamp, "technique": "exploit"},
            {"name": "Aave drain", "date": new_stamp, "technique": "drain"},
        ]

    monkeypatch.setattr(security, "_hacks", newer)
    ntfy.captured.clear()
    _run(security.poll_hacks())
    _run(ntfy.drain())
    _run(security.poll_hacks())
    _run(ntfy.drain())
    titles = [item["title"] for item in ntfy.captured]
    assert titles == ["Possibile exploit su Aave"]
    assert "999999" not in ntfy.captured[0]["body"]
