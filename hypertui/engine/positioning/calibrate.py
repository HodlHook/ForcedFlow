from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..config import DEFAULT_DATA_DIR
from .config import PositioningConfig, load_config, positioning_dir
from .ranker import RANKED_METRICS
from .store import PositioningStore


REPORT_SCHEMA_VERSION = "qualla-positioning.calibration/v1"


def run_calibration_report(
    *,
    config: PositioningConfig | None = None,
    data_dir: Path = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Grade the system against its own logged predictions.

    Reports (a) per-metric cross-sectional rank correlation with forward
    returns, (b) performance by ranked direction, (c) realized-vs-predicted
    impact ratios per coin. Suggestions (weights, per-coin impact k) only
    appear once the sample-size gates pass; the report NEVER mutates config —
    apply suggestions manually in data/positioning/config.json.
    """
    config = config or load_config()
    base_dir = positioning_dir(data_dir)
    store = PositioningStore(base_dir / "positioning.db")

    coin_runs = store.completed_coin_runs()
    run_days = len({row["created_at"][:10] for row in coin_runs})
    metric_stats = _metric_information(coin_runs)
    direction_stats = _direction_performance(coin_runs)

    scenarios = store.realized_flow_scenarios()
    impact_stats, k_suggestions = _impact_calibration(scenarios, config)

    weight_suggestions = None
    if run_days >= config.calibration_min_runs:
        weight_suggestions = _suggest_weights(metric_stats)

    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "sample": {
            "coin_runs_with_returns": len(coin_runs),
            "distinct_run_days": run_days,
            "realized_flow_scenarios": len(scenarios),
            "min_run_days_for_weights": config.calibration_min_runs,
            "min_scenarios_for_impact_k": config.calibration_min_scenarios,
        },
        "metric_information": metric_stats,
        "direction_performance": direction_stats,
        "impact_calibration": impact_stats,
        "suggested_weights": weight_suggestions,
        "suggested_impact_k_per_coin": k_suggestions or None,
        "note": (
            "suggestions are advisory; apply manually via data/positioning/config.json"
            if weight_suggestions or k_suggestions
            else f"insufficient history: weight tuning needs {config.calibration_min_runs}"
            f" run days (have {run_days}), impact-k needs"
            f" {config.calibration_min_scenarios} realized scenarios per coin"
        ),
    }
    target = base_dir / "calibration_report.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(target)
    return report


def _metric_information(coin_runs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Mean cross-sectional Spearman correlation, metric vs forward return.

    Computed per run (candidates compete against each other, matching how the
    ranker uses the metrics), oriented so positive = the metric's long side
    made money, then averaged over runs.
    """
    orientation = {name: sign for name, sign, _ in RANKED_METRICS}
    by_run: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in coin_runs:
        by_run[row["run_id"]].append(row)
    stats: dict[str, Any] = {}
    for metric, sign in orientation.items():
        correlations: dict[str, list[float]] = {"1d": [], "3d": [], "7d": []}
        for rows in by_run.values():
            for horizon in correlations:
                pairs = [
                    (row["metrics"].get(metric), row.get(f"fwd_ret_{horizon}"))
                    for row in rows
                ]
                pairs = [
                    (value, ret)
                    for value, ret in pairs
                    if value is not None and ret is not None
                ]
                if len(pairs) < 3:
                    continue
                correlation = _spearman(
                    [value for value, _ in pairs], [ret for _, ret in pairs]
                )
                if correlation is not None:
                    correlations[horizon].append(sign * correlation)
        stats[metric] = {
            horizon: {
                "mean_rank_ic": round(sum(values) / len(values), 4) if values else None,
                "runs": len(values),
            }
            for horizon, values in correlations.items()
        }
    return stats


def _direction_performance(coin_runs: list[Mapping[str, Any]]) -> dict[str, Any]:
    buckets: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for row in coin_runs:
        direction = row["direction"]
        for horizon in ("1d", "3d", "7d"):
            ret = row.get(f"fwd_ret_{horizon}")
            if ret is None:
                continue
            # Signed by trade direction; neutral tracked raw for reference.
            signed = -ret if direction == "short" else ret
            buckets[direction][horizon].append(signed)
    return {
        direction: {
            horizon: {
                "mean_return": round(sum(values) / len(values), 5),
                "hit_rate": round(
                    sum(1 for value in values if value > 0) / len(values), 3
                ),
                "count": len(values),
            }
            for horizon, values in horizons.items()
            if values
        }
        for direction, horizons in buckets.items()
    }


def _impact_calibration(
    scenarios: list[Mapping[str, Any]],
    config: PositioningConfig,
) -> tuple[dict[str, Any], dict[str, float]]:
    """Realized/predicted impact ratios; suggest k per coin when sampled enough."""
    ratios_by_coin: dict[str, list[float]] = defaultdict(list)
    triggered = 0
    for scenario in scenarios:
        predicted = scenario.get("predicted_impact_mid")
        realized = scenario.get("realized_return")
        if realized is None:
            continue
        triggered += 1
        if not predicted or predicted <= 0:
            continue
        ratios_by_coin[str(scenario["coin"])].append(abs(realized) / predicted)
    stats: dict[str, Any] = {}
    suggestions: dict[str, float] = {}
    for coin, ratios in sorted(ratios_by_coin.items()):
        median = _median(ratios)
        stats[coin] = {
            "events": len(ratios),
            "median_realized_over_predicted": round(median, 3),
        }
        if len(ratios) >= config.calibration_min_scenarios:
            current_k = config.impact_k_per_coin.get(coin, config.impact_k)
            suggestions[coin] = round(current_k * median, 3)
    stats["_triggered_total"] = triggered
    return stats, suggestions


def _suggest_weights(metric_stats: Mapping[str, Any]) -> dict[str, float] | None:
    """Weights proportional to positive mean 3d rank-IC; floor at 0.25 so no
    metric is silently killed by a noisy sample."""
    scores: dict[str, float] = {}
    for metric, horizons in metric_stats.items():
        ic = ((horizons.get("3d") or {}).get("mean_rank_ic")) or 0.0
        scores[metric] = max(0.0, ic)
    if not any(scores.values()):
        return None
    mean_positive = sum(scores.values()) / max(
        1, sum(1 for value in scores.values() if value > 0)
    )
    return {
        metric: round(max(0.25, score / mean_positive), 3)
        for metric, score in scores.items()
    }


def _spearman(a: Iterable[float], b: Iterable[float]) -> float | None:
    ranks_a = _ranks(list(a))
    ranks_b = _ranks(list(b))
    n = len(ranks_a)
    if n < 3:
        return None
    mean_a = sum(ranks_a) / n
    mean_b = sum(ranks_b) / n
    cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(ranks_a, ranks_b))
    var_a = sum((x - mean_a) ** 2 for x in ranks_a)
    var_b = sum((y - mean_b) ** 2 for y in ranks_b)
    if var_a <= 0 or var_b <= 0:
        return None
    return cov / math.sqrt(var_a * var_b)


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    index = 0
    while index < len(order):
        tie_end = index
        while (
            tie_end + 1 < len(order)
            and values[order[tie_end + 1]] == values[order[index]]
        ):
            tie_end += 1
        mean_rank = (index + tie_end) / 2.0
        for position in range(index, tie_end + 1):
            ranks[order[position]] = mean_rank
        index = tie_end + 1
    return ranks


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


__all__ = ["REPORT_SCHEMA_VERSION", "run_calibration_report"]
