from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .config import PositioningConfig
from .metrics import CoinMetrics


# Metric -> (weight attribute, orientation for the LONG side, factor template).
# Orientation +1: a high cross-sectional rank argues for longs; -1: against.
RANKED_METRICS: tuple[tuple[str, int, str], ...] = (
    ("smart_bias", +1, "profitable cohorts lean {direction}"),
    ("sm_flow_24h", +1, "smart money 24h perp flow is {direction}"),
    ("retail_bias", -1, "retail crowd leans {direction} (fade)"),
    ("hlp_bias", -1, "HLP house book is {direction} (fade)"),
    ("fuel_asym", -1, "liquidation fuel is stacked {fuel_side} price"),
    ("crowding", -1, "funding is stretched with the crowd"),
    ("weak_hands", +1, "trapped crowd on the short side"),  # Phase 2, null for now
)


@dataclass(frozen=True)
class RankedCoin:
    coin: str
    direction: str  # long | short | neutral
    conviction: float  # 0-100
    long_score: float  # normalized [-1, 1]
    metrics: CoinMetrics
    ranks: dict[str, float | None]
    contributions: dict[str, float]
    top_factors: tuple[str, ...]
    coverage: float  # share of ranked metrics that were non-null
    screener_hint: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "coin": self.coin,
            "direction": self.direction,
            "conviction": round(self.conviction, 1),
            "long_score": round(self.long_score, 4),
            "metrics": self.metrics.to_dict(),
            "ranks": self.ranks,
            "contributions": {k: round(v, 4) for k, v in self.contributions.items()},
            "top_factors": list(self.top_factors),
            "coverage": round(self.coverage, 3),
            "screener_hint": dict(self.screener_hint),
        }


def rank_candidates(
    metrics: Sequence[CoinMetrics],
    config: PositioningConfig,
    *,
    screener_hints: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[RankedCoin]:
    """Cross-sectional ranking: candidates compete against each other per metric.

    Missing metric values stay out of that metric's ranking and the coin's
    weights are renormalized over the metrics it does have — never imputed.
    """

    hints = screener_hints or {}
    normalized_ranks: dict[str, dict[str, float]] = {}
    for name, _, _ in RANKED_METRICS:
        values = {
            item.coin: getattr(item, name)
            for item in metrics
            if getattr(item, name) is not None
        }
        normalized_ranks[name] = _normalized_rank(values)

    results: list[RankedCoin] = []
    for item in metrics:
        weighted_sum = 0.0
        weight_total = 0.0
        ranks: dict[str, float | None] = {}
        contributions: dict[str, float] = {}
        for name, orientation, _ in RANKED_METRICS:
            rank = normalized_ranks[name].get(item.coin)
            ranks[name] = round(rank, 4) if rank is not None else None
            if rank is None:
                continue
            weight = getattr(config.weights, name)
            # Centered rank in [-0.5, 0.5]; orientation flips fade metrics.
            contribution = weight * orientation * (rank - 0.5)
            contributions[name] = contribution
            weighted_sum += contribution
            weight_total += weight
        # spot_perp_div enters as a signed value directly (Phase 2; null now).
        if item.spot_perp_div is not None:
            weight = config.weights.spot_perp_div
            contribution = weight * 0.5 * _clamp(item.spot_perp_div, -1.0, 1.0)
            contributions["spot_perp_div"] = contribution
            weighted_sum += contribution
            weight_total += weight

        score = 2.0 * weighted_sum / weight_total if weight_total > 0 else 0.0
        score = _clamp(score, -1.0, 1.0)
        if score > config.neutral_score_band:
            direction = "long"
        elif score < -config.neutral_score_band:
            direction = "short"
        else:
            direction = "neutral"
        coverage = (
            sum(1 for name, _, _ in RANKED_METRICS if ranks.get(name) is not None)
            / len(RANKED_METRICS)
        )
        results.append(
            RankedCoin(
                coin=item.coin,
                direction=direction,
                conviction=abs(score) * 100.0,
                long_score=score,
                metrics=item,
                ranks=ranks,
                contributions=contributions,
                top_factors=_top_factors(item, contributions),
                coverage=coverage,
                screener_hint=dict(hints.get(item.coin) or {}),
            )
        )
    results.sort(key=lambda row: abs(row.long_score), reverse=True)
    return results


def _normalized_rank(values: Mapping[str, float]) -> dict[str, float]:
    """Rank values ascending and normalize to [0, 1]; ties share their mean rank."""
    if not values:
        return {}
    if len(values) == 1:
        return {coin: 0.5 for coin in values}
    ordered = sorted(values.items(), key=lambda pair: pair[1])
    ranks: dict[str, float] = {}
    index = 0
    while index < len(ordered):
        tie_end = index
        while tie_end + 1 < len(ordered) and ordered[tie_end + 1][1] == ordered[index][1]:
            tie_end += 1
        mean_rank = (index + tie_end) / 2.0
        for position in range(index, tie_end + 1):
            ranks[ordered[position][0]] = mean_rank / (len(ordered) - 1)
        index = tie_end + 1
    return ranks


def _top_factors(item: CoinMetrics, contributions: Mapping[str, float]) -> tuple[str, ...]:
    templates = {name: template for name, _, template in RANKED_METRICS}
    ordered = sorted(contributions.items(), key=lambda pair: abs(pair[1]), reverse=True)
    factors: list[str] = []
    for name, contribution in ordered[:3]:
        if abs(contribution) < 1e-9:
            continue
        value = getattr(item, name, None)
        template = templates.get(name, name)
        text = template.format(
            direction="long" if (value or 0) > 0 else "short",
            fuel_side="below" if (value or 0) > 0 else "above",
        )
        side = "supports longs" if contribution > 0 else "supports shorts"
        detail = f" [{name}={value:+.3f}]" if isinstance(value, float) else ""
        factors.append(f"{text} — {side}{detail}")
    return tuple(factors)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


__all__ = ["RANKED_METRICS", "RankedCoin", "rank_candidates"]
