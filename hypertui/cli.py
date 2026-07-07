from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .engine.config import DEFAULT_DATA_DIR
from .engine.positioning import load_config


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="forcedflow", description="ForcedFlow positioning-engine CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    rank = sub.add_parser("rank", help="Run the cross-sectional positioning ranker")
    rank.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    rank.add_argument(
        "--candidates",
        type=Path,
        required=True,
        help="JSON file: a list of symbols, or {coin, side, score} objects",
    )
    rank.add_argument("--no-alerts", action="store_true")
    rank.set_defaults(func=cmd_rank)

    flow = sub.add_parser("flow", help="Run the mechanical flow engine")
    flow.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    flow.add_argument(
        "--coins", default=None, help="Comma-separated coins; default: last rank's mapped coins"
    )
    flow.add_argument("--no-contagion", action="store_true")
    flow.set_defaults(func=cmd_flow)

    map_cmd = sub.add_parser("map", help="Build Positioning Maps for explicit coins")
    map_cmd.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    map_cmd.add_argument("--coins", required=True, help="Comma-separated coins, e.g. BTC,ETH")
    map_cmd.set_defaults(func=cmd_map)

    backfill = sub.add_parser(
        "backfill", help="Grade past ranker/flow predictions against realized candles"
    )
    backfill.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    backfill.set_defaults(func=cmd_backfill)

    calibrate = sub.add_parser(
        "calibrate", help="Report metric IC, direction performance, impact-k suggestions"
    )
    calibrate.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    calibrate.set_defaults(func=cmd_calibrate)

    watch = sub.add_parser(
        "watch", help="Watch BTC and rerun the flow engine on large moves"
    )
    watch.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    watch.add_argument(
        "--interval-minutes",
        type=float,
        default=None,
        help="Also force a rerun every N minutes regardless of price",
    )
    watch.set_defaults(func=cmd_watch)

    return parser


def cmd_rank(args: argparse.Namespace) -> int:
    from .engine.positioning.pipeline import run_daily

    output = run_daily(
        candidates_path=args.candidates,
        config=load_config(),
        data_dir=args.data_dir,
        send_alert_hooks=not args.no_alerts,
    )
    print(f"Run {output['run_id']}: ranked {len(output['rankings'])} candidates")
    for row in output["rankings"]:
        print(
            f"  {row['coin']:<10} {row['direction']:<7} conviction {row['conviction']:>5.1f}"
            f"  coverage {row['coverage']:.0%}"
        )
    print(f"Wrote {args.data_dir / 'positioning' / 'ranker_output.json'}")
    return 0


def cmd_flow(args: argparse.Namespace) -> int:
    from .engine.positioning.flow_engine import run_flow_engine

    coins = (
        [coin.strip() for coin in str(args.coins).split(",") if coin.strip()]
        if args.coins
        else None
    )
    output = run_flow_engine(
        coins,
        config=load_config(),
        data_dir=args.data_dir,
        include_contagion=not args.no_contagion,
    )
    print(f"Flow engine ran on: {', '.join(output['coins'])}")
    print(f"Wrote {args.data_dir / 'positioning' / 'flow_output.json'}")
    return 0


def cmd_map(args: argparse.Namespace) -> int:
    from .engine.positioning.pipeline import build_maps

    coins = [coin.strip() for coin in str(args.coins).split(",") if coin.strip()]
    results = build_maps(coins, config=load_config(), data_dir=args.data_dir)
    for coin, payload in results.items():
        status = "ok" if payload is not None else "no map (missing HT data or mark price)"
        print(f"  {coin}: {status}")
    return 0


def cmd_backfill(args: argparse.Namespace) -> int:
    from .engine.positioning.backfill import backfill_flow_realizations, backfill_forward_returns
    from .engine.positioning.store import PositioningStore

    config = load_config()
    store = PositioningStore(args.data_dir / "positioning" / "positioning.db")
    filled = backfill_forward_returns(store, config=config, data_dir=args.data_dir)
    print(f"Backfilled forward returns: {filled}")
    graded = backfill_flow_realizations(store, config=config, data_dir=args.data_dir)
    print(f"Graded flow scenarios: {graded}")
    return 0


def cmd_calibrate(args: argparse.Namespace) -> int:
    from .engine.positioning.calibrate import run_calibration_report

    report = run_calibration_report(config=load_config(), data_dir=args.data_dir)
    sample = report["sample"]
    print(
        f"Sample: {sample['coin_runs_with_returns']} graded coin-runs over"
        f" {sample['distinct_run_days']} days; {sample['realized_flow_scenarios']}"
        f" realized flow scenarios"
    )
    print(f"  {report['note']}")
    print(f"Wrote {args.data_dir / 'positioning' / 'calibration_report.json'}")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    from .engine.positioning.watch import watch_btc_and_rerun

    config = load_config()
    print(
        f"Watching BTC: rerun on {config.flow_rerun_btc_move_pct:.1%} move"
        + (f" or every {args.interval_minutes:g} min" if args.interval_minutes else "")
        + f", polling every {config.watch_poll_seconds:g}s. Ctrl-C to stop."
    )
    watch_btc_and_rerun(
        config=config, data_dir=args.data_dir, interval_minutes=args.interval_minutes
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
