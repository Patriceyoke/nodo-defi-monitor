"""Schede veicolo in Garage. I dati di prova si cancellano alla fine del modulo."""

from __future__ import annotations

import json
from datetime import date, timedelta
from io import BytesIO

from conftest import APP  # noqa: F401


LAN = "10.21.0.15"
OUTSIDE = "192.168.1.10"


class Headers(dict):
    def get(self, key, default=""):
        return super().get(key, default)


def call(server, method: str, path: str, ip: str, body: dict | None = None, bearer: str | None = None):
    raw = b"" if body is None else json.dumps(body).encode()
    handler = server.Handler.__new__(server.Handler)
    handler.client_address = (ip, 40000)
    handler.headers = Headers({"Content-Length": str(len(raw))})
    if bearer is not None:
        handler.headers["Authorization"] = bearer
    handler.rfile = BytesIO(raw)
    handler.wfile = BytesIO()
    handler.path = path
    handler.command = method
    handler.requestline = f"{method} {path} HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    handler.close_connection = True
    if method == "POST":
        handler.do_POST()
    else:
        handler.do_GET()
    text = handler.wfile.getvalue().decode()
    status = int(text.split(" ", 2)[1])
    payload = {}
    body_text = ""
    if "\r\n\r\n" in text:
        body_text = text.split("\r\n\r\n", 1)[1]
        if body_text.startswith("{") or body_text.startswith("["):
            payload = json.loads(body_text)
    return status, payload, body_text


def _vehicle(**overrides):
    data = {
        "external_id": "veicolo-prova",
        "name": "Veicolo prova",
        "plate": "no-targa",
        "type": "car",
        "odometer_km": 10000,
        "odometer_as_of": "2026-11-01",
        "tax_due": "2027-05-30",
        "note": None,
    }
    data.update(overrides)
    return data


def test_empty_garage_says_no_vehicle(casa):
    logic, server = casa
    html = server.page_section("garage")
    assert "Veicoli" in html
    assert "Nessun veicolo." in html
    assert "Ancora vuoto." in html
    assert "Officina" not in html


def test_import_auth_matches_items_import(casa):
    logic, server = casa
    body = {"vehicles": [_vehicle()]}
    status, payload, _ = call(server, "POST", "/api/vehicles/import", OUTSIDE, body)
    assert status == 401
    assert payload["error"] == "unauthorized"
    assert logic.list_vehicles() if False else not __import__("vehicles").list_vehicles()
    status, payload, _ = call(server, "POST", "/api/vehicles/import", LAN, body)
    assert status == 200
    assert payload["created"]["vehicles"]
    status, payload, _ = call(server, "GET", "/api/vehicles", OUTSIDE)
    assert status == 401
    status, payload, _ = call(server, "GET", "/api/vehicles", LAN)
    assert status == 200
    assert payload["vehicles"][0]["plate_label"] == "senza targa"
    assert payload["vehicles"][0]["open_count"] == 0
    __import__("vehicles").delete_vehicle("veicolo-prova")


def test_validation_names_field_and_does_not_write(casa):
    logic, server = casa
    import vehicles
    status, payload, _ = call(
        server,
        "POST",
        "/api/vehicles/import",
        LAN,
        {"vehicles": [_vehicle(), {**_vehicle(external_id="altro"), "type": "bici"}]},
    )
    assert status == 400
    assert payload == {"error": "type"}
    assert vehicles.list_vehicles() == []


def test_upsert_keeps_absent_rows(casa):
    import vehicles
    logic, server = casa
    today = logic.today_bkk()
    call(
        server,
        "POST",
        "/api/vehicles/import",
        LAN,
        {
            "vehicles": [_vehicle()],
            "open": [
                {
                    "external_id": "lavoro-prova",
                    "vehicle_id": "veicolo-prova",
                    "title": "Tagliando",
                    "priority": "media",
                    "due_date": (today + timedelta(days=40)).isoformat(),
                    "due_km": 12000,
                    "note": "Nota di prova.",
                    "repeat_months": 12,
                    "repeat_km": 10000,
                }
            ],
            "warranties": [
                {
                    "external_id": "garanzia-attiva",
                    "vehicle_id": "veicolo-prova",
                    "title": "Garanzia prova",
                    "end_date": "2027-08-18",
                    "end_km": None,
                    "status": "active",
                },
                {
                    "external_id": "garanzia-archivio",
                    "vehicle_id": "veicolo-prova",
                    "title": "Archiviata",
                    "end_date": "2025-01-01",
                    "end_km": None,
                    "status": "archived",
                },
            ],
        },
    )
    call(
        server,
        "POST",
        "/api/vehicles/import",
        LAN,
        {"vehicles": [_vehicle(odometer_km=10100)]},
    )
    detail = vehicles.get_vehicle("veicolo-prova")
    assert detail["vehicle"]["odometer_km"] == 10100
    assert len(detail["open"]) == 1
    assert detail["open"][0]["title"] == "Tagliando"
    assert [item["external_id"] for item in detail["warranties"]] == ["garanzia-attiva"]


