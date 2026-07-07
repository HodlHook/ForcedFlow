from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import plotext
import pytest

from hypertui.charts import draw_cascade, draw_fuel, draw_price_map, draw_walls
from hypertui.cli import build_parser
from hypertui.data import DataHub


NOW = datetime.now(timezone.utc)


def _fixture_data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    positioning = data / "positioning" / "maps"
    positioning.mkdir(parents=True)
    map_payload = {
        "coin": "AAA",
        "mark_px": 100.0,
        "snapshot_at": NOW.isoformat().replace("+00:00", "Z"),
        "stale_after_minutes": 45,
        "layers": {
            "liquidation_fuel": [
                {"price_low": 94.0, "price_high": 95.0, "liquidation_usd": 5e6, "side": "below"},
                {"price_low": 105.0, "price_high": 106.0, "liquidation_usd": 2e6, "side": "above"},
            ],
            "stop_tp_walls": {
                "bins": [
                    {
                        "price_low": 96.0,
                        "price_high": 96.5,
                        "stop_sell_usd": 3e6,
                        "stop_buy_usd": 0.0,
                        "tp_sell_usd": 1e6,
                        "tp_buy_usd": 0.0,
                    }
                ],
                "unsized_position_tpsl_counts": {"stop": 3, "take_profit": 1},
            },
            "pain_lines": [
                {"cohort": "retail", "side": "long", "entry_vwap": 104.0, "notional_usd": 1e6}
            ],
            "defense_lines": [
                {"cohort": "smart", "side": "short", "entry_vwap": 108.0, "notional_usd": 5e6}
            ],
        },
        "readouts": {
            "sweep_asymmetry": {
                "band_pct": 0.03,
                "harvestable_below_usd": 8e6,
                "harvestable_above_usd": 2e6,
                "verdict": "path of least resistance: down",
            },
            "nearest_defended_level": {"below": None, "above": None},
            "underwater_share": {"retail_long": 0.5, "retail_short": 0.2},
        },
        "annotations": {"hlp_notional_usd": -1e5, "sm_flow_24h_usd": 2e5},
    }
    (positioning / "AAA.json").write_text(json.dumps(map_payload))
    (data / "positioning" / "ranker_output.json").write_text(
        json.dumps(
            {
                "generated_at": NOW.isoformat(),
                "rankings": [
                    {
                        "coin": "AAA",
                        "direction": "long",
                        "conviction": 55.0,
                        "coverage": 0.86,
                        "top_factors": ["profitable cohorts lean long [smart_bias=+0.5]"],
                        "screener_hint": {"side_hint": "long", "screener_score": 60},
                    }
                ],
                "regime": {
                    "btc_downside_fuel_ratio": 0.5,
                    "eth_downside_fuel_ratio": 1.0,
                    "cap_alt_longs": False,
                    "cap_alt_shorts": True,
                    "caveat": "HL-only sample",
                },
                "carry": {"AAA": {"unwind_trigger": False}},
                "call_budget": {"hypertracker": {"used": 10, "limit": 95}},
            }
        )
    )
    (data / "positioning" / "flow_output.json").write_text(
        json.dumps(
            {
                "generated_at": NOW.isoformat(),
                "cascade_ladders": {
                    "AAA": {
                        "coin": "AAA",
                        "mark_px": 100.0,
                        "adl_risk": True,
                        "down": {
                            "steps": [
                                {"step": 1, "price": 99.5, "triggered_usd": 1e6, "self_sustaining": False},
                                {"step": 2, "price": 99.0, "triggered_usd": 8e6, "self_sustaining": True},
                            ],
                            "cascades": [],
                            "total_triggered_usd": 9e6,
                        },
                        "up": {"steps": [], "cascades": [], "total_triggered_usd": 0.0},
                    }
                },
                "sweep_scenarios": {
                    "AAA": [
                        {
                            "trigger_price": 96.25,
                            "side": "below",
                            "stop_flow_usd": 3e6,
                            "projected_landing": 95.9,
                            "classification": "continuation risk",
                        }
                    ]
                },
                "contagion": {
                    "scenarios": [
                        {
                            "shock": -0.05,
                            "breaching_accounts": 1,
                            "forced_flows": [
                                {"coin": "BBB", "direction": "sell", "forced_flow_usd": -2e6}
                            ],
                        }
                    ]
                },
            }
        )
    )
    candles_dir = data / "candles" / "1d"
    candles_dir.mkdir(parents=True)
    rows = []
    for offset in range(20, 0, -1):
        stamp = NOW - timedelta(days=offset)
        rows.append(
            {
                "time": stamp.isoformat(),
                "open": 100.0,
                "high": 103.0,
                "low": 97.0,
                "close": 101.0,
                "volume": 5.0,
            }
        )
    pd.DataFrame(rows).to_csv(candles_dir / "AAA.csv", index=False)
    return data


