from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from .config import PositioningConfig
from .impact import estimate_impact, impact_mid_pct


FLOW_SCHEMA_VERSION = "qualla-positioning.flow/v1"


def liquidation_levels_from_positions(
    positions: Iterable[Mapping[str, Any]],
    *,
    mark_px: float,
) -> list[tuple[float, float]]:
    """(liquidation_price, notional) pairs from the full positions export.

    Long liquidations sit below mark, short liquidations above; positions with
    absent/absurd liquidation prices (deep-collateral accounts) are skipped.
    """
    levels: list[tuple[float, float]] = []
    for row in positions:
        liq_px = _number(row.get("liquidationPrice"))
        value = _number(row.get("value"))
        side = str(row.get("side") or "").lower()
        if liq_px is None or liq_px <= 0 or value is None or value <= 0:
            continue
        if side == "long" and liq_px >= mark_px:
            continue
        if side == "short" and liq_px <= mark_px:
            continue
        levels.append((liq_px, value))
    return levels


def liquidation_levels_from_heatmap(
    heatmap: Any,
    *,
    mark_px: float,
) -> list[tuple[float, float]]:
    """Fallback fuel source when the positions export is unavailable."""
    levels: list[tuple[float, float]] = []
    if not isinstance(heatmap, Mapping):
        return levels
    for bin_row in heatmap.get("heatmap") or ():
        if not isinstance(bin_row, Mapping):
            continue
        start = _number(bin_row.get("priceBinStart"))
        end = _number(bin_row.get("priceBinEnd"))
        value = _number(bin_row.get("liquidationValue"))
        if start is None or end is None or value is None or value <= 0:
            continue
        levels.append(((start + end) / 2.0, value))
    return levels


def build_cascade_ladder(
    coin: str,
    *,
    mark_px: float,
    liq_levels: list[tuple[float, float]],
    adv_usd: float | None,
    oi_notional: float | None,
    depth_below_usd: float | None,
    depth_above_usd: float | None,
    config: PositioningConfig,
    sigma_daily: float | None = None,
) -> dict[str, Any]:
    """10.1: walk price in flow_step_pct increments in both directions.

    At each step, accumulate the liquidation notional whose trigger sits in
    that step; its estimated impact decides whether the move reaches the next
    step (self-sustaining) or stalls (absorbed). Output is the if-then ladder:
    cascade start levels, projected terminal levels, forced notional totals.
    """
    down = _walk(
        coin,
        mark_px=mark_px,
        liq_levels=liq_levels,
        direction=-1,
        adv_usd=adv_usd,
        depth_usd=depth_below_usd,
        config=config,
        sigma_daily=sigma_daily,
    )
    up = _walk(
        coin,
        mark_px=mark_px,
        liq_levels=liq_levels,
        direction=+1,
        adv_usd=adv_usd,
        depth_usd=depth_above_usd,
        config=config,
        sigma_daily=sigma_daily,
    )
    adl_risk = None
    if oi_notional and oi_notional > 0:
        worst = max(down["total_triggered_usd"], up["total_triggered_usd"])
        adl_risk = worst / oi_notional >= config.flow_adl_oi_fraction
    return {
        "coin": coin,
        "mark_px": mark_px,
        "step_pct": config.flow_step_pct,
        "down": down,
        "up": up,
        # ADL: in extreme cascades HL force-closes opposite-side winners too,
        # amplifying beyond the visible fuel.
        "adl_risk": adl_risk,
    }


