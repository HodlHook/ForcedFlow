from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from .config import PositioningConfig


STOP_ORDER_TYPES = ("Stop Limit", "Stop Market")
TP_ORDER_TYPES = ("Take Profit Limit", "Take Profit Market")
MAP_SCHEMA_VERSION = "qualla-positioning.map/v1"


def summarize_positions(
    rows: Iterable[Mapping[str, Any]],
    *,
    mark_px: float,
    config: PositioningConfig,
    exclude_addresses: set[str] | None = None,
    smart_overrides: set[str] | None = None,
) -> dict[str, Any]:
    """Cohort entry-basis aggregates from the full open-positions export.

    Produces, per cohort (retail = size segments, smart = PnL segments) and
    side: notional, notional-weighted entry (pain/defense line), underwater
    notional, and position count. Also emits the largest short positions,
    which the carry detector cross-checks against spot balances, and the
    largest positions overall, which feed identity resolution.

    `smart_overrides` (identity-resolved smart money) join the smart cohort
    regardless of their PnL segment; `exclude_addresses` (carry farmers)
    leave it.
    """
    excluded = {address.casefold() for address in (exclude_addresses or set())}
    overrides = {address.casefold() for address in (smart_overrides or set())}
    retail_ids = {int(v) for v in config.retail_segment_ids}
    smart_ids = {int(v) for v in config.smart_segment_ids}
    books: dict[tuple[str, str], dict[str, float]] = {}
    largest_shorts: list[dict[str, Any]] = []
    largest_positions: list[dict[str, Any]] = []

    for row in rows:
        side = str(row.get("side") or "").strip().lower()
        if side not in ("long", "short"):
            continue
        value = _number(row.get("value"))
        entry = _number(row.get("entryPrice"))
        if value is None or value <= 0 or entry is None or entry <= 0:
            continue
        address = str(row.get("address") or "").strip().casefold()
        size_segment = _int(row.get("profile_sizeSegmentId"))
        pnl_segment = _int(row.get("profile_perpPnlSegmentId"))
        cohorts = []
        if size_segment in retail_ids:
            cohorts.append("retail")
        if (pnl_segment in smart_ids or address in overrides) and address not in excluded:
            cohorts.append("smart")
        if value >= config.identity_min_position_usd:
            largest_positions.append(
                {
                    "address": str(row.get("address") or ""),
                    "side": side,
                    "value_usd": value,
                    "entry_price": entry,
                    "pnl_segment": pnl_segment,
                    "size_segment": size_segment,
                    "cohort_smart": "smart" in cohorts,
                }
            )
        underwater = entry < mark_px if side == "short" else entry > mark_px
        for cohort in cohorts:
            book = books.setdefault(
                (cohort, side),
                {"notional": 0.0, "entry_weighted": 0.0, "underwater": 0.0, "count": 0.0},
            )
            book["notional"] += value
            book["entry_weighted"] += entry * value
            book["count"] += 1
            if underwater:
                book["underwater"] += value
        if side == "short" and value >= config.carry_min_short_usd:
            largest_shorts.append(
                {
                    "address": str(row.get("address") or ""),
                    "value_usd": value,
                    "size": _number(row.get("size")),
                    "entry_price": entry,
                }
            )

    largest_shorts.sort(key=lambda item: item["value_usd"], reverse=True)
    largest_positions.sort(key=lambda item: item["value_usd"], reverse=True)
    summary: dict[str, Any] = {"mark_px": mark_px, "books": {}}
    for (cohort, side), book in books.items():
        notional = book["notional"]
        summary["books"][f"{cohort}_{side}"] = {
            "notional_usd": round(notional, 2),
            "entry_vwap": round(book["entry_weighted"] / notional, 8) if notional else None,
            "underwater_share": round(book["underwater"] / notional, 4) if notional else None,
            "position_count": int(book["count"]),
        }
    summary["largest_shorts"] = largest_shorts[: max(20, config.carry_max_wallet_checks)]
    summary["largest_positions"] = largest_positions[:20]
    return summary