class TestDataHub:
    def test_loads_fixture_artifacts(self, tmp_path):
        hub = DataHub(_fixture_data_dir(tmp_path))
        assert hub.mapped_coins() == ["AAA"]
        assert hub.ranker_output()["rankings"][0]["coin"] == "AAA"
        assert hub.flow_coins() == ["AAA"]
        assert not hub.map_stale(hub.map_for("AAA"))
        assert len(hub.candles("AAA", days=30)) == 20
        assert "HT budget 10/95" in hub.status_line()

    def test_missing_dir_is_graceful(self, tmp_path):
        hub = DataHub(tmp_path / "nowhere")
        assert hub.ranker_output() is None
        assert hub.mapped_coins() == []
        assert "no ranker_output.json" in hub.status_line()


class TestCharts:
    def _map(self, tmp_path):
        hub = DataHub(_fixture_data_dir(tmp_path))
        return hub, hub.map_for("AAA")

    def test_price_map_builds(self, tmp_path):
        hub, payload = self._map(tmp_path)
        plotext.clear_figure()
        plotext.plotsize(90, 25)
        assert draw_price_map(plotext, hub.candles("AAA"), payload)
        assert len(plotext.build()) > 100

    def test_fuel_and_walls_build(self, tmp_path):
        _, payload = self._map(tmp_path)
        for draw in (draw_fuel, draw_walls):
            plotext.clear_figure()
            plotext.plotsize(90, 18)
            assert draw(plotext, payload)
            assert len(plotext.build()) > 100

    def test_cascade_builds_and_handles_empty(self, tmp_path):
        hub = DataHub(_fixture_data_dir(tmp_path))
        ladder = hub.flow_output()["cascade_ladders"]["AAA"]
        plotext.clear_figure()
        plotext.plotsize(90, 18)
        assert draw_cascade(plotext, ladder)
        output = plotext.build()
        assert "ADL RISK" in output
        plotext.clear_figure()
        assert draw_cascade(plotext, {}) is False


class TestApp:
    def test_tabs_render_and_reload(self, tmp_path):
        from textual.widgets import DataTable

        from hypertui.app import HyperTUIApp

        hub = DataHub(_fixture_data_dir(tmp_path))
        app = HyperTUIApp(hub)

        async def drive():
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.pause()
                assert app.query_one("#rank-table", DataTable).row_count == 1
                await pilot.press("down")
                await pilot.pause()
                await pilot.press("2")
                await pilot.pause()
                await pilot.press("3")
                await pilot.pause()
                assert app.query_one("#sweep-table", DataTable).row_count == 1
                assert app.query_one("#contagion-table", DataTable).row_count == 1
                await pilot.press("4")
                await pilot.pause()
                await pilot.press("5")
                await pilot.pause()
                from textual.widgets import Static

                doc = app.query_one("#engine-doc", Static)
                assert doc.content is not None
                await pilot.press("r")
                await pilot.pause()

        asyncio.run(drive())


class TestEngineDoc:
    def test_signals_table_and_explanations_present(self):
        from rich.console import Console

        from hypertui.app import _engine_doc

        console = Console(record=True, width=140)
        console.print(_engine_doc())
        rendered = console.export_text()
        for expected in (
            "8 positioning signals",
            "smart_bias",
            "spot_perp_div",
            "How conviction is built",
            "Coverage",
            "Top factor",
            "regime cap",
            "downside fuel ratio",
            "carry unwind triggers",
        ):
            assert expected in rendered


class TestCli:
    def test_all_subcommands_registered(self):
        parser = build_parser()
        for command in ("rank", "flow", "map", "backfill", "calibrate", "watch"):
            args = parser.parse_args([command] + (
                ["--candidates", "x.json"] if command == "rank" else
                ["--coins", "BTC"] if command == "map" else []
            ))
            assert args.func.__module__ == "hypertui.cli"

    def test_rank_requires_candidates(self):
        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["rank"])
