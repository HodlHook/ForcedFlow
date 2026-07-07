from __future__ import annotations

import argparse
from typing import Any

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Select,
    Static,
    TabbedContent,
    TabPane,
)
from textual_plotext import PlotextPlot

from . import charts
from .data import DataHub


ACCENT = "#A87820"
GREEN = "#00A868"
RED = "#E6505A"
BLUE = "#5096E6"
GRAY = "#8C96A0"


def _direction_text(direction: str) -> Text:
    color = GREEN if direction == "long" else RED if direction == "short" else GRAY
    return Text(direction.upper(), style=f"bold {color}")


def _conviction_bar(conviction: float, capped: bool) -> Text:
    filled = int(round(conviction / 10))
    bar = "█" * filled + "░" * (10 - filled)
    text = Text(f"{bar} {conviction:5.1f}")
    if capped:
        text.append("  ⛔regime", style=ACCENT)
    return text


class RankingsPane(Vertical):
    def __init__(self, hub: DataHub) -> None:
        super().__init__()
        self.hub = hub

    def compose(self) -> ComposeResult:
        table: DataTable = DataTable(id="rank-table", cursor_type="row")
        yield table
        with Horizontal(id="rank-panels"):
            yield Static(id="regime-panel", classes="panel")
            yield Static(id="factors-panel", classes="panel")

    def on_mount(self) -> None:
        table = self.query_one("#rank-table", DataTable)
        table.add_columns("coin", "direction", "conviction /100", "coverage", "top factor")
        self.reload()

    def reload(self) -> None:
        output = self.hub.ranker_output() or {}
        table = self.query_one("#rank-table", DataTable)
        table.clear()
        self._rankings = {row["coin"]: row for row in output.get("rankings") or ()}
        for row in output.get("rankings") or ():
            factors = row.get("top_factors") or []
            table.add_row(
                Text(row["coin"], style="bold"),
                _direction_text(str(row.get("direction"))),
                _conviction_bar(float(row.get("conviction") or 0.0), bool(row.get("regime_capped"))),
                f"{float(row.get('coverage') or 0.0):.0%}",
                Text(factors[0] if factors else "—"),
                key=row["coin"],
            )
        self.query_one("#regime-panel", Static).update(_regime_summary(output))
        panel = self.query_one("#factors-panel", Static)
        panel.update("Select a row to see all factors.")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        coin = str(event.row_key.value) if event.row_key else None
        row = (getattr(self, "_rankings", None) or {}).get(coin)
        if not row:
            return
        # Factor strings contain [metric=value] fragments, so build Rich Text
        # rather than markup (Textual would parse the brackets).
        text = Text()
        text.append(f"{coin} — factor contributions\n", style="bold")
        for factor in row.get("top_factors") or ():
            text.append(f"  • {factor}\n")
        hint = row.get("screener_hint") or {}
        if hint.get("side_hint"):
            text.append(
                f"  screener hint: {hint['side_hint']} (score {hint.get('screener_score')})\n"
            )
        if row.get("conviction_raw") is not None:
            text.append(
                f"  conviction before regime cap: {row['conviction_raw']}\n", style=ACCENT
            )
        self.query_one("#factors-panel", Static).update(text)


def _regime_summary(output: dict[str, Any]) -> str:
    regime = output.get("regime") or {}
    if not regime:
        return "No regime data — run positioning-rank."
    lines = ["[bold]BTC/ETH regime[/bold]"]
    for coin in ("btc", "eth"):
        ratio = regime.get(f"{coin}_downside_fuel_ratio")
        crowd = regime.get(f"{coin}_retail_crowding")
        lines.append(
            f"  {coin.upper()}: downside fuel ratio {ratio}"
            f"   retail crowding {crowd if crowd is not None else '—'}"
        )
    caps = []
    if regime.get("cap_alt_longs"):
        caps.append(f"[{RED}]alt LONGS capped[/]")
    if regime.get("cap_alt_shorts"):
        caps.append(f"[{RED}]alt SHORTS capped[/]")
    lines.append("  " + (" ".join(caps) if caps else f"[{GREEN}]no caps active[/]"))
    carry = output.get("carry") or {}
    triggered = [coin for coin, row in carry.items() if row.get("unwind_trigger")]
    lines.append(
        f"  carry unwind triggers: {', '.join(triggered) if triggered else 'none'}"
    )
    lines.append(f"  {regime.get('caveat', '')}")
    return "\n".join(lines)


