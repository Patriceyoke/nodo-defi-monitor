"""Red nav badges: unseen urgent counts, same-day dismiss, next-day return."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from io import BytesIO

from conftest import APP  # noqa: F401


SECTIONS = ("casa", "garage", "documenti", "immigrazione")


class Headers(dict):
    def get(self, key, default=""):
        return super().get(key, default)


def call(server, method: str, path: str):
    handler = server.Handler.__new__(server.Handler)
    handler.client_address = ("127.0.0.1", 40000)
    handler.headers = Headers({"Content-Length": "0"})
    handler.rfile = BytesIO(b"")
    handler.wfile = BytesIO()
    handler.path = path
    handler.command = method
    handler.requestline = f"{method} {path} HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    handler.close_connection = True
    if method == "GET":
        handler.do_GET()
    else:
        raise AssertionError(method)
    raw = handler.wfile.getvalue()
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split()[1])
    return status, body.decode("utf-8")


def _wipe(logic) -> None:
    conn = sqlite3.connect(logic.DB_PATH)
    try:
        conn.execute("DELETE FROM history")
        conn.execute("DELETE FROM items")
        conn.execute("DELETE FROM urgent_seen")
        for table in ("vehicle_jobs", "vehicle_warranties", "vehicles"):
            try:
                conn.execute(f"DELETE FROM {table}")
            except sqlite3.OperationalError:
                pass
        conn.commit()
    finally:
        conn.close()


def _item(external_id: str, section: str, title: str, due: str, interval: str = "once") -> dict:
    payload = {
        "external_id": external_id,
        "section": section,
        "title": title,
        "person": "Demo",
        "due_day": None,
        "due_date": due,
        "interval": interval,
        "amount_thb": None,
        "notes": "",
        "status": "pending",
    }
    if section == "casa":
        payload["interval"] = "once"
    if section == "documenti":
        payload["tipo"] = title
        payload["scadenza"] = due
    if section == "immigrazione":
        payload["tipo"] = "visto"
        payload["scadenza_visto"] = due
        payload["interval"] = "yearly"
    if section == "garage":
        payload["tipo"] = "bollo"
        payload["data"] = due
        payload["interval"] = "yearly"
    return payload


def _nav(html: str) -> str:
    return html.split("<nav>", 1)[1].split("</nav>", 1)[0]


def _by_external(logic, external_id: str) -> dict:
    for section in SECTIONS:
        for view in logic.section_items(section):
            if view["external_id"] == external_id:
                return view
    raise AssertionError(external_id)


def _badge_for(nav: str, href: str) -> str | None:
    marker = f'href="{href}"'
    start = nav.index(marker)
    chunk = nav[start:nav.index("</a>", start)]
    if 'class="nav-badge"' not in chunk:
        return None
    inner = chunk.split('class="nav-badge">', 1)[1]
    return inner.split("</span>", 1)[0]


def _seed_colors(logic, today: date) -> dict[str, str]:
    red = (today + timedelta(days=4)).isoformat()
    amber = (today + timedelta(days=21)).isoformat()
    green = (today + timedelta(days=34)).isoformat()
    overdue = (today - timedelta(days=2)).isoformat()
    items = []
    ids = {}
    for section in SECTIONS:
        ids[f"{section}-red"] = f"badge-{section}-red"
        ids[f"{section}-amber"] = f"badge-{section}-amber"
        ids[f"{section}-green"] = f"badge-{section}-green"
        items.extend(
            [
                _item(ids[f"{section}-red"], section, f"{section} rosso", red),
                _item(ids[f"{section}-amber"], section, f"{section} ambra", amber),
                _item(ids[f"{section}-green"], section, f"{section} verde", green),
            ]
        )
    items.append(_item("badge-casa-overdue", "casa", "casa scaduto", overdue))
    logic.import_items({"items": items})
    return ids


def test_red_only_counts_across_deadline_tabs(casa, monkeypatch):
    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    counts = logic.nav_badge_counts()
    assert counts["casa"] == 2
    assert counts["garage"] == 1
    assert counts["documenti"] == 1
    assert counts["immigrazione"] == 1
    assert counts["spese"] == 0
    home = server.page_home()
    nav = _nav(home)
    assert _badge_for(nav, "/casa") == "2"
    assert _badge_for(nav, "/garage") == "1"
    assert _badge_for(nav, "/documenti") == "1"
    assert _badge_for(nav, "/immigrazione") == "1"
    assert _badge_for(nav, "/spese") is None
    assert "nav-badge" not in nav.split('href="/spese"', 1)[1]


def test_zero_count_hides_badge_and_nine_plus(casa, monkeypatch):
    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    assert logic.badge_label(0) == ""
    assert logic.badge_label(9) == "9"
    assert logic.badge_label(10) == "9+"
    nav = _nav(server.page_home())
    for href in ("/casa", "/garage", "/documenti", "/immigrazione", "/spese"):
        assert _badge_for(nav, href) is None
    due = (today + timedelta(days=3)).isoformat()
    logic.import_items(
        {"items": [_item(f"badge-many-{index}", "casa", f"Rata {index}", due) for index in range(10)]}
    )
    assert logic.nav_badge_counts()["casa"] == 10
    assert _badge_for(_nav(server.page_home()), "/casa") == "9+"


def test_spese_never_gets_a_badge(casa, monkeypatch):
    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    for html in (server.page_home(), server.page_spese("mese", True), server.page_section("casa")):
        nav = _nav(html)
        spese = nav.split('href="/spese"', 1)[1].split("</a>", 1)[0]
        assert "nav-badge" not in spese
    assert logic.nav_badge_counts()["spese"] == 0
    logic.mark_section_seen("spese")
    assert logic.nav_badge_counts()["spese"] == 0


def test_opening_tab_hides_badge_for_the_same_day(casa, monkeypatch):
    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    status, home = call(server, "GET", "/")
    assert status == 200
    assert _badge_for(_nav(home), "/casa") == "2"
    status, casa_page = call(server, "GET", "/casa")
    assert status == 200
    nav = _nav(casa_page)
    assert _badge_for(nav, "/casa") is None
    assert _badge_for(nav, "/garage") == "1"
    assert _badge_for(nav, "/documenti") == "1"
    assert _badge_for(nav, "/immigrazione") == "1"
    status, again = call(server, "GET", "/casa")
    assert status == 200
    assert _badge_for(_nav(again), "/casa") is None
    assert logic.nav_badge_counts()["casa"] == 0


def test_home_does_not_mark_tabs_seen(casa, monkeypatch):
    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    status, home = call(server, "GET", "/")
    assert status == 200
    assert _badge_for(_nav(home), "/casa") == "2"
    status, spese = call(server, "GET", "/spese")
    assert status == 200
    assert _badge_for(_nav(spese), "/casa") == "2"
    assert logic.nav_badge_counts()["casa"] == 2


def test_next_day_badge_returns_if_still_unresolved(casa, monkeypatch):
    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    logic.mark_section_seen("casa")
    logic.mark_section_seen("garage")
    logic.mark_section_seen("documenti")
    logic.mark_section_seen("immigrazione")
    assert logic.nav_badge_counts() == {
        "casa": 0,
        "garage": 0,
        "documenti": 0,
        "immigrazione": 0,
        "spese": 0,
    }
    tomorrow = today + timedelta(days=1)
    monkeypatch.setattr(logic, "today_bkk", lambda: tomorrow)
    counts = logic.nav_badge_counts()
    assert counts["casa"] == 2
    assert counts["garage"] == 1
    assert counts["documenti"] == 1
    assert counts["immigrazione"] == 1
    nav = _nav(server.page_home())
    assert _badge_for(nav, "/casa") == "2"
    assert _badge_for(nav, "/spese") is None


def test_paid_or_done_stops_counting_immediately(casa, monkeypatch):
    logic, _server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    ids = _seed_colors(logic, today)
    casa_item = _by_external(logic, ids["casa-red"])
    garage_item = _by_external(logic, ids["garage-red"])
    documenti_item = _by_external(logic, ids["documenti-red"])
    visto_item = _by_external(logic, ids["immigrazione-red"])
    logic.mark_done(casa_item["id"], {})
    logic.mark_done(garage_item["id"], {})
    logic.mark_done(documenti_item["id"], {})
    logic.mark_done(visto_item["id"], {})
    counts = logic.nav_badge_counts()
    assert counts["casa"] == 1
    assert counts["garage"] == 0
    assert counts["documenti"] == 0
    assert counts["immigrazione"] == 0


def test_new_urgent_item_same_day_shows_badge_again(casa, monkeypatch):
    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    logic.mark_section_seen("casa")
    assert logic.nav_badge_counts()["casa"] == 0
    due = (today + timedelta(days=2)).isoformat()
    logic.import_items({"items": [_item("badge-casa-new", "casa", "Nuova rata", due)]})
    assert logic.nav_badge_counts()["casa"] == 1
    assert _badge_for(_nav(server.page_home()), "/casa") == "1"
    logic.mark_section_seen("casa")
    assert logic.nav_badge_counts()["casa"] == 0


def test_seen_state_survives_reload(casa, monkeypatch):
    logic, _server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    logic.mark_section_seen("documenti")
    logic.ensure_storage()
    assert logic.nav_badge_counts()["documenti"] == 0
    conn = sqlite3.connect(logic.DB_PATH)
    try:
        rows = conn.execute("SELECT item_key, seen_on FROM urgent_seen").fetchall()
    finally:
        conn.close()
    assert rows
    assert all(seen_on == today.isoformat() for _key, seen_on in rows)


def test_garage_red_vehicle_job_counts_and_clears_when_done(casa, monkeypatch):
    import vehicles

    logic, server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    vehicles.import_vehicles(
        {
            "vehicles": [
                {
                    "external_id": "badge-auto",
                    "name": "Auto badge",
                    "plate": "no-targa",
                    "type": "car",
                    "odometer_km": 10000,
                    "odometer_as_of": today.isoformat(),
                    "tax_due": None,
                    "note": None,
                }
            ],
            "open": [
                {
                    "external_id": "badge-job-red",
                    "vehicle_id": "badge-auto",
                    "title": "Controllo rosso",
                    "priority": "alta",
                    "due_date": (today + timedelta(days=3)).isoformat(),
                    "due_km": None,
                    "note": None,
                    "repeat_months": None,
                    "repeat_km": None,
                },
                {
                    "external_id": "badge-job-amber",
                    "vehicle_id": "badge-auto",
                    "title": "Controllo ambra",
                    "priority": "media",
                    "due_date": (today + timedelta(days=20)).isoformat(),
                    "due_km": None,
                    "note": None,
                    "repeat_months": None,
                    "repeat_km": None,
                },
            ],
        }
    )
    assert logic.nav_badge_counts()["garage"] == 1
    assert _badge_for(_nav(server.page_home()), "/garage") == "1"
    logic.mark_section_seen("garage")
    assert logic.nav_badge_counts()["garage"] == 0
    vehicles.mark_job_done("badge-auto", "badge-job-red")
    assert logic.nav_badge_counts()["garage"] == 0
    tomorrow = today + timedelta(days=1)
    monkeypatch.setattr(logic, "today_bkk", lambda: tomorrow)
    assert logic.nav_badge_counts()["garage"] == 0


def test_export_and_import_ignore_seen_table(casa, monkeypatch):
    logic, _server = casa
    today = date(2026, 12, 25)
    monkeypatch.setattr(logic, "today_bkk", lambda: today)
    _wipe(logic)
    _seed_colors(logic, today)
    logic.mark_section_seen("casa")
    exported = logic.export_all()
    assert "urgent_seen" not in exported
    dumped = json.dumps(exported)
    assert "urgent_seen" not in dumped
    logic.import_items({"items": [_item("badge-casa-red", "casa", "casa rosso", (today + timedelta(days=4)).isoformat())]})
    assert logic.nav_badge_counts()["casa"] == 0
