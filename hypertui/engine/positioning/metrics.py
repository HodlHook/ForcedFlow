from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping

from .config import PositioningConfig
from .snapshots import SharedSnapshot


@dataclass(frozen=True)
class CoinMetrics:
    """Section-3 metrics for one coin. None = source missing; never imputed."""

    coin: str
    mark_px: float | None
    open_interest_notional: float | None
    retail_bias: float | None  # signed net / gross exposure of retail cohorts
    retail_gross_usd: float | None
    smart_bias: float | None  # same for profitable-PnL cohorts
    smart_gross_usd: float | None
    sm_flow_24h: float | None  # Nansen labeled SM net perp flow, USD
    sm_stance_usd: float | None  # SM longs USD + shorts USD (shorts negative)
    hlp_bias: float | None  # HLP signed notional / OI notional
    hlp_notional_usd: float | None
    fuel_asym: float | None  # (liq value below - above mark) / OI notional
    fuel_below_usd: float | None
    fuel_above_usd: float | None
    crowding: float | None  # funding percentile [0,1] x sign(retail_bias)
    funding_percentile: float | None
    oi_divergence: bool | None  # OI up while price flat over lookback
    spot_perp_div: float | None = None  # Phase 2
    weak_hands: float | None = None  # Phase 2

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_metrics(
    coin_snapshot: Mapping[str, Any],
    shared: SharedSnapshot,
    config: PositioningConfig,
) -> CoinMetrics:
    coin = str(coin_snapshot.get("coin") or "").strip().upper()
    context = shared.asset_contexts.get(coin) or {}
    mark_px = _number(context.get("mark_px"))
    oi_notional = _number(context.get("open_interest_notional"))

    retail_net, retail_gross = _cohort_exposure(
        coin_snapshot.get("segment_metrics"), config.retail_segment_ids
    )
    smart_net, smart_gross = _cohort_exposure(
        coin_snapshot.get("segment_metrics"), config.smart_segment_ids
    )
    retail_bias = retail_net / retail_gross if retail_gross else None
    smart_bias = smart_net / smart_gross if smart_gross else None

    screener = coin_snapshot.get("nansen_screener_sm")
    sm_flow = None
    sm_stance = None
    if isinstance(screener, Mapping):
        sm_flow = _number(screener.get("net_position_change"))
        longs = _number(screener.get("current_smart_money_position_longs_usd"))
        shorts = _number(screener.get("current_smart_money_position_shorts_usd"))
        if longs is not None or shorts is not None:
            # Shorts are reported negative by Nansen, so plain sum nets the book.
            sm_stance = (longs or 0.0) + (shorts or 0.0)

    hlp_notional = shared.hlp_positions.get(coin)
    hlp_bias = (
        hlp_notional / oi_notional
        if hlp_notional is not None and oi_notional
        else None
    )

    fuel_below, fuel_above = _liquidation_fuel(
        coin_snapshot.get("liquidation_heatmap"), mark_px, config.fuel_band_pct
    )
    fuel_asym = None
    if fuel_below is not None and fuel_above is not None and oi_notional:
        fuel_asym = (fuel_below - fuel_above) / oi_notional

    funding_now = _number(context.get("funding"))
    percentile = _funding_percentile(coin_snapshot.get("funding_history"), funding_now)
    crowding = None
    if percentile is not None and retail_bias is not None:
        # Percentile is centered so negative funding stretches count for shorts:
        # +1 = crowd pays peak funding in its own direction, -1 = opposite.
        crowding = (2.0 * percentile - 1.0) * _sign(retail_bias)

    spot_perp_div = _spot_perp_divergence(
        coin_snapshot.get("nansen_netflow"), retail_bias, config
    )

    from .map import weak_hands_metric  # local import to avoid a module cycle

    weak_hands = weak_hands_metric(coin_snapshot.get("positions_summary"))

    return CoinMetrics(
        coin=coin,
        mark_px=mark_px,
        open_interest_notional=oi_notional,
        retail_bias=_round(retail_bias),
        retail_gross_usd=_round(retail_gross),
        smart_bias=_round(smart_bias),
        smart_gross_usd=_round(smart_gross),
        sm_flow_24h=_round(sm_flow),
        sm_stance_usd=_round(sm_stance),
        hlp_bias=_round(hlp_bias),
        hlp_notional_usd=_round(hlp_notional),
        fuel_asym=_round(fuel_asym),
        fuel_below_usd=_round(fuel_below),
        fuel_above_usd=_round(fuel_above),
        crowding=_round(crowding),
        funding_percentile=_round(percentile),
        oi_divergence=_oi_divergence(coin_snapshot.get("position_metrics"), context, config),
        spot_perp_div=spot_perp_div,
        weak_hands=weak_hands,
    )


