"""Interfaccia italiana e API di Casa Viale. Il token non viene mai scritto nei log."""

from __future__ import annotations

import ipaddress
import json
import os
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import logic
import vehicles

PORT = 8795
STATIC = Path(__file__).resolve().parent / "static"
_UMBREL_DOCKER = (
    ipaddress.ip_network("10.21.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
)


def peer_on_umbrel_docker(ip: str) -> bool:
    """True only for the socket peer, never for a forwarded header."""
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0].strip("[]"))
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return any(addr in net for net in _UMBREL_DOCKER)

_STROKE = 'fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"'
ICONS = {
    "casa": (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        f'<path {_STROKE} d="M4 10.5 12 4l8 6.5V20a1 1 0 0 1-1 1h-5.2v-6.2H10.2V21H5a1 1 0 0 1-1-1z"/>'
        "</svg>"
    ),
    "garage": (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        f'<path {_STROKE} d="M14.7 6.3a4.2 4.2 0 0 0-5.8 5.6L4 17l3 3 5.1-5.1a4.2 4.2 0 0 0 5.6-5.6L15.2 11l-2.2-2.2z"/>'
        "</svg>"
    ),
    "documenti": (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        f'<rect {_STROKE} x="5" y="3.5" width="14" height="17" rx="2"/>'
        f'<path {_STROKE} d="M8.5 8.5h7M8.5 12h7M8.5 15.5h4.5"/>'
        "</svg>"
    ),
    "immigrazione": (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        f'<circle {_STROKE} cx="12" cy="8.5" r="4.6"/>'
        f'<circle {_STROKE} cx="12" cy="8.5" r="1.7"/>'
        f'<path {_STROKE} d="M8 15.2h8M9.2 15.2v3.1M14.8 15.2v3.1M8.4 18.3h7.2"/>'
        "</svg>"
    ),
    "carte": (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        f'<rect {_STROKE} x="3" y="6" width="18" height="12" rx="2"/>'
        f'<path {_STROKE} d="M3 10h18"/>'
        "</svg>"
    ),
    "spese": (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        f'<path {_STROKE} d="M7 3.5h10v17l-1.7-1.1L13.6 20.5 12 19.4 10.4 20.5 8.7 19.4 7 20.5z"/>'
        f'<path {_STROKE} d="M9.2 8h5.6M9.2 11.5h5.6M9.2 15h3.4"/>'
        "</svg>"
    ),
}
CHART_COLORS = {
    "bollette": "#1e6b45",
    "condominio": "#1d4e89",
    "abbonamenti": "#6b3fa0",
    "garage": "#0e6b6b",
    "documenti": "#8a5a12",
    "altro": "#5c5346",
    "carte": "#7a2e0e",
}


def esc(value) -> str:
    text = "" if value is None else str(value)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _nav_badge(count: int) -> str:
    label = logic.badge_label(count)
    if not label:
        return ""
    return f'<span class="nav-badge">{esc(label)}</span>'


def layout(heading: str, body: str, active: str) -> str:
    badges = logic.nav_badge_counts()
    links = []
    for sid, name in logic.NAV:
        current = ' aria-current="page"' if sid == active else ""
        count = 0 if sid == "spese" else int(badges.get(sid, 0) or 0)
        badge = _nav_badge(count)
        aria = ""
        if count > 0:
            word = "urgente" if count == 1 else "urgenti"
            aria = f' aria-label="{esc(name)}, {count} {word}"'
        links.append(
            f'<a href="/{sid}"{current}{aria}>'
            f'<span class="nav-icon">{ICONS[sid]}{badge}</span>'
            f"<span>{esc(name)}</span></a>"
        )
    wrap_class = "wrap wrap-spese" if active == "spese" else "wrap"
    body_class = ' class="spese-body"' if active == "spese" else ""
    return f"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="format-detection" content="telephone=no">
