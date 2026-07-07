from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from ..hyperliquid import HyperliquidClient
from ..nansen import NansenClient
from .budget import BudgetExhausted, CallBudgeter
from .config import PositioningConfig
from .hypertracker import HyperTrackerClient, HyperTrackerError


@dataclass
class SharedSnapshot:
    """Market-wide inputs fetched once per run, shared by all candidates."""

    fetched_at: str
    asset_contexts: dict[str, dict[str, float | None]] = field(default_factory=dict)
    hlp_positions: dict[str, float] = field(default_factory=dict)
    ht_market_oi: list[dict[str, Any]] | None = None
    ht_heatmap: Any | None = None
    errors: dict[str, str] = field(default_factory=dict)


def collect_shared(
    *,
    hl: HyperliquidClient,
    ht: HyperTrackerClient | None,
    config: PositioningConfig,
) -> SharedSnapshot:
    snapshot = SharedSnapshot(fetched_at=_iso_now())
    try:
        contexts = hl.meta_and_asset_contexts()
        for _, row in contexts.iterrows():
            coin = str(row.get("name") or "").strip()
            if not coin:
                continue
            snapshot.asset_contexts[coin.upper()] = {
                "mark_px": _number(row.get("markPx")),
                "funding": _number(row.get("funding")),
                "premium": _number(row.get("premium")),
                "open_interest_notional": _number(row.get("open_interest_notional")),
                "day_notional_volume": _number(row.get("dayNtlVlm")),
                "prev_day_px": _number(row.get("prevDayPx")),
            }
    except Exception as exc:
        snapshot.errors["asset_contexts"] = str(exc)

    for vault in _expand_vaults(hl, config.hlp_vault_addresses, snapshot.errors):
        try:
            state = hl.clearinghouse_state(vault)
            for item in state.get("assetPositions") or ():
                position = item.get("position") if isinstance(item, Mapping) else None
                if not isinstance(position, Mapping):
                    continue
                coin = str(position.get("coin") or "").strip().upper()
                size = _number(position.get("szi"))
                entry = _number(position.get("entryPx"))
                value = _number(position.get("positionValue"))
                if not coin or size is None:
                    continue
                mark = (snapshot.asset_contexts.get(coin) or {}).get("mark_px")
                notional = (
                    size * mark
                    if mark is not None
                    else (math.copysign(value, size) if value is not None else size * (entry or 0.0))
                )
                snapshot.hlp_positions[coin] = snapshot.hlp_positions.get(coin, 0.0) + notional
        except Exception as exc:
            snapshot.errors[f"hlp:{vault[:10]}"] = str(exc)

    if ht is not None and ht.configured:
        try:
            snapshot.ht_market_oi = ht.market_open_interest()
        except (HyperTrackerError, BudgetExhausted) as exc:
            snapshot.errors["ht_market_oi"] = str(exc)
        try:
            snapshot.ht_heatmap = ht.position_heatmap("24h")
        except (HyperTrackerError, BudgetExhausted) as exc:
            snapshot.errors["ht_heatmap"] = str(exc)
    return snapshot


def _expand_vaults(
    hl: HyperliquidClient,
    vaults: tuple[str, ...],
    errors: dict[str, str],
) -> list[str]:
    """Expand parent vaults (e.g. HLP) into the child vaults that hold positions."""
    expanded: list[str] = []
    for vault in vaults:
        children: list[str] = []
        try:
            details = hl.post_info({"type": "vaultDetails", "vaultAddress": vault})
            relationship = details.get("relationship") if isinstance(details, Mapping) else None
            if isinstance(relationship, Mapping) and relationship.get("type") == "parent":
                data = relationship.get("data")
                if isinstance(data, Mapping):
                    children = [
                        str(address)
                        for address in data.get("childAddresses") or ()
                        if str(address).startswith("0x")
                    ]
        except Exception as exc:
            errors[f"vault_details:{vault[:10]}"] = str(exc)
        expanded.extend(children or [vault])
    return expanded


def collect_coin(
    coin: str,
    *,
    ht: HyperTrackerClient | None,
    nansen: NansenClient | None,
    hl: HyperliquidClient,
    config: PositioningConfig,
    budgeter: CallBudgeter | None = None,
) -> dict[str, Any]:
    """Fetch all per-coin raw inputs. Missing sources land in `errors`, values None."""

    coin = str(coin or "").strip().upper()
    snapshot: dict[str, Any] = {
        "coin": coin,
        "fetched_at": _iso_now(),
        "segment_metrics": None,
        "liquidation_heatmap": None,
        "position_breakdown": None,
        "position_metrics": None,
        "nansen_screener_sm": None,
        "nansen_netflow": None,
        "positions_summary": None,
        "errors": {},
    }

    if ht is not None and ht.configured:
        for name, fetch in (
            ("segment_metrics", lambda: ht.segment_metrics(coin, config.segment_window)),
            ("liquidation_heatmap", lambda: ht.liquidation_heatmap(coin)),
            ("position_breakdown", lambda: ht.position_breakdown_by_size(coin)),
            (
                "position_metrics",
                lambda: ht.position_metrics(
                    coin,
                    start=datetime.now(timezone.utc)
                    - timedelta(hours=config.oi_divergence_lookback_hours),
                ),
            ),
        ):
            try:
                snapshot[name] = fetch()
            except BudgetExhausted as exc:
                snapshot["errors"][name] = str(exc)
                break  # budget is global: no point trying further HT calls
            except Exception as exc:
                snapshot["errors"][name] = str(exc)
    else:
        snapshot["errors"]["hypertracker"] = "HyperTracker is not configured."

    if nansen is not None and nansen.configured:
        try:
            if budgeter is not None:
                budgeter.acquire("nansen")
            snapshot["nansen_screener_sm"] = nansen.perp_screener(
                coin, trader_type="sm", window_hours=24
            )
        except Exception as exc:
            snapshot["errors"]["nansen_screener_sm"] = str(exc)
        try:
            if budgeter is not None:
                budgeter.acquire("nansen")
            token = config.spot_contract_overrides.get(coin, coin)
            snapshot["nansen_netflow"] = nansen.smart_money_netflow(
                token, chains=config.netflow_chains
            )
        except Exception as exc:
            snapshot["errors"]["nansen_netflow"] = str(exc)
    else:
        snapshot["errors"]["nansen"] = "Nansen is not configured."

    try:
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=max(7, config.funding_percentile_days))
        history = hl.funding_history(
            coin,
            int(start.timestamp() * 1000),
            int(now.timestamp() * 1000),
        )
        rates = [
            rate
            for rate in (
                _number(value) for value in history.get("funding_rate", ())
            )
            if rate is not None
        ]
        snapshot["funding_history"] = rates or None
    except Exception as exc:
        snapshot["errors"]["funding_history"] = str(exc)

    return snapshot


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = ["SharedSnapshot", "collect_coin", "collect_shared"]