def test_colors_and_sort_and_pages(casa):
    import vehicles
    logic, server = casa
    today = logic.today_bkk()
    vehicles.import_vehicles(
        {
            "open": [
                {
                    "external_id": "rosso-data",
                    "vehicle_id": "veicolo-prova",
                    "title": "Controllo rosso",
                    "priority": "bassa",
                    "due_date": today.isoformat(),
                    "due_km": None,
                    "note": None,
                    "repeat_months": None,
                    "repeat_km": None,
                },
                {
                    "external_id": "verde-alta",
                    "vehicle_id": "veicolo-prova",
                    "title": "Controllo verde",
                    "priority": "alta",
                    "due_date": (today + timedelta(days=40)).isoformat(),
                    "due_km": 20000,
                    "note": "Così le gomme non si consumano solo da un lato.",
                    "repeat_months": None,
                    "repeat_km": None,
                },
                {
                    "external_id": "ambra-km",
                    "vehicle_id": "veicolo-prova",
                    "title": "Controllo ambra",
                    "priority": "media",
                    "due_date": (today + timedelta(days=40)).isoformat(),
                    "due_km": 10900,
                    "note": None,
                    "repeat_months": None,
                    "repeat_km": None,
                },
            ]
        }
    )
    detail = vehicles.get_vehicle("veicolo-prova")
    colors = {job["title"]: job["color"] for job in detail["open"]}
    assert colors["Controllo rosso"] == "red"
    assert colors["Controllo verde"] == "green"
    assert colors["Controllo ambra"] == "amber"
    assert "il primo dei due" in detail["open"][1]["due_label"] or "il primo dei due" in detail["open"][2]["due_label"]
    titles = [job["title"] for job in detail["open"]]
    assert titles[0] == "Controllo verde"
    garage = server.page_section("garage")
    assert "Veicolo prova" in garage
    assert "senza targa" in garage
    assert "consigliate" in garage
    page = server.page_vehicle(detail)
    assert "Indietro" in page
    assert 'href="/garage"' in page
    assert "Consigliato" in page
    assert "Storia" in page
    assert "Garanzie" in page
    assert "Garanzia prova" in page
    assert "Archiviata" not in page
    assert "Segna fatto" in page
    assert "Così le gomme non si consumano solo da un lato." in page
    # no existing scadenza duplicated from vehicle warranties
    assert garage.count("Garanzia prova") == 0


def test_color_uses_only_date_without_odometer(casa):
    import vehicles
    logic, _server = casa
    today = logic.today_bkk()
    vehicles.import_vehicles({"vehicles": [_vehicle(external_id="senza-km", name="Altro prova", odometer_km=None, odometer_as_of=None)]})
    vehicles.import_vehicles(
        {
            "open": [
                {
                    "external_id": "solo-data",
                    "vehicle_id": "senza-km",
                    "title": "Solo data",
                    "priority": "media",
                    "due_date": (today + timedelta(days=40)).isoformat(),
                    "due_km": 100,
                    "note": None,
                    "repeat_months": None,
                    "repeat_km": None,
                }
            ]
        }
    )
    job = vehicles.get_vehicle("senza-km")["open"][0]
    assert job["color"] == "green"
    vehicles.delete_vehicle("senza-km")


