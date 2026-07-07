from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from ..hyperliquid import HyperliquidClient
from .config import PositioningConfig


def detect_carry(
    coin: str,
    *,
    positions_summary: Mapping[str, Any] | None,
    funding_history: Iterable[float] | None,
    funding_now: float | None,
    mark_px: float | None,
    hl: HyperliquidClient,
    config: PositioningConfig,
) -> dict[str, Any]:
    """Carry-unwind detector (10.3), Phase 2 scope.

    Identifies funding farmers among the largest shorts: wallets that hold
    roughly the same size of the asset spot (via the free HL
    spotClearinghouseState endpoint) as they are short perp. Aggregated carry
    notional is a LOWER BOUND — only the top shorts are checked, and only HL
    spot balances are visible. The unwind trigger fires when current funding
    drops below breakeven while the trailing mean was positive (the farm was
    profitable and just stopped being so).

    Side benefit: the returned addresses are excluded from smart-money defense
    lines, since their shorts are not directional.
    """

    result: dict[str, Any] = {
        "coin": coin,
        "carry_notional_usd": None,
        "carry_addresses": [],
        "checked_wallets": 0,
        "funding_now": funding_now,
        "funding_trailing_mean": None,
        "unwind_trigger": None,
        "expected_flow": None,
    }

    rates = [
        value
        for value in (_number(rate) for rate in funding_history or ())
        if value is not None
    ]
    if rates:
        # HL funding is hourly; use the most recent N days of prints.
        window = max(24, 24 * config.carry_funding_mean_days)
        trailing = rates[-window:]
        trailing_mean = sum(trailing) / len(trailing)
        result["funding_trailing_mean"] = round(trailing_mean, 9)
        if funding_now is not None:
            result["unwind_trigger"] = bool(funding_now < 0.0 and trailing_mean > 0.0)

    shorts = list((positions_summary or {}).get("largest_shorts") or ())
    spot_symbol = config.spot_symbol_overrides.get(coin, coin)
    carry_notional = 0.0
    carry_addresses: list[str] = []
    checked = 0
    for short in shorts[: config.carry_max_wallet_checks]:
        address = str(short.get("address") or "").strip()
        short_size = _number(short.get("size"))
        if not address.startswith("0x") or short_size is None or short_size <= 0:
            continue
        checked += 1
        spot_size = _spot_balance(hl, address, spot_symbol)
        if spot_size is None or spot_size <= 0:
            continue
        mismatch = abs(spot_size - short_size) / short_size
        if mismatch <= config.carry_size_match_tolerance:
            carry_addresses.append(address)
            carry_notional += float(short.get("value_usd") or 0.0)

    result["checked_wallets"] = checked
    if checked:
        result["carry_notional_usd"] = round(carry_notional, 2)
        result["carry_addresses"] = carry_addresses
    if result["unwind_trigger"] and carry_notional > 0:
        result["expected_flow"] = {
            "perp_buy_back_usd": round(carry_notional, 2),
            "spot_sell_usd": round(carry_notional, 2),
            "note": "lower bound: only top shorts with visible HL spot were checked",
        }
    return result


def _spot_balance(hl: HyperliquidClient, address: str, symbol: str) -> float | None:
    try:
        state = hl.post_info({"type": "spotClearinghouseState", "user": address})
    except Exception:
        return None
    if not isinstance(state, Mapping):
        return None
    wanted = symbol.strip().casefold()
    for balance in state.get("balances") or ():
        if not isinstance(balance, Mapping):
            continue
        name = str(balance.get("coin") or "").strip().casefold()
        # HL spot wraps some majors (e.g. UBTC/UETH); accept the U-prefixed twin.
        if name == wanted or name == f"u{wanted}":
            return _number(balance.get("total"))
    return None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = ["detect_carry"]
