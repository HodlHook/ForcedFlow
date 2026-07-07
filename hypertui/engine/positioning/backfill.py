from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from ..config import DEFAULT_DATA_DIR
from ..hyperliquid import HyperliquidClient
from ..storage import load_candles
from .config import PositioningConfig
from .store import PositioningStore


def backfill_forward_returns(
    store: PositioningStore,
    *,
    config: PositioningConfig,
    data_dir: Path = DEFAULT_DATA_DIR,
    hl: HyperliquidClient | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Fill realized 1/3/7-day forward returns for logged runs.

    Prefers local daily candles (same Hyperliquid venue the ranker runs on) and
    falls back to the free candleSnapshot API for coins not collected locally.
    Returns are raw price returns from the run's mark price; sign-adjust per
    trade direction at analysis time.
    """

    current = now or datetime.now(timezone.utc)
    client = hl or HyperliquidClient()
    filled = {f"{days}d": 0 for days in config.forward_return_days}
    candle_cache: dict[str, pd.DataFrame] = {}

    for days in config.forward_return_days:
        for pending in store.pending_backfills(days, current):
            coin = str(pending["coin"])
            base_px = float(pending["mark_px"])
            if base_px <= 0:
                continue
            run_time = _parse(pending["created_at"])
            if run_time is None:
                continue
            target = run_time + timedelta(days=days)
            close = _close_at(
                coin,
                target,
                data_dir=data_dir,
                client=client,
                cache=candle_cache,
            )
            if close is None:
                continue
            store.fill_return(
                pending["run_id"], coin, days, round(close / base_px - 1.0, 6)
            )
            filled[f"{days}d"] += 1
    return filled


def backfill_flow_realizations(
    store: PositioningStore,
    *,
    config: PositioningConfig,
    data_dir: Path = DEFAULT_DATA_DIR,
    hl: HyperliquidClient | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Grade logged flow scenarios against realized daily candles.

    A directional scenario counts as triggered when price touches its trigger
    within the horizon; realized_return is the same-day continuation beyond
    the trigger (low/trigger-1 for downside, high/trigger-1 for upside) — the
    quantity the impact model predicts, so realized/predicted ratios calibrate
    per-coin k. Contagion scenarios grade against BTC's worst move in the
    shock direction. Untriggered scenarios past the horizon are closed with a
    null return (realized_at set) so they stop being re-checked.
    """
    current = now or datetime.now(timezone.utc)
    client = hl or HyperliquidClient()
    counters = {"triggered": 0, "expired": 0, "pending": 0}
    candle_cache: dict[str, pd.DataFrame] = {}
    horizon = timedelta(days=config.flow_realization_horizon_days)

    for scenario in store.pending_flow_scenarios(
        min_age_days=config.flow_realization_min_age_days, now=current
    ):
        created = _parse(scenario["created_at"])
        if created is None:
            continue
        coin = str(scenario["coin"])
        kind = str(scenario["kind"])
        if kind == "contagion":
            outcome = _grade_contagion(
                scenario, created, current, horizon, data_dir, client, candle_cache
            )
        else:
            outcome = _grade_directional(
                scenario, created, current, horizon, data_dir, client, candle_cache
            )
        if outcome is None:
            counters["pending"] += 1
            continue
        realized_return, realized_at = outcome
        store.resolve_flow_scenario(
            scenario["scenario_id"],
            realized_return=realized_return,
            realized_at=realized_at,
        )
        counters["triggered" if realized_return is not None else "expired"] += 1
    return counters


def _grade_directional(
    scenario: dict,
    created: datetime,
    now: datetime,
    horizon: timedelta,
    data_dir: Path,
    client: HyperliquidClient,
    cache: dict[str, pd.DataFrame],
) -> tuple[float | None, datetime] | None:
    trigger = scenario.get("trigger_price")
    if not trigger or trigger <= 0:
        return None, created  # ungradeable: close immediately as expired
    kind = str(scenario["kind"])
    if kind == "cascade_down":
        direction = "down"
    elif kind == "cascade_up":
        direction = "up"
    elif kind == "sweep":
        direction = "down" if str(scenario["payload"].get("side")) == "below" else "up"
    else:
        return None, created
    frame = _daily_candles(str(scenario["coin"]), created, now, data_dir, client, cache)
    if frame is None:
        return None if now < created + horizon else (None, created + horizon)
    window = frame[
        (frame["time"] >= pd.Timestamp(created))
        & (frame["time"] <= pd.Timestamp(created + horizon))
    ]
    for _, row in window.iterrows():
        low, high = float(row["low"]), float(row["high"])
        if direction == "down" and low <= trigger:
            return round(low / trigger - 1.0, 6), row["time"].to_pydatetime()
        if direction == "up" and high >= trigger:
            return round(high / trigger - 1.0, 6), row["time"].to_pydatetime()
    if now >= created + horizon:
        return None, created + horizon
    return None  # still inside the horizon: keep pending


def _grade_contagion(
    scenario: dict,
    created: datetime,
    now: datetime,
    horizon: timedelta,
    data_dir: Path,
    client: HyperliquidClient,
    cache: dict[str, pd.DataFrame],
) -> tuple[float | None, datetime] | None:
    shock = scenario["payload"].get("shock")
    try:
        shock = float(shock)
    except (TypeError, ValueError):
        return None, created
    frame = _daily_candles("BTC", created, now, data_dir, client, cache)
    if frame is None:
        return None if now < created + horizon else (None, created + horizon)
    frame = frame.sort_values("time").copy()
    frame["prev_close"] = frame["close"].astype(float).shift(1)
    window = frame[
        (frame["time"] >= pd.Timestamp(created))
        & (frame["time"] <= pd.Timestamp(created + horizon))
    ]
    if window.empty:
        return None if now < created + horizon else (None, created + horizon)
    extreme = 0.0
    for _, row in window.iterrows():
        prev = row["prev_close"]
        if not prev or pd.isna(prev):
            continue
        move = (
            float(row["low"]) / float(prev) - 1.0
            if shock < 0
            else float(row["high"]) / float(prev) - 1.0
        )
        extreme = min(extreme, move) if shock < 0 else max(extreme, move)
        if (shock < 0 and move <= shock) or (shock > 0 and move >= shock):
            return round(move, 6), row["time"].to_pydatetime()
    if now >= created + horizon:
        # Shock never materialized: record the worst move seen, flagged by
        # magnitude below the shock threshold.
        return None, created + horizon
    return None


def _daily_candles(
    coin: str,
    start: datetime,
    end: datetime,
    data_dir: Path,
    client: HyperliquidClient,
    cache: dict[str, pd.DataFrame],
) -> pd.DataFrame | None:
    frame = cache.get(coin)
    if frame is None:
        frame = load_candles(coin, "1d", data_dir)
        if frame.empty or _latest_time(frame) < end - timedelta(days=1):
            try:
                fetched = client.candle_snapshot(
                    coin,
                    "1d",
                    int((start - timedelta(days=2)).timestamp() * 1000),
                    int((end + timedelta(days=1)).timestamp() * 1000),
                )
                if not fetched.empty:
                    frame = fetched
            except Exception:
                pass  # keep whatever local coverage exists
        if not frame.empty and "time" in frame.columns:
            frame = frame.copy()
            frame["time"] = pd.to_datetime(frame["time"], utc=True)
        cache[coin] = frame
    if frame.empty or not {"time", "low", "high", "close"}.issubset(frame.columns):
        return None
    return frame


def _close_at(
    coin: str,
    target: datetime,
    *,
    data_dir: Path,
    client: HyperliquidClient,
    cache: dict[str, pd.DataFrame],
) -> float | None:
    candles = cache.get(coin)
    if candles is None:
        candles = load_candles(coin, "1d", data_dir)
        if candles.empty or _latest_time(candles) < target:
            try:
                start = target - timedelta(days=10)
                end = target + timedelta(days=2)
                candles = client.candle_snapshot(
                    coin,
                    "1d",
                    int(start.timestamp() * 1000),
                    int(end.timestamp() * 1000),
                )
            except Exception:
                candles = pd.DataFrame()
        cache[coin] = candles
    if candles.empty or "time" not in candles.columns:
        return None
    frame = candles.copy()
    frame["time"] = pd.to_datetime(frame["time"], utc=True)
    # First daily close at or after the target keeps horizons honest for runs
    # that happen intraday.
    eligible = frame[frame["time"] >= pd.Timestamp(target)]
    if eligible.empty:
        return None
    value = eligible.iloc[0].get("close")
    try:
        close = float(value)
    except (TypeError, ValueError):
        return None
    return close if close > 0 else None


def _latest_time(candles: pd.DataFrame) -> datetime:
    if candles.empty or "time" not in candles.columns:
        return datetime.min.replace(tzinfo=timezone.utc)
    stamp = pd.to_datetime(candles["time"], utc=True).max()
    return stamp.to_pydatetime()


def _parse(value: object) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


__all__ = ["backfill_flow_realizations", "backfill_forward_returns"]
