from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..config import DEFAULT_DATA_DIR
from ..hyperliquid import HyperliquidClient
from ..storage import load_candles
from .budget import CallBudgeter
from .config import PositioningConfig, load_config, positioning_dir
from .contagion import load_account_books, run_contagion, select_accounts
from .flow import (
    FLOW_SCHEMA_VERSION,
    build_cascade_ladder,
    build_sweep_scenarios,
    liquidation_levels_from_heatmap,
    liquidation_levels_from_positions,
)
from .hypertracker import PROVIDER as HT_PROVIDER
from .hypertracker import HyperTrackerClient
from .impact import depth_within_band, impact_mid_pct
from .store import PositioningStore


def run_flow_engine(
    coins: list[str] | None = None,
    *,
    config: PositioningConfig | None = None,
    data_dir: Path = DEFAULT_DATA_DIR,
    include_contagion: bool = True,
) -> dict[str, Any]:
    """Phase 3 daily pass: cascade ladders + sweep scenarios per mapped coin,
    plus the cross-margin contagion stress matrix.

    Meant to run right after `positioning-rank` so the HT exports are still
    cached (re-fetching costs 1 budgeted call per coin otherwise). Rerun after
    >2% BTC moves — HT snapshots refresh every 15-20 minutes.
    """
    config = config or load_config()
    base_dir = positioning_dir(data_dir)
    maps_dir = base_dir / "maps"
    target_coins = [coin.strip().upper() for coin in (coins or []) if coin.strip()]
    if not target_coins:
        target_coins = sorted(
            {path.stem.upper() for path in maps_dir.glob("*.json")}
            | {coin.upper() for coin in config.regime_coins}
        )
    if not target_coins:
        raise RuntimeError("No coins to run the flow engine on: run positioning-rank first.")

    budgeter = CallBudgeter(
        base_dir / "call_budget.json",
        {
            HT_PROVIDER: min(config.hypertracker_hard_stop, config.hypertracker_daily_budget),
            "nansen": config.nansen_daily_budget,
        },
    )
    hl = HyperliquidClient()
    ht = HyperTrackerClient(budgeter=budgeter, cache_ttl_minutes=config.cache_ttl_minutes)
    store = PositioningStore(base_dir / "positioning.db")

    contexts = _asset_contexts(hl)
    marks = {
        coin: values["mark_px"]
        for coin, values in contexts.items()
        if values.get("mark_px")
    }
    adv_by_coin = {coin: values.get("day_notional_volume") for coin, values in contexts.items()}

    ladders: dict[str, Any] = {}
    sweeps: dict[str, Any] = {}
    positions_by_coin: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}

    for coin in target_coins:
        mark_px = marks.get(coin)
        if not mark_px:
            errors[coin] = "no mark price"
            continue
        positions: list[dict[str, Any]] = []
        heatmap = None
        if ht.configured:
            try:
                positions = ht.open_positions(coin)
            except Exception as exc:
                errors[f"{coin}:positions"] = str(exc)
            try:
                heatmap = ht.liquidation_heatmap(coin)
            except Exception as exc:
                errors[f"{coin}:heatmap"] = str(exc)
        if positions:
            positions_by_coin[coin] = positions
            liq_levels = liquidation_levels_from_positions(positions, mark_px=mark_px)
            fuel_source = "positions_export"
        else:
            liq_levels = liquidation_levels_from_heatmap(heatmap, mark_px=mark_px)
            fuel_source = "liquidation_heatmap"
        if not liq_levels:
            errors[f"{coin}:fuel"] = "no liquidation levels available"
            continue

        depth_below = depth_above = None
        try:
            book = hl.l2_book(coin)
            depth_below = depth_within_band(
                book, mark_px=mark_px, band_pct=config.impact_depth_band_pct, side="sell"
            )
            depth_above = depth_within_band(
                book, mark_px=mark_px, band_pct=config.impact_depth_band_pct, side="buy"
            )
        except Exception as exc:
            errors[f"{coin}:l2"] = str(exc)

        sigma = _sigma_daily(coin, data_dir, config)
        ladder = build_cascade_ladder(
            coin,
            mark_px=mark_px,
            liq_levels=liq_levels,
            adv_usd=adv_by_coin.get(coin),
            oi_notional=contexts.get(coin, {}).get("open_interest_notional"),
            depth_below_usd=depth_below,
            depth_above_usd=depth_above,
            config=config,
            sigma_daily=sigma,
        )
        ladder["fuel_source"] = fuel_source
        ladders[coin] = ladder

        map_payload = _load_map(maps_dir / f"{coin}.json")
        coin_sweeps: list[dict[str, Any]] = []
        if map_payload is not None:
            coin_sweeps = build_sweep_scenarios(
                coin,
                mark_px=mark_px,
                map_payload=map_payload,
                adv_usd=adv_by_coin.get(coin),
                depth_below_usd=depth_below,
                depth_above_usd=depth_above,
                config=config,
                sigma_daily=sigma,
            )
            sweeps[coin] = coin_sweeps
            map_payload["flow"] = {"cascade_ladder": ladder, "sweep_scenarios": coin_sweeps}
            _save_map(maps_dir / f"{coin}.json", map_payload)

        for direction in ("down", "up"):
            for cascade in ladder[direction]["cascades"]:
                store.record_flow_scenario(
                    coin=coin,
                    kind=f"cascade_{direction}",
                    payload=cascade,
                    trigger_price=cascade.get("start_price"),
                    predicted_impact_mid=None,
                )
        for scenario in coin_sweeps:
            store.record_flow_scenario(
                coin=coin,
                kind="sweep",
                payload=scenario,
                trigger_price=scenario.get("trigger_price"),
                predicted_impact_mid=impact_mid_pct(scenario.get("impact")),
            )

    contagion = None
    if include_contagion and positions_by_coin:
        addresses = select_accounts(positions_by_coin, config)
        books, account_errors = load_account_books(
            addresses, hl=hl, marks=marks, config=config
        )
        errors.update({f"account:{k[:10]}": v for k, v in account_errors.items()})
        contagion_coins = {
            position.coin for book in books for position in book.positions
        }
        contagion = run_contagion(
            books,
            marks=marks,
            adv_by_coin=adv_by_coin,
            config=config,
            sigma_by_coin={
                coin: sigma
                for coin in contagion_coins
                if (sigma := _sigma_daily(coin, data_dir, config)) is not None
            },
        )
        for scenario in contagion["scenarios"]:
            store.record_flow_scenario(
                coin="MARKET",
                kind="contagion",
                payload=scenario,
                trigger_price=None,
                predicted_impact_mid=None,
            )

    output = {
        "schema_version": FLOW_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "coins": target_coins,
        "cascade_ladders": ladders,
        "sweep_scenarios": sweeps,
        "contagion": contagion,
        "call_budget": budgeter.snapshot(),
        "errors": errors,
    }
    target = base_dir / "flow_output.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(target)
    return output