def build_stop_tp_walls(
    orders: Iterable[Mapping[str, Any]],
    *,
    mark_px: float,
    config: PositioningConfig,
) -> dict[str, Any]:
    """Histogram of resting trigger-order notional per price bin.

    Split by order intent: stop vs take-profit and reduce (closing a position)
    vs increase. Full-position TP/SLs report size 0 and cannot be sized; they
    are counted separately so the unsized share is visible.
    """
    band = config.map_price_band_pct
    bin_pct = config.map_price_bin_pct
    low = mark_px * (1.0 - band)
    high = mark_px * (1.0 + band)
    bins: dict[int, dict[str, Any]] = {}
    unsized = {"stop": 0, "take_profit": 0}

    for order in orders:
        if not order.get("isTrigger"):
            continue
        if order.get("untriggered") is False:
            continue
        order_type = str(order.get("orderType") or "")
        if order_type in STOP_ORDER_TYPES:
            kind = "stop"
        elif order_type in TP_ORDER_TYPES:
            kind = "take_profit"
        else:
            continue
        trigger_px = _number(order.get("triggerPx"))
        if trigger_px is None or trigger_px <= 0 or not (low <= trigger_px <= high):
            continue
        size = _number(order.get("sz")) or 0.0
        if size <= 0:
            unsized[kind] += 1
            continue
        notional = size * trigger_px
        intent = "reduce" if order.get("reduceOnly") else "increase"
        # Side A = sell when triggered, B = buy.
        flow = "sell" if str(order.get("side")) == "A" else "buy"
        index = int(math.floor((trigger_px / mark_px - 1.0) / bin_pct))
        entry = bins.setdefault(
            index,
            {
                "price_low": round(mark_px * (1.0 + index * bin_pct), 8),
                "price_high": round(mark_px * (1.0 + (index + 1) * bin_pct), 8),
                "stop_sell_usd": 0.0,
                "stop_buy_usd": 0.0,
                "tp_sell_usd": 0.0,
                "tp_buy_usd": 0.0,
                "reduce_usd": 0.0,
                "increase_usd": 0.0,
                "order_count": 0,
            },
        )
        entry[f"{'stop' if kind == 'stop' else 'tp'}_{flow}_usd"] += notional
        entry[f"{intent}_usd"] += notional
        entry["order_count"] += 1

    rows = [bins[index] for index in sorted(bins)]
    for row in rows:
        for key, value in row.items():
            if key.endswith("_usd"):
                row[key] = round(value, 2)
    return {"bins": rows, "unsized_position_tpsl_counts": unsized}


def build_positioning_map(
    coin: str,
    *,
    mark_px: float,
    liquidation_heatmap: Any,
    orders: Iterable[Mapping[str, Any]] | None,
    positions_summary: Mapping[str, Any] | None,
    config: PositioningConfig,
    hlp_notional_usd: float | None = None,
    sm_flow_24h_usd: float | None = None,
    snapshot_at: datetime | None = None,
) -> dict[str, Any]:
    """Assemble the forward-looking map payload (section 8) for one coin."""

    stamp = snapshot_at or datetime.now(timezone.utc)
    fuel = _fuel_layer(liquidation_heatmap, mark_px, config)
    walls = (
        build_stop_tp_walls(orders, mark_px=mark_px, config=config)
        if orders is not None
        else None
    )
    books = dict((positions_summary or {}).get("books") or {})
    pain_lines = _entry_bands(books, "retail")
    defense_lines = _entry_bands(books, "smart")
    readouts = _readouts(
        mark_px=mark_px,
        fuel_bins=fuel,
        walls=walls,
        books=books,
        config=config,
    )
    return {
        "schema_version": MAP_SCHEMA_VERSION,
        "coin": coin,
        "snapshot_at": stamp.isoformat().replace("+00:00", "Z"),
        "stale_after_minutes": config.stale_map_minutes,
        "mark_px": mark_px,
        "layers": {
            "liquidation_fuel": fuel,
            "stop_tp_walls": walls,
            "pain_lines": pain_lines,
            "defense_lines": defense_lines,
        },
        "annotations": {
            "hlp_notional_usd": hlp_notional_usd,
            "sm_flow_24h_usd": sm_flow_24h_usd,
        },
        "readouts": readouts,
    }


def map_is_stale(map_payload: Mapping[str, Any], now: datetime | None = None) -> bool:
    stamp = _parse_timestamp(map_payload.get("snapshot_at"))
    if stamp is None:
        return True
    minutes = _number(map_payload.get("stale_after_minutes")) or 45.0
    return (now or datetime.now(timezone.utc)) - stamp > timedelta(minutes=minutes)


def weak_hands_metric(positions_summary: Mapping[str, Any] | None) -> float | None:
    """Metric 8: trapped-crowd differential in [-1, 1].

    Positive = retail shorts are more underwater than retail longs (squeeze
    fuel for longs); negative = trapped longs (capitulation fuel for shorts).
    """
    if not isinstance(positions_summary, Mapping):
        return None
    books = positions_summary.get("books") or {}
    long_book = books.get("retail_long") or {}
    short_book = books.get("retail_short") or {}
    long_share = _number(long_book.get("underwater_share"))
    short_share = _number(short_book.get("underwater_share"))
    if long_share is None and short_share is None:
        return None
    return round((short_share or 0.0) - (long_share or 0.0), 4)