class EnginePane(VerticalScroll):
    """Static reference: what feeds the ranker, and what each column means.

    Pure documentation — reads no files, makes no network calls. Scrollable
    since it's the longest single screen in the app.
    """

    def compose(self) -> ComposeResult:
        yield Static(id="engine-doc", classes="panel")

    def on_mount(self) -> None:
        self.query_one("#engine-doc", Static).update(_engine_doc())

    def reload(self) -> None:
        pass  # static content; nothing to reload


def _engine_doc() -> Group:
    signals = Table(title="8 positioning signals", expand=True)
    signals.add_column("signal", style="bold")
    signals.add_column("what it measures")
    signals.add_column("source")
    signals.add_column("used as", justify="center")
    rows = [
        ("smart_bias", "Are large, historically-profitable trader cohorts net long or short this coin?", "HyperTracker", "direct"),
        ("sm_flow_24h", "Labeled smart-money wallets opening/closing longs vs shorts, last 24h", "Nansen", "direct"),
        ("retail_bias", "Are small/retail-size accounts net long or short?", "HyperTracker", "[bold]fade[/bold]"),
        ("hlp_bias", "Which way is Hyperliquid's own market-making vault positioned?", "Hyperliquid", "[bold]fade[/bold]"),
        ("fuel_asym", "Is liquidation fuel stacked more below or above price?", "HyperTracker", "[bold]fade[/bold]"),
        ("crowding", "Is funding rate stretched in the crowd's own direction?", "Hyperliquid", "[bold]fade[/bold]"),
        ("weak_hands", "Are retail longs or retail shorts more underwater right now?", "HyperTracker", "direct"),
        ("spot_perp_div", "Is smart money accumulating/distributing spot opposite retail's perp position?", "Nansen", "bonus"),
    ]
    for row in rows:
        signals.add_row(*row)

    text = Text()
    text.append("\n“direct” ", style=GREEN)
    text.append("= a bullish reading on the signal supports a long call directly. ")
    text.append("“fade” ", style=RED)
    text.append(
        "= these four are contrarian: a crowded/one-sided reading argues for "
        "the OPPOSITE trade (crowded retail longs, a crowded HLP book, fuel stacked "
        "against a side, and stretched funding in the crowd's own direction all "
        "support fading that crowd). “bonus” = adds to the score when available "
        "but isn't counted in coverage.\n\n"
    )

    text.append("How conviction is built\n", style="bold underline")
    text.append(
        "Coins are never scored in isolation — every metric is ranked "
        "cross-sectionally, this coin vs. every other candidate in today's batch, "
        "on that one metric. The ranked positions are combined with weights into "
        "one score from -1 (max short conviction) to +1 (max long conviction). "
        "conviction = |score| × 100. So conviction reflects how extreme a coin is "
        "relative to today's other candidates, not an absolute probability.\n\n"
    )

    text.append("Coverage\n", style="bold underline")
    text.append(
        "How many of the 7 core signals (the table above minus spot_perp_div) "
        "actually had usable data for that coin. Missing data is never "
        "guessed — a missing metric is left out and the remaining weights are "
        "renormalized. 100% = all 7 resolved, the score rests on the full "
        "picture. 14% (1 of 7) = the whole call rides on a single metric — "
        "treat that with far more skepticism than the same conviction number "
        "backed by full coverage.\n\n"
    )

    text.append("Top factor\n", style="bold underline")
    text.append(
        "The single metric that contributed the most (by absolute weight) to "
        "that coin's score, written as a plain sentence with the raw value in "
        "brackets, e.g. “smart money 24h perp flow is short — supports shorts "
        "[sm_flow_24h=-20560.609]”. Select a row on the Rankings tab to see the "
        "full ranked list, not just the top one.\n\n"
    )

    text.append("The regime cap (⛔regime badge)\n", style="bold underline")
    text.append(
        "This is a market-wide RISK FLAG on a coin's direction, never a "
        "confirmation. It fires from BTC's own liquidation/stop fuel alone:\n"
    )
    text.append(
        "  • BTC fuel stacked ABOVE price dominates (squeeze risk) "
        "→ every coin's SHORT call gets conviction discounted — a BTC squeeze "
        "would tend to drag alts up, against the short.\n"
    )
    text.append(
        "  • BTC fuel stacked BELOW price dominates (crash risk) "
        "→ every coin's LONG call gets discounted — a BTC crash would drag "
        "alts down, against the long.\n"
    )
    text.append(
        "The engine still believes the coin's own direction based on its own "
        "cohort/flow data (that's why direction didn't flip) — it's discounting "
        "conviction because that specific direction is the one exposed to being "
        "overridden by a market-wide BTC move. No badge does not mean BTC is "
        "calm — it means the current fuel imbalance doesn't oppose this coin's "
        "particular call.\n\n"
    )

    text.append(
        "Reading the BTC/ETH regime panel (bottom-left, Rankings tab)\n",
        style="bold underline",
    )
    text.append(
        "The panel is six lines, top to bottom. Here's what each one means:\n\n"
    )
    text.append("  1. ", style="bold")
    text.append("“BTC/ETH regime” — just the panel's header, no data.\n")
    text.append("  2–3. ", style="bold")
    text.append(
        "“BTC: downside fuel ratio X   retail crowding Y” (line 2) and the "
        "same for ETH (line 3). ratio = harvestable liquidation+stop notional "
        "below price ÷ above price, within ±3% of mark, for that coin itself. "
        "≥1.5 → crash fuel dominates (this is what caps LONGS on line 4). "
        "≤0.67 → squeeze fuel dominates (caps SHORTS). Between those, neither "
        "cap fires. crowding = that coin's own retail_bias — positive = "
        "retail net long, negative = net short; shown for context only, it "
        "doesn't itself trigger a cap.\n"
    )
    text.append("  4. ", style="bold")
    text.append(
        "“alt LONGS capped” / “alt SHORTS capped” / “no caps active” — the "
        "direct consequence of the ratios on lines 2–3 crossing their "
        "threshold. This is the line that explains every ⛔regime badge you "
        "see on individual Rankings rows.\n"
    )
    text.append("  5. ", style="bold")
    text.append(
        "“carry unwind triggers: none” (or a coin list) — a separate "
        "detector: it flags coins where large wallets holding spot-long + "
        "perp-short (funding farmers, not directional traders) are about to "
        "be forced to unwind because funding just flipped negative on them. "
        "A coin showing up here means real mechanical buy-perp/sell-spot "
        "pressure is likely coming, unrelated to anyone's directional view.\n"
    )
    text.append("  6. ", style="bold")
    text.append(
        "the caveat — a fixed disclaimer that this whole regime read only "
        "sees Hyperliquid's own order flow, while BTC/ETH price discovery "
        "actually happens across Binance, CME, and the ETFs too — treat the "
        "ratios as a sample, not gospel.\n\n"
    )

    text.append(
        "Reading the Flow Engine chart (cascade ladder, Flow Engine tab)\n",
        style="bold underline",
    )
    text.append(
        "Axes are like the fuel chart, not the price chart: X = price, "
        "walked outward from mark in fixed 0.5% steps to about ±20% (NOT "
        "time). Y = $M of liquidation notional that would trigger at that "
        "one step — a step's own number, not a running total. The amber "
        "vertical line is mark price, splitting the chart into a down half "
        "(left) and an up half (right).\n\n"
    )
    text.append(
        "This chart isn't just showing where the fuel sits — the fuel chart "
        "already does that — it simulates, step by step outward from mark: "
        "“if this step's liquidations fire, is the resulting price move big "
        "enough to also trigger the next step?”\n"
    )
    text.append("  • ", style="bold")
    text.append(
        "gray bar = absorbed — fuel exists there, but the engine estimates "
        "the market has enough depth to soak up the forced flow without it "
        "reaching the next step. A one-off shock, not a chain reaction.\n"
    )
    text.append("  • ", style="bold")
    text.append(
        "solid red (down) / solid green (up) = self-sustaining — that "
        "step's forced flow is estimated to move price at least 0.5% on its "
        "own, reaching the next step and triggering it too. Consecutive "
        "self-sustaining steps chain into a single cascade (the domino "
        "zone).\n"
    )
    text.append(
        "“— ADL RISK” in the title means fuel is heavy enough on both sides "
        "that Hyperliquid's auto-deleverage could also force-close "
        "profitable opposite-side positions, amplifying the move beyond "
        "what's visible in the bars.\n\n"
    )
    text.append(
        "Below the chart: the sweep-scenarios table walks the SAME resting "
        "stop orders shown on the Positioning Map's wall chart, but as "
        "if-thens — “sweep to this price, $X of stops fire, landing here” — "
        "classified as continuation risk or wick-reversal candidate "
        "depending on whether the landing zone hits a smart-money defense "
        "band. The contagion table is market-wide (not tied to the coin "
        "dropdown): for each BTC shock size, how many large cross-margin "
        "accounts breach and what gets force-bought/sold as a result — this "
        "is where a coin you never scanned can show up, purely because "
        "someone else's BTC position blew up their whole account.\n"
    )

    return Group(signals, text)