def _spot_perp_divergence(
    netflow_rows: Any,
    retail_bias: float | None,
    config: PositioningConfig,
) -> float | None:
    """Metric 7: SM spot flow against the retail perp crowd, in {-1, 0, +1}.

    +1 = SM accumulating spot while retail is net short perp (long signal);
    -1 = SM distributing while retail is net long. Null when the coin has no
    spot token / netflow data or retail bias is unknown.
    """
    if retail_bias is None or not isinstance(netflow_rows, (list, tuple)):
        return None
    total = 0.0
    found = False
    for row in netflow_rows:
        if not isinstance(row, Mapping):
            continue
        flow = _number(row.get("net_flow_24h_usd"))
        if flow is None:
            continue
        total += flow
        found = True
    if not found:
        return None
    if abs(total) < config.spot_perp_min_flow_usd or retail_bias == 0.0:
        return 0.0
    divergent = _sign(total) != _sign(retail_bias)
    return _sign(total) if divergent else 0.0


def _cohort_exposure(
    segment_metrics: Any,
    segment_ids: Iterable[int],
) -> tuple[float | None, float | None]:
    """Latest signed net and gross USD exposure summed over the given segments.

    Works on the segment-metrics export: per segment a columns/data matrix whose
    newest row carries totalPositionValue and totalPositionValueLong.
    """
    wanted = {int(sid) for sid in segment_ids}
    if not isinstance(segment_metrics, Mapping):
        return None, None
    net = 0.0
    gross = 0.0
    found = False
    for entry in segment_metrics.get("data") or ():
        if not isinstance(entry, Mapping):
            continue
        segment = entry.get("segment")
        if not isinstance(segment, Mapping) or _number(segment.get("id")) not in wanted:
            continue
        metrics = entry.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        columns = list(metrics.get("columns") or ())
        rows = metrics.get("data") or ()
        try:
            value_index = columns.index("totalPositionValue")
            long_index = columns.index("totalPositionValueLong")
            time_index = columns.index("timestamp")
        except ValueError:
            continue
        latest = None
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) <= max(
                value_index, long_index, time_index
            ):
                continue
            if latest is None or str(row[time_index]) > str(latest[time_index]):
                latest = row
        if latest is None:
            continue
        total = _number(latest[value_index])
        long_value = _number(latest[long_index])
        if total is None or long_value is None:
            continue
        short_value = total - long_value
        net += long_value - short_value
        gross += total
        found = True
    if not found:
        return None, None
    return net, gross


def _liquidation_fuel(
    heatmap: Any,
    mark_px: float | None,
    band_pct: float,
) -> tuple[float | None, float | None]:
    if not isinstance(heatmap, Mapping) or mark_px is None or mark_px <= 0:
        return None, None
    low = mark_px * (1.0 - band_pct)
    high = mark_px * (1.0 + band_pct)
    below = 0.0
    above = 0.0
    found = False
    for bin_row in heatmap.get("heatmap") or ():
        if not isinstance(bin_row, Mapping):
            continue
        start = _number(bin_row.get("priceBinStart"))
        end = _number(bin_row.get("priceBinEnd"))
        value = _number(bin_row.get("liquidationValue"))
        if start is None or end is None or value is None:
            continue
        found = True
        center = (start + end) / 2.0
        if low <= center < mark_px:
            below += value
        elif mark_px < center <= high:
            above += value
    if not found:
        return None, None
    return below, above


def _funding_percentile(
    history: Any,
    funding_now: float | None,
) -> float | None:
    if funding_now is None or not isinstance(history, (list, tuple)) or len(history) < 8:
        return None
    rates = [rate for rate in (_number(value) for value in history) if rate is not None]
    if len(rates) < 8:
        return None
    below = sum(1 for rate in rates if rate < funding_now)
    equal = sum(1 for rate in rates if rate == funding_now)
    return (below + 0.5 * equal) / len(rates)


def _oi_divergence(
    position_metrics: Any,
    context: Mapping[str, Any],
    config: PositioningConfig,
) -> bool | None:
    """OI rising while price flat over the lookback: crowding without conviction."""
    if not isinstance(position_metrics, Mapping):
        return None
    rows = [
        row
        for row in position_metrics.get("metrics") or ()
        if isinstance(row, Mapping) and _number(row.get("totalPositionValue")) is not None
    ]
    if len(rows) < 2:
        return None
    rows.sort(key=lambda row: str(row.get("createdAt") or ""))
    first = _number(rows[0].get("totalPositionValue"))
    last = _number(rows[-1].get("totalPositionValue"))
    if not first or last is None:
        return None
    oi_change = last / first - 1.0
    mark = _number(context.get("mark_px"))
    prev_day = _number(context.get("prev_day_px"))
    if mark is None or not prev_day:
        return None
    price_change = mark / prev_day - 1.0
    return bool(
        oi_change >= config.oi_divergence_min_oi_change
        and abs(price_change) <= config.oi_divergence_max_price_change
    )


def _sign(value: float) -> float:
    return 1.0 if value > 0 else -1.0 if value < 0 else 0.0


def _round(value: float | None, digits: int = 6) -> float | None:
    return round(value, digits) if value is not None else None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = ["CoinMetrics", "compute_metrics"]
