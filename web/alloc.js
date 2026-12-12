/* Ripartizione rows: one line per protocol · asset, yields weighted by USD. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  root.NodoAlloc = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  function labelOf(row) {
    return `${row.protocol || "Posizione"} · ${row.asset || ""}`.trim();
  }

  function positiveUsd(row) {
    const usd = Number(row && row.usd);
    return Number.isFinite(usd) && usd > 0 ? usd : 0;
  }

  function weightedRate(rows, field) {
    let weighted = 0;
    let base = 0;
    (rows || []).forEach((row) => {
      const usd = positiveUsd(row);
      const rate = Number(row[field]);
      if (!(usd > 0) || row[field] == null || !Number.isFinite(rate)) return;
      weighted += usd * rate;
      base += usd;
    });
    return base > 0 ? weighted / base : null;
  }

  function spanDays(rows) {
    const days = [];
    (rows || []).forEach((row) => {
      const rate = Number(row.apy7);
      if (row.apy7 == null || !Number.isFinite(rate)) return;
      const n = Number(row.apy7_days);
      if (Number.isFinite(n) && n > 0) days.push(n);
    });
    return days;
  }

  function historyDays(rows) {
    const days = spanDays(rows);
    if (!days.length) return 0;
    return Math.min(...days);
  }

  function totalHistoryDays(rows) {
    const days = spanDays(rows);
    if (!days.length) return 0;
    const min = Math.min(...days);
    const max = Math.max(...days);
    // Short rows keep their own note. The total is marked only when every
    // contributing position is still inside a window shorter than 7 days.
    if (max >= 7) return 7;
    return min;
  }

  function valued(positions) {
    return (positions || []).filter((row) => positiveUsd(row) > 0);
  }

  function groupAllocation(positions) {
    const map = new Map();
    valued(positions).forEach((row) => {
      const label = labelOf(row);
      if (!map.has(label)) map.set(label, []);
      map.get(label).push(row);
    });
    const groups = [...map.entries()].map(([label, rows]) => ({
      label,
      usd: rows.reduce((sum, row) => sum + positiveUsd(row), 0),
      apy: weightedRate(rows, "apy"),
      apy7: weightedRate(rows, "apy7"),
      apy7Days: historyDays(rows),
    }));
    groups.sort((a, b) => b.usd - a.usd || a.label.localeCompare(b.label, "it"));
    return groups;
  }

  function allocationTotal(positions) {
    const rows = valued(positions);
    return {
      usd: rows.reduce((sum, row) => sum + positiveUsd(row), 0),
      apy: weightedRate(rows, "apy"),
      apy7: weightedRate(rows, "apy7"),
      apy7Days: totalHistoryDays(rows),
    };
  }

  return { labelOf, weightedRate, groupAllocation, allocationTotal };
});