class MapPane(Vertical):
    def __init__(self, hub: DataHub) -> None:
        super().__init__()
        self.hub = hub
        self.coin: str | None = None

    def compose(self) -> ComposeResult:
        yield Select([], prompt="coin", id="map-coin", allow_blank=True)
        yield PlotextPlot(id="price-plot")
        with Horizontal(id="map-lower"):
            yield PlotextPlot(id="fuel-plot")
            yield PlotextPlot(id="walls-plot")
        yield Static(id="readouts", classes="panel")

    def on_mount(self) -> None:
        self.reload()

    def reload(self) -> None:
        coins = self.hub.mapped_coins()
        select = self.query_one("#map-coin", Select)
        select.set_options((coin, coin) for coin in coins)
        if coins and (self.coin not in coins):
            self.coin = coins[0]
        if self.coin:
            select.value = self.coin
            self._render_coin(self.coin)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "map-coin" and event.value != Select.BLANK:
            self.coin = str(event.value)
            self._render_coin(self.coin)

    def _render_coin(self, coin: str) -> None:
        payload = self.hub.map_for(coin)
        if payload is None:
            self.query_one("#readouts", Static).update(f"No map for {coin}.")
            return
        candles = self.hub.candles(coin, days=30)
        price = self.query_one("#price-plot", PlotextPlot)
        charts.draw_price_map(price.plt, candles, payload)
        price.refresh()
        fuel = self.query_one("#fuel-plot", PlotextPlot)
        charts.draw_fuel(fuel.plt, payload)
        fuel.refresh()
        walls = self.query_one("#walls-plot", PlotextPlot)
        charts.draw_walls(walls.plt, payload)
        walls.refresh()
        self.query_one("#readouts", Static).update(_readout_text(payload, self.hub))