def _walk(
    coin: str,
    *,
    mark_px: float,
    liq_levels: list[tuple[float, float]],
    direction: int,
    adv_usd: float | None,
    depth_usd: float | None,
    config: PositioningConfig,
    sigma_daily: float | None = None,
) -> dict[str, Any]:
    step_pct = config.flow_step_pct
    steps: list[dict[str, Any]] = []
    cascades: list[dict[str, Any]] = []
    cumulative = 0.0
    active: dict[str, Any] | None = None

    for index in range(1, config.flow_max_steps + 1):
        near = mark_px * (1.0 + direction * step_pct * (index - 1))
        far = mark_px * (1.0 + direction * step_pct * index)
        low, high = (min(near, far), max(near, far))
        triggered = sum(
            value
            for price, value in liq_levels
            if low < price <= high or (index == 1 and price == near)
        )
        cumulative += triggered
        impact = estimate_impact(
            triggered,
            coin=coin,
            adv_usd=adv_usd,
            depth_usd_at_band=depth_usd,
            config=config,
            sigma_daily=sigma_daily,
        )
        mid = impact_mid_pct(impact) or 0.0
        self_sustaining = mid >= step_pct and triggered >= config.flow_min_cluster_usd
        steps.append(
            {
                "step": index,
                "price": round(far, 8),
                "triggered_usd": round(triggered, 2),
                "cumulative_usd": round(cumulative, 2),
                "impact": impact,
                "self_sustaining": self_sustaining,
            }
        )
        if self_sustaining and active is None:
            active = {
                "start_price": round(near, 8),
                "start_step": index,
                "forced_usd": 0.0,
            }
        if active is not None:
            active["forced_usd"] += triggered
            if not self_sustaining:
                active["terminal_price"] = round(far, 8)
                active["terminal_step"] = index
                active["forced_usd"] = round(active["forced_usd"], 2)
                cascades.append(active)
                active = None
    if active is not None:
        # Still self-sustaining at the walk boundary: terminal unknown, beyond range.
        active["terminal_price"] = None
        active["terminal_step"] = None
        active["forced_usd"] = round(active["forced_usd"], 2)
        active["open_ended"] = True
        cascades.append(active)

    return {
        "direction": "down" if direction < 0 else "up",
        "steps": steps,
        "cascades": cascades,
        "total_triggered_usd": round(cumulative, 2),
    }


def build_sweep_scenarios(
    coin: str,
    *,
    mark_px: float,
    map_payload: Mapping[str, Any],
    adv_usd: float | None,
    depth_below_usd: float | None,
    depth_above_usd: float | None,
    config: PositioningConfig,
    sigma_daily: float | None = None,
) -> list[dict[str, Any]]:
    """10.5: if-then ladder for resting stop shelves from the map walls.

    "Sweep of shelf at X triggers $Y stop-market flow, impact dP%, landing
    on/off a defense band" — landing near a smart-cohort entry band classifies
    as wick-reversal candidate, otherwise continuation risk.
    """
    walls = ((map_payload.get("layers") or {}).get("stop_tp_walls")) or {}
    bins = walls.get("bins") or ()
    defenses = ((map_payload.get("layers") or {}).get("defense_lines")) or ()
    defense_levels = [
        float(band["entry_vwap"])
        for band in defenses
        if isinstance(band, Mapping) and band.get("entry_vwap")
    ]
    shelves: list[dict[str, Any]] = []
    for bin_row in bins:
        if not isinstance(bin_row, Mapping):
            continue
        stop_usd = float(bin_row.get("stop_sell_usd") or 0.0) + float(
            bin_row.get("stop_buy_usd") or 0.0
        )
        if stop_usd < config.sweep_min_shelf_usd:
            continue
        center = (float(bin_row["price_low"]) + float(bin_row["price_high"])) / 2.0
        shelves.append({"price": center, "stop_usd": stop_usd})
    shelves.sort(key=lambda shelf: shelf["stop_usd"], reverse=True)

    scenarios: list[dict[str, Any]] = []
    for shelf in shelves[: config.sweep_max_scenarios]:
        below = shelf["price"] < mark_px
        impact = estimate_impact(
            shelf["stop_usd"],
            coin=coin,
            adv_usd=adv_usd,
            depth_usd_at_band=depth_below_usd if below else depth_above_usd,
            config=config,
            sigma_daily=sigma_daily,
        )
        mid = impact_mid_pct(impact) or 0.0
        landing = shelf["price"] * (1.0 - mid) if below else shelf["price"] * (1.0 + mid)
        near_defense = any(
            min(shelf["price"], landing) * 0.999
            <= level
            <= max(shelf["price"], landing) * 1.001
            for level in defense_levels
        )
        scenarios.append(
            {
                "trigger_price": round(shelf["price"], 8),
                "side": "below" if below else "above",
                "stop_flow_usd": round(shelf["stop_usd"], 2),
                "impact": impact,
                "projected_landing": round(landing, 8),
                "lands_on_defense": near_defense,
                "classification": (
                    "wick-reversal candidate" if near_defense else "continuation risk"
                ),
            }
        )
    return scenarios


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = [
    "FLOW_SCHEMA_VERSION",
    "build_cascade_ladder",
    "build_sweep_scenarios",
    "liquidation_levels_from_heatmap",
    "liquidation_levels_from_positions",
]
