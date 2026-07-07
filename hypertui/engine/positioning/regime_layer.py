from __future__ import annotations

import math
from dataclasses import replace
from typing import Any, Mapping

from .config import PositioningConfig
from .metrics import CoinMetrics
from .ranker import RankedCoin


def compute_market_regime(
    regime_metrics: Mapping[str, CoinMetrics],
    regime_maps: Mapping[str, Mapping[str, Any] | None],
    config: PositioningConfig,
) -> dict[str, Any]:
    """BTC/ETH regime read (section 9): harvestable fuel asymmetry + crowding.

    Caveat encoded here and in the output: HL positioning on BTC/ETH is a
    sample; price discovery is shared with Binance/CME/ETFs. This is a proxy
    until a cross-exchange overlay (CoinGlass) is added.
    """

    regime: dict[str, Any] = {
        "caveat": "HL-only sample; BTC/ETH price discovery is shared with other venues.",
        "fuel_ratio_threshold": config.regime_fuel_ratio_threshold,
        "conviction_factor": config.regime_conviction_factor,
    }
    for coin in config.regime_coins:
        key = coin.lower()
        metrics = regime_metrics.get(coin)
        map_payload = regime_maps.get(coin)
        downside_ratio = _downside_fuel_ratio(map_payload)
        if downside_ratio is None and metrics is not None:
            # Fallback when the map (orders layer) is unavailable: liq-only.
            below = metrics.fuel_below_usd
            above = metrics.fuel_above_usd
            if below is not None and above is not None and above > 0:
                downside_ratio = below / above
        regime[f"{key}_downside_fuel_ratio"] = (
            round(downside_ratio, 3) if isinstance(downside_ratio, float) else downside_ratio
        )
        regime[f"{key}_retail_crowding"] = metrics.retail_bias if metrics else None
        regime[f"{key}_crowding_stretch"] = metrics.crowding if metrics else None

    regime["cap_alt_longs"] = _breaches(regime, config, "downside")
    regime["cap_alt_shorts"] = _breaches_upside(regime, config)
    return regime


def apply_regime_caps(
    ranked: list[RankedCoin],
    regime: Mapping[str, Any],
    config: PositioningConfig,
) -> list[RankedCoin]:
    """Cap alt conviction when BTC fuel is stacked against the trade direction.

    Alts do not fight a BTC cascade: longs are damped when downside fuel
    dominates, shorts when upside fuel dominates. Regime coins themselves are
    left untouched. Raw conviction stays available in the run log.
    """

    cap_longs = bool(regime.get("cap_alt_longs"))
    cap_shorts = bool(regime.get("cap_alt_shorts"))
    if not cap_longs and not cap_shorts:
        return ranked
    factor = config.regime_conviction_factor
    regime_coins = {coin.upper() for coin in config.regime_coins}
    adjusted: list[RankedCoin] = []
    for row in ranked:
        if row.coin in regime_coins:
            adjusted.append(row)
            continue
        if (row.direction == "long" and cap_longs) or (
            row.direction == "short" and cap_shorts
        ):
            adjusted.append(replace(row, conviction=row.conviction * factor))
        else:
            adjusted.append(row)
    return adjusted


def _downside_fuel_ratio(map_payload: Mapping[str, Any] | None) -> float | str | None:
    """Harvestable (liq + stop) notional below vs above price from map readouts."""
    if not isinstance(map_payload, Mapping):
        return None
    sweep = ((map_payload.get("readouts") or {}).get("sweep_asymmetry")) or {}
    below = _number(sweep.get("harvestable_below_usd"))
    above = _number(sweep.get("harvestable_above_usd"))
    if below is None or above is None or (below == 0.0 and above == 0.0):
        return None
    if above == 0.0:
        return "inf"
    return below / above


def _breaches(regime: Mapping[str, Any], config: PositioningConfig, side: str) -> bool:
    ratio = regime.get("btc_downside_fuel_ratio")
    if ratio == "inf":
        return True
    value = _number(ratio)
    return value is not None and value >= config.regime_fuel_ratio_threshold


def _breaches_upside(regime: Mapping[str, Any], config: PositioningConfig) -> bool:
    ratio = regime.get("btc_downside_fuel_ratio")
    if ratio == "inf":
        return False
    value = _number(ratio)
    if value is None or value <= 0:
        return False
    # Mirror: upside fuel dominance is the inverse ratio breaching the threshold.
    return (1.0 / value) >= config.regime_fuel_ratio_threshold


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = ["apply_regime_caps", "compute_market_regime"]
