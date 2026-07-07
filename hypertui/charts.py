from __future__ import annotations

from typing import Any, Mapping

import pandas as pd

# Palette validated for a dark terminal surface (dataviz six-checks):
# green/red carry the long/short (up/down) book semantics fixed by the spec;
# blue = take-profit flow; amber = mark price accent. Retail cohort uses the
# dimmed variants (identity is also carried by the legend label, never color
# alone). Gray is the non-categorical neutral for absorbed cascade steps.
LONG_GREEN = (0, 168, 104)
SHORT_RED = (230, 80, 90)
TP_BLUE = (80, 150, 230)
MARK_AMBER = (168, 120, 32)
RETAIL_GREEN = (62, 107, 82)
RETAIL_RED = (138, 74, 72)
NEUTRAL_GRAY = (140, 150, 160)


def draw_price_map(plt: Any, candles: pd.DataFrame, map_payload: Mapping[str, Any]) -> bool:
    """Candles with the positioning levels: pain (retail) and defense (smart)
    entry bands plus the mark price. One price axis; levels are labeled in the
    legend with their exact values."""
    plt.clear_data()
    coin = str(map_payload.get("coin") or "?")
    mark = float(map_payload.get("mark_px") or 0.0)
    label_x = None
    if not candles.empty:
        plt.date_form("d/m/Y")
        dates = [stamp.strftime("%d/%m/%Y") for stamp in candles["time"]]
        data = {
            "Open": [float(v) for v in candles["open"]],
            "Close": [float(v) for v in candles["close"]],
            "High": [float(v) for v in candles["high"]],
            "Low": [float(v) for v in candles["low"]],
        }
        plt.candlestick(dates, data)
        # Anchor level labels inside the plotted date range; an out-of-range
        # x would stretch the axis and squeeze the candles.
        label_x = dates[max(0, len(dates) // 8)]
    layers = map_payload.get("layers") or {}
    for band in layers.get("defense_lines") or ():
        color = LONG_GREEN if band.get("side") == "long" else SHORT_RED
        level = float(band["entry_vwap"])
        plt.hline(level, color)
        if label_x is not None:
            plt.text(f"smart {band['side']} {level:g}", x=label_x, y=level, color=color)
    for band in layers.get("pain_lines") or ():
        color = RETAIL_GREEN if band.get("side") == "long" else RETAIL_RED
        level = float(band["entry_vwap"])
        plt.hline(level, color)
        if label_x is not None:
            plt.text(f"retail {band['side']} {level:g}", x=label_x, y=level, color=color)
    if mark > 0:
        plt.hline(mark, MARK_AMBER)
    plt.title(f"{coin} — price with pain/defense levels (amber = mark)")
    return True


def draw_fuel(plt: Any, map_payload: Mapping[str, Any]) -> bool:
    """Liquidation fuel by price bin: red bars below mark (long liquidations,
    downside cascade fuel), green above (short liquidations)."""
    plt.clear_data()
    bins = (map_payload.get("layers") or {}).get("liquidation_fuel") or []
    if not bins:
        plt.title("liquidation fuel — no data")
        return False
    below_x, below_y, above_x, above_y = [], [], [], []
    for row in bins:
        center = _tick((float(row["price_low"]) + float(row["price_high"])) / 2.0)
        value = float(row["liquidation_usd"]) / 1e6
        if row.get("side") == "below":
            below_x.append(center)
            below_y.append(value)
        else:
            above_x.append(center)
            above_y.append(value)
    if below_x:
        plt.bar(below_x, below_y, color=SHORT_RED, label="below mark (long liqs)")
    if above_x:
        plt.bar(above_x, above_y, color=LONG_GREEN, label="above mark (short liqs)")
    # plotext recomputes x-ticks from scratch on every bar() call, so the
    # LAST call silently overwrites axis labels from the first — without this
    # fix only whichever side was plotted last (here: above/short) would ever
    # get price labels, even though both sides of bars render correctly.
    _set_price_ticks(plt, below_x + above_x)
    plt.title(f"{map_payload.get('coin')} — liquidation fuel ($M by price)")
    plt.xlabel("price")
    return True


def draw_walls(plt: Any, map_payload: Mapping[str, Any]) -> bool:
    """Resting stop and take-profit notional by trigger price."""
    plt.clear_data()
    walls = (map_payload.get("layers") or {}).get("stop_tp_walls") or {}
    bins = walls.get("bins") or []
    if not bins:
        plt.title("stop/TP walls — no data")
        return False
    prices, stop_sell, stop_buy, tp_total = [], [], [], []
    for row in bins:
        prices.append(_tick((float(row["price_low"]) + float(row["price_high"])) / 2.0))
        stop_sell.append(float(row.get("stop_sell_usd") or 0.0) / 1e6)
        stop_buy.append(float(row.get("stop_buy_usd") or 0.0) / 1e6)
        tp_total.append(
            (float(row.get("tp_sell_usd") or 0.0) + float(row.get("tp_buy_usd") or 0.0)) / 1e6
        )
    plt.bar(prices, stop_sell, color=SHORT_RED, label="sell stops")
    plt.bar(prices, stop_buy, color=LONG_GREEN, label="buy stops")
    plt.bar(prices, tp_total, color=TP_BLUE, label="take profits")
    _set_price_ticks(plt, prices)
    unsized = walls.get("unsized_position_tpsl_counts") or {}
    plt.title(
        f"{map_payload.get('coin')} — stop/TP walls ($M)"
        f"  [unsized TP/SL: {unsized.get('stop', 0)}s/{unsized.get('take_profit', 0)}tp]"
    )
    plt.xlabel("trigger price")
    return True


def draw_cascade(plt: Any, ladder: Mapping[str, Any]) -> bool:
    """Cascade ladder: triggered liquidation notional per 0.5% step in both
    directions. Saturated bars are self-sustaining steps (the cascade zone);
    gray bars are absorbed."""
    plt.clear_data()
    if not ladder:
        plt.title("cascade ladder — no data")
        return False
    drew = False
    absorbed_labeled = False
    all_prices: list[float] = []
    for direction, active_color in (("down", SHORT_RED), ("up", LONG_GREEN)):
        walk = ladder.get(direction) or {}
        active_x, active_y, calm_x, calm_y = [], [], [], []
        for step in walk.get("steps") or ():
            value = float(step.get("triggered_usd") or 0.0) / 1e6
            price = _tick(float(step["price"]))
            if step.get("self_sustaining"):
                active_x.append(price)
                active_y.append(value)
            elif value > 0:
                calm_x.append(price)
                calm_y.append(value)
        all_prices.extend(active_x)
        all_prices.extend(calm_x)
        if calm_x:
            plt.bar(
                calm_x,
                calm_y,
                color=NEUTRAL_GRAY,
                label=None if absorbed_labeled else "absorbed",
            )
            absorbed_labeled = True
            drew = True
        if active_x:
            plt.bar(active_x, active_y, color=active_color, label=f"{direction} CASCADE")
            drew = True
    mark = float(ladder.get("mark_px") or 0.0)
    if mark > 0:
        plt.vline(mark, MARK_AMBER)
    # See draw_fuel: bar() resets x-ticks on every call, so without this the
    # down-side (or up-side) price labels get silently dropped.
    _set_price_ticks(plt, all_prices)
    adl = " — ADL RISK" if ladder.get("adl_risk") else ""
    plt.title(f"{ladder.get('coin')} — cascade ladder ($M per 0.5% step){adl}")
    plt.xlabel("price (amber = mark)")
    return drew


def _set_price_ticks(plt: Any, prices: list[float], count: int = 5) -> None:
    """Force explicit x-ticks spanning the FULL price range plotted.

    Needed whenever a chart calls bar() more than once with different x
    subsets (e.g. below-mark vs above-mark bars): plotext's bar() recomputes
    ticks from scratch on every call by default, so only the last call's x
    range would otherwise get axis labels.
    """
    unique = sorted(set(prices))
    if len(unique) <= count:
        ticks = unique
    else:
        low, high = unique[0], unique[-1]
        span = high - low
        ticks = sorted({_tick(low + span * i / (count - 1)) for i in range(count)})
    if ticks:
        plt.xticks(ticks)


def _tick(value: float) -> float:
    """Round to 5 significant digits so axis ticks stay readable."""
    if value == 0:
        return 0.0
    from math import floor, log10

    digits = 4 - floor(log10(abs(value)))
    return round(value, max(0, digits))


__all__ = [
    "LONG_GREEN",
    "MARK_AMBER",
    "NEUTRAL_GRAY",
    "RETAIL_GREEN",
    "RETAIL_RED",
    "SHORT_RED",
    "TP_BLUE",
    "draw_cascade",
    "draw_fuel",
    "draw_price_map",
    "draw_walls",
]