def _readout_text(payload: dict[str, Any], hub: DataHub) -> str:
    readouts = payload.get("readouts") or {}
    sweep = readouts.get("sweep_asymmetry") or {}
    under = readouts.get("underwater_share") or {}
    nearest = readouts.get("nearest_defended_level") or {}
    stale = f" [{RED}]STALE[/]" if hub.map_stale(payload) else ""
    lines = [
        f"[bold]{payload.get('coin')}[/bold] snapshot {payload.get('snapshot_at', '?')[:16]}{stale}",
        (
            f"  sweep ±{sweep.get('band_pct')}: below ${_millions(sweep.get('harvestable_below_usd'))}"
            f" vs above ${_millions(sweep.get('harvestable_above_usd'))}"
            f" → [bold]{sweep.get('verdict')}[/bold]"
        ),
        (
            f"  underwater: retail longs {_pct(under.get('retail_long'))},"
            f" retail shorts {_pct(under.get('retail_short'))}"
        ),
    ]
    for side in ("below", "above"):
        level = nearest.get(side)
        if level:
            lines.append(
                f"  nearest defense {side}: {level['level']:g}"
                f" ({level['cohort']} {level['side']}, ${_millions(level.get('notional_usd'))})"
            )
    annotations = payload.get("annotations") or {}
    lines.append(
        f"  HLP ${_millions(annotations.get('hlp_notional_usd'))}"
        f"  |  SM 24h flow ${_millions(annotations.get('sm_flow_24h_usd'))}"
    )
    flow = payload.get("flow") or {}
    for scenario in (flow.get("sweep_scenarios") or [])[:2]:
        lines.append(
            f"  sweep @{scenario['trigger_price']:g}: ${_millions(scenario['stop_flow_usd'])}"
            f" stops → {scenario['classification']}"
        )
    return "\n".join(lines)


