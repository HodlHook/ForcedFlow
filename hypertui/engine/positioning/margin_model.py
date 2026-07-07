from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping


# Version the margin math separately from the engine: HL margin rules change
# rarely but consequentially. v1 assumptions:
# - maintenance margin rate = 1/(2 * maxLeverage) per position (HL docs:
#   maintenance is half the initial margin at the asset's max leverage);
# - all positions of an account are stressed at account level (isolated
#   positions technically fail alone; treating them as cross overstates
#   contagion slightly — conservative for a risk model);
# - post-shock equity = accountValue + sum(szi * (P' - P)).
MARGIN_MODEL_VERSION = "hl-margin-v1"


@dataclass(frozen=True)
class BookPosition:
    coin: str
    szi: float  # signed size (base units)
    mark_px: float
    position_value: float  # abs notional at mark
    max_leverage: float
    is_cross: bool

    @property
    def maintenance_rate(self) -> float:
        return 0.5 / self.max_leverage if self.max_leverage > 0 else 0.05


@dataclass(frozen=True)
class AccountBook:
    address: str
    account_value: float
    maintenance_margin_now: float | None
    positions: tuple[BookPosition, ...] = field(default_factory=tuple)

    @property
    def total_notional(self) -> float:
        return sum(position.position_value for position in self.positions)


def parse_clearinghouse_state(
    address: str,
    state: Mapping[str, Any],
    marks: Mapping[str, float],
) -> AccountBook | None:
    """Build an AccountBook from a clearinghouseState response.

    `marks` supplies current mark prices (from metaAndAssetCtxs); positions in
    coins without a mark are valued at entry as a fallback.
    """
    summary = state.get("marginSummary")
    account_value = _number((summary or {}).get("accountValue"))
    if account_value is None:
        return None
    positions: list[BookPosition] = []
    for item in state.get("assetPositions") or ():
        position = item.get("position") if isinstance(item, Mapping) else None
        if not isinstance(position, Mapping):
            continue
        coin = str(position.get("coin") or "").strip().upper()
        szi = _number(position.get("szi"))
        if not coin or szi is None or szi == 0.0:
            continue
        mark = marks.get(coin) or _number(position.get("entryPx"))
        if mark is None or mark <= 0:
            continue
        value = _number(position.get("positionValue")) or abs(szi) * mark
        max_leverage = _number(position.get("maxLeverage")) or 10.0
        leverage = position.get("leverage")
        is_cross = (
            str((leverage or {}).get("type") or "cross").lower() == "cross"
            if isinstance(leverage, Mapping)
            else True
        )
        positions.append(
            BookPosition(
                coin=coin,
                szi=szi,
                mark_px=mark,
                position_value=value,
                max_leverage=max_leverage,
                is_cross=is_cross,
            )
        )
    if not positions:
        return None
    return AccountBook(
        address=address,
        account_value=account_value,
        maintenance_margin_now=_number(state.get("crossMaintenanceMarginUsed")),
        positions=tuple(positions),
    )


def stress_account(
    book: AccountBook,
    price_moves: Mapping[str, float],
) -> dict[str, Any]:
    """Re-margin an account under per-coin price moves (fractions, e.g. -0.05).

    Returns post-shock equity, maintenance requirement, and the breach flag.
    When an account breaches, its FULL book becomes forced flow.
    """
    equity = book.account_value
    maintenance = 0.0
    for position in book.positions:
        move = float(price_moves.get(position.coin, 0.0))
        new_px = position.mark_px * (1.0 + move)
        equity += position.szi * (new_px - position.mark_px)
        new_value = abs(position.szi) * new_px
        maintenance += new_value * position.maintenance_rate
    breach = equity < maintenance
    return {
        "address": book.address,
        "equity_post": round(equity, 2),
        "maintenance_post": round(maintenance, 2),
        "breach": breach,
        "margin_ratio_post": round(equity / maintenance, 4) if maintenance > 0 else None,
    }


def forced_flows(book: AccountBook, price_moves: Mapping[str, float]) -> dict[str, float]:
    """Signed forced flow per coin when this account is liquidated.

    Longs are force-sold (negative flow), shorts force-bought (positive),
    valued at the shocked price.
    """
    flows: dict[str, float] = {}
    for position in book.positions:
        move = float(price_moves.get(position.coin, 0.0))
        notional = abs(position.szi) * position.mark_px * (1.0 + move)
        signed = -notional if position.szi > 0 else notional
        flows[position.coin] = flows.get(position.coin, 0.0) + signed
    return flows


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = [
    "MARGIN_MODEL_VERSION",
    "AccountBook",
    "BookPosition",
    "forced_flows",
    "parse_clearinghouse_state",
    "stress_account",
]
