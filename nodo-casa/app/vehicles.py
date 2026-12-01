"""Schede veicolo in Garage. I dati arrivano dall'import, non dal codice."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import uuid4

import logic

VEHICLE_TYPES = ("car", "moto", "scooter", "ebike")
PRIORITIES = ("alta", "media", "bassa")
WARRANTY_STATUSES = ("active", "archived")
PRIORITY_ORDER = {"alta": 0, "media": 1, "bassa": 2}
COLOR_ORDER = {"red": 0, "amber": 1, "green": 2}

Invalid = logic.Invalid


def ensure_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS vehicles (
          id TEXT PRIMARY KEY,
          external_id TEXT UNIQUE NOT NULL,
          name TEXT NOT NULL,
          plate TEXT,
          type TEXT,
          odometer_km INTEGER,
          odometer_as_of TEXT,
          tax_due TEXT,
          note TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS vehicle_jobs (
          id TEXT PRIMARY KEY,
          external_id TEXT UNIQUE NOT NULL,
          vehicle_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          title TEXT NOT NULL,
          priority TEXT,
          due_date TEXT,
          due_km INTEGER,
          note TEXT,
          repeat_months INTEGER,
          repeat_km INTEGER,
          done_date TEXT,
          odometer_km INTEGER,
          shop TEXT,
          total_thb TEXT,
          items TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS vehicle_warranties (
          id TEXT PRIMARY KEY,
          external_id TEXT UNIQUE NOT NULL,
          vehicle_id TEXT NOT NULL,
          title TEXT NOT NULL,
          end_date TEXT,
          end_km INTEGER,
          status TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS vehicle_jobs_vehicle ON vehicle_jobs(vehicle_id, kind);
        CREATE INDEX IF NOT EXISTS vehicle_warranties_vehicle ON vehicle_warranties(vehicle_id);
        """
    )


class LowerOdometer(Invalid):
    def __init__(self) -> None:
        super().__init__("confirm_lower")


def parse_km_input(raw: str | None) -> tuple[int | None, str | None]:
    """Read a phone field. Dots are thousands marks. A comma is not a decimal."""
    text = (raw or "").strip()
    if not text:
        return None, "odometer_km"
    if "," in text:
        return None, "Solo numeri interi."
    compact = text.replace(".", "")
    if not compact.isdigit():
        return None, "Solo numeri interi."
    number = int(compact)
    if number <= 0:
        return None, "odometer_km"
    return number, None


def format_km(value) -> str:
    if value is None or value == "":
        return ""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return ""
    sign = "-" if number < 0 else ""
    digits = str(abs(number))
    groups = []
    while digits:
        groups.append(digits[-3:])
        digits = digits[:-3]
    return f"{sign}{'.'.join(reversed(groups))} km"


def display_plate(plate: str | None) -> str:
    text = (plate or "").strip()
    if not text:
        return ""
    if text.lower() == "no-targa":
        return "senza targa"
    return text


def _text(data: dict, key: str, *, required: bool, limit: int) -> str | None:
    if key not in data or data.get(key) in (None, ""):
        if required:
            raise Invalid(key)
        return None
    value = data.get(key)
    if not isinstance(value, str):
        raise Invalid(key)
    text = value.strip()
    if not text or len(text) > limit:
        raise Invalid(key)
    return text


def _external(data: dict, key: str = "external_id") -> str:
    value = _text(data, key, required=True, limit=200)
    return value or ""


def _date(data: dict, key: str, *, required: bool = False) -> str | None:
    if key not in data or data.get(key) in (None, ""):
        if required:
            raise Invalid(key)
        return None
    value = data.get(key)
    if not isinstance(value, str):
        raise Invalid(key)
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as exc:
        raise Invalid(key) from exc


def _int(data: dict, key: str, *, required: bool = False, minimum: int | None = 0) -> int | None:
    if key not in data or data.get(key) in (None, ""):
        if required:
            raise Invalid(key)
        return None
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise Invalid(key)
    if minimum is not None and value < minimum:
        raise Invalid(key)
    return value


def _choice(data: dict, key: str, allowed: tuple[str, ...], *, required: bool) -> str | None:
    if key not in data or data.get(key) in (None, ""):
        if required:
            raise Invalid(key)
        return None
    value = data.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise Invalid(key)
    return value


