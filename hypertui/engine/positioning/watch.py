from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..config import DEFAULT_DATA_DIR
from ..hyperliquid import HyperliquidClient
from .config import PositioningConfig, load_config, positioning_dir
from .flow_engine import run_flow_engine


def watch_btc_and_rerun(
    *,
    config: PositioningConfig | None = None,
    data_dir: Path = DEFAULT_DATA_DIR,
    interval_minutes: float | None = None,
    max_iterations: int | None = None,
    runner: Callable[..., Any] | None = None,
    on_event: Callable[[str], None] = print,
) -> int:
    """Event-triggered flow rerun (10.2): watch BTC, rerun on >threshold moves.

    Polls BTC's mid (free allMids call) and reruns the flow engine when price
    has moved more than flow_rerun_btc_move_pct since the last flow run.
    `interval_minutes` additionally forces periodic reruns. Runs until
    interrupted (or max_iterations, used by tests). HT snapshots refresh every
    15-20 minutes, so reruns inside that window mostly re-read cache.
    """
    config = config or load_config()
    base_dir = positioning_dir(data_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    state_path = base_dir / "watch_state.json"
    hl = HyperliquidClient()
    run = runner or (lambda: run_flow_engine(config=config, data_dir=data_dir))

    state = _load_state(state_path)
    iterations = 0
    reruns = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        try:
            btc_px = _btc_mid(hl)
        except Exception as exc:
            on_event(f"watch: price poll failed ({exc}); retrying")
            time.sleep(config.watch_poll_seconds)
            continue
        anchor = state.get("last_flow_btc_px")
        last_run_at = _parse(state.get("last_flow_at"))
        move = abs(btc_px / anchor - 1.0) if anchor else None
        due_move = move is not None and move >= config.flow_rerun_btc_move_pct
        due_time = (
            interval_minutes is not None
            and last_run_at is not None
            and (datetime.now(timezone.utc) - last_run_at).total_seconds()
            >= interval_minutes * 60
        )
        if anchor is None or due_move or due_time:
            reason = (
                "first run"
                if anchor is None
                else f"BTC moved {move:+.2%}" if due_move else "interval elapsed"
            )
            on_event(f"watch: rerunning flow engine ({reason}, BTC {btc_px})")
            try:
                run()
                state = {
                    "last_flow_btc_px": btc_px,
                    "last_flow_at": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                }
                _save_state(state_path, state)
                reruns += 1
            except Exception as exc:
                on_event(f"watch: flow run failed ({exc})")
        if max_iterations is None or iterations < max_iterations:
            time.sleep(config.watch_poll_seconds)
    return reruns


def _btc_mid(hl: HyperliquidClient) -> float:
    mids = hl.post_info({"type": "allMids"})
    if not isinstance(mids, dict):
        raise RuntimeError("unexpected allMids response")
    price = float(mids.get("BTC") or 0.0)
    if not math.isfinite(price) or price <= 0:
        raise RuntimeError("no BTC mid in allMids response")
    return price


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def _parse(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


__all__ = ["watch_btc_and_rerun"]