def _fuel_layer(
    heatmap: Any, mark_px: float, config: PositioningConfig
) -> list[dict[str, Any]] | None:
    if not isinstance(heatmap, Mapping) or mark_px <= 0:
        return None
    low = mark_px * (1.0 - config.map_price_band_pct)
    high = mark_px * (1.0 + config.map_price_band_pct)
    rows = []
    for bin_row in heatmap.get("heatmap") or ():
        if not isinstance(bin_row, Mapping):
            continue
        start = _number(bin_row.get("priceBinStart"))
        end = _number(bin_row.get("priceBinEnd"))
        value = _number(bin_row.get("liquidationValue"))
        if start is None or end is None or value is None:
            continue
        center = (start + end) / 2.0
        if not (low <= center <= high):
            continue
        rows.append(
            {
                "price_low": start,
                "price_high": end,
                "liquidation_usd": round(value, 2),
                "position_count": _int(bin_row.get("positionsCount")),
                "most_impacted_segment": _int(bin_row.get("mostImpactedSegment")),
                "side": "below" if center < mark_px else "above",
            }
        )
    return rows or None


def _entry_bands(books: Mapping[str, Any], cohort: str) -> list[dict[str, Any]] | None:
    bands = []
    for side in ("long", "short"):
        book = books.get(f"{cohort}_{side}")
        if not isinstance(book, Mapping) or book.get("entry_vwap") is None:
            continue
        bands.append(
            {
                "cohort": cohort,
                "side": side,
                "entry_vwap": book["entry_vwap"],
                "notional_usd": book.get("notional_usd"),
                "underwater_share": book.get("underwater_share"),
                "position_count": book.get("position_count"),
                # Aggregated exports carry high confidence; entry basis derived
                # from the positions file is exact but point-in-time.
                "confidence": "high",
            }
        )
    return bands or None


def _readouts(
    *,
    mark_px: float,
    fuel_bins: list[dict[str, Any]] | None,
    walls: Mapping[str, Any] | None,
    books: Mapping[str, Any],
    config: PositioningConfig,
) -> dict[str, Any]:
    band = config.sweep_band_pct
    low = mark_px * (1.0 - band)
    high = mark_px * (1.0 + band)

    liq_below = liq_above = 0.0
    for row in fuel_bins or ():
        center = (row["price_low"] + row["price_high"]) / 2.0
        if low <= center < mark_px:
            liq_below += row["liquidation_usd"]
        elif mark_px < center <= high:
            liq_above += row["liquidation_usd"]

    stop_below = stop_above = 0.0
    for row in (walls or {}).get("bins") or ():
        center = (row["price_low"] + row["price_high"]) / 2.0
        stops = row["stop_sell_usd"] + row["stop_buy_usd"]
        if low <= center < mark_px:
            stop_below += stops
        elif mark_px < center <= high:
            stop_above += stops

    harvest_below = liq_below + stop_below
    harvest_above = liq_above + stop_above
    if harvest_below == 0.0 and harvest_above == 0.0:
        verdict = None
        ratio = None
    else:
        ratio = harvest_below / harvest_above if harvest_above > 0 else math.inf
        if ratio > 1.25:
            verdict = "path of least resistance: down"
        elif ratio < 0.8:
            verdict = "path of least resistance: up"
        else:
            verdict = "balanced sweep fuel"

    defenses = []
    for side in ("long", "short"):
        book = books.get(f"smart_{side}")
        if isinstance(book, Mapping) and book.get("entry_vwap"):
            defenses.append(
                {
                    "level": book["entry_vwap"],
                    "cohort": "smart",
                    "side": side,
                    "notional_usd": book.get("notional_usd"),
                }
            )
    nearest_below = max(
        (d for d in defenses if d["level"] < mark_px),
        key=lambda d: d["level"],
        default=None,
    )
    nearest_above = min(
        (d for d in defenses if d["level"] > mark_px),
        key=lambda d: d["level"],
        default=None,
    )

    def _share(book_key: str) -> float | None:
        book = books.get(book_key)
        return _number(book.get("underwater_share")) if isinstance(book, Mapping) else None

    return {
        "sweep_asymmetry": {
            "band_pct": band,
            "harvestable_below_usd": round(harvest_below, 2),
            "harvestable_above_usd": round(harvest_above, 2),
            "ratio_below_over_above": (
                round(ratio, 3) if ratio not in (None, math.inf) else ratio and "inf"
            ),
            "verdict": verdict,
        },
        "nearest_defended_level": {"below": nearest_below, "above": nearest_above},
        "underwater_share": {
            "retail_long": _share("retail_long"),
            "retail_short": _share("retail_short"),
        },
    }


def _parse_timestamp(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = [
    "MAP_SCHEMA_VERSION",
    "build_positioning_map",
    "build_stop_tp_walls",
    "map_is_stale",
    "summarize_positions",
    "weak_hands_metric",
]