def _asset_contexts(hl: HyperliquidClient) -> dict[str, dict[str, float | None]]:
    contexts: dict[str, dict[str, float | None]] = {}
    frame = hl.meta_and_asset_contexts()
    for _, row in frame.iterrows():
        coin = str(row.get("name") or "").strip().upper()
        if not coin:
            continue
        contexts[coin] = {
            "mark_px": _number(row.get("markPx")),
            "day_notional_volume": _number(row.get("dayNtlVlm")),
            "open_interest_notional": _number(row.get("open_interest_notional")),
        }
    return contexts


def _sigma_daily(
    coin: str, data_dir: Path, config: PositioningConfig
) -> float | None:
    """Realized daily volatility from local candles; None -> model fallback."""
    try:
        candles = load_candles(coin, "1d", data_dir)
    except Exception:
        return None
    if candles.empty or "close" not in candles.columns:
        return None
    closes = candles["close"].astype(float).tail(config.impact_sigma_lookback_days + 1)
    if len(closes) < 8:
        return None
    returns = closes.pct_change().dropna()
    sigma = float(returns.std())
    return sigma if math.isfinite(sigma) and sigma > 0 else None


def _load_map(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, Mapping) else None


def _save_map(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(dict(payload), ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(path)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = ["run_flow_engine"]
