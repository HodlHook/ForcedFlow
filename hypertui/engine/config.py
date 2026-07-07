from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


DEFAULT_DATA_DIR = Path("data")
DEFAULT_REPORTS_DIR = Path("reports")
HYPERLIQUID_CANDLE_LIMIT = 5000

INTERVAL_MS = {
    "1m": 60_000,
    "3m": 3 * 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "30m": 30 * 60_000,
    "1h": 60 * 60_000,
    "2h": 2 * 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "8h": 8 * 60 * 60_000,
    "12h": 12 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
    "3d": 3 * 24 * 60 * 60_000,
    "1w": 7 * 24 * 60 * 60_000,
}


@dataclass(frozen=True)
class SignalConfig:
    first_leg_min_move: float = 0.12
    first_leg_min_bars: int = 3
    first_leg_max_bars: int = 7
    consolidation_min_bars: int = 6
    consolidation_max_bars: int = 14
    consolidation_occupancy_min: float = 0.55
    max_retracement_of_leg: float = 0.75
    touch_tolerance_pct: float = 0.01
    min_level_touches: int = 2
    min_adr_pct: float = 0.04
    min_risk_reward: float = 0.0
    min_long_30d_return: float = 0.0
    max_short_30d_return: float = 0.0
    ma_fast: int = 10
    ma_slow: int = 20
    long_allowed_regimes: tuple[str, ...] = ("bull", "sideways", "unknown")
    short_allowed_regimes: tuple[str, ...] = ("bear", "sideways", "unknown")


@dataclass(frozen=True)
class LiquidityConfig:
    min_day_notional_volume: float = 1_000_000.0
    min_open_interest_notional: float = 100_000.0
    max_impact_spread_bps: float = 35.0


@dataclass(frozen=True)
class BacktestConfig:
    fee_rate_bps: float = 5.0
    slippage_bps: float = 5.0
    max_hold_bars: int = 20
    trigger_expiration_bars: int = 5
    stop_model: str = "consolidation"
    target_model: str = "symmetry"
    exit_model: str = "fixed"
    r_multiple: float = 3.0
    partial_r: float = 2.0
    partial_fraction: float = 0.5
    trail_ma: int = 10
    move_stop_to_breakeven: bool = True
    require_regime: bool = True