class FlowPane(Vertical):
    def __init__(self, hub: DataHub) -> None:
        super().__init__()
        self.hub = hub
        self.coin: str | None = None

    def compose(self) -> ComposeResult:
        yield Select([], prompt="coin", id="flow-coin", allow_blank=True)
        yield PlotextPlot(id="cascade-plot")
        with Horizontal(id="flow-lower"):
            yield DataTable(id="sweep-table")
            yield DataTable(id="contagion-table")

    def on_mount(self) -> None:
        sweeps = self.query_one("#sweep-table", DataTable)
        sweeps.add_columns("sweep trigger", "stops $M", "landing", "class")
        contagion = self.query_one("#contagion-table", DataTable)
        contagion.add_columns("BTC shock", "breaches", "top forced flows")
        self.reload()

    def reload(self) -> None:
        coins = self.hub.flow_coins()
        select = self.query_one("#flow-coin", Select)
        select.set_options((coin, coin) for coin in coins)
        if coins and (self.coin not in coins):
            self.coin = coins[0]
        if self.coin:
            select.value = self.coin
            self._render_coin(self.coin)
        self._render_contagion()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "flow-coin" and event.value != Select.BLANK:
            self.coin = str(event.value)
            self._render_coin(self.coin)

    def _render_coin(self, coin: str) -> None:
        output = self.hub.flow_output() or {}
        ladder = (output.get("cascade_ladders") or {}).get(coin)
        plot = self.query_one("#cascade-plot", PlotextPlot)
        charts.draw_cascade(plot.plt, ladder or {})
        plot.refresh()
        table = self.query_one("#sweep-table", DataTable)
        table.clear()
        for scenario in (output.get("sweep_scenarios") or {}).get(coin) or ():
            style = RED if scenario.get("classification") == "continuation risk" else GREEN
            table.add_row(
                f"{scenario['trigger_price']:g} ({scenario['side']})",
                _millions(scenario.get("stop_flow_usd")),
                f"{scenario.get('projected_landing'):g}",
                Text(str(scenario.get("classification")), style=style),
            )

    def _render_contagion(self) -> None:
        output = self.hub.flow_output() or {}
        contagion = output.get("contagion") or {}
        table = self.query_one("#contagion-table", DataTable)
        table.clear()
        for scenario in contagion.get("scenarios") or ():
            flows = scenario.get("forced_flows") or []
            summary = ", ".join(
                f"{flow['coin']} {flow['direction']} ${_millions(flow['forced_flow_usd'])}"
                for flow in flows[:3]
            )
            shock = float(scenario.get("shock") or 0.0)
            table.add_row(
                Text(f"{shock:+.0%}", style=RED if shock < 0 else GREEN),
                str(scenario.get("breaching_accounts")),
                summary or "—",
            )


class CalibratePane(Vertical):
    def __init__(self, hub: DataHub) -> None:
        super().__init__()
        self.hub = hub

    def compose(self) -> ComposeResult:
        yield Static(id="calibration", classes="panel")

    def on_mount(self) -> None:
        self.reload()

    def reload(self) -> None:
        report = self.hub.calibration_report()
        target = self.query_one("#calibration", Static)
        if not report:
            target.update("No calibration report — run positioning-calibrate.")
            return
        sample = report.get("sample") or {}
        lines = [
            "[bold]Calibration report[/bold]  " + str(report.get("generated_at", ""))[:16],
            (
                f"  {sample.get('coin_runs_with_returns')} graded coin-runs over"
                f" {sample.get('distinct_run_days')} days;"
                f" {sample.get('realized_flow_scenarios')} realized flow scenarios"
            ),
        ]
        for direction, horizons in (report.get("direction_performance") or {}).items():
            for horizon, stats in horizons.items():
                lines.append(
                    f"  {direction:<8} {horizon}: mean {stats['mean_return']:+.4f}"
                    f"  hit {stats['hit_rate']:.0%} (n={stats['count']})"
                )
        for metric, horizons in (report.get("metric_information") or {}).items():
            ic = (horizons.get("3d") or {}).get("mean_rank_ic")
            if ic is not None:
                lines.append(f"  IC(3d) {metric:<16} {ic:+.3f} over {horizons['3d']['runs']} runs")
        if report.get("suggested_weights"):
            lines.append(f"  suggested weights: {report['suggested_weights']}")
        if report.get("suggested_impact_k_per_coin"):
            lines.append(f"  suggested impact k: {report['suggested_impact_k_per_coin']}")
        lines.append(f"  [dim]{report.get('note', '')}[/dim]")
        target.update("\n".join(lines))