def test_segna_fatto_repeats_and_confirm_page(casa):
    import vehicles
    logic, server = casa
    today = logic.today_bkk()
    detail = vehicles.get_vehicle("veicolo-prova")
    job = next(item for item in detail["open"] if item["external_id"] == "lavoro-prova")
    html = server.page_vehicle_confirm(detail, job)
    assert "Segnare come fatto?" in html
    assert "Tagliando" in html
    assert 'action="/garage/v/veicolo-prova/jobs/lavoro-prova/fatto"' in html
    status, payload, _ = call(
        server,
        "POST",
        "/api/vehicles/veicolo-prova/jobs/lavoro-prova/done",
        LAN,
    )
    assert status == 200
    titles_open = [item["title"] for item in payload["open"]]
    assert "Tagliando" in titles_open
    assert "lavoro-prova" not in [item["external_id"] for item in payload["open"]]
    done = next(item for item in payload["done"] if item["external_id"] == "lavoro-prova")
    assert done["date"] == today.isoformat()
    assert done["odometer_km"] == 10100
    nxt = next(item for item in payload["open"] if item["title"] == "Tagliando")
    assert nxt["due_date"] == logic.add_months(today, 12).isoformat()
    assert nxt["due_km"] == 10100 + 10000
    assert nxt["note"] == "Nota di prova."
    storia = server.page_vehicle(payload)
    assert "Nessun intervento." not in storia
    assert done["date_label"] in storia


def test_garage_scadenze_list_unchanged(casa):
    logic, server = casa
    logic.import_items(
        {
            "items": [
                {
                    "external_id": "bollo-prova",
                    "section": "garage",
                    "title": "Bollo",
                    "person": "",
                    "due_day": None,
                    "due_date": "2027-05-30",
                    "interval": "yearly",
                    "amount_thb": None,
                    "notes": "",
                    "status": "pending",
                }
            ]
        }
    )
    html = server.page_section("garage")
    assert "Veicoli" in html
    assert html.index("Veicoli") < html.index("Bollo")
    assert html.count("Bollo") == 1
    assert 'href="/voce/' in html
    # other sections untouched
    casa_html = server.page_section("casa")
    assert "Veicoli" not in casa_html


def test_missing_field_is_null_and_done_history(casa):
    import vehicles
    logic, server = casa
    vehicles.import_vehicles(
        {
            "done": [
                {
                    "external_id": "fatto-prova",
                    "vehicle_id": "veicolo-prova",
                    "date": "2026-10-01",
                    "odometer_km": None,
                    "title": "Intervento passato",
                    "shop": None,
                    "total_thb": None,
                    "items": ["Filtro", "Olio"],
                }
            ]
        }
    )
    detail = vehicles.get_vehicle("veicolo-prova")
    job = next(item for item in detail["done"] if item["external_id"] == "fatto-prova")
    assert job["shop"] is None
    assert job["items"] == ["Filtro", "Olio"]
    html = server.page_vehicle(detail)
    assert "Filtro" in html
    assert "Olio" in html
    assert "fattura" not in html.lower()


def _form(server, path, ip, fields):
    from urllib.parse import urlencode

    raw = urlencode(fields).encode()
    handler = server.Handler.__new__(server.Handler)
    handler.client_address = (ip, 40000)
    handler.headers = Headers({"Content-Length": str(len(raw))})
    handler.rfile = BytesIO(raw)
    handler.wfile = BytesIO()
    handler.path = path
    handler.command = "POST"
    handler.requestline = f"POST {path} HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    handler.close_connection = True
    handler.do_POST()
    text = handler.wfile.getvalue().decode()
    status = int(text.split(" ", 2)[1])
    body = text.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in text else ""
    return status, body


