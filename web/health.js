/* Health factor bands. Same cuts as the phone alerts: 2.0, 1.6, 1.3. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  root.NodoHealth = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const WATCH = 2.0;
  const HIGH = 1.6;
  const URGENT = 1.3;
  const GAUGE_MIN = 1.0;
  const GAUGE_MAX = 3.0;

  function finiteHealth(value) {
    if (value == null || value === "") return null;
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }

  function bandFor(health) {
    const n = finiteHealth(health);
    if (n == null) return null;
    if (n < URGENT) return "urgent";
    if (n < HIGH) return "high";
    if (n < WATCH) return "watch";
    return "ok";
  }

  function toneFor(health) {
    const band = bandFor(health);
    if (band === "ok") return "ok";
    if (band === "watch") return "warn";
    if (band === "high" || band === "urgent") return "bad";
    return "muted";
  }

  function statusLabel(health) {
    const band = bandFor(health);
    if (band === "ok") return "Sicuro";
    if (band === "watch") return "Attenzione";
    if (band === "high") return "Rischio alto";
    if (band === "urgent") return "Urgente";
    return "n/d";
  }

  function liquidationLabel(health) {
    const band = bandFor(health);
    if (band === "ok") return "Basso";
    if (band === "watch") return "Medio";
    if (band === "high") return "Alto";
    if (band === "urgent") return "Urgente";
    return "n/d";
  }

  function liquidationRoomPct(health) {
    const n = finiteHealth(health);
    if (n == null || n <= 0) return null;
    if (n <= 1) return 0;
    return (1 - 1 / n) * 100;
  }

  function gaugePct(health) {
    const n = finiteHealth(health);
    if (n == null) return 0;
    if (n <= GAUGE_MIN) return 0;
    if (n >= GAUGE_MAX) return 100;
    return ((n - GAUGE_MIN) / (GAUGE_MAX - GAUGE_MIN)) * 100;
  }

  function worstLoan(rows) {
    const loans = (rows || []).filter((item) => item && item.debt && finiteHealth(item.health_factor) != null);
    if (!loans.length) return null;
    return loans.slice().sort((a, b) => Number(a.health_factor) - Number(b.health_factor))[0];
  }

  return {
    WATCH,
    HIGH,
    URGENT,
    GAUGE_MIN,
    GAUGE_MAX,
    finiteHealth,
    bandFor,
    toneFor,
    statusLabel,
    liquidationLabel,
    liquidationRoomPct,
    gaugePct,
    worstLoan,
  };
});
