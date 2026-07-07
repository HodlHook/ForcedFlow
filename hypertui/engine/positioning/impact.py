from __future__ import annotations

import math
from typing import Any, Mapping

from .config import PositioningConfig


MODEL_VERSION = "impact-sqrt-v1"


def estimate_impact(
    notional_usd: float,
    *,
    coin: str,
    adv_usd: float | None,
    depth_usd_at_band: float | None,
    config: PositioningConfig,
    sigma_daily: float | None = None,
) -> dict[str, Any] | None:
    """Expected |price impact| of forcing `notional_usd` through the market.

    Default model is the square-root law dP% = k * sigma_daily * sqrt(Y/ADV)
    (Almgren/BARRA form: participation scaled by daily volatility). k defaults
    to config.impact_k until per-coin calibration from logged cascade events
    exists (config.impact_k_per_coin). The low/high bracket from k_low/k_high
    is mandatory — impact models are rough, so ranges, not point estimates.

    A linear depth-based estimate (Y / resting depth within the band) is
    reported alongside as a bootstrap sanity check when L2 data is available.
    """
    if notional_usd is None or notional_usd <= 0:
        return None
    result: dict[str, Any] = {
        "model_version": MODEL_VERSION,
        "notional_usd": round(notional_usd, 2),
    }
    if adv_usd and adv_usd > 0:
        k = config.impact_k_per_coin.get(coin, config.impact_k)
        sigma = sigma_daily if sigma_daily and sigma_daily > 0 else config.impact_sigma_fallback
        base = sigma * math.sqrt(notional_usd / adv_usd)
        result["sqrt_law"] = {
            "k": k,
            "sigma_daily": round(sigma, 5),
            "impact_pct_low": round(config.impact_k_low * base, 6),
            "impact_pct_mid": round(k * base, 6),
            "impact_pct_high": round(config.impact_k_high * base, 6),
        }
    if depth_usd_at_band and depth_usd_at_band > 0:
        result["depth_linear"] = {
            "band_pct": config.impact_depth_band_pct,
            "depth_usd": round(depth_usd_at_band, 2),
            "impact_pct": round(
                config.impact_depth_band_pct * notional_usd / depth_usd_at_band, 5
            ),
        }
    if "sqrt_law" not in result and "depth_linear" not in result:
        return None
    return result


def impact_mid_pct(estimate: Mapping[str, Any] | None) -> float | None:
    """The point estimate used for cascade propagation decisions."""
    if not isinstance(estimate, Mapping):
        return None
    sqrt_law = estimate.get("sqrt_law")
    if isinstance(sqrt_law, Mapping) and sqrt_law.get("impact_pct_mid") is not None:
        return float(sqrt_law["impact_pct_mid"])
    depth = estimate.get("depth_linear")
    if isinstance(depth, Mapping) and depth.get("impact_pct") is not None:
        return float(depth["impact_pct"])
    return None


def depth_within_band(
    l2_frame: Any,
    *,
    mark_px: float,
    band_pct: float,
    side: str,
) -> float | None:
    """Resting notional within band_pct of mark on the side a forced flow hits.

    `side` is the flow direction: "sell" consumes bids, "buy" consumes asks.
    Accepts the normalized l2_book DataFrame from qualla.hyperliquid.
    """
    if l2_frame is None or mark_px <= 0:
        return None
    book_side = "bid" if side == "sell" else "ask"
    try:
        frame = l2_frame[l2_frame["side"] == book_side]
    except (KeyError, TypeError):
        return None
    if frame.empty:
        return None
    low = mark_px * (1.0 - band_pct)
    high = mark_px * (1.0 + band_pct)
    total = 0.0
    for _, row in frame.iterrows():
        price = float(row["price"])
        if low <= price <= high:
            total += float(row["notional"])
    return total if total > 0 else None


__all__ = ["MODEL_VERSION", "depth_within_band", "estimate_impact", "impact_mid_pct"]