def _amount(data: dict, key: str) -> str | None:
    if key not in data or data.get(key) in (None, ""):
        return None
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise Invalid(key)
    try:
        dec = Decimal(str(value))
    except InvalidOperation as exc:
        raise Invalid(key) from exc
    if not dec.is_finite() or dec < 0:
        raise Invalid(key)
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _items(data: dict) -> list[str] | None:
    if "items" not in data or data.get("items") in (None, ""):
        return None
    value = data.get("items")
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise Invalid("items")
    return [item.strip() for item in value]


def _parse_vehicle(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise Invalid("vehicles")
    return {
        "external_id": _external(raw),
        "name": _text(raw, "name", required=True, limit=200),
        "plate": _text(raw, "plate", required=False, limit=40),
        "type": _choice(raw, "type", VEHICLE_TYPES, required=True),
        "odometer_km": _int(raw, "odometer_km"),
        "odometer_as_of": _date(raw, "odometer_as_of"),
        "tax_due": _date(raw, "tax_due"),
        "note": _text(raw, "note", required=False, limit=2000),
    }


def _parse_open(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise Invalid("open")
    return {
        "external_id": _external(raw),
        "vehicle_id": _external(raw, "vehicle_id"),
        "title": _text(raw, "title", required=True, limit=200),
        "priority": _choice(raw, "priority", PRIORITIES, required=True),
        "due_date": _date(raw, "due_date"),
        "due_km": _int(raw, "due_km"),
        "note": _text(raw, "note", required=False, limit=2000),
        "repeat_months": _int(raw, "repeat_months", minimum=1),
        "repeat_km": _int(raw, "repeat_km", minimum=1),
    }


def _parse_done(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise Invalid("done")
    return {
        "external_id": _external(raw),
        "vehicle_id": _external(raw, "vehicle_id"),
        "date": _date(raw, "date", required=True),
        "odometer_km": _int(raw, "odometer_km"),
        "title": _text(raw, "title", required=True, limit=200),
        "shop": _text(raw, "shop", required=False, limit=200),
        "total_thb": _amount(raw, "total_thb"),
        "items": _items(raw),
    }


def _parse_warranty(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise Invalid("warranties")
    return {
        "external_id": _external(raw),
        "vehicle_id": _external(raw, "vehicle_id"),
        "title": _text(raw, "title", required=True, limit=200),
        "end_date": _date(raw, "end_date"),
        "end_km": _int(raw, "end_km"),
        "status": _choice(raw, "status", WARRANTY_STATUSES, required=False) or "active",
    }


def _row(conn, table: str, external_id: str):
    return conn.execute(f"SELECT id FROM {table} WHERE external_id = ?", (external_id,)).fetchone()


def _upsert(conn, table: str, external_id: str, columns: dict, stamp: str) -> str:
    found = _row(conn, table, external_id)
    keys = list(columns)
    if found:
        assignments = ", ".join(f"{key} = ?" for key in keys)
        conn.execute(
            f"UPDATE {table} SET {assignments}, updated_at = ? WHERE id = ?",
            [columns[key] for key in keys] + [stamp, found["id"]],
        )
        return found["id"]
    item_id = str(uuid4())
    names = ["id", "external_id", *keys, "created_at", "updated_at"]
    placeholders = ", ".join("?" for _ in names)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(names)}) VALUES ({placeholders})",
        [item_id, external_id, *[columns[key] for key in keys], stamp, stamp],
    )
    return item_id


def import_vehicles(body: dict) -> dict:
    if not isinstance(body, dict):
        raise Invalid("vehicles")
    present = [key for key in ("vehicles", "open", "done", "warranties") if key in body]
    if not present:
        raise Invalid("vehicles")
    raw_vehicles = body.get("vehicles", [])
    raw_open = body.get("open", [])
    raw_done = body.get("done", [])
    raw_warranties = body.get("warranties", [])
    for key, raw in (
        ("vehicles", raw_vehicles),
        ("open", raw_open),
        ("done", raw_done),
        ("warranties", raw_warranties),
    ):
        if key in body and not isinstance(raw, list):
            raise Invalid(key)
    if "vehicles" not in body:
        raw_vehicles = []
    if "open" not in body:
        raw_open = []
    if "done" not in body:
        raw_done = []
    if "warranties" not in body:
        raw_warranties = []
    vehicles = [_parse_vehicle(item) for item in raw_vehicles]
    opens = [_parse_open(item) for item in raw_open]
    dones = [_parse_done(item) for item in raw_done]
    warranties = [_parse_warranty(item) for item in raw_warranties]
    stamp = logic.now_iso()
    created = {"vehicles": [], "open": [], "done": [], "warranties": []}
    updated = {"vehicles": [], "open": [], "done": [], "warranties": []}
    with logic._db_lock() as conn:
        known = {
            row["external_id"]
            for row in conn.execute("SELECT external_id FROM vehicles").fetchall()
        }
        for item in vehicles:
            known.add(item["external_id"])
            existed = _row(conn, "vehicles", item["external_id"])
            item_id = _upsert(
                conn,
                "vehicles",
                item["external_id"],
                {
                    "name": item["name"],
                    "plate": item["plate"],
                    "type": item["type"],
                    "odometer_km": item["odometer_km"],
                    "odometer_as_of": item["odometer_as_of"],
                    "tax_due": item["tax_due"],
                    "note": item["note"],
                },
                stamp,
            )
            (updated if existed else created)["vehicles"].append(item_id)
        for item in opens:
            if item["vehicle_id"] not in known:
                raise Invalid("vehicle_id")
            existed = _row(conn, "vehicle_jobs", item["external_id"])
            item_id = _upsert(
                conn,
                "vehicle_jobs",
                item["external_id"],
                {
                    "vehicle_id": item["vehicle_id"],
                    "kind": "open",
                    "title": item["title"],
                    "priority": item["priority"],
                    "due_date": item["due_date"],
                    "due_km": item["due_km"],
                    "note": item["note"],
                    "repeat_months": item["repeat_months"],
                    "repeat_km": item["repeat_km"],
                    "done_date": None,
                    "odometer_km": None,
                    "shop": None,
                    "total_thb": None,
                    "items": None,
                },
                stamp,
            )
            (updated if existed else created)["open"].append(item_id)
        for item in dones:
            if item["vehicle_id"] not in known:
                raise Invalid("vehicle_id")
            existed = _row(conn, "vehicle_jobs", item["external_id"])
            item_id = _upsert(
                conn,
                "vehicle_jobs",
                item["external_id"],
                {
                    "vehicle_id": item["vehicle_id"],
                    "kind": "done",
                    "title": item["title"],
                    "priority": None,
                    "due_date": None,
                    "due_km": None,
                    "note": None,
                    "repeat_months": None,
                    "repeat_km": None,
                    "done_date": item["date"],
                    "odometer_km": item["odometer_km"],
                    "shop": item["shop"],
                    "total_thb": item["total_thb"],
                    "items": json.dumps(item["items"], ensure_ascii=False) if item["items"] is not None else None,
                },
                stamp,
            )
            (updated if existed else created)["done"].append(item_id)
        for item in warranties:
            if item["vehicle_id"] not in known:
                raise Invalid("vehicle_id")
            existed = _row(conn, "vehicle_warranties", item["external_id"])
            item_id = _upsert(
                conn,
                "vehicle_warranties",
                item["external_id"],
                {
                    "vehicle_id": item["vehicle_id"],
                    "title": item["title"],
                    "end_date": item["end_date"],
                    "end_km": item["end_km"],
                    "status": item["status"],
                },
                stamp,
            )
            (updated if existed else created)["warranties"].append(item_id)
    logic.backup_database()
    return {"created": created, "updated": updated}


def _job_color(due_date: str | None, due_km: int | None, odometer_km: int | None, today: date) -> str | None:
    date_level = None
    date_metric = 10_000
    if due_date:
        delta = (date.fromisoformat(due_date) - today).days
        date_metric = delta
        if delta <= 7:
            date_level = "red"
        elif delta <= 30:
            date_level = "amber"
        else:
            date_level = "green"
    km_level = None
    km_metric = 10_000_000
    if odometer_km is not None and due_km is not None:
        remaining = due_km - odometer_km
        km_metric = remaining
        if remaining <= 500:
            km_level = "red"
        elif remaining <= 1000:
            km_level = "amber"
        else:
            km_level = "green"
    if odometer_km is None:
        km_level = None
    if not date_level and not km_level:
        return None
    if not date_level:
        return km_level
    if not km_level:
        return date_level
    if COLOR_ORDER[date_level] <= COLOR_ORDER[km_level]:
        return date_level
    return km_level


def _nearness(due_date: str | None, due_km: int | None, odometer_km: int | None, today: date) -> tuple:
    """Smaller is closer/more urgent, after colour."""
    color = _job_color(due_date, due_km, odometer_km, today)
    date_metric = 10_000
    if due_date:
        date_metric = (date.fromisoformat(due_date) - today).days
    km_metric = 10_000_000
    if odometer_km is not None and due_km is not None:
        km_metric = due_km - odometer_km
    if due_date and odometer_km is not None and due_km is not None:
        metric = min(date_metric, km_metric)
    elif due_date:
        metric = date_metric
    elif odometer_km is not None and due_km is not None:
        metric = km_metric
    else:
        metric = 10_000
    return (COLOR_ORDER.get(color, 9), metric)


def _vehicle_from_row(row) -> dict:
    return {
        "id": row["id"],
        "external_id": row["external_id"],
        "name": row["name"],
        "plate": row["plate"],
        "plate_label": display_plate(row["plate"]),
        "type": row["type"],
        "odometer_km": row["odometer_km"],
        "odometer_as_of": row["odometer_as_of"],
        "odometer_label": logic.short_date(row["odometer_as_of"]) if row["odometer_as_of"] else "",
        "km_label": format_km(row["odometer_km"]),
        "tax_due": row["tax_due"],
        "tax_label": logic.short_date(row["tax_due"]) if row["tax_due"] else "",
        "note": row["note"],
    }


def _open_from_row(row, odometer_km: int | None, today: date) -> dict:
    due_date = row["due_date"]
    due_km = row["due_km"]
    bits = []
    if due_date:
        bits.append(logic.short_date(due_date))
    if due_km is not None:
        bits.append(format_km(due_km))
    if due_date and due_km is not None:
        bits.append("il primo dei due")
    return {
        "id": row["id"],
        "external_id": row["external_id"],
        "vehicle_id": row["vehicle_id"],
        "title": row["title"],
        "priority": row["priority"],
        "due_date": due_date,
        "due_km": due_km,
        "note": row["note"],
        "repeat_months": row["repeat_months"],
        "repeat_km": row["repeat_km"],
        "color": _job_color(due_date, due_km, odometer_km, today),
        "due_label": " · ".join(bits),
    }


def _done_from_row(row) -> dict:
    items = []
    if row["items"]:
        try:
            parsed = json.loads(row["items"])
            if isinstance(parsed, list):
                items = [str(item) for item in parsed]
        except json.JSONDecodeError:
            items = []
    return {
        "id": row["id"],
        "external_id": row["external_id"],
        "vehicle_id": row["vehicle_id"],
        "date": row["done_date"],
        "date_label": logic.short_date(row["done_date"]) if row["done_date"] else "",
        "odometer_km": row["odometer_km"],
        "km_label": format_km(row["odometer_km"]),
        "title": row["title"],
        "shop": row["shop"],
        "total_thb": row["total_thb"],
        "total_label": logic.format_baht(row["total_thb"]) if row["total_thb"] not in (None, "") else "",
        "items": items,
    }


def _warranty_from_row(row) -> dict:
    bits = []
    if row["end_date"]:
        bits.append("fino al " + logic.short_date(row["end_date"]))
    if row["end_km"] is not None:
        bits.append("fino a " + format_km(row["end_km"]))
    return {
        "id": row["id"],
        "external_id": row["external_id"],
        "vehicle_id": row["vehicle_id"],
        "title": row["title"],
        "end_date": row["end_date"],
        "end_km": row["end_km"],
        "status": row["status"],
        "until_label": " · ".join(bits),
    }


def set_odometer(external_id: str, body: dict) -> dict | None:
    """Store a new reading. A lower value is kept only when confirm_lower is true."""
    if not isinstance(body, dict):
        raise Invalid("odometer_km")
    with logic._db_lock() as conn:
        row = conn.execute(
            "SELECT * FROM vehicles WHERE external_id = ?",
            (external_id,),
        ).fetchone()
        if row is None:
            return None
        if row["type"] == "ebike":
            raise Invalid("type")
        value = _int(body, "odometer_km", required=True, minimum=1)
        if value is None:
            raise Invalid("odometer_km")
        if "logged_at" in body and body.get("logged_at") not in (None, ""):
            logged = _date(body, "logged_at", required=True)
        else:
            logged = logic.today_bkk().isoformat()
        current = row["odometer_km"]
        if current is not None and value < int(current) and body.get("confirm_lower") is not True:
            raise LowerOdometer()
        conn.execute(
            "UPDATE vehicles SET odometer_km = ?, odometer_as_of = ?, updated_at = ? WHERE id = ?",
            (value, logged, logic.now_iso(), row["id"]),
        )
    found = get_vehicle(external_id)
    return None if found is None else found["vehicle"]


def list_vehicles() -> list[dict]:
    today = logic.today_bkk()
    with logic._db_lock() as conn:
        rows = conn.execute("SELECT * FROM vehicles ORDER BY name, external_id").fetchall()
        result = []
        for row in rows:
            vehicle = _vehicle_from_row(row)
            jobs = conn.execute(
                "SELECT * FROM vehicle_jobs WHERE vehicle_id = ? AND kind = 'open'",
                (row["external_id"],),
            ).fetchall()
            vehicle["open_count"] = len(jobs)
            vehicle["open"] = [
                _open_from_row(job, row["odometer_km"], today) for job in jobs
            ]
            result.append(vehicle)
        return result


def get_vehicle(external_id: str) -> dict | None:
    today = logic.today_bkk()
    with logic._db_lock() as conn:
        row = conn.execute("SELECT * FROM vehicles WHERE external_id = ?", (external_id,)).fetchone()
        if row is None:
            return None
        vehicle = _vehicle_from_row(row)
        opens = [
            _open_from_row(job, row["odometer_km"], today)
            for job in conn.execute(
                "SELECT * FROM vehicle_jobs WHERE vehicle_id = ? AND kind = 'open'",
                (external_id,),
            ).fetchall()
        ]
        opens.sort(
            key=lambda job: (
                PRIORITY_ORDER.get(job["priority"] or "", 9),
                *_nearness(job["due_date"], job["due_km"], row["odometer_km"], today),
                job["title"],
            )
        )
        dones = [
            _done_from_row(job)
            for job in conn.execute(
                """
                SELECT * FROM vehicle_jobs
                WHERE vehicle_id = ? AND kind = 'done'
                ORDER BY done_date DESC, updated_at DESC
                """,
                (external_id,),
            ).fetchall()
        ]
        warranties = [
            _warranty_from_row(item)
            for item in conn.execute(
                """
                SELECT * FROM vehicle_warranties
                WHERE vehicle_id = ? AND status = 'active'
                ORDER BY title
                """,
                (external_id,),
            ).fetchall()
        ]
        return {"vehicle": vehicle, "open": opens, "done": dones, "warranties": warranties}


def get_open_job(vehicle_id: str, job_external_id: str) -> dict | None:
    detail = get_vehicle(vehicle_id)
    if detail is None:
        return None
    for job in detail["open"]:
        if job["external_id"] == job_external_id:
            return {"vehicle": detail["vehicle"], "job": job}
    return None


def mark_job_done(vehicle_id: str, job_external_id: str) -> dict | None:
    today = logic.today_bkk()
    stamp = logic.now_iso()
    with logic._db_lock() as conn:
        vehicle = conn.execute(
            "SELECT * FROM vehicles WHERE external_id = ?", (vehicle_id,)
        ).fetchone()
        job = conn.execute(
            "SELECT * FROM vehicle_jobs WHERE external_id = ? AND vehicle_id = ? AND kind = 'open'",
            (job_external_id, vehicle_id),
        ).fetchone()
        if vehicle is None or job is None:
            return None
        conn.execute(
            """
            UPDATE vehicle_jobs
            SET kind = 'done',
                done_date = ?,
                odometer_km = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (today.isoformat(), vehicle["odometer_km"], stamp, job["id"]),
        )
        if job["repeat_months"] or job["repeat_km"]:
            next_date = None
            if job["repeat_months"]:
                next_date = logic.add_months(today, int(job["repeat_months"])).isoformat()
            next_km = None
            if job["repeat_km"] and vehicle["odometer_km"] is not None:
                next_km = int(vehicle["odometer_km"]) + int(job["repeat_km"])
            conn.execute(
                """
                INSERT INTO vehicle_jobs (
                  id, external_id, vehicle_id, kind, title, priority, due_date, due_km,
                  note, repeat_months, repeat_km, done_date, odometer_km, shop, total_thb,
                  items, created_at, updated_at
                ) VALUES (?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, ?, ?)
                """,
                (
                    str(uuid4()),
                    str(uuid4()),
                    vehicle_id,
                    job["title"],
                    job["priority"],
                    next_date,
                    next_km,
                    job["note"],
                    job["repeat_months"],
                    job["repeat_km"],
                    stamp,
                    stamp,
                ),
            )
    logic.backup_database()
    return get_vehicle(vehicle_id)


def delete_vehicle(external_id: str) -> bool:
    """Only for tests: remove a vehicle and its jobs and warranties."""
    with logic._db_lock() as conn:
        row = conn.execute("SELECT id FROM vehicles WHERE external_id = ?", (external_id,)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM vehicle_jobs WHERE vehicle_id = ?", (external_id,))
        conn.execute("DELETE FROM vehicle_warranties WHERE vehicle_id = ?", (external_id,))
        conn.execute("DELETE FROM vehicles WHERE external_id = ?", (external_id,))
        return True
