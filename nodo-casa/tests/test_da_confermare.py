"""Voci aperte senza data e senza km: blocco chiuso «Da confermare». Dati di prova cancellati alla fine."""

from __future__ import annotations

from conftest import APP  # noqa: F401


def _open(external_id, vehicle_id, title, priority="media", due_date=None, due_km=None, note=None):
    return {
        "external_id": external_id,
        "vehicle_id": vehicle_id,
        "title": title,
        "priority": priority,
        "due_date": due_date,
        "due_km": due_km,
        "note": note,
        "repeat_months": None,
        "repeat_km": None,
    }


def _vehicle(external_id, name):
    return {
        "external_id": external_id,
        "name": name,
        "plate": "no-targa",
        "type": "car",
        "odometer_km": 10000,
        "odometer_as_of": "2026-11-01",
        "tax_due": None,
        "note": None,
    }


def _between(html, start, end):
    a = html.index(start)
    b = html.index(end, a)
    return html[a:b]


def test_undated_open_jobs_move_to_closed_block(casa):
    import vehicles
    logic, server = casa
    vehicles.import_vehicles({
        "vehicles": [_vehicle("misto-prova", "Mezzo misto prova")],
        "open": [
            _open("scad-data-prova", "misto-prova", "Con data prova", "bassa", due_date="2027-03-01"),
            _open("scad-km-prova", "misto-prova", "Con km prova", "media", due_km=15000),
            _open("conf-alta-prova", "misto-prova", "Da vedere alta prova", "alta", note="Nota alta di prova."),
            _open("conf-bassa-prova", "misto-prova", "Da vedere bassa prova", "bassa"),
        ],
    })
    try:
        detail = vehicles.get_vehicle("misto-prova")
        page = server.page_vehicle(detail)
        assert "<h2 class=\"strip\">Consigliato</h2>" in page
        consigliato = _between(page, "Consigliato</h2>", "Da confermare")
        assert "Con data prova" in consigliato
        assert "Con km prova" in consigliato
        assert "Da vedere alta prova" not in consigliato
        assert '<details class="paid-block">' in page
        assert "<details open" not in page
        assert "Da confermare · 2</summary>" in page
        assert page.index("Consigliato") < page.index("Da confermare") < page.index("Storia</h2>")
        confirm = _between(page, "<details class=\"paid-block\">", "</details>")
        for text in ("Da vedere alta prova", "Nota alta di prova.", "Da vedere bassa prova", "alta", "bassa"):
            assert text in confirm
        assert confirm.count("Segna fatto") == 2
        assert "/jobs/conf-alta-prova/conferma" in confirm
        # priority stored is unchanged
        saved = {job["external_id"]: job["priority"] for job in detail["open"]}
        assert saved["conf-alta-prova"] == "alta"
        assert saved["conf-bassa-prova"] == "bassa"
        garage = server.page_section("garage")
        assert "2 consigliate" in garage
        assert "4 consigliate" not in garage
    finally:
        vehicles.delete_vehicle("misto-prova")


def test_only_undated_hides_consigliato_and_count(casa):
    import vehicles
    logic, server = casa
    vehicles.import_vehicles({
        "vehicles": [_vehicle("solo-conf-prova", "Solo conferma prova")],
        "open": [
            _open("solo-conf-1", "solo-conf-prova", "Prima da confermare prova", "alta"),
            _open("solo-conf-2", "solo-conf-prova", "Seconda da confermare prova"),
        ],
    })
    try:
        page = server.page_vehicle(vehicles.get_vehicle("solo-conf-prova"))
        assert "Consigliato" not in page
        assert "Niente in sospeso" not in page
        assert "Da confermare · 2</summary>" in page
        assert "<details open" not in page
        garage = server.page_section("garage")
        assert "consigliat" not in garage
        assert "Solo conferma prova" in garage
    finally:
        vehicles.delete_vehicle("solo-conf-prova")


def test_no_open_jobs_shows_neither_block(casa):
    import vehicles
    logic, server = casa
    vehicles.import_vehicles({"vehicles": [_vehicle("vuoto-prova", "Vuoto prova")]})
    try:
        page = server.page_vehicle(vehicles.get_vehicle("vuoto-prova"))
        assert "Consigliato" not in page
        assert "Da confermare" not in page
        assert "Storia" in page
        garage = server.page_section("garage")
        assert "consigliat" not in garage
    finally:
        vehicles.delete_vehicle("vuoto-prova")


def test_segna_fatto_in_confirm_block_marks_done_without_date(casa):
    import vehicles
    logic, server = casa
    vehicles.import_vehicles({
        "vehicles": [_vehicle("fatto-prova", "Fatto prova")],
        "open": [_open("fatto-conf-prova", "fatto-prova", "Lavoro da confermare prova", "alta")],
    })
    try:
        html = server.page_vehicle_confirm(
            vehicles.get_vehicle("fatto-prova"),
            vehicles.get_open_job("fatto-prova", "fatto-conf-prova")["job"],
        )
        assert "Segnare come fatto?" in html
        result = vehicles.mark_job_done("fatto-prova", "fatto-conf-prova")
        assert result["open"] == []
        done = result["done"][0]
        assert done["external_id"] == "fatto-conf-prova"
        assert done["date"] == logic.today_bkk().isoformat()
        page = server.page_vehicle(result)
        assert "Da confermare" not in page
        assert "Lavoro da confermare prova" in page
    finally:
        vehicles.delete_vehicle("fatto-prova")


def test_single_due_job_says_one_consigliata(casa):
    import vehicles
    logic, server = casa
    vehicles.import_vehicles({
        "vehicles": [_vehicle("una-prova", "Una prova")],
        "open": [
            _open("una-scad-prova", "una-prova", "Una scadenza prova", due_km=20000),
            _open("una-conf-prova", "una-prova", "Una da confermare prova"),
        ],
    })
    try:
        garage = server.page_section("garage")
        assert "1 consigliata" in garage
        assert "2 consigliate" not in garage
    finally:
        vehicles.delete_vehicle("una-prova")