<title>{esc(heading)}</title>
<link rel="stylesheet" href="/static/style.css">
</head>
<body{body_class}>
<div class="{wrap_class}">
<header><a href="/">Casa Viale</a></header>
{body}
</div>
<nav>{''.join(links)}</nav>
</body>
</html>
"""


def pill(text: str, color: str = "") -> str:
    kind = f" {color}" if color in ("red", "amber", "green") else ""
    return f'<span class="pill{kind}">{esc(text)}</span>'


def tile_head(sid: str, name: str) -> str:
    return (
        f'<span class="tile-top"><span class="mark">{ICONS[sid]}</span>'
        f"<h2>{esc(name)}</h2></span>"
    )


def count_pill(red: int) -> str:
    if red > 0:
        return pill(f"{red} in rosso", "red")
    return pill(f"{red} in rosso")


def _rincaro_badge(view: dict) -> str:
    alert = view.get("rincaro") or {}
    if not alert:
        return ""
    return f'<span class="badge rincaro">{esc(alert.get("badge") or "")}</span>'


def donut_svg(slices: list[dict]) -> str:
    if not slices:
        return ""
    radius = 54
    circ = 2 * 3.14159265 * radius
    offset = 0.0
    total = sum(float(item["amount_thb"]) for item in slices) or 1
    circles = []
    for item in slices:
        length = float(item["amount_thb"]) / total * circ
        color = CHART_COLORS.get(item["id"], "#1e6b45")
        circles.append(
            f'<circle cx="72" cy="72" r="{radius}" fill="none" stroke="{color}" stroke-width="24" '
            f'stroke-dasharray="{length:.2f} {circ - length:.2f}" stroke-dashoffset="{-offset:.2f}" '
            'transform="rotate(-90 72 72)"/>'
        )
        offset += length
    return f'<svg class="donut" viewBox="0 0 144 144" role="img">{"".join(circles)}</svg>'


def bar_rows(slices: list[dict]) -> str:
    if not slices:
        return ""
    peak = max(float(item["amount_thb"]) for item in slices) or 1
    rows = []
    for item in slices:
        width = max(4, float(item["amount_thb"]) / peak * 100)
        color = CHART_COLORS.get(item["id"], "#1e6b45")
        rows.append(
            '<div class="bar-row envelope">'
            f'<span class="envelope-tab" style="background:{color}"></span>'
            f'<span class="cat-name">{esc(item["label"])}</span>'
            f'<strong class="cat-meta">{esc(logic.format_baht(item["amount_thb"]))}</strong>'
            f'<span class="bar"><span style="width:{width:.1f}%;background:{color}"></span></span>'
            "</div>"
        )
    return f'<div class="envelope-stack">{"".join(rows)}</div>'


def page_home(periodo: str = "mese", with_cards: bool = False) -> str:
    data = logic.home()
    parts = []
    for alert in data.get("rincari") or []:
        parts.append(f'<p class="banner rincaro">{esc(alert["text"])}</p>')
    if data["empty"]:
        parts.append(
            '<div class="empty-hero">'
            f'<span class="mark">{ICONS["casa"]}</span>'
            '<p class="empty">Ancora vuoto.</p>'
            "</div>"
        )
    for section in data["sections"]:
        if section["empty"]:
            note = "" if data["empty"] else "<p>Ancora vuoto.</p>"
            inner = tile_head(section["id"], section["name"]) + note
        elif section["next"]:
            nxt = section["next"]
            inner = (
                tile_head(section["id"], section["name"])
                + f'<p class="date">{esc(nxt["due_label"])}</p>'
                + f'<p class="pills">{pill(nxt["distance"], nxt["color"] or "")}{count_pill(section["red"])}</p>'
            )
        else:
            word = section["done_word"] if section["all_done"] else "Da fare"
            tone = "green" if section["all_done"] else ""
            inner = (
                tile_head(section["id"], section["name"])
                + f'<p class="pills">{pill(word, tone)}{count_pill(section["red"])}</p>'
            )
        parts.append(f'<a class="tile" href="/{section["id"]}">{inner}</a>')
    watch = data.get("watch") or []
    if watch:
        parts.append('<h2 class="strip">Entro 90 giorni</h2>')
        for row in watch:
            when = " · ".join(bit for bit in (row["due_label"], row["distance"]) if bit)
            parts.append(
                f'<a class="row" href="/voce/{esc(row["id"])}">'
                f'<span class="mark">{ICONS[row["section"]]}</span>'
                f'<span class="row-copy"><strong>{esc(row["label"])}</strong>'
                f'<span class="sub">{esc(row["section_name"])}</span>'
                f"{pill(when, row['color'] or '')}</span></a>"
            )
    if not data["empty"]:
        parts.append('<h2 class="strip">Prossimi 30 giorni</h2>')
        if not data["upcoming"]:
            parts.append('<p class="quiet">Ancora vuoto.</p>')
        for row in data["upcoming"]:
            date_bit = row["due_label"]
            if row.get("amount_label"):
                date_bit = f"{date_bit} · {row['amount_label']}"
            when = " · ".join(bit for bit in (date_bit, row["distance"]) if bit)
            parts.append(
                f'<a class="row" href="/voce/{esc(row["id"])}">'
                f'<span class="mark">{ICONS[row["section"]]}</span>'
                f'<span class="row-copy"><strong>{esc(row["label"])}</strong>'
                f'<span class="sub">{esc(row["section_name"])}</span>'
                f"{pill(when, row['color'] or '')}</span></a>"
            )
    parts.append('<a class="settings" href="/impostazioni">Impostazioni</a>')
    return layout("Casa Viale", "\n".join(parts), "")


_HTTPS = re.compile(r"https://[^\s<>\"']+")


def first_https(text: str) -> str:
    if not text:
        return ""
    match = _HTTPS.search(text)
    if not match:
        return ""
    return match.group(0).rstrip(".,;:!?)]}")


def note_remainder(text: str) -> str:
    url = first_https(text)
    if not url:
        return text.strip()
    return " ".join(text.replace(url, " ", 1).split())


def _note_raw(payload: dict) -> str:
    return payload.get("note") or payload.get("notes") or ""


def _secondary(view: dict) -> str:
    payload = view["payload"]
    section = view["section"]
    if section == "garage":
        tipo = payload.get("tipo")
        if not tipo:
            return ""
        return logic.GARAGE_TIPI.get(tipo, tipo)
    if section == "documenti":
        return payload.get("persona") or payload.get("person") or ""
    return ""


def _job_is_due(job: dict) -> bool:
    """Open advice is a deadline only when it has a date or a kilometre."""
    return bool(job.get("due_date")) or job.get("due_km") is not None


def _open_job_html(vehicle_id: str, job: dict) -> str:
    status = pill(job["priority"] or "", job["color"] or "")
    due = f'<span class="sub">{esc(job["due_label"])}</span>' if job["due_label"] else ""
    note = f'<span class="sub">{esc(job["note"])}</span>' if job["note"] else ""
    href = (
        f'/garage/v/{esc(vehicle_id)}/jobs/'
        f'{esc(job["external_id"])}/conferma'
    )
    return (
        '<div class="row job-row">'
        f'<span class="mark">{ICONS["garage"]}</span>'
        f'<span class="row-copy"><strong>{esc(job["title"])}</strong>'
        f"{due}{note}{status}</span></div>"
        f'<a class="button" href="{href}">Segna fatto</a>'
    )


def page_vehicles_block() -> str:
    fleet = vehicles.list_vehicles()
    parts = ['<h2 class="strip">Veicoli</h2>']
    if not fleet:
        parts.append('<p class="quiet">Nessun veicolo.</p>')
        return "".join(parts)
    for item in fleet:
        bits = []
        if item["plate_label"]:
            bits.append(item["plate_label"])
        if item["km_label"]:
            bits.append(item["km_label"])
        count = sum(1 for job in item.get("open") or [] if _job_is_due(job))
        if count == 1:
            bits.append("1 consigliata")
        elif count > 1:
            bits.append(f"{count} consigliate")
        sub = " · ".join(bits)
        parts.append(
            f'<a class="row" href="/garage/v/{esc(item["external_id"])}">'
            f'<span class="mark">{ICONS["garage"]}</span>'
            f'<span class="row-copy"><strong>{esc(item["name"])}</strong>'
            f'<span class="sub">{esc(sub)}</span></span></a>'
        )
    return "".join(parts)


def _km_form(item: dict, note: str = "", value: str = "", confirm: bool = False) -> str:
    if item.get("type") not in ("car", "moto", "scooter"):
        return ""
    warning = f'<p class="quiet">{esc(note)}</p>' if note else ""
    hidden = '<input type="hidden" name="confirm_lower" value="1">' if confirm else ""
    return (
        f"{warning}"
        f'<form method="post" action="/garage/v/{esc(item["external_id"])}/km">'
        f'<label>Km<input name="odometer_km" inputmode="numeric" autocomplete="off" value="{esc(value)}"></label>'
        f"{hidden}"
        '<button type="submit">Salva km</button></form>'
    )


def page_vehicle(detail: dict, km_note: str = "", km_value: str = "", km_confirm: bool = False) -> str:
    item = detail["vehicle"]
    bits = []
    if item["plate_label"]:
        bits.append(item["plate_label"])
    if item["km_label"]:
        km = item["km_label"]
        if item["odometer_label"]:
            km += " al " + item["odometer_label"]
        bits.append(km)
    elif item.get("type") in ("car", "moto", "scooter"):
        bits.append("Km non registrati")
    if item["tax_label"]:
        bits.append("bollo " + item["tax_label"])
    head = (
        '<p><a class="back" href="/garage">Indietro</a></p>'
        '<article class="card">'
        f'<span class="tile-top"><span class="mark">{ICONS["garage"]}</span>'
        f"<h1>{esc(item['name'])}</h1></span>"
        + (f'<p class="lead">{esc(" · ".join(bits))}</p>' if bits else "")
        + _km_form(item, km_note, km_value, km_confirm)
        + "</article>"
    )
    due_jobs = [job for job in detail["open"] if _job_is_due(job)]
    confirm_jobs = [job for job in detail["open"] if not _job_is_due(job)]
    blocks = [head]
    if due_jobs:
        blocks.append('<h2 class="strip">Consigliato</h2>')
        for job in due_jobs:
            blocks.append(_open_job_html(item["external_id"], job))
    if confirm_jobs:
        inner = "".join(_open_job_html(item["external_id"], job) for job in confirm_jobs)
        blocks.append(
            '<details class="paid-block">'
            f'<summary>Da confermare · {len(confirm_jobs)}</summary>'
            f'<div class="paid-rows">{inner}</div></details>'
        )
    blocks.append('<h2 class="strip">Storia</h2>')
    if not detail["done"]:
        blocks.append('<p class="quiet">Nessun intervento.</p>')
    else:
        for job in detail["done"]:
            bits = [b for b in (job["date_label"], job["km_label"], job["shop"], job["total_label"]) if b]
            lines = "".join(f"<li>{esc(line)}</li>" for line in job["items"])
            extra = f'<ul class="history">{lines}</ul>' if lines else ""
            sub = f'<span class="sub">{esc(" · ".join(bits))}</span>' if bits else ""
            blocks.append(
                '<div class="row job-row">'
                f'<span class="mark">{ICONS["garage"]}</span>'
                f'<span class="row-copy"><strong>{esc(job["title"])}</strong>'
                f"{sub}{extra}</span></div>"
            )
    if detail["warranties"]:
        blocks.append('<h2 class="strip">Garanzie</h2>')
        for item_w in detail["warranties"]:
            sub = f'<span class="sub">{esc(item_w["until_label"])}</span>' if item_w["until_label"] else ""
            blocks.append(
                '<div class="row job-row">'
                f'<span class="mark">{ICONS["garage"]}</span>'
                f'<span class="row-copy"><strong>{esc(item_w["title"])}</strong>{sub}</span></div>'
            )
    return layout(item["name"], "".join(blocks), "garage")


def page_vehicle_confirm(detail: dict, job: dict) -> str:
    href = (
        f'/garage/v/{esc(detail["vehicle"]["external_id"])}/jobs/'
        f'{esc(job["external_id"])}/fatto'
    )
    cancel = f'/garage/v/{esc(detail["vehicle"]["external_id"])}'
    body = (
        '<article class="card">'
        f'<span class="tile-top"><span class="mark">{ICONS["garage"]}</span>'
        "<h1>Segnare come fatto?</h1></span>"
        f'<p class="lead">{esc(job["title"])}</p></article>'
        f'<form method="post" action="{href}">'
        '<button type="submit">Conferma</button></form>'
        f'<a class="button secondary" href="{cancel}">Annulla</a>'
    )
    return layout("Segnare come fatto?", body, "garage")


def page_section(section: str) -> str:
    name = logic.SECTION_NAMES[section]
    items = logic.section_items(section)
    prefix = page_vehicles_block() if section == "garage" else ""
    if not items:
        body = (
            prefix
            + '<div class="empty-hero">'
            f'<span class="mark">{ICONS[section]}</span>'
            f"<h1>{esc(name)}</h1>"
            '<p class="empty">Ancora vuoto.</p>'
            "</div>"
        )
        return layout(name, body, section)
    def row_html(view: dict, force_green: bool = False) -> str:
        extra = ""
        if section == "documenti" and view["payload"].get("numero"):
            extra = f'<span class="sub">Numero {esc(view["payload"]["numero"])}</span>'
        secondary = _secondary(view)
        date_bit = view["due_label"]
        if view.get("amount_label"):
            date_bit = f"{date_bit} · {view['amount_label']}"
        bits = [bit for bit in (date_bit, secondary) if bit]
        status = view["distance"] or view["stato_label"]
        color = "green" if force_green else (view["color"] or "")
        return (
            f'<a class="row {esc(color)}" href="/voce/{esc(view["id"])}">'
            f'<span class="mark">{ICONS[section]}</span>'
            f'<span class="row-copy"><strong>{esc(view["label"])}</strong>'
            f'{("<span class=\"sub\">" + esc(" · ".join(bits)) + "</span>") if bits else ""}'
            f"{extra}"
            f'{pill(status, color)}{_rincaro_badge(view)}</span></a>'
        )

    rows = [prefix, f"<h1>{esc(name)}</h1>"] if prefix else [f"<h1>{esc(name)}</h1>"]
    open_items = [view for view in items if not view.get("paid_this_month")]
    paid_items = [view for view in items if view.get("paid_this_month")]
    rows.extend(row_html(view) for view in open_items)
    if paid_items:
        inner = "".join(row_html(view, force_green=True) for view in paid_items)
        rows.append(
            '<details class="paid-block">'
            f"<summary>Pagati questo mese <span class=\"count\">{len(paid_items)}</span></summary>"
            f'<div class="paid-rows">{inner}</div></details>'
        )
    return layout(name, "\n".join(rows), section)


def _field_rows(view: dict) -> list[tuple[str, str]]:
    payload = view["payload"]
    section = view["section"]
    rows: list[tuple[str, str]] = []
    if section == "casa":
        rows.append(("Titolo", payload.get("titolo") or payload.get("title") or ""))
        day = payload.get("giorno", payload.get("due_day"))
        if day:
            rows.append(("Giorno del mese", str(day)))
        if payload.get("importo_thb"):
            rows.append(("Importo", f"{payload['importo_thb']} baht"))
        shown = note_remainder(_note_raw(payload))
        if shown:
            rows.append(("Note", shown))
    elif section == "garage":
        rows.append(("Veicolo", payload.get("veicolo") or payload.get("title") or ""))
        if payload.get("tipo") in logic.GARAGE_TIPI:
            rows.append(("Tipo", logic.GARAGE_TIPI[payload["tipo"]]))
        if payload.get("km") is not None:
            rows.append(("Chilometri", str(payload["km"])))
        shown = note_remainder(_note_raw(payload))
        if shown:
            rows.append(("Note", shown))
    elif section == "documenti":
        person = payload.get("persona") or payload.get("person") or ""
        if person:
            rows.append(("Persona", person))
        rows.append(("Tipo di documento", payload.get("tipo") or payload.get("title") or ""))
        if payload.get("numero"):
            rows.append(("Numero", payload["numero"]))
        shown = note_remainder(_note_raw(payload))
        if shown:
            rows.append(("Note", shown))
    else:
        kind = payload.get("tipo")
        rows.append(("Tipo", logic.VISTO_TIPI.get(kind, payload.get("title") or "")))
        if payload.get("ultimo_rapporto"):
            rows.append(("Ultimo rapporto", logic.short_date(payload["ultimo_rapporto"])))
        if payload.get("prossima"):
            rows.append(("Prossima data", logic.short_date(payload["prossima"])))
        elif payload.get("tipo") == "rapporto_90" and payload.get("ultimo_rapporto"):
            computed = date.fromisoformat(payload["ultimo_rapporto"]) + timedelta(days=90)
            rows.append(("Prossimo rapporto", logic.short_date(computed.isoformat())))
        if payload.get("scadenza_visto"):
            rows.append(("Scadenza visto", logic.short_date(payload["scadenza_visto"])))
        shown = note_remainder(_note_raw(payload))
        if shown:
            rows.append(("Note", shown))
    if view["due_label"] and section != "immigrazione":
        rows.append(("Scadenza", view["due_label"]))
    return rows


def page_item(view: dict) -> str:
    rows = "".join(f"<dt>{esc(label)}</dt><dd>{esc(value)}</dd>" for label, value in _field_rows(view))
    color = view["color"] or ""
    status = view["distance"] or view["stato_label"]
    history = ""
    if view["history"]:
        lines = []
        for entry in view["history"]:
            bit = f"{entry['kind_label']} il {entry['paid_label']}" if entry["paid_label"] else entry["kind_label"]
            if entry.get("amount_thb"):
                bit += f" · {entry['amount_thb']} baht"
            if entry.get("note"):
                bit += f" · {entry['note']}"
            lines.append(f"<li>{esc(bit)}</li>")
        history = '<h2>Storico</h2><ul class="history">' + "".join(lines) + "</ul>"
    action = ""
    pay = first_https(_note_raw(view["payload"]))
    if pay:
        action += (
            f'<a class="button" href="{esc(pay)}" target="_blank" rel="noopener noreferrer">Paga</a>'
        )
    if not view["done"]:
        word = "Segna pagato" if view["section"] == "casa" else "Segna fatto"
        action += f'<a class="button" href="/voce/{esc(view["id"])}/conferma">{word}</a>'
    body = (
        '<article class="card">'
        f'<span class="tile-top"><span class="mark">{ICONS[view["section"]]}</span>'
        f"<h1>{esc(view['label'])}</h1></span>"
        f'<p class="pills">{pill(status, color)}{_rincaro_badge(view)}</p>'
        + (f'<p class="banner rincaro">{esc(view["rincaro"]["text"])}</p>' if view.get("rincaro") else "")
        + f"<dl>{rows}</dl>"
        + f"{history}</article>{action}"
    )
    return layout(view["label"], body, view["section"])


def page_confirm(view: dict) -> str:
    if view["done"]:
        return page_item(view)
    question = "Segnare come pagato?" if view["section"] == "casa" else "Segnare come fatto?"
    body = (
        '<article class="card">'
        f'<span class="tile-top"><span class="mark">{ICONS[view["section"]]}</span>'
        f"<h1>{question}</h1></span>"
        f"<p class=\"lead\">{esc(view['label'])}</p></article>"
        f'<form method="post" action="/voce/{esc(view["id"])}/fatto">'
        f'<button type="submit">Conferma</button></form>'
        f'<a class="button secondary" href="/voce/{esc(view["id"])}">Annulla</a>'
    )
    return layout(question, body, view["section"])


def page_settings() -> str:
    text = "Token agente presente" if logic.token_present() else "Token agente assente"
    rates = logic.get_rates()
    body = (
        f'<article class="card"><h1>Impostazioni</h1><p class="lead">{text}</p>'
        '<form method="post" action="/impostazioni/cambi">'
        f'<label>Cambio dollaro in baht<input name="rate_usd" inputmode="decimal" value="{esc(rates["rate_usd"])}"></label>'
        f'<label>Cambio euro in baht<input name="rate_eur" inputmode="decimal" value="{esc(rates["rate_eur"])}"></label>'
        "<button type=\"submit\">Salva cambi</button></form>"
        '<p><a href="/schema">Schema di importazione</a></p></article>'
    )
    return layout("Impostazioni", body, "")


def page_schema() -> str:
    raw = json.dumps(logic.IMPORT_EXAMPLE, ensure_ascii=False, indent=2)
    body = f'<article class="card"><h1>Schema di importazione</h1><pre>{esc(raw)}</pre></article>'
    return layout("Schema", body, "")


def _card_lines_html(lines: list[dict]) -> str:
    rows = []
    for line in lines:
        rows.append(
            f'<p class="date">{esc(line.get("name") or "")} · {esc(line.get("display") or "")}</p>'
        )
    return "".join(rows)


def _spese_toggles(periodo: str, with_cards: bool, anno: str = "") -> str:
    carte_flag = "1" if with_cards else "0"
    card_other = "0" if with_cards else "1"
    card_label = "Senza carte" if with_cards else "Con carte"
    extra = f"&amp;anno={esc(anno)}" if periodo == "mesi" and anno else ""
    return (
        '<p class="toggle spese-toggle">'
        f'<a class="{"on" if periodo == "mese" else ""}" href="/spese?periodo=mese&amp;carte={carte_flag}">Mese scorso</a>'
        f'<a class="{"on" if periodo == "anno" else ""}" href="/spese?periodo=anno&amp;carte={carte_flag}">Quest\'anno</a>'
        f'<a class="{"on" if periodo == "mesi" else ""}" href="/spese?periodo=mesi&amp;carte={carte_flag}">Per mese</a>'
        f'<a class="toggle-side" href="/spese?periodo={esc(periodo)}&amp;carte={card_other}{extra}">{esc(card_label)}</a>'
        "</p>"
    )


MONTH_NAMES = (
    "Gennaio", "Febbraio", "Marzo", "Aprile", "Maggio", "Giugno",
    "Luglio", "Agosto", "Settembre", "Ottobre", "Novembre", "Dicembre",
)
CURRENCY_TITLES = {"THB": "Baht", "USD": "Dollari", "EUR": "Euro"}


def _money_whole(value, currency: str) -> str:
    """Whole units for scanning: ฿12.300, 1.250 USD."""
    dec = Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if currency == "THB":
        return logic.format_baht(dec)
    text = logic.format_card_amount(dec, currency).replace(",00", "")
    return text


def _month_name(key: str, year: bool = False) -> str:
    name = MONTH_NAMES[int(key[5:7]) - 1]
    return f"{name} {key[:4]}" if year else name


def _mesi_chart(series: dict) -> str:
    """Stacked columns, one per month. The highest month sits on a pale amber band."""
    months = series["months"]
    currency = series["currency"]
    count = len(months)
    width, height, top, bottom = 360, 200, 28, 22
    plot = height - top - bottom
    peak_value = float(max(row["total"] for row in months)) or 1.0
    slot = width / max(count, 1)
    bar_w = min(26.0, slot * 0.62)
    parts = []
    if series.get("average") is not None and count > 1:
        y = top + plot - float(series["average"]) / peak_value * plot
        parts.append(
            f'<line x1="0" y1="{y:.1f}" x2="{width}" y2="{y:.1f}" stroke="#5c5346" stroke-width="1.2" '
            'stroke-dasharray="4 4" opacity="0.7"/>'
        )
    for index, row in enumerate(months):
        cx = slot * index + slot / 2
        x = cx - bar_w / 2
        is_peak = row["month"] == series["peak"]
        if is_peak:
            parts.append(
                f'<rect x="{slot * index:.1f}" y="2" width="{slot:.1f}" height="{height - 4}" rx="8" '
                'fill="#8a5a12" opacity="0.13"/>'
            )
        y_base = top + plot
        opacity = "0.55" if row["partial"] else "1"
        for value, color in ((row["casa_total"], "#1e6b45"), (row["card_total"], "#7a2e0e")):
            seg = float(value) / peak_value * plot
            if seg <= 0:
                continue
            y_base -= seg
            parts.append(
                f'<rect x="{x:.1f}" y="{y_base:.1f}" width="{bar_w:.1f}" height="{seg:.1f}" '
                f'fill="{color}" opacity="{opacity}"/>'
            )
        if is_peak:
            parts.append(
                f'<text x="{cx:.1f}" y="{max(y_base - 6, 14):.1f}" text-anchor="middle" font-size="13" '
                f'font-weight="800" fill="#8a5a12">{esc(_money_whole(row["total"], currency))}</text>'
            )
        parts.append(
            f'<text x="{cx:.1f}" y="{height - 6}" text-anchor="middle" font-size="11" '
            f'font-weight="{800 if is_peak else 600}" fill="#1c1915">{esc(logic.MONTHS[int(row["month"][5:7]) - 1])}</text>'
        )
    return (
        f'<svg class="mesi-chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Spesa per mese in {esc(currency)}">{"".join(parts)}</svg>'
    )


def _mesi_rank(series: dict) -> str:
    currency = series["currency"]
    average = series.get("average")
    ranked = sorted(series["months"], key=lambda row: (-row["total"], row["month"]), reverse=False)
    peak_value = float(ranked[0]["total"]) or 1.0
    rows = []
    for position, row in enumerate(ranked, start=1):
        width = max(4, float(row["total"]) / peak_value * 100)
        tags = ""
        if row["month"] == series["peak"]:
            tags += '<span class="tag hot">più alto</span>'
        if row["partial"]:
            tags += '<span class="tag">in corso</span>'
        note = ""
        if average and not row["partial"] and float(average) > 0 and len(series["months"]) > 1:
            delta = int(((row["total"] - average) / average * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if delta:
                note = f'<span class="sub">{"+" if delta > 0 else "−"}{abs(delta)}% sulla media</span>'
        detail = []
        base = float(row["total"]) or 1.0
        for part in row["casa"]:
            color = CHART_COLORS.get(part["id"], "#1e6b45")
            detail.append(
                '<div class="cat-row">'
                f'<span class="cat-top"><span class="cat-name">{esc(part["label"])}</span>'
                f'<span class="cat-meta">{esc(_money_whole(part["amount"], currency))}</span></span>'
                f'<span class="bar"><span style="width:{max(3, float(part["amount"]) / base * 100):.1f}%;background:{color}"></span></span>'
                "</div>"
            )
        for part in row["cards"]:
            detail.append(
                '<div class="cat-row">'
                f'<span class="cat-top"><span class="cat-name">{esc(part["name"])}</span>'
                f'<span class="cat-meta">{esc(_money_whole(part["amount"], currency))}</span></span>'
                f'<span class="bar"><span style="width:{max(3, float(part["amount"]) / base * 100):.1f}%;background:#7a2e0e"></span></span>'
                "</div>"
            )
        if row["top"]:
            words = " · ".join(
                f'{esc(item["label"])} {esc(_money_whole(item["amount"], currency))}' for item in row["top"]
            )
            detail.append(f'<p class="sub mesi-top">Sulle carte: {words}</p>')
        hot = " hot" if row["month"] == series["peak"] else ""
        rows.append(
            f'<details class="mese-row envelope{hot}"><summary>'
            f'<span class="mese-pos">{position}</span>'
            '<span class="mese-main">'
            f'<span class="cat-top"><span class="cat-name">{esc(_month_name(row["month"], True))}{tags}</span>'
            f'<span class="cat-meta">{esc(_money_whole(row["total"], currency))}</span></span>'
            f'<span class="bar"><span class="stk" style="width:{width:.1f}%">'
            f'<i style="flex:{float(row["casa_total"]):.2f};background:#1e6b45"></i>'
            f'<i style="flex:{float(row["card_total"]):.2f};background:#7a2e0e"></i></span></span>'
            f'{note}</span></summary>'
            f'<div class="mese-detail">{"".join(detail)}</div></details>'
        )
    return "".join(rows)


def _mesi_block(series: dict, with_cards: bool) -> str:
    currency = series["currency"]
    peak = next(row for row in series["months"] if row["month"] == series["peak"])
    average = series.get("average")
    stats = [
        ("Mese più alto", _money_whole(peak["total"], currency), _month_name(peak["month"], True)),
        ("Totale", _money_whole(series["total"], currency), f'{len(series["months"])} mesi'),
        (
            "Media al mese",
            _money_whole(average, currency) if average is not None else "—",
            "mesi chiusi" if average is not None else "serve un mese chiuso",
        ),
    ]
    tiles = "".join(
        f'<div class="mesi-stat{" hot" if label == "Mese più alto" else ""}">'
        f'<span class="sub">{esc(label)}</span><strong>{esc(value)}</strong><span class="sub">{esc(note)}</span></div>'
        for label, value, note in stats
    )
    has_casa = any(row["casa_total"] > 0 for row in series["months"])
    has_cards = any(row["card_total"] > 0 for row in series["months"])
    legend = ""
    if has_casa:
        legend += '<span><i class="swatch" style="background:#1e6b45"></i>Casa e scadenze</span>'
    if has_cards:
        legend += '<span><i class="swatch" style="background:#7a2e0e"></i>Carte</span>'
    if series.get("average") is not None and len(series["months"]) > 1:
        legend += '<span><i class="swatch dash"></i>Media</span>'
    return (
        '<section class="mesi-block envelope-tray">'
        f'<p class="currency-kicker">{esc(CURRENCY_TITLES.get(currency, currency))}</p>'
        f'<h2>Mese per mese · {esc(CURRENCY_TITLES.get(currency, currency))}</h2>'
        f'<div class="mesi-stats">{tiles}</div>'
        f'{_mesi_chart(series)}'
        f'<p class="legend">{legend}</p>'
        '<h3>Dal più alto al più basso</h3>'
        f'<div class="envelope-stack">{_mesi_rank(series)}</div>'
        "</section>"
    )


def _mesi_chips(data: dict, with_cards: bool) -> str:
    if not data["years"]:
        return ""
    carte = "1" if with_cards else "0"
    chips = [
        f'<a class="chip{" on" if not data["anno"] else ""}" href="/spese?periodo=mesi&amp;carte={carte}">Ultimi 12 mesi</a>'
    ]
    for year in reversed(data["years"]):
        on = " on" if data["anno"] == year else ""
        chips.append(f'<a class="chip{on}" href="/spese?periodo=mesi&amp;carte={carte}&amp;anno={esc(year)}">{esc(year)}</a>')
    return f'<p class="chips">{"".join(chips)}</p>'


def _spese_summary_html(periodo: str, spese: dict, with_cards: bool) -> str:
    """Period totals already on the page, one envelope per currency. Never mixes baht and dollars."""
    period_label = "Mese scorso" if periodo == "mese" else "Quest'anno"
    tiles = []
    if spese.get("total_thb"):
        tiles.append(
            '<div class="envelope summary-envelope">'
            '<span class="envelope-tab" style="background:#1e6b45"></span>'
            '<span class="sub">Scadenze · Baht</span>'
            f'<strong>{esc(logic.format_baht(spese["total_thb"]))}</strong>'
            f'<span class="sub">{esc(period_label)}</span>'
            "</div>"
        )
    if with_cards:
        for line in spese.get("card_lines") or []:
            currency = str(line.get("currency") or "THB").upper()
            tiles.append(
                '<div class="envelope summary-envelope">'
                f'<span class="envelope-tab" style="background:{"#7a2e0e" if currency == "THB" else "#1d4e89"}"></span>'
                f'<span class="sub">{esc(line.get("name") or "")} · {esc(CURRENCY_TITLES.get(currency, currency))}</span>'
                f'<strong>{esc(line.get("display") or "")}</strong>'
                f'<span class="sub">{esc(period_label)}</span>'
                "</div>"
            )
    if not tiles:
        return ""
    return f'<div class="spese-summary">{"".join(tiles)}</div>'


def page_spese_mesi(with_cards: bool = True, anno: str = "") -> str:
    data = logic.monthly_spending(with_cards, anno)
    if data["empty"]:
        inner = '<p class="empty">Ancora nessun pagamento con importo da mostrare mese per mese.</p>'
    else:
        inner = "".join(_mesi_block(series, with_cards) for series in data["series"])
        if with_cards:
            inner += '<p class="sub mesi-note">Baht e dollari restano separati. La spesa in baht somma le scadenze pagate e le carte in baht.</p>'
        else:
            inner += '<p class="sub mesi-note">Senza carte: solo scadenze pagate, in baht.</p>'
    body = (
        '<article class="card spese-page"><h1>Spese</h1>'
        f"{_spese_toggles('mesi', with_cards, data['anno'])}"
        f"{_mesi_chips(data, with_cards)}{inner}"
        "</article>"
    )
    return layout("Spese · Per mese", body, "spese")


def _card_tiles_html(cards: list, shown: dict) -> str:
    if not cards:
        return ""
    tiles = []
    for card in cards:
        current = shown.get((card["id"], card["currency"]), "") or "—"
        tiles.append(
            f'<a class="card-tile envelope" href="/carte/{esc(card["id"])}">'
            f'<strong class="card-tile-name">{esc(card["name"])}</strong>'
            f'<span class="sub">{esc(card["kind"])} · {esc(card["currency"])}</span>'
            f'<span class="card-tile-amount">{esc(current)}</span>'
            "</a>"
        )
    return f'<div class="card-tiles">{"".join(tiles)}</div>'


def _currency_columns_html(periodo: str, charts: list, analysis: list, tiles_by_currency: dict | None = None) -> str:
    """One column per currency: optional card tiles, then category bars and analysis."""
    analysis_by = {}
    for block in analysis:
        analysis_by.setdefault(block["currency"], []).append(block)
    currencies = []
    for chart in charts:
        if chart["currency"] not in currencies:
            currencies.append(chart["currency"])
    for currency in analysis_by:
        if currency not in currencies:
            currencies.append(currency)
    if tiles_by_currency:
        for currency in tiles_by_currency:
            if currency not in currencies and tiles_by_currency[currency]:
                currencies.append(currency)
    cols = []
    for currency in currencies:
        chart = [item for item in charts if item["currency"] == currency]
        ana = analysis_by.get(currency) or []
        tiles = ""
        if tiles_by_currency is not None:
            tiles = tiles_by_currency.get(currency) or ""
        inner = tiles + _out_charts_html(periodo, chart) + _analysis_html(ana)
        if not inner:
            continue
        title = CURRENCY_TITLES.get(currency, currency)
        cols.append(
            f'<div class="currency-col" data-currency="{esc(currency)}">'
            f'<p class="currency-kicker">{esc(title)}</p>{inner}</div>'
        )
    if not cols:
        return ""
    return f'<div class="currency-grid">{"".join(cols)}</div>'


def page_spese(periodo: str = "mese", with_cards: bool = True, anno: str = "") -> str:
    if periodo == "mesi":
        return page_spese_mesi(with_cards, anno)
    if periodo not in ("mese", "anno"):
        periodo = "mese"
    spese = logic.spending(periodo, with_cards)
    categories = ""
    if spese.get("slices"):
        categories = (
            "<h2>Categorie</h2>"
            + donut_svg(spese["slices"])
            + bar_rows(spese["slices"])
        )
        if spese.get("total_thb"):
            categories += f'<p class="lead">Categorie {esc(logic.format_baht(spese["total_thb"]))}</p>'
        categories = f'<section class="scadenza-cats">{categories}</section>'
    elif not with_cards or not spese.get("card_lines"):
        categories = (
            "<h2>Categorie</h2>"
            '<p class="empty">Ancora nessun pagamento con importo.</p>'
        )
    cards_block = ""
    if with_cards:
        cards = logic.list_cards()
        shown = {
            (line.get("id"), line.get("currency")): line.get("display") or ""
            for line in (spese.get("card_lines") or [])
        }
        tiles = _card_tiles_html(cards, shown)
        charts, analysis = logic.card_views(periodo)
        new_form = (
            '<h2>Nuova carta</h2>'
            '<form method="post" action="/carte/nuova">'
            '<label>Nome<input name="name" required></label>'
            '<label>Tipo<select name="kind"><option value="credito">credito</option><option value="debito">debito</option></select></label>'
            '<label>Valuta<select name="currency"><option>THB</option><option>USD</option><option>EUR</option></select></label>'
            '<button type="submit">Aggiungi carta</button></form>'
        )
        cards_block = tiles + _currency_columns_html(periodo, charts, analysis) + new_form
    body = (
        '<article class="card spese-page"><h1>Spese</h1>'
        f"{_spese_toggles(periodo, with_cards)}"
        f"{_spese_summary_html(periodo, spese, with_cards)}"
        f"{categories}{cards_block}"
        "</article>"
    )
    return layout("Spese", body, "spese")


def _out_charts_html(periodo: str, charts: list) -> str:
    blocks = []
    for chart in charts:
        rows = []
        legend = []
        for bar in chart["bars"]:
            color = bar.get("color") or logic.CATEGORY_COLORS.get(bar["category"], "#5c5346")
            href = (
                "/spese/uscite?periodo="
                + quote(periodo)
                + "&valuta="
                + quote(chart["currency"])
                + "&categoria="
                + quote(bar["category"])
            )
            width = max(4, int(bar["percent"]))
            legend.append(
                f'<span><i class="swatch" style="background:{esc(color)}"></i>{esc(bar["category"])}</span>'
            )
            rows.append(
                f'<a class="cat-row envelope" href="{esc(href)}">'
                f'<span class="envelope-tab" style="background:{esc(color)}"></span>'
                f'<span class="cat-top"><span class="cat-name">{esc(bar["category"])}</span>'
                f'<span class="cat-meta">{esc(bar.get("amount") or "")}</span></span>'
                f'<span class="envelope-foot"><span class="bar"><span style="width:{width}%;background:{esc(color)}"></span></span>'
                f'<span class="cat-share">{int(bar["percent"])}%</span></span>'
                "</a>"
            )
        if rows:
            blocks.append(
                f'<section class="cat-block"><h3>Categorie {esc(chart["currency"])}</h3>'
                f'<p class="legend">{"".join(legend)}</p>'
                f'<div class="envelope-stack">{"".join(rows)}</div></section>'
            )
    return "".join(blocks)


def _amount_bars(title: str, rows: list[dict], label_key: str, amount_key: str, text_key: str, color: str = "#1e6b45") -> str:
    if not rows:
        return ""
    peak = max(float(row.get(amount_key) or 0) for row in rows) or 1
    lines = []
    for row in rows:
        width = max(4, float(row.get(amount_key) or 0) / peak * 100)
        lines.append(
            '<div class="cat-row envelope">'
            f'<span class="envelope-tab" style="background:{esc(color)}"></span>'
            f'<span class="cat-top"><span class="cat-name">{esc(row.get(label_key) or "")}</span>'
            f'<span class="cat-meta">{esc(row.get(text_key) or "")}</span></span>'
            f'<span class="bar"><span style="width:{width:.1f}%;background:{esc(color)}"></span></span>'
            "</div>"
        )
    return f'<h3>{esc(title)}</h3><div class="envelope-stack">{"".join(lines)}</div>'


def _analysis_html(blocks_in: list) -> str:
    blocks = []
    for block in blocks_in:
        currency = block["currency"]
        parts = []
        months = block.get("months") or []
        if months:
            labelled = []
            for item in months:
                index = int(item["month"][5:7]) - 1
                labelled.append({
                    "label": logic.MONTHS[index],
                    "amount": item["amount"],
                    "text": item["display"],
                })
            parts.append(_amount_bars(f"Andamento {currency}", labelled, "label", "amount", "text"))
        cards = block.get("cards") or []
        if len(cards) >= 1:
            parts.append(_amount_bars(
                f"Per carta {currency}",
                [{"label": item["name"], "amount": item["amount"], "text": f'{item["percent"]}% · {item["display"]}'} for item in cards],
                "label", "amount", "text",
            ))
            counts = "".join(
                f'<p class="quiet-line">{esc(item["name"])} · {int(item["count"])} movimenti</p>'
                for item in cards
            )
            parts.append(f"<h3>Movimenti {esc(currency)}</h3>{counts}")
        changes = block.get("changes") or []
        if changes:
            lines = []
            for item in changes:
                color = logic.CATEGORY_COLORS.get(item["category"], "#5c5346")
                if item["direction"] == "up":
                    sign = "+"
                elif item["direction"] == "down":
                    sign = "−"
                else:
                    sign = ""
                lines.append(
                    f'<p class="quiet-line"><i class="swatch" style="background:{esc(color)}"></i>'
                    f'{esc(item["category"])} · {sign}{int(item["percent"])}%</p>'
                )
            parts.append(f"<h3>Rispetto al mese prima · {esc(currency)}</h3>{''.join(lines)}")
        if parts:
            blocks.append(f'<section class="analysis">{"".join(parts)}</section>')
    return "".join(blocks)


def page_card_merchants(periodo: str, currency: str, category: str) -> str:
    rows = logic.card_category_transactions(periodo, currency, category)
    color = logic.CATEGORY_COLORS.get(category, "#5c5346")
    if rows:
        items = []
        for row in rows:
            when = logic.short_date(row["date"]) if row.get("date") and len(row["date"]) >= 10 else ""
            if when and not row["date"].startswith(str(logic.today_bkk().year)):
                when = f"{when} {row['date'][:4]}"
            items.append(
                '<li class="envelope">'
                f'<span class="envelope-tab" style="background:{esc(color)}"></span>'
                f'<span class="tx-main"><span class="who">{esc(row["merchant"])}</span>'
                f'<span class="meta">{esc(when)}</span>'
                f'<span class="meta">{esc(row["card"])}</span></span>'
                f'<strong>{esc(row["amount"])}</strong>'
                "</li>"
            )
        listing = f'<ul class="tx-list envelope-stack">{"".join(items)}</ul>'
    else:
        listing = '<p class="quiet-line">Ancora vuoto.</p>'
    body = (
        '<article class="card spese-page spese-detail">'
        f'<p><a class="back" href="/spese?periodo={esc(periodo)}&amp;carte=1">Indietro</a></p>'
        f'<h1><i class="swatch" style="background:{esc(color)}"></i>{esc(category)}</h1>'
        f'<p class="currency-kicker">{esc(CURRENCY_TITLES.get(currency, currency))}</p>'
        f"{listing}</article>"
    )
    return layout(category or "Uscite", body, "spese")


def page_cards() -> str:
    return page_spese("mese", True)


def page_card(card: dict) -> str:
    lines = []
    for month in card["months"]:
        bits = [month["month"], month.get("display") or ""]
        if month.get("opening"):
            bits.append("apertura " + str(month["opening"]))
        if month.get("money_in"):
            bits.append("entrate " + str(month["money_in"]))
        if month.get("money_out"):
            bits.append("uscite " + str(month["money_out"]))
        if month.get("closing"):
            bits.append("chiusura " + str(month["closing"]))
        lines.append(f'<li>{esc(" · ".join(bit for bit in bits if bit))}</li>')
        for tx in month.get("transactions") or []:
            lines.append(
                f'<li>{esc(tx.get("date") or "")} {esc(tx.get("merchant") or "")} '
                f'{esc(tx.get("statement_amount") or "")} {esc(tx.get("statement_currency") or "")}</li>'
            )
    plastics = "".join(
        f'<li>{esc(item.get("label") or "")}</li>' for item in card.get("plastics") or [] if item.get("label")
    )
    plastic_block = f'<h2>Carte</h2><ul class="history">{plastics}</ul>' if plastics else ""
    history = plastic_block + ("<ul class=\"history\">" + "".join(lines) + "</ul>" if lines else "<p>Ancora vuoto.</p>")
    body = (
        f'<article class="card spese-page spese-detail"><h1>{esc(card["name"])}</h1>'
        f'<p class="lead">{esc(card["kind"])} · {esc(card["currency"])}</p>{history}'
        '<h2>Modifica</h2>'
        f'<form method="post" action="/carte/{esc(card["id"])}/modifica">'
        f'<label>Nome<input name="name" value="{esc(card["name"])}" required></label>'
        f'<label>Tipo<select name="kind"><option value="credito"{" selected" if card["kind"]=="credito" else ""}>credito</option>'
        f'<option value="debito"{" selected" if card["kind"]=="debito" else ""}>debito</option></select></label>'
        '<button type="submit">Salva nome</button></form>'
        f'<form method="post" action="/carte/{esc(card["id"])}/elimina"><button type="submit">Elimina</button></form>'
        "</article>"
    )
    return layout(card["name"], body, "spese")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        try:
            path = urlparse(self.path).path
        except Exception:
            path = ""
        print(f"{self.command} {path}", flush=True)

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length", "0")
        try:
            size = int(length)
        except ValueError:
            size = 0
        if size < 0 or size > 1_000_000:
            raise logic.Invalid("body")
        if size == 0:
            return b""
        return self.rfile.read(size)

    def _bearer_state(self) -> str:
        """ok, bad, or absent. The header value is not logged."""
        header = self.headers.get("Authorization", "")
        if not header:
            return "absent"
        scheme, _, rest = header.partition(" ")
        token = rest.strip()
        if scheme.lower() != "bearer" or not token:
            return "absent"
        if logic.token_matches(token):
            return "ok"
        return "bad"

    def _peer_ip(self) -> str:
        if not self.client_address:
            return ""
        return str(self.client_address[0])

    def _write_allowed(self) -> bool:
        state = self._bearer_state()
        if state == "bad":
            return False
        if state == "ok":
            return True
        return peer_on_umbrel_docker(self._peer_ip())

    def _json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _html(self, code: int, page: str) -> None:
        raw = page.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:
        try:
            self._get()
        except logic.Invalid:
            self._html(400, layout("Errore", "<p>Dati non validi.</p>", ""))
        except Exception:
            print("errore interno", flush=True)
            self._html(500, layout("Errore", "<p>Errore interno.</p>", ""))

    def _get(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/api/health":
            self._json(200, {"ok": True})
            return
        if path == "/api/schema":
            self._json(200, logic.IMPORT_EXAMPLE)
            return
        if path == "/api/home":
            self._json(200, logic.home())
            return
        if path == "/api/spese/mesi":
            query = parse_qs(urlparse(self.path).query)
            carte = (query.get("carte") or ["0"])[0] == "1"
            anno = (query.get("anno") or [""])[0]
            self._json(200, logic.monthly_spending_public(logic.monthly_spending(carte, anno)))
            return
        if path == "/api/spese":
            query = parse_qs(urlparse(self.path).query)
            periodo = (query.get("periodo") or ["mese"])[0]
            carte = (query.get("carte") or ["0"])[0] == "1"
            self._json(200, logic.spending(periodo, carte))
            return
        if path == "/api/cards":
            if not self._write_allowed():
                self._json(401, {"error": "unauthorized"})
                return
            self._json(200, {"cards": logic.list_cards()})
            return
        if path.startswith("/api/cards/"):
            if not self._write_allowed():
                self._json(401, {"error": "unauthorized"})
                return
            card_id = path.removeprefix("/api/cards/").strip("/")
            if not card_id or "/" in card_id:
                self._json(404, {"error": "non trovato"})
                return
            found = next((card for card in logic.list_cards() if card["id"] == card_id), None)
            if found is None:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, found)
            return
        if path == "/api/export":
            self._json(200, logic.export_all())
            return
        if path == "/api/settings":
            self._json(200, {"token_present": logic.token_present()})
            return
        if path.startswith("/api/sections/"):
            section = path.removeprefix("/api/sections/")
            if section not in logic.SECTIONS:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, {"section": section, "items": [logic.public_item(item) for item in logic.section_items(section)]})
            return
        if path == "/static/style.css":
            raw = (STATIC / "style.css").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        if path == "/":
            query = parse_qs(urlparse(self.path).query)
            if query.get("spese"):
                periodo = (query.get("spese") or ["mese"])[0]
                carte = (query.get("carte") or ["1"])[0]
                self._redirect(f"/spese?periodo={periodo}&carte={carte}")
                return
            self._html(200, page_home())
            return
        if path == "/spese/uscite":
            query = parse_qs(urlparse(self.path).query)
            periodo = (query.get("periodo") or ["mese"])[0]
            currency = (query.get("valuta") or [""])[0]
            category = (query.get("categoria") or [""])[0]
            self._html(200, page_card_merchants(periodo, currency, category))
            return
        if path == "/spese":
            query = parse_qs(urlparse(self.path).query)
            periodo = (query.get("periodo") or query.get("spese") or ["mese"])[0]
            with_cards = (query.get("carte") or ["1"])[0] != "0"
            anno = (query.get("anno") or [""])[0]
            self._html(200, page_spese(periodo, with_cards, anno))
            return
        if path == "/schema":
            self._html(200, page_schema())
            return
        if path == "/carte":
            self._redirect("/spese")
            return
        if path.startswith("/carte/"):
            card_id = path.removeprefix("/carte/").strip("/")
            if card_id and "/" not in card_id:
                found = next((card for card in logic.list_cards() if card["id"] == card_id), None)
                if found:
                    self._html(200, page_card(found))
                    return
        if path == "/impostazioni":
            self._html(200, page_settings())
            return
        if path == "/api/vehicles":
            if not self._write_allowed():
                self._json(401, {"error": "unauthorized"})
                return
            self._json(200, {"vehicles": vehicles.list_vehicles()})
            return
        if path.startswith("/api/vehicles/"):
            if not self._write_allowed():
                self._json(401, {"error": "unauthorized"})
                return
            external_id = unquote(path.removeprefix("/api/vehicles/").strip("/"))
            if not external_id or "/" in external_id:
                self._json(404, {"error": "non trovato"})
                return
            detail = vehicles.get_vehicle(external_id)
            if detail is None:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, detail)
            return
        if path.startswith("/garage/v/"):
            rest = unquote(path.removeprefix("/garage/v/"))
            vehicle_id, _, tail = rest.partition("/")
            if not vehicle_id:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", "garage"))
                return
            if tail.startswith("jobs/") and tail.endswith("/conferma"):
                job_id = tail.removeprefix("jobs/").removesuffix("/conferma").strip("/")
                found = vehicles.get_open_job(vehicle_id, job_id)
                if found is None:
                    self._html(404, layout("Non trovato", "<p>Non trovato.</p>", "garage"))
                    return
                self._html(200, page_vehicle_confirm({"vehicle": found["vehicle"]}, found["job"]))
                return
            if tail:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", "garage"))
                return
            detail = vehicles.get_vehicle(vehicle_id)
            if detail is None:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", "garage"))
                return
            self._html(200, page_vehicle(detail))
            return
        if path.strip("/") in logic.SECTIONS:
            section = path.strip("/")
            logic.mark_section_seen(section)
            self._html(200, page_section(section))
            return
        if path.startswith("/voce/"):
            rest = path.removeprefix("/voce/")
            item_id, _, tail = rest.partition("/")
            view = logic.get_item(item_id)
            if view is None:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", ""))
                return
            if tail == "conferma":
                self._html(200, page_confirm(view))
                return
            if tail == "":
                self._html(200, page_item(view))
                return
        self._html(404, layout("Non trovato", "<p>Non trovato.</p>", ""))

    def _invalid(self, exc: logic.Invalid) -> None:
        body = {"error": getattr(exc, "field", None) or "body"}
        external_id = getattr(exc, "external_id", None)
        if external_id:
            body["external_id"] = external_id
        self._json(400, body)

    def do_POST(self) -> None:
        try:
            self._post()
        except logic.Invalid as exc:
            self._invalid(exc)
        except Exception:
            print("errore interno", flush=True)
            self._json(500, {"error": "errore interno"})

    def _form_body(self) -> dict:
        raw = self._read_body()
        parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        return {key: values[-1] for key, values in parsed.items()}

    def _json_body(self) -> dict:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise logic.Invalid("body") from exc
        if not isinstance(data, dict):
            raise logic.Invalid("body")
        return data

    def _post(self) -> None:
        path = urlparse(self.path).path.rstrip("/")
        if path == "/impostazioni/cambi":
            form = self._form_body()
            logic.set_rates(form.get("rate_usd"), form.get("rate_eur"))
            self._redirect("/impostazioni")
            return
        if path == "/carte/nuova":
            form = self._form_body()
            logic.create_card({"name": form.get("name"), "kind": form.get("kind"), "currency": form.get("currency")})
            self._redirect("/spese")
            return
        if path == "/carte/mese":
            form = self._form_body()
            if form.get("rate_usd") or form.get("rate_eur"):
                logic.set_rates(form.get("rate_usd"), form.get("rate_eur"))
            month = form.get("month")
            for card in logic.list_cards():
                payload = {"month": month, "currency": card["currency"]}
                filled = False
                for key in ("opening", "money_in", "money_out", "closing"):
                    value = form.get(f"{key}_{card['id']}", "")
                    if value != "":
                        payload[key] = value
                        filled = True
                if not filled:
                    continue
                logic.save_card_month(card["id"], payload)
            self._redirect("/spese")
            return
        if path.startswith("/carte/") and path.endswith("/mese"):
            card_id = path.removeprefix("/carte/").removesuffix("/mese").strip("/")
            form = self._form_body()
            logic.save_card_month(card_id, form)
            self._redirect(f"/carte/{card_id}")
            return
        if path.startswith("/carte/") and path.endswith("/modifica"):
            card_id = path.removeprefix("/carte/").removesuffix("/modifica").strip("/")
            form = self._form_body()
            logic.patch_card(card_id, form)
            self._redirect(f"/carte/{card_id}")
            return
        if path.startswith("/carte/") and path.endswith("/elimina"):
            card_id = path.removeprefix("/carte/").removesuffix("/elimina").strip("/")
            self._read_body()
            logic.delete_card(card_id)
            self._redirect("/spese")
            return
        if path == "/api/cards":
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            card = logic.create_card(self._json_body())
            self._json(201, card)
            return
        if path.startswith("/api/cards/") and path.endswith("/months"):
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            card_id = path.removeprefix("/api/cards/").removesuffix("/months").strip("/")
            saved = logic.save_card_month(card_id, self._json_body())
            if saved is None:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, saved)
            return
        if path.startswith("/api/vehicles/") and path.endswith("/odometer"):
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            external_id = unquote(path.removeprefix("/api/vehicles/").removesuffix("/odometer").strip("/"))
            if not external_id or "/" in external_id:
                self._read_body()
                self._json(404, {"error": "non trovato"})
                return
            try:
                saved = vehicles.set_odometer(external_id, self._json_body())
            except vehicles.LowerOdometer:
                self._json(400, {"error": "confirm_lower"})
                return
            if saved is None:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, saved)
            return
        if path == "/api/vehicles/import":
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            result = vehicles.import_vehicles(self._json_body())
            self._json(200, result)
            return
        if path.startswith("/api/vehicles/") and "/jobs/" in path and path.endswith("/done"):
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            rest = unquote(path.removeprefix("/api/vehicles/").removesuffix("/done").strip("/"))
            vehicle_id, sep, job_part = rest.partition("/jobs/")
            if not sep or not vehicle_id or not job_part or "/" in vehicle_id or "/" in job_part:
                self._read_body()
                self._json(404, {"error": "non trovato"})
                return
            self._read_body()
            detail = vehicles.mark_job_done(vehicle_id, job_part)
            if detail is None:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, detail)
            return
        if path.startswith("/garage/v/") and path.endswith("/km"):
            vehicle_id = unquote(path.removeprefix("/garage/v/").removesuffix("/km").strip("/"))
            form = self._form_body()
            detail = vehicles.get_vehicle(vehicle_id) if vehicle_id and "/" not in vehicle_id else None
            if detail is None:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", "garage"))
                return
            if detail["vehicle"].get("type") == "ebike":
                self._html(200, page_vehicle(detail))
                return
            number, problem = vehicles.parse_km_input(form.get("odometer_km"))
            typed = form.get("odometer_km") or ""
            if problem or number is None:
                message = problem if problem and problem != "odometer_km" else "Solo numeri interi."
                self._html(200, page_vehicle(detail, message, typed))
                return
            try:
                vehicles.set_odometer(
                    vehicle_id,
                    {
                        "odometer_km": number,
                        "confirm_lower": form.get("confirm_lower") == "1",
                    },
                )
            except vehicles.LowerOdometer:
                self._html(
                    200,
                    page_vehicle(detail, "È meno del precedente. Salvare lo stesso?", typed, True),
                )
                return
            self._redirect(f"/garage/v/{quote(vehicle_id)}")
            return
        if path.startswith("/garage/v/") and path.endswith("/fatto"):
            rest = unquote(path.removeprefix("/garage/v/").removesuffix("/fatto").strip("/"))
            vehicle_id, sep, job_part = rest.partition("/jobs/")
            self._read_body()
            if not sep or not vehicle_id or not job_part:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", "garage"))
                return
            detail = vehicles.mark_job_done(vehicle_id, job_part)
            if detail is None:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", "garage"))
                return
            self._redirect(f"/garage/v/{quote(vehicle_id)}")
            return
        if path == "/api/import":
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            result = logic.import_items(self._json_body())
            self._json(200, result)
            return
        if path == "/api/items":
            item = logic.create_item(self._json_body())
            self._json(201, logic.public_item(item))
            return
        if path.startswith("/api/items/") and path.endswith("/done"):
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            item_id = path.removeprefix("/api/items/").removesuffix("/done").strip("/")
            item = logic.mark_done(item_id, self._json_body())
            if item is None:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, logic.public_item(item))
            return
        if path.startswith("/voce/") and path.endswith("/fatto"):
            item_id = path.removeprefix("/voce/").removesuffix("/fatto").strip("/")
            self._read_body()
            item = logic.mark_done(item_id, {})
            if item is None:
                self._html(404, layout("Non trovato", "<p>Non trovato.</p>", ""))
                return
            self._redirect(f"/voce/{item_id}")
            return
        self._read_body()
        self._json(404, {"error": "non trovato"})

    def do_DELETE(self) -> None:
        try:
            path = urlparse(self.path).path.rstrip("/")
            if path.startswith("/api/cards/") and "/months/" in path:
                if not self._write_allowed():
                    self._json(401, {"error": "unauthorized"})
                    return
                card_id, _, month = path.removeprefix("/api/cards/").partition("/months/")
                if not logic.delete_card_month(card_id, month):
                    self._json(404, {"error": "non trovato"})
                    return
                self._json(200, {"ok": True})
                return
            if path.startswith("/api/cards/"):
                if not self._write_allowed():
                    self._json(401, {"error": "unauthorized"})
                    return
                card_id = path.removeprefix("/api/cards/")
                if not card_id or "/" in card_id:
                    self._json(404, {"error": "non trovato"})
                    return
                if not logic.delete_card(card_id):
                    self._json(404, {"error": "non trovato"})
                    return
                self._json(200, {"ok": True})
                return
            prefix = "/api/items/"
            if not path.startswith(prefix):
                self._json(404, {"error": "non trovato"})
                return
            external_id = unquote(path.removeprefix(prefix))
            if not external_id or "/" in external_id:
                self._json(404, {"error": "non trovato"})
                return
            if not self._write_allowed():
                self._json(401, {"error": "unauthorized"})
                return
            if not logic.delete_by_external_id(external_id):
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, {"ok": True})
        except Exception:
            print("errore interno", flush=True)
            self._json(500, {"error": "errore interno"})

    def do_PATCH(self) -> None:
        try:
            path = urlparse(self.path).path.rstrip("/")
            if path.startswith("/api/cards/"):
                if not self._write_allowed():
                    self._read_body()
                    self._json(401, {"error": "unauthorized"})
                    return
                card_id = path.removeprefix("/api/cards/")
                if not card_id or "/" in card_id:
                    self._read_body()
                    self._json(404, {"error": "non trovato"})
                    return
                card = logic.patch_card(card_id, self._json_body())
                if card is None:
                    self._json(404, {"error": "non trovato"})
                    return
                self._json(200, card)
                return
            if not path.startswith("/api/items/"):
                self._read_body()
                self._json(404, {"error": "non trovato"})
                return
            if not self._write_allowed():
                self._read_body()
                self._json(401, {"error": "unauthorized"})
                return
            item_id = path.removeprefix("/api/items/")
            if "/" in item_id or not item_id:
                self._read_body()
                self._json(404, {"error": "non trovato"})
                return
            item = logic.patch_item(item_id, self._json_body())
            if item is None:
                self._json(404, {"error": "non trovato"})
                return
            self._json(200, logic.public_item(item))
        except logic.Invalid as exc:
            self._invalid(exc)
        except Exception:
            print("errore interno", flush=True)
            self._json(500, {"error": "errore interno"})


def main() -> None:
    os.umask(0o077)
    logic.ensure_storage()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print(f"Casa Viale in ascolto sulla porta {PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
