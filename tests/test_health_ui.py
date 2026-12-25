"""Health factor traffic-light bands. Same cuts as the phone alerts."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app.ntfy import band_for

ROOT = Path(__file__).resolve().parents[1]


def _run(script: str):
    completed = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout)


def test_js_bands_match_the_phone_alert_cuts():
    samples = [2.4, 2.0, 1.999, 1.85, 1.6, 1.599, 1.45, 1.3, 1.299, 1.05, 0.9]
    result = _run(
        """
        const health = require("./web/health.js");
        const samples = %s;
        console.log(JSON.stringify(samples.map((value) => ({
          value,
          band: health.bandFor(value),
          tone: health.toneFor(value),
          status: health.statusLabel(value),
          liquidation: health.liquidationLabel(value),
          room: health.liquidationRoomPct(value),
          gauge: health.gaugePct(value),
        }))));
        """
        % json.dumps(samples)
    )
    expected_tone = {"ok": "ok", "watch": "warn", "high": "bad", "urgent": "bad"}
    expected_status = {"ok": "Sicuro", "watch": "Attenzione", "high": "Rischio alto", "urgent": "Urgente"}
    expected_liq = {"ok": "Basso", "watch": "Medio", "high": "Alto", "urgent": "Urgente"}
    for row in result:
        band = band_for(row["value"])
        assert row["band"] == band
        assert row["tone"] == expected_tone[band]
        assert row["status"] == expected_status[band]
        assert row["liquidation"] == expected_liq[band]
    by_value = {row["value"]: row for row in result}
    assert by_value[2.0]["band"] == "ok"
    assert by_value[1.6]["band"] == "watch"
    assert by_value[1.3]["band"] == "high"
    assert by_value[2.0]["room"] == 50
    assert by_value[1.05]["room"] > 0
    assert by_value[0.9]["room"] == 0
    assert by_value[0.9]["gauge"] == 0
    assert by_value[2.0]["gauge"] == pytest.approx(50)
    assert by_value[2.4]["gauge"] == pytest.approx(70)
    result = _run(
        """
        const health = require("./web/health.js");
        console.log(JSON.stringify({
          low: health.gaugePct(1.0),
          high: health.gaugePct(5.4),
          mid: health.gaugePct(1.6),
        }));
        """
    )
    assert result["low"] == 0
    assert result["high"] == 100
    assert result["mid"] == pytest.approx(30)


def test_worst_loan_is_the_lowest_health_factor():
    result = _run(
        """
        const health = require("./web/health.js");
        const loan = health.worstLoan([
          { debt: true, health_factor: 2.4, label: "Casa" },
          { debt: false, health_factor: 1.1, label: "Ignora" },
          { debt: true, health_factor: 1.45, label: "Mutuo" },
          { debt: true, health_factor: null, label: "V4" },
        ]);
        console.log(JSON.stringify({
          label: loan.label,
          health: loan.health_factor,
          missing: health.worstLoan([{ debt: true, health_factor: null }]),
          empty: health.worstLoan([]),
        }));
        """
    )
    assert result["label"] == "Mutuo"
    assert result["health"] == 1.45
    assert result["missing"] is None
    assert result["empty"] is None


def test_dashboard_uses_the_shared_health_colors():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    script = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
    assert "health.js?v=" in html
    assert "NodoHealth" in script
    assert "Rischio liquidazione" in script
    assert "health-status" in script
    assert "hf-gauge" in script
    assert "Margine" in script
    assert "health-lights" not in script
    assert "< 1.5" not in script
    assert ".health-status.ok" in css
    assert ".health-status.warn" in css
    assert ".health-status.bad" in css
    assert ".hf-gauge" in css
    assert ".health-light" not in css
