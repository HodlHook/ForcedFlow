from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..config import DEFAULT_DATA_DIR, DEFAULT_REPORTS_DIR
from ..hyperliquid import HyperliquidClient
from ..nansen import NansenClient
from .alerts import send_alerts
from .budget import CallBudgeter
from .carry import detect_carry
from .config import PositioningConfig, dump_config, load_config, positioning_dir
from .hypertracker import PROVIDER as HT_PROVIDER
from .hypertracker import HyperTrackerClient
from .identity import (
    load_identity_store,
    refresh_leaderboards,
    resolve_identities,
    save_identity_store,
    smart_override_addresses,
)
from .map import build_positioning_map, summarize_positions
from .metrics import compute_metrics
from .ranker import rank_candidates
from .regime_layer import apply_regime_caps, compute_market_regime
from .snapshots import SharedSnapshot, collect_coin, collect_shared
from .store import PositioningStore


OUTPUT_SCHEMA_VERSION = "qualla-positioning.ranker/v1"


@dataclass(frozen=True)
class Candidate:
    coin: str
    side_hint: str | None = None
    screener_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "coin": self.coin,
            "side_hint": self.side_hint,
            "screener_score": self.screener_score,
        }


def load_candidates(
    path: str | Path | None,
    *,
    reports_dir: Path = DEFAULT_REPORTS_DIR,
    max_candidates: int = 10,
) -> list[Candidate]:
    """Load the daily candidate set.

    Accepts a candidates.json (list of symbols, or list of objects with
    coin/side/score); falls back to the screener's current_candidates.csv.
    """

    if path is not None:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        items = raw.get("candidates") if isinstance(raw, Mapping) else raw
        if not isinstance(items, list):
            raise ValueError("candidates file must contain a list")
        candidates = []
        for item in items:
            if isinstance(item, str):
                candidates.append(Candidate(coin=item.strip().upper()))
            elif isinstance(item, Mapping):
                coin = str(item.get("coin") or item.get("symbol") or "").strip().upper()
                if not coin:
                    continue
                side = str(item.get("side") or item.get("direction") or "").strip().lower()
                candidates.append(
                    Candidate(
                        coin=coin,
                        side_hint=side if side in ("long", "short") else None,
                        screener_score=_number(item.get("score") or item.get("setup_score")),
                    )
                )
        return _dedupe(candidates)[:max_candidates]

    csv_path = reports_dir / "current_candidates.csv"
    if not csv_path.exists():
        return []
    candidates = []
    with csv_path.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if str(row.get("invalidation_reason") or "").strip():
                continue
            coin = str(row.get("coin") or "").strip().upper()
            if not coin:
                continue
            side = str(row.get("side") or "").strip().lower()
            candidates.append(
                Candidate(
                    coin=coin,
                    side_hint=side if side in ("long", "short") else None,
                    screener_score=_number(row.get("setup_score")),
                )
            )
    candidates.sort(key=lambda item: item.screener_score or 0.0, reverse=True)
    return _dedupe(candidates)[:max_candidates]


