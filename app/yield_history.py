"""Per-wallet value history and estimated interest from hourly snapshots.

Interest is the growth in token amount, valued at the latest price. A jump much
larger than the APY would accrue is treated as a deposit or a withdrawal.
A price move with the same amount is not interest. Months use Asia/Bangkok.

Exchange-rate staking tokens (wstETH, rETH, a wstETH supply on Aave, ...) keep
the same token amount and earn because each token is worth more ETH. For those
the interest is the growth of the position in ETH units, amount times token
price divided by the ETH price, so the ETH price itself does not count.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

BANGKOK = ZoneInfo("Asia/Bangkok")
YEAR_SECONDS = 365.25 * 86400
DAY_SECONDS = 86400
APY7_DAYS = 7
# A shorter window than one day is not an average yet.
APY7_MIN_SPAN = DAY_SECONDS
# Hourly rows miss an exact day boundary by up to one interval. Applied only
# after the 24-hour minimum, so 23 hours still has no average.
APY7_DAY_SLACK = 2 * 3600
NOTE = (
    "Conta tutto ciò che è investito: stablecoin e depositi (Aave, Compound, "
    "Fluid, Sky, Spark...) dalla crescita della quantità, e i token di staking ETH "
    "a tasso di cambio (wstETH, rETH, weETH, vault Ether.fi...) dalla crescita del "
    "loro valore in ETH. Valutato al prezzo di adesso. Un versamento o un prelievo "
    "molto più grande dell'interesse atteso non conta. Il solo movimento di prezzo "
    "non conta. I debiti non contano."
)

# Tokens whose balance stays the same while each token becomes worth more ETH.
EXCHANGE_RATE_ETH_ASSETS = {
    "wsteth", "reth", "cbeth", "sweth", "oseth", "meth", "sfrxeth", "ankreth",
    "wbeth", "rseth", "ezeth", "ethx", "oeth", "aethwsteth", "aethreth",
}
# Positions whose own price is about 1 ETH, used to read the ETH price of old snapshots.
ETH_PEGGED_ASSETS = {"eth", "weth", "steth", "eeth", "aethweth"}
# A rebase or a rate update can land once a day, so one hourly step may carry a
# whole day of yield. The deposit limit is never below this many days of yield.
MIN_EXPECTED_DAYS = 1.5
DEPOSIT_FACTOR = 2.5
# Exchange-rate readings compare snapshots about a day apart, so price noise
# stays small next to a day of staking yield.
RATE_JUMP_MIN = 0.004  # a token-amount change above 0.4% is a deposit or a withdrawal


def empty_realized_yield() -> dict[str, Any]:
    return {
        "estimate": True,
        "note": NOTE,
        "current_month_usd": 0.0,
        "months": [],
        "by_wallet": [],
        "by_position": [],
    }


def empty_wallet_series() -> dict[str, Any]:
    return {"wallets": [], "points": []}


def _wallet_id(owner: str, label: str) -> str:
    return f"{owner}::{label}"


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _position_key(row: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(row.get("owner") or ""),
        str(row.get("label") or "Portafoglio"),
        str(row.get("chain") or ""),
        str(row.get("protocol") or ""),
        str(row.get("asset") or ""),
    )


def _index(positions: list[dict[str, Any]] | None) -> dict[tuple[str, str, str, str, str], dict[str, float | None]]:
    out: dict[tuple[str, str, str, str, str], dict[str, float | None]] = {}
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        key = _position_key(row)
        slot = out.setdefault(key, {"amount": 0.0, "value": 0.0, "apy_weight": 0.0, "apy_base": 0.0, "apy": None, "debt": False})
        if _is_debt(row):
            slot["debt"] = True
        amount = _num(row.get("amount")) or 0.0
        value = _num(row.get("value_usd"))
        if value is None:
            value = _num(row.get("usd")) or 0.0
        slot["amount"] = float(slot["amount"] or 0) + amount
        slot["value"] = float(slot["value"] or 0) + value
        apy = _num(row.get("apy"))
        if apy is not None and amount > 0:
            slot["apy_weight"] = float(slot["apy_weight"] or 0) + apy * amount
            slot["apy_base"] = float(slot["apy_base"] or 0) + amount
    for slot in out.values():
        base = float(slot["apy_base"] or 0)
        slot["apy"] = (float(slot["apy_weight"] or 0) / base) if base else None
    return out


def _is_debt(row: dict[str, Any]) -> bool:
    if row.get("debt"):
        return True
    if str(row.get("protocol") or "").strip().lower().startswith("debito"):
        return True
    value = _num(row.get("value_usd"))
    if value is None:
        value = _num(row.get("usd"))
    return value is not None and value < 0


def _asset(key: tuple[str, str, str, str, str]) -> str:
    return str(key[4] or "").strip().lower()


def is_exchange_rate_eth(key: tuple[str, str, str, str, str]) -> bool:
    return _asset(key) in EXCHANGE_RATE_ETH_ASSETS


def _price(slot: dict[str, float | None] | None) -> float | None:
    if not slot:
        return None
    amount = float(slot.get("amount") or 0)
    value = float(slot.get("value") or 0)
    if amount <= 0 or value <= 0:
        return None
    return value / amount


def _expected(previous: float, apy: float | None, seconds: float) -> float:
    if apy is None:
        return 0.0
    rate = float(apy) / 100.0
    if rate <= 0 or previous <= 0 or seconds <= 0:
        return 0.0
    span = max(float(seconds), MIN_EXPECTED_DAYS * DAY_SECONDS)
    return previous * ((1.0 + rate) ** (span / YEAR_SECONDS) - 1.0)


def accrual_amount(previous: float, current: float, apy: float | None, seconds: float) -> float:
    """Token amount that looks like interest, not a deposit or a withdrawal."""
    if previous <= 0 or seconds <= 0 or current <= previous or apy is None:
        return 0.0
    expected = _expected(previous, apy, seconds)
    delta = current - previous
    if expected <= 0 or delta > expected * DEPOSIT_FACTOR:
        return 0.0
    return delta


def accrual_signed(previous: float, current: float, apy: float | None, seconds: float) -> float:
    """Net change that looks like yield, keeping small dips so price noise cancels out.

    A move larger than the deposit limit, up or down, is a deposit or a withdrawal.
    """
    if previous <= 0 or seconds <= 0 or apy is None:
        return 0.0
    expected = _expected(previous, apy, seconds)
    delta = current - previous
    if expected <= 0 or abs(delta) > expected * DEPOSIT_FACTOR:
        return 0.0
    return delta


def _month_key(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), BANGKOK).strftime("%Y-%m")


def _wallets_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    wallets = []
    for row in payload.get("wallets") or []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "Portafoglio")
        owner = str(row.get("owner") or "")
        wallets.append({
            "id": _wallet_id(owner, label),
            "label": label,
            "owner": owner,
            "total_usd": round(float(_num(row.get("total_usd")) or 0), 2),
        })
    if wallets:
        return wallets
    return []


def build(rows: list[dict[str, Any]] | None, *, now: int | None = None) -> dict[str, Any]:
    """Value series plus estimated interest. ``rows`` are history payloads with ts."""
    ordered = sorted(
        [row for row in (rows or []) if isinstance(row, dict) and row.get("ts") is not None],
        key=lambda row: int(row["ts"]),
    )
    points: list[dict[str, Any]] = []
    seen_wallets: dict[str, dict[str, str]] = {}
    indexed: list[tuple[int, dict[tuple[str, str, str, str, str], dict[str, float | None]]]] = []
    for row in ordered:
        payload = row
        total = _num(payload.get("total_usd"))
        if total is None:
            total = _num(payload.get("defi_usd")) or 0.0
        wallets = _wallets_from_payload(payload)
        for wallet in wallets:
            seen_wallets[wallet["id"]] = {"id": wallet["id"], "label": wallet["label"], "owner": wallet["owner"]}
        points.append({
            "ts": int(row["ts"]),
            "total_usd": round(float(total or 0), 2),
            "wallets": wallets,
        })
        indexed.append((int(row["ts"]), _index(payload.get("positions"))))

    latest_prices: dict[tuple[str, str, str, str, str], float] = {}
    for _ts, slots in reversed(indexed):
        for key, slot in slots.items():
            if key in latest_prices:
                continue
            price = _price(slot)
            if price is not None:
                latest_prices[key] = price

    eth_prices = [_eth_price(row, slots) for row, (_ts, slots) in zip(ordered, indexed)]
    latest_eth = next((price for price in reversed(eth_prices) if price), None)

    # (position key) -> month -> usd
    interest: dict[tuple[str, str, str, str, str], dict[str, float]] = {}

    def add(key: tuple[str, str, str, str, str], month: str, usd: float) -> None:
        bucket = interest.setdefault(key, {})
        bucket[month] = bucket.get(month, 0.0) + usd

    for (prev_ts, prev_slots), (next_ts, next_slots) in zip(indexed, indexed[1:]):
        seconds = next_ts - prev_ts
        if seconds <= 0:
            continue
        month = _month_key(next_ts)
        for key, prev in prev_slots.items():
            nxt = next_slots.get(key)
            if not nxt or prev.get("debt") or nxt.get("debt"):
                continue
            if is_exchange_rate_eth(key):
                continue
            gained = accrual_amount(
                float(prev.get("amount") or 0),
                float(nxt.get("amount") or 0),
                prev.get("apy") if isinstance(prev.get("apy"), (int, float)) else None,
                seconds,
            )
            if gained <= 0:
                continue
            price = latest_prices.get(key) or _price(nxt) or _price(prev)
            if not price:
                continue
            add(key, month, gained * price)

    # Exchange-rate staking tokens: growth in ETH units. Price noise moves both
    # ways, so each stretch between a deposit or a withdrawal is measured from
    # its start to its end instead of adding up hourly ups and downs.
    series: dict[tuple[str, str, str, str, str], list[tuple[int, float, float, float | None]]] = {}
    for index, (ts, slots) in enumerate(indexed):
        eth = eth_prices[index]
        if not eth:
            continue
        for key, slot in slots.items():
            if not is_exchange_rate_eth(key) or slot.get("debt"):
                continue
            price = _price(slot)
            amount = float(slot.get("amount") or 0)
            if price is None or amount <= 0:
                continue
            apy = slot.get("apy") if isinstance(slot.get("apy"), (int, float)) else None
            series.setdefault(key, []).append((ts, amount, amount * price / eth, apy))
    for key, pts in series.items():
        if not latest_eth or len(pts) < 2:
            continue
        segments: list[list[tuple[int, float, float, float | None]]] = [[pts[0]]]
        for prev, cur in zip(pts, pts[1:]):
            jump = False
            if prev[1] > 0:
                rel = cur[1] / prev[1] - 1.0
                expected_rel = _expected(1.0, prev[3], cur[0] - prev[0])
                if abs(rel) > max(RATE_JUMP_MIN, DEPOSIT_FACTOR * expected_rel):
                    jump = True
            if jump:
                segments.append([cur])
            else:
                segments[-1].append(cur)
        for seg in segments:
            if len(seg) < 2:
                continue
            gained = seg[-1][2] - seg[0][2]
            span = seg[-1][0] - seg[0][0]
            if span <= 0:
                continue
            # More than the deposit limit over the whole stretch is not yield.
            limit = _expected(seg[0][2], seg[0][3] if seg[0][3] else 3.0, span) * DEPOSIT_FACTOR
            if limit > 0 and abs(gained) > max(limit, seg[0][2] * RATE_JUMP_MIN):
                continue
            if not gained:
                continue
            # Split across months by time; each step lands in the month of its later snapshot.
            for a_, b_ in zip(seg, seg[1:]):
                share = (b_[0] - a_[0]) / span
                if share > 0:
                    add(key, _month_key(b_[0]), gained * share * latest_eth)

    moment = int(datetime.now(BANGKOK).timestamp() if now is None else now)
    current_month = _month_key(moment)

    # Sanity cap: a month cannot exceed CAP_FACTOR times what value x APY implies.
    caps = _month_caps(indexed)
    by_month_position: dict[str, list[tuple[tuple[str, str, str, str, str], float]]] = {}
    for key, months in interest.items():
        for month, usd in months.items():
            by_month_position.setdefault(month, []).append((key, usd))
    for month, items in by_month_position.items():
        total = sum(usd for _key, usd in items)
        cap = caps.get(month)
        if cap is not None and total > cap > 0:
            scale = cap / total
            for key, usd in items:
                interest[key][month] = usd * scale

    wallets: dict[tuple[str, str], dict[str, float]] = {}
    by_position = []
    month_totals: dict[str, float] = {}
    for key, months in sorted(interest.items()):
        months = {month: usd for month, usd in months.items() if usd >= 0.005}
        if not months:
            continue
        owner, label = key[0], key[1]
        wallet = wallets.setdefault((owner, label), {})
        for month, usd in months.items():
            wallet[month] = wallet.get(month, 0.0) + usd
        by_position.append({
            "wallet_id": _wallet_id(owner, label),
            "label": label,
            "owner": owner,
            "chain": key[2],
            "protocol": key[3],
            "asset": key[4],
            "current_month_usd": round(months.get(current_month, 0.0), 2),
            "months": [{"month": month, "usd": round(usd, 2)} for month, usd in sorted(months.items())],
        })
    by_wallet = []
    for (owner, label), months in sorted(wallets.items()):
        packed = [{"month": month, "usd": round(usd, 2)} for month, usd in sorted(months.items())]
        for item in packed:
            month_totals[item["month"]] = month_totals.get(item["month"], 0.0) + item["usd"]
        by_wallet.append({
            "id": _wallet_id(owner, label),
            "label": label,
            "owner": owner,
            "current_month_usd": round(months.get(current_month, 0.0), 2),
            "months": packed,
        })
    by_position.sort(key=lambda row: (-row["current_month_usd"], row["label"], row["protocol"], row["asset"]))
    months_out = [{"month": month, "usd": round(usd, 2)} for month, usd in sorted(month_totals.items())]
    return {
        "wallet_series": {
            "wallets": list(seen_wallets.values()),
            "points": points,
        },
        "realized_yield": {
            "estimate": True,
            "note": NOTE,
            "current_month_usd": round(month_totals.get(current_month, 0.0), 2),
            "months": months_out,
            "by_wallet": by_wallet,
            "by_position": by_position,
        },
    }


CAP_FACTOR = 2.5


def _eth_price(payload: dict[str, Any], slots: dict[tuple[str, str, str, str, str], dict[str, Any]]) -> float | None:
    """ETH price saved with the snapshot, or read from a position worth about 1 ETH."""
    stored = _num(payload.get("eth_usd"))
    if stored and stored > 0:
        return stored
    found = []
    for key, slot in slots.items():
        if slot.get("debt") or _asset(key) not in ETH_PEGGED_ASSETS:
            continue
        price = _price(slot)
        if price:
            found.append(price)
    if not found:
        return None
    found.sort()
    return found[len(found) // 2]


def _month_caps(
    indexed: list[tuple[int, dict[tuple[str, str, str, str, str], dict[str, Any]]]],
) -> dict[str, float]:
    """Upper bound per month: CAP_FACTOR x sum(value x APY) over the days the month was observed.

    The observed span runs from the last snapshot before the month (or the first
    one in it) to the last snapshot in the month, so a rebase that lands in one
    hourly step is still inside the bound.
    """
    spans: dict[str, list[float]] = {}
    rates: dict[str, list[float]] = {}
    prev_ts: int | None = None
    for ts, slots in indexed:
        month = _month_key(ts)
        span = spans.setdefault(month, [float(prev_ts if prev_ts is not None else ts), float(ts)])
        span[1] = float(ts)
        implied_year = 0.0
        for key, slot in slots.items():
            if slot.get("debt") or str(key[3] or "") == "Wallet":
                continue
            apy = slot.get("apy")
            value = float(slot.get("value") or 0)
            if not isinstance(apy, (int, float)) or apy <= 0 or value <= 0:
                continue
            implied_year += value * float(apy) / 100.0
        rates.setdefault(month, []).append(implied_year)
        prev_ts = ts
    caps: dict[str, float] = {}
    for month, (start, end) in spans.items():
        days = max((end - start) / DAY_SECONDS, MIN_EXPECTED_DAYS)
        yearly = sorted(rates.get(month) or [0.0])
        median = yearly[len(yearly) // 2]
        caps[month] = CAP_FACTOR * median * days / 365.25
    return caps


def _moment(now: int | None) -> int:
    if now is None:
        return int(time.time())
    try:
        return int(now)
    except (TypeError, ValueError):
        return int(time.time())


def _coverage_days(span_seconds: int) -> int:
    """Whole days of history. Under 24 hours is 0. A full week is 7."""
    span = int(span_seconds)
    if span < APY7_MIN_SPAN:
        return 0
    days = (span + APY7_DAY_SLACK) // DAY_SECONDS
    return max(1, min(APY7_DAYS, int(days)))


def _snapshot_apy(rows: list[dict[str, Any]]) -> float | None:
    """One reading for one hour. Several rows of the same position are USD-weighted."""
    weighted = 0.0
    base = 0.0
    plain: list[float] = []
    for row in rows:
        apy = _num(row.get("apy"))
        if apy is None:
            continue
        usd = _num(row.get("value_usd"))
        if usd is None:
            usd = _num(row.get("usd"))
        weight = abs(usd) if usd else 0.0
        if weight > 0:
            weighted += weight * apy
            base += weight
        else:
            plain.append(apy)
    if base > 0:
        return weighted / base
    if plain:
        return sum(plain) / len(plain)
    return None


def apy7_index(
    history_rows: list[dict[str, Any]] | None,
    *,
    now: int | None = None,
) -> dict[tuple[str, str, str, str, str], dict[str, Any]]:
    """Rolling 7-day mean APY for each position in one owner's hourly history.

    ``history_rows`` are payloads from ``get_history`` for a single bucket
    (``io``, ``moglie`` or ``tutti``). Null APY readings are skipped. Snapshots
    older than seven days are ignored. If the position's snapshots in that
    window span less than 24 hours, ``apy7`` is None and ``apy7_days`` is 0.
    Otherwise ``apy7`` is the mean of the non-null readings and ``apy7_days``
    is how many days that window actually covers, from 1 to 7.
    """
    moment = _moment(now)
    start = moment - APY7_DAYS * DAY_SECONDS
    buckets: dict[tuple[str, str, str, str, str], dict[int, list[dict[str, Any]]]] = {}
    for row in history_rows or []:
        if not isinstance(row, dict) or row.get("ts") is None:
            continue
        try:
            ts = int(row["ts"])
        except (TypeError, ValueError):
            continue
        if ts < start or ts > moment:
            continue
        grouped: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
        for pos in row.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            grouped.setdefault(_position_key(pos), []).append(pos)
        for key, poses in grouped.items():
            buckets.setdefault(key, {}).setdefault(ts, []).extend(poses)
    out: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for key, by_ts in buckets.items():
        stamps = sorted(by_ts)
        span = stamps[-1] - stamps[0] if len(stamps) > 1 else 0
        days = _coverage_days(span)
        readings: list[float] = []
        for ts in stamps:
            apy = _snapshot_apy(by_ts[ts])
            if apy is not None:
                readings.append(apy)
        average = round(sum(readings) / len(readings), 4) if readings and days else None
        out[key] = {"apy7": average, "apy7_days": days}
    return out


def attach_apy7(
    positions: list[dict[str, Any]] | None,
    history_rows: list[dict[str, Any]] | None,
    *,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Set ``apy7`` and ``apy7_days`` on each position. Missing history is null / 0."""
    index = apy7_index(history_rows, now=now)
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        found = index.get(_position_key(row))
        if found:
            row["apy7"] = found["apy7"]
            row["apy7_days"] = found["apy7_days"]
        else:
            row["apy7"] = None
            row["apy7_days"] = 0
    return positions or []
