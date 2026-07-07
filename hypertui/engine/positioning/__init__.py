"""Positioning-intelligence layer: cohort/COT-style ranking of screener candidates.

Phase 1 (ranker core): ingest adapters with hard call budgets, section-3 metrics,
cross-sectional ranker, SQLite run logging, forward-return backfill, alert hooks.
Phase 2: Positioning Maps (fuel/walls/pain/defense), BTC/ETH regime layer,
metrics 7-8, carry-unwind detector. Phase 3 (mechanical flow engine): cascade
ladders, stop-sweep scenarios, cross-margin contagion stress matrix, and the
volatility-scaled market-impact model. Feedback loop: flow-scenario realization
grading, the calibration report (positioning-calibrate), the BTC-move watch
daemon, and identity resolution / entry-quality weighting via Nansen Profiler
and leaderboards. See docs/positioning/endpoints.md for the verified provider
map.
"""

from .budget import BudgetExhausted, CallBudgeter
from .config import MetricWeights, PositioningConfig, load_config
from .metrics import CoinMetrics, compute_metrics
from .pipeline import Candidate, load_candidates, run_daily
from .ranker import RankedCoin, rank_candidates
from .store import PositioningStore

__all__ = [
    "BudgetExhausted",
    "CallBudgeter",
    "Candidate",
    "CoinMetrics",
    "MetricWeights",
    "PositioningConfig",
    "PositioningStore",
    "RankedCoin",
    "compute_metrics",
    "load_candidates",
    "load_config",
    "rank_candidates",
    "run_daily",
]