def run_daily(
    *,
    candidates_path: str | Path | None = None,
    config: PositioningConfig | None = None,
    data_dir: Path = DEFAULT_DATA_DIR,
    reports_dir: Path = DEFAULT_REPORTS_DIR,
    output_path: str | Path | None = None,
    send_alert_hooks: bool = True,
) -> dict[str, Any]:
    """One full ranker run: ingest -> metrics -> rank -> persist -> output/alerts."""

    config = config or load_config()
    base_dir = positioning_dir(data_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    candidates = load_candidates(
        candidates_path, reports_dir=reports_dir, max_candidates=config.max_candidates
    )
    if not candidates:
        raise RuntimeError(
            "No candidates: pass --candidates path/to/candidates.json "
            "(a JSON list of symbols, or {coin, side, score} objects)."
        )

    budgeter = CallBudgeter(
        base_dir / "call_budget.json",
        {
            HT_PROVIDER: min(config.hypertracker_hard_stop, config.hypertracker_daily_budget),
            "nansen": config.nansen_daily_budget,
        },
    )
    hl = HyperliquidClient()
    ht = HyperTrackerClient(budgeter=budgeter, cache_ttl_minutes=config.cache_ttl_minutes)
    nansen = NansenClient()

    shared = collect_shared(hl=hl, ht=ht, config=config)

    # Regime coins are collected FIRST so the always-on BTC/ETH layer owns its
    # slice of the HT budget before candidates start spending it.
    regime_coins = tuple(coin.upper() for coin in config.regime_coins)
    regime_snapshots: dict[str, dict[str, Any]] = {}
    regime_maps: dict[str, dict[str, Any] | None] = {}
    regime_carry: dict[str, dict[str, Any]] = {}
    for coin in regime_coins:
        snapshot = collect_coin(
            coin, ht=ht, nansen=nansen, hl=hl, config=config, budgeter=budgeter
        )
        map_payload, carry = _build_map_for_coin(
            coin, snapshot, shared, ht=ht, hl=hl, config=config,
            nansen=nansen, budgeter=budgeter,
        )
        regime_snapshots[coin] = snapshot
        regime_maps[coin] = map_payload
        if carry is not None:
            regime_carry[coin] = carry
    regime_metrics = {
        coin: compute_metrics(snapshot, shared, config)
        for coin, snapshot in regime_snapshots.items()
    }

    coin_snapshots = {
        candidate.coin: (
            regime_snapshots[candidate.coin]
            if candidate.coin in regime_snapshots
            else collect_coin(
                candidate.coin,
                ht=ht,
                nansen=nansen,
                hl=hl,
                config=config,
                budgeter=budgeter,
            )
        )
        for candidate in candidates
    }
    hints = {candidate.coin: candidate.to_dict() for candidate in candidates}
    metrics = [
        compute_metrics(coin_snapshots[candidate.coin], shared, config)
        for candidate in candidates
    ]
    ranked = rank_candidates(metrics, config, screener_hints=hints)

    # Positioning Maps for the top-K candidates (+2 HT calls each); entry-basis
    # data also unlocks metric 8, so those coins are re-ranked afterwards.
    candidate_maps: dict[str, dict[str, Any] | None] = {}
    candidate_carry: dict[str, dict[str, Any]] = {}
    for row in ranked[: config.map_top_k]:
        if row.coin in regime_maps:
            candidate_maps[row.coin] = regime_maps[row.coin]
            continue
        snapshot = coin_snapshots[row.coin]
        map_payload, carry = _build_map_for_coin(
            row.coin, snapshot, shared, ht=ht, hl=hl, config=config,
            nansen=nansen, budgeter=budgeter,
        )
        candidate_maps[row.coin] = map_payload
        if carry is not None:
            candidate_carry[row.coin] = carry
    metrics = [
        compute_metrics(coin_snapshots[candidate.coin], shared, config)
        for candidate in candidates
    ]
    ranked = rank_candidates(metrics, config, screener_hints=hints)

    regime = compute_market_regime(regime_metrics, regime_maps, config)
    raw_conviction = {row.coin: row.conviction for row in ranked}
    ranked = apply_regime_caps(ranked, regime, config)

    store = PositioningStore(base_dir / "positioning.db")
    run_id = store.record_run(
        ranked=ranked,
        config_dump=dump_config(config),
        budget_snapshot=budgeter.snapshot(),
        shared_errors=shared.errors,
        snapshot_errors={
            coin: snapshot.get("errors") or {}
            for coin, snapshot in coin_snapshots.items()
        },
    )

    maps_dir = base_dir / "maps"
    maps_dir.mkdir(parents=True, exist_ok=True)
    all_maps = {**regime_maps, **candidate_maps}
    all_carry = {**regime_carry, **candidate_carry}
    for coin, map_payload in all_maps.items():
        if map_payload is None:
            continue
        store.record_map(
            run_id=run_id,
            coin=coin,
            map_payload=map_payload,
            carry=all_carry.get(coin),
        )
        map_file = maps_dir / f"{coin}.json"
        map_file.write_text(
            json.dumps(map_payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    alert_results: list[dict[str, Any]] = []
    if send_alert_hooks:
        alert_results = send_alerts(
            ranked,
            run_id=run_id,
            threshold=config.conviction_alert_threshold,
            store=store,
        )

    rankings = []
    for row in ranked:
        entry = row.to_dict()
        raw = raw_conviction.get(row.coin)
        if raw is not None and abs(raw - row.conviction) > 1e-9:
            entry["conviction_raw"] = round(raw, 1)
            entry["regime_capped"] = True
        rankings.append(entry)

    output = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "candidates": [candidate.to_dict() for candidate in candidates],
        "rankings": rankings,
        "regime": regime,
        "maps": {
            coin: {
                "path": str(maps_dir / f"{coin}.json"),
                "snapshot_at": payload.get("snapshot_at"),
                "readouts": payload.get("readouts"),
            }
            for coin, payload in all_maps.items()
            if payload is not None
        },
        "carry": all_carry,
        "call_budget": budgeter.snapshot(),
        "shared_errors": dict(shared.errors),
        "alerts": alert_results,
    }
    target = Path(output_path) if output_path else base_dir / "ranker_output.json"
    temporary = target.with_suffix(f"{target.suffix}.tmp")
    temporary.write_text(
        json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(target)
    return output


def build_maps(
    coins: list[str],
    *,
    config: PositioningConfig | None = None,
    data_dir: Path = DEFAULT_DATA_DIR,
) -> dict[str, dict[str, Any] | None]:
    """Standalone Positioning Map build for explicit coins (CLI entry point)."""
    config = config or load_config()
    base_dir = positioning_dir(data_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    budgeter = CallBudgeter(
        base_dir / "call_budget.json",
        {
            HT_PROVIDER: min(config.hypertracker_hard_stop, config.hypertracker_daily_budget),
            "nansen": config.nansen_daily_budget,
        },
    )
    hl = HyperliquidClient()
    ht = HyperTrackerClient(budgeter=budgeter, cache_ttl_minutes=config.cache_ttl_minutes)
    nansen = NansenClient()
    shared = collect_shared(hl=hl, ht=ht, config=config)
    maps_dir = base_dir / "maps"
    maps_dir.mkdir(parents=True, exist_ok=True)
    results: dict[str, dict[str, Any] | None] = {}
    for raw_coin in coins:
        coin = str(raw_coin).strip().upper()
        if not coin:
            continue
        snapshot = collect_coin(
            coin, ht=ht, nansen=nansen, hl=hl, config=config, budgeter=budgeter
        )
        map_payload, _carry = _build_map_for_coin(
            coin, snapshot, shared, ht=ht, hl=hl, config=config,
            nansen=nansen, budgeter=budgeter,
        )
        results[coin] = map_payload
        if map_payload is not None:
            (maps_dir / f"{coin}.json").write_text(
                json.dumps(map_payload, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
    return results


def _build_map_for_coin(
    coin: str,
    snapshot: dict[str, Any],
    shared: SharedSnapshot,
    *,
    ht: HyperTrackerClient,
    hl: HyperliquidClient,
    config: PositioningConfig,
    nansen: NansenClient | None = None,
    budgeter: CallBudgeter | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch map inputs (+2 HT calls), run identity resolution and carry
    detection, and assemble the map.

    Identity-resolved smart money (profiler labels, related-wallet links,
    leaderboard top earners) is folded INTO the smart cohort; identified carry
    shorts are excluded — a funding farmer's short is not a directional bet.
    The positions summary lands on the snapshot so metric 8 (weak_hands)
    picks it up.
    """
    context = shared.asset_contexts.get(coin) or {}
    mark_px = context.get("mark_px")
    if mark_px is None or mark_px <= 0 or not ht.configured:
        return None, None

    orders = None
    try:
        orders = ht.orders_snapshot(coin)
    except Exception as exc:
        snapshot.setdefault("errors", {})["orders_snapshot"] = str(exc)
    positions = None
    try:
        positions = ht.open_positions(coin)
    except Exception as exc:
        snapshot.setdefault("errors", {})["open_positions"] = str(exc)

    carry = None
    summary = None
    if positions:
        identity_store = load_identity_store()
        overrides: set[str] = set()
        if nansen is not None and nansen.configured:
            try:
                refresh_leaderboards(
                    [coin],
                    nansen=nansen,
                    config=config,
                    store=identity_store,
                    budgeter=budgeter,
                )
                overrides = smart_override_addresses(identity_store)
                first_pass = summarize_positions(
                    positions, mark_px=mark_px, config=config, smart_overrides=overrides
                )
                resolve_identities(
                    (
                        row
                        for row in first_pass.get("largest_positions") or ()
                        if not row.get("cohort_smart")
                    ),
                    nansen=nansen,
                    config=config,
                    store=identity_store,
                    budgeter=budgeter,
                )
                save_identity_store(identity_store)
            except Exception as exc:
                snapshot.setdefault("errors", {})["identity"] = str(exc)
        overrides = smart_override_addresses(identity_store)
        summary = summarize_positions(
            positions, mark_px=mark_px, config=config, smart_overrides=overrides
        )
        carry = detect_carry(
            coin,
            positions_summary=summary,
            funding_history=snapshot.get("funding_history"),
            funding_now=context.get("funding"),
            mark_px=mark_px,
            hl=hl,
            config=config,
        )
        excluded = set(carry.get("carry_addresses") or ())
        if excluded:
            summary = summarize_positions(
                positions,
                mark_px=mark_px,
                config=config,
                exclude_addresses=excluded,
                smart_overrides=overrides,
            )
        snapshot["positions_summary"] = summary

    if orders is None and summary is None and snapshot.get("liquidation_heatmap") is None:
        return None, carry

    screener = snapshot.get("nansen_screener_sm") or {}
    map_payload = build_positioning_map(
        coin,
        mark_px=mark_px,
        liquidation_heatmap=snapshot.get("liquidation_heatmap"),
        orders=orders,
        positions_summary=summary,
        config=config,
        hlp_notional_usd=shared.hlp_positions.get(coin),
        sm_flow_24h_usd=(
            screener.get("net_position_change") if isinstance(screener, Mapping) else None
        ),
    )
    return map_payload, carry


def _dedupe(candidates: list[Candidate]) -> list[Candidate]:
    seen: set[str] = set()
    unique: list[Candidate] = []
    for candidate in candidates:
        if candidate.coin in seen:
            continue
        seen.add(candidate.coin)
        unique.append(candidate)
    return unique


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "Candidate",
    "OUTPUT_SCHEMA_VERSION",
    "build_maps",
    "load_candidates",
    "run_daily",
]
