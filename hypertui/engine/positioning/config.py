from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from ..config import DEFAULT_DATA_DIR


DEFAULT_POSITIONING_DIR = DEFAULT_DATA_DIR / "positioning"
DEFAULT_CONFIG_PATH = DEFAULT_POSITIONING_DIR / "config.json"

# Hyperliquid HLP vault. Contrarian house signal; override in config.json if it moves.
DEFAULT_HLP_VAULTS = ("0xdfc24b077bc1425ad1dea75bcb6f8158e10df303",)


@dataclass(frozen=True)
class MetricWeights:
    """Ranker weights. Equal by default until 60+ days of logged outcomes."""

    smart_bias: float = 1.0
    sm_flow_24h: float = 1.0
    retail_bias: float = 1.0
    hlp_bias: float = 1.0
    fuel_asym: float = 1.0
    crowding: float = 1.0
    spot_perp_div: float = 1.0  # Phase 2; null until implemented
    weak_hands: float = 1.0  # Phase 2; null until implemented


@dataclass(frozen=True)
class PositioningConfig:
    # Cohort mapping (HyperTracker segment IDs; see docs/positioning/endpoints.md).
    # HT segments are one-dimensional (size OR all-time PnL), so "large-equity AND
    # profitable" is approximated by the profitable-PnL segments; remap here if HT
    # ever ships intersection cohorts.
    retail_segment_ids: tuple[int, ...] = (16, 1)  # Shrimp, Fish
    smart_segment_ids: tuple[int, ...] = (8, 9)  # Money Printer, Smart Money
    segment_window: str = "all"  # segment-metrics file: all | 24h | 7d | 30d

    weights: MetricWeights = field(default_factory=MetricWeights)

    hlp_vault_addresses: tuple[str, ...] = DEFAULT_HLP_VAULTS
    funding_percentile_days: int = 60
    oi_divergence_lookback_hours: int = 48
    oi_divergence_min_oi_change: float = 0.05
    oi_divergence_max_price_change: float = 0.01
    fuel_band_pct: float = 0.15  # only count liq clusters within +/-15% of mark

    max_candidates: int = 10
    conviction_alert_threshold: float = 70.0
    neutral_score_band: float = 0.15  # |normalized score| below this => neutral

    # Positioning Map (section 8). Maps are built for the top-K ranked
    # candidates plus BTC/ETH; each map costs +2 HT calls (orders + positions).
    map_top_k: int = 4
    map_price_band_pct: float = 0.20  # layers span +/-20% around mark
    map_price_bin_pct: float = 0.005  # wall histogram bin width
    sweep_band_pct: float = 0.03  # sweep-asymmetry readout window
    stale_map_minutes: int = 45

    # BTC/ETH regime layer (section 9). Budget for these is reserved before
    # any candidate calls; alt conviction is capped when BTC fuel is stacked
    # against the trade direction.
    regime_coins: tuple[str, ...] = ("BTC", "ETH")
    regime_fuel_ratio_threshold: float = 1.5  # harvestable -3% vs +3% notional
    regime_conviction_factor: float = 0.5

    # Metric 7 (spot_perp_div): Nansen SM spot netflow. Symbol usually resolves
    # server-side; add contract overrides for symbol collisions.
    netflow_chains: tuple[str, ...] = ("all",)
    spot_contract_overrides: dict[str, str] = field(default_factory=dict)
    spot_perp_min_flow_usd: float = 25_000.0  # ignore dust netflow

    # Carry-unwind detector (10.3): wallet long spot + short same-asset perp.
    # Spot balances come from the free HL spotClearinghouseState endpoint for
    # the largest shorts only.
    carry_max_wallet_checks: int = 8
    carry_min_short_usd: float = 100_000.0
    carry_size_match_tolerance: float = 0.35
    carry_funding_mean_days: int = 7
    spot_symbol_overrides: dict[str, str] = field(default_factory=dict)

    # Phase 3: Mechanical Flow Engine (section 10).
    # 10.1 cascade ladder: walk price in flow_step_pct increments both ways.
    flow_step_pct: float = 0.005
    flow_max_steps: int = 40  # +/-20% from mark
    flow_min_cluster_usd: float = 25_000.0  # ignore dust steps for cascade starts
    flow_adl_oi_fraction: float = 0.15  # cascade notional/OI above this flags ADL risk
    # 10.4 market impact: sqrt-law dP% = k*sqrt(Y/ADV); k is per-coin calibratable
    # once logged cascade events exist. Low/high bracket is the mandatory CI.
    impact_k: float = 1.0
    impact_k_low: float = 0.5
    impact_k_high: float = 2.0
    impact_k_per_coin: dict[str, float] = field(default_factory=dict)
    impact_sigma_fallback: float = 0.04  # daily vol when local candles are missing
    impact_sigma_lookback_days: int = 30
    impact_depth_band_pct: float = 0.01  # L2 depth window for the bootstrap estimate
    # 10.5 sweep scenarios: shelves = wall bins holding at least this much stop flow.
    sweep_min_shelf_usd: float = 250_000.0
    sweep_max_scenarios: int = 6
    # 10.2 cross-margin contagion: account universe comes from the mapped coins'
    # positions exports; books are pulled via free HL clearinghouseState calls.
    contagion_max_accounts: int = 60
    contagion_min_account_value: float = 250_000.0
    contagion_min_open_positions: int = 2
    contagion_shocks: tuple[float, ...] = (-0.03, -0.05, -0.10, 0.03, 0.05, 0.10)
    contagion_alt_beta: float = 1.2
    contagion_sleep_seconds: float = 0.08

    # Forward-testing / calibration loop.
    flow_realization_horizon_days: int = 7  # trigger must fire within this window
    flow_realization_min_age_days: float = 1.0
    calibration_min_runs: int = 60  # distinct run days before weight suggestions
    calibration_min_scenarios: int = 10  # per-coin realized events before k suggestions
    # Event-triggered rerun (10.2): positioning-watch reruns the flow engine
    # when BTC moves this much since the last flow run.
    flow_rerun_btc_move_pct: float = 0.02
    watch_poll_seconds: float = 60.0

    # Identity resolution (spec section 5): resolve large unlabeled wallets via
    # Nansen Profiler and fold confirmed smart money into the smart cohort.
    identity_max_lookups_per_run: int = 10
    identity_resolve_related: bool = True
    identity_min_position_usd: float = 500_000.0
    identity_leaderboard_refresh_days: int = 7
    identity_leaderboard_top_n: int = 15
    identity_smart_label_terms: tuple[str, ...] = (
        "fund",
        "smart",
        "smart money",
        "market maker",
        "institution",
        "family office",
        "prop",
    )

    # Call budgets (hard counters, daily reset at UTC midnight).
    hypertracker_daily_budget: int = 100
    hypertracker_hard_stop: int = 95
    nansen_daily_budget: int = 200
    cache_ttl_minutes: int = 20  # HT snapshot cadence is ~15-20 min

    forward_return_days: tuple[int, ...] = (1, 3, 7)


