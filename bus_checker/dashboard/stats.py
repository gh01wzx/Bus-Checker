"""Pure calculations behind the dashboard. Rates are always ratios of summed counts."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

COUNT_COLUMNS = ("events", "on_time", "early", "late", "delay_sum_sec")
AUCKLAND = ZoneInfo("Pacific/Auckland")


def collection_coverage(
    volume: pd.DataFrame, start: date, end: date, feed: str = "trip_updates"
) -> tuple[int, int, int, datetime] | None:
    if volume.empty or "successful_api_slots" not in volume:
        return None
    rows = volume[volume["feed"] == feed]
    if rows.empty or rows["first_api_date"].isna().all():
        return None
    as_of = pd.Timestamp(rows["coverage_as_of"].max()).to_pydatetime().astimezone(UTC)
    # The first attempt alone does not establish coverage for the earlier part of that day.
    first = max(pd.Timestamp(rows["first_api_date"].min()).date(), pd.Timestamp(rows["collection_date"].min()).date())
    end = min(end, as_of.astimezone(AUCKLAND).date())
    day = max(start, first)
    slots = expected = days = 0
    observed = {pd.Timestamp(row.collection_date).date(): row.successful_api_slots for row in rows.itertuples()}
    while day <= end:
        midnight = datetime.combine(day, time(), AUCKLAND).astimezone(UTC)
        following = datetime.combine(day + timedelta(days=1), time(), AUCKLAND).astimezone(UTC)
        count = int((min(as_of, following) - midnight).total_seconds() // 300)
        if day > first or day in observed:
            expected += max(count, 0)
            slots += observed.get(day, 0)
            days += 1
        day += timedelta(days=1)
    return slots, expected, days, as_of


@dataclass(frozen=True)
class DelayBound:
    symbol: str
    seconds: float


def delay_estimate_text(value: float | DelayBound | None, *, unit: bool = True) -> str:
    if value is None:
        return "-"
    if isinstance(value, DelayBound):
        text = f"{value.symbol}{value.seconds / 60:g}"
    else:
        text = f"{value / 60:.1f}"
    return f"{text} min" if unit else text


def ratio(numerator: float, denominator: float) -> float | None:
    if denominator is None or denominator == 0 or pd.isna(denominator):
        return None
    return float(numerator) / float(denominator)


def with_rates(frame: pd.DataFrame) -> pd.DataFrame:
    """Add on_time_pct, early_pct, late_pct and mean_delay_sec from summed counts."""
    result = frame.copy()
    events = result["events"].where(result["events"] > 0)
    result["on_time_pct"] = 100 * result["on_time"] / events
    result["early_pct"] = 100 * result["early"] / events
    result["late_pct"] = 100 * result["late"] / events
    if "delay_sum_sec" in result:
        result["mean_delay_sec"] = result["delay_sum_sec"] / events
    return result


def rollup(frame: pd.DataFrame, keys: Sequence[str], extra: Iterable[str] = ()) -> pd.DataFrame:
    """Sum the count columns by ``keys`` and recompute rates. Never averages percentages."""
    columns = [c for c in (*COUNT_COLUMNS, *extra) if c in frame.columns]
    if frame.empty:
        empty = pd.DataFrame(columns=[*keys, *columns])
        return with_rates(empty) if "events" in columns else empty
    summed = frame.groupby(list(keys), dropna=False)[columns].sum().reset_index()
    return with_rates(summed)


def totals(frame: pd.DataFrame, extra: Iterable[str] = ()) -> dict[str, float | None]:
    columns = [c for c in (*COUNT_COLUMNS, *extra) if c in frame.columns]
    sums = {c: float(frame[c].sum()) if not frame.empty else 0.0 for c in columns}
    events = sums.get("events", 0.0)
    sums["on_time_pct"] = _pct(sums.get("on_time", 0.0), events)
    sums["late_pct"] = _pct(sums.get("late", 0.0), events)
    sums["early_pct"] = _pct(sums.get("early", 0.0), events)
    sums["mean_delay_sec"] = ratio(sums.get("delay_sum_sec", 0.0), events)
    return sums


def _pct(numerator: float, denominator: float) -> float | None:
    value = ratio(numerator, denominator)
    return None if value is None else 100 * value


def histogram_quantiles(
    buckets: pd.Series,
    counts: pd.Series,
    quantiles: Sequence[float] = (0.5, 0.9, 0.95),
    *,
    limits: tuple[int, int] = (-15, 30),
) -> dict[float, float | DelayBound | None]:
    """Approximate delay quantiles (seconds) from one-minute histogram buckets.

    Bucket ``b`` holds delays in ``[60*b, 60*(b+1))`` seconds; edge buckets hold the clamped
    tails. Values are linearly interpolated inside the bucket.
    """
    frame = (
        pd.DataFrame({"bucket": buckets.to_numpy(), "count": counts.to_numpy()})
        .groupby("bucket", as_index=False)["count"]
        .sum()
        .sort_values("bucket")
    )
    total = float(frame["count"].sum())
    result: dict[float, float | DelayBound | None] = {}
    if total <= 0:
        return dict.fromkeys(quantiles)
    cumulative = frame["count"].cumsum().to_numpy()
    starts = frame["bucket"].to_numpy()
    sizes = frame["count"].to_numpy()
    for q in quantiles:
        target = q * total
        index = int((cumulative >= target).argmax())
        if starts[index] == limits[0]:
            result[q] = DelayBound("<", (limits[0] + 1) * 60)
            continue
        if starts[index] == limits[1]:
            result[q] = DelayBound("≥", limits[1] * 60)
            continue
        before = cumulative[index] - sizes[index]
        fraction = (target - before) / sizes[index] if sizes[index] else 0.0
        result[q] = float((starts[index] + fraction) * 60)
    return result


def delay_std(events: float, total: float, squares: float) -> float | None:
    if not events or events < 2:
        return None
    variance = (squares - total * total / events) / (events - 1)
    return math.sqrt(max(variance, 0.0))


def change(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return current - previous