def test_odometer_field_and_lower_reading(casa):
    import vehicles
    logic, server = casa
    today = logic.today_bkk()
    vehicles.import_vehicles({
        "vehicles": [
            _vehicle(external_id="km-prova", name="Mezzo prova", odometer_km=None, odometer_as_of=None),
            _vehicle(external_id="bici-prova", name="Bici prova", type="ebike", odometer_km=None, odometer_as_of=None),
        ],
        "open": [{
            "external_id": "soglia-prova",
            "vehicle_id": "km-prova",
            "title": "Controllo prova",
            "priority": "media",
            "due_date": "2027-12-01",
            "due_km": 12000,
            "note": None,
            "repeat_months": None,
            "repeat_km": None,
        }],
    })
    try:
        blank = server.page_vehicle(vehicles.get_vehicle("km-prova"))
        assert "Km non registrati" in blank
        assert "Salva km" in blank
        assert "Salva km" not in server.page_section("garage")
        bike = server.page_vehicle(vehicles.get_vehicle("bici-prova"))
        assert "Salva km" not in bike
        assert "Km non registrati" not in bike
        assert vehicles.parse_km_input("94.983") == (94983, None)
        assert vehicles.parse_km_input("94,983")[1] == "Solo numeri interi."
        status, body = _form(server, "/garage/v/km-prova/km", LAN, {"odometer_km": "94,983"})
        assert status == 200
        assert "Solo numeri interi." in body
        assert vehicles.get_vehicle("km-prova")["vehicle"]["odometer_km"] is None
        status, _ = _form(server, "/garage/v/km-prova/km", LAN, {"odometer_km": "10.000"})
        assert status == 303
        saved = vehicles.get_vehicle("km-prova")["vehicle"]
        assert saved["odometer_km"] == 10000
        assert saved["odometer_as_of"] == today.isoformat()
        assert "10.000 km" in server.page_vehicle(vehicles.get_vehicle("km-prova"))
        before = saved["odometer_as_of"]
        status, payload, _ = call(
            server, "POST", "/api/vehicles/km-prova/odometer", LAN,
            {"odometer_km": 10000, "logged_at": "2026-11-02"},
        )
        assert status == 200
        assert payload["odometer_km"] == 10000
        assert payload["odometer_as_of"] == "2026-11-02"
        assert payload["odometer_as_of"] != before or before != "2026-11-02"
        status, payload, _ = call(
            server, "POST", "/api/vehicles/km-prova/odometer", LAN, {"odometer_km": 9000},
        )
        assert status == 400
        assert payload["error"] == "confirm_lower"
        assert vehicles.get_vehicle("km-prova")["vehicle"]["odometer_km"] == 10000
        status, body = _form(server, "/garage/v/km-prova/km", LAN, {"odometer_km": "9.000"})
        assert status == 200
        assert "È meno del precedente. Salvare lo stesso?" in body
        assert 'name="confirm_lower"' in body
        assert vehicles.get_vehicle("km-prova")["vehicle"]["odometer_km"] == 10000
        status, _ = _form(
            server, "/garage/v/km-prova/km", LAN,
            {"odometer_km": "9.000", "confirm_lower": "1"},
        )
        assert status == 303
        assert vehicles.get_vehicle("km-prova")["vehicle"]["odometer_km"] == 9000
        status, _ = _form(server, "/garage/v/km-prova/km", LAN, {"odometer_km": "11.600"})
        assert status == 303
        detail = vehicles.get_vehicle("km-prova")
        job = detail["open"][0]
        assert job["due_date"] == "2027-12-01"
        assert job["due_km"] == 12000
        assert job["color"] == "red"
        assert "il primo dei due" in job["due_label"]
        status, payload, _ = call(
            server, "POST", "/api/vehicles/bici-prova/odometer", LAN, {"odometer_km": 10},
        )
        assert status == 400
        assert payload["error"] == "type"
        assert vehicles.get_vehicle("bici-prova")["vehicle"]["odometer_km"] is None
        status, _, _ = call(
            server, "POST", "/api/vehicles/km-prova/odometer", OUTSIDE, {"odometer_km": 12000},
        )
        assert status == 401
        status, payload, _ = call(
            server, "POST", "/api/vehicles/manca/odometer", LAN, {"odometer_km": 10},
        )
        assert status == 404
        status, payload, _ = call(
            server, "POST", "/api/vehicles/km-prova/odometer", LAN, {"odometer_km": 0},
        )
        assert status == 400
        assert payload["error"] == "odometer_km"
    finally:
        vehicles.delete_vehicle("km-prova")
        vehicles.delete_vehicle("bici-prova")


def test_cleanup_removes_prova_data(casa):
    import vehicles
    logic, _server = casa
    assert vehicles.delete_vehicle("veicolo-prova")
    assert vehicles.get_vehicle("veicolo-prova") is None
    assert vehicles.list_vehicles() == []
    # scadenza di prova della lista garage: va via dal db di test, non e un veicolo
    if logic.get_item("bollo-prova"):
        # leave list-item cleanup to the temp database being discarded
        pass