def positioning_dir(data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    return data_dir / "positioning"


def load_config(path: str | Path | None = None) -> PositioningConfig:
    """Load config, applying JSON overrides from data/positioning/config.json."""

    config = PositioningConfig()
    config_path = Path(path) if path is not None else _env_config_path()
    if not config_path.exists():
        return config
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return config
    if not isinstance(raw, Mapping):
        return config
    overrides: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "weights" and isinstance(value, Mapping):
            weight_overrides = {
                name: float(value[name])
                for name in MetricWeights.__dataclass_fields__
                if name in value
            }
            overrides["weights"] = replace(MetricWeights(), **weight_overrides)
        elif key in PositioningConfig.__dataclass_fields__:
            default = getattr(config, key)
            if isinstance(default, tuple) and isinstance(value, (list, tuple)):
                element = type(default[0]) if default else str
                overrides[key] = tuple(element(item) for item in value)
            elif isinstance(default, bool):
                overrides[key] = bool(value)
            elif isinstance(default, int):
                overrides[key] = int(value)
            elif isinstance(default, float):
                overrides[key] = float(value)
            else:
                overrides[key] = value
    return replace(config, **overrides)


def dump_config(config: PositioningConfig) -> dict[str, Any]:
    return asdict(config)


def _env_config_path() -> Path:
    return Path(os.getenv("QUALLA_POSITIONING_CONFIG", str(DEFAULT_CONFIG_PATH)))


__all__ = [
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_POSITIONING_DIR",
    "MetricWeights",
    "PositioningConfig",
    "dump_config",
    "load_config",
    "positioning_dir",
]