class HyperTUIApp(App):
    """Terminal cockpit for the positioning engine."""

    TITLE = "HyperTUI — positioning intelligence"
    CSS = """
    #rank-table { height: 1fr; }
    #rank-panels { height: auto; max-height: 12; }
    .panel { padding: 0 1; border: round $surface-lighten-2; width: 1fr; }
    #price-plot { height: 3fr; min-height: 14; }
    #map-lower { height: 2fr; min-height: 10; }
    #fuel-plot, #walls-plot { width: 1fr; }
    #readouts { height: auto; max-height: 10; }
    #cascade-plot { height: 2fr; min-height: 12; }
    #flow-lower { height: 1fr; }
    #sweep-table, #contagion-table { width: 1fr; }
    #calibration { height: 1fr; }
    #engine-doc { height: auto; }
    Select { width: 24; }
    """
    BINDINGS = [
        Binding("q", "quit", "quit"),
        Binding("r", "reload", "reload files"),
        Binding("g", "run_rank", "run rank"),
        Binding("f", "run_flow", "run flow"),
        Binding("1", "tab('tab-rank')", "rankings", show=False),
        Binding("2", "tab('tab-map')", "map", show=False),
        Binding("3", "tab('tab-flow')", "flow", show=False),
        Binding("4", "tab('tab-cal')", "calibration", show=False),
        Binding("5", "tab('tab-engine')", "engine", show=False),
    ]

    def __init__(self, hub: DataHub | None = None) -> None:
        super().__init__()
        self.hub = hub or DataHub()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent():
            with TabPane("1 Rankings", id="tab-rank"):
                yield RankingsPane(self.hub)
            with TabPane("2 Positioning Map", id="tab-map"):
                yield MapPane(self.hub)
            with TabPane("3 Flow Engine", id="tab-flow"):
                yield FlowPane(self.hub)
            with TabPane("4 Calibration", id="tab-cal"):
                yield CalibratePane(self.hub)
            with TabPane("5 Engine", id="tab-engine"):
                yield EnginePane()
        yield Static(self.hub.status_line(), id="status-bar")
        yield Footer()

    def action_reload(self) -> None:
        for pane_type in (RankingsPane, MapPane, FlowPane, CalibratePane, EnginePane):
            for pane in self.query(pane_type):
                pane.reload()
        self.query_one("#status-bar", Static).update(self.hub.status_line())
        self.notify("Reloaded from disk.")

    def action_tab(self, tab_id: str) -> None:
        self.query_one(TabbedContent).active = tab_id

    def action_run_rank(self) -> None:
        self.notify("Running positioning-rank… (this fetches live data)")
        self.run_worker(self._run_rank, thread=True, exclusive=True, group="engine")

    def action_run_flow(self) -> None:
        self.notify("Running flow engine… (this fetches live data)")
        self.run_worker(self._run_flow, thread=True, exclusive=True, group="engine")

    def _run_rank(self) -> None:
        from .engine.positioning.pipeline import run_daily

        try:
            run_daily(data_dir=self.hub.data_root, reports_dir=self.hub.reports_dir)
            self.call_from_thread(self._after_engine, "positioning-rank finished")
        except Exception as exc:
            self.call_from_thread(self.notify, f"rank failed: {exc}", severity="error")

    def _run_flow(self) -> None:
        from .engine.positioning.flow_engine import run_flow_engine

        try:
            run_flow_engine(data_dir=self.hub.data_root)
            self.call_from_thread(self._after_engine, "flow engine finished")
        except Exception as exc:
            self.call_from_thread(self.notify, f"flow failed: {exc}", severity="error")

    def _after_engine(self, message: str) -> None:
        self.notify(message)
        self.action_reload()


def main() -> int:
    parser = argparse.ArgumentParser(prog="hypertui")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Engine data dir (contains positioning/); default: ./data or ../data",
    )
    args = parser.parse_args()
    HyperTUIApp(DataHub(args.data_dir)).run()
    return 0


def _millions(value: Any) -> str:
    try:
        return f"{float(value) / 1e6:,.1f}M"
    except (TypeError, ValueError):
        return "—"


def _pct(value: Any) -> str:
    try:
        return f"{float(value):.0%}"
    except (TypeError, ValueError):
        return "—"


if __name__ == "__main__":
    raise SystemExit(main())
