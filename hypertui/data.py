from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from .engine.positioning.map import map_is_stale
from .engine.storage import load_candles


class DataHub:
    """Read-only view over the engine's on-disk artifacts.

    The engine writes everything relative to a data dir (`data/positioning/…`).
    Resolution order: explicit argument > HYPERTUI_DATA_DIR > ./data >
    ../data (running from inside HyperTUI next to the Qualla checkout).
    """

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_root = _resolve_data_dir(data_dir)
        self.reports_dir = self.data_root.parent / "reports"

    @property
    def positioning_dir(self) -> Path:
        return self.data_root / "positioning"

    def ranker_output(self) -> dict[str, Any] | None:
        return _read_json(self.positioning_dir / "ranker_output.json")

    def flow_output(self) -> dict[str, Any] | None:
        return _read_json(self.positioning_dir / "flow_output.json")

    def calibration_report(self) -> dict[str, Any] | None:
        return _read_json(self.positioning_dir / "calibration_report.json")

    def mapped_coins(self) -> list[str]:
        maps_dir = self.positioning_dir / "maps"
        if not maps_dir.exists():
            return []
        return sorted(path.stem.upper() for path in maps_dir.glob("*.json"))

    def map_for(self, coin: str) -> dict[str, Any] | None:
        return _read_json(self.positioning_dir / "maps" / f"{coin.upper()}.json")

    def map_stale(self, payload: dict[str, Any] | None) -> bool:
        return payload is None or map_is_stale(payload)

    def candles(self, coin: str, days: int = 30) -> pd.DataFrame:
        frame = load_candles(coin, "1d", self.data_root)
        if frame.empty or "time" not in frame.columns:
            return pd.DataFrame()
        frame = frame.copy()
        frame["time"] = pd.to_datetime(frame["time"], utc=True)
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        return frame[frame["time"] >= pd.Timestamp(cutoff)].reset_index(drop=True)

    def flow_coins(self) -> list[str]:
        output = self.flow_output() or {}
        return sorted((output.get("cascade_ladders") or {}).keys())

    def status_line(self) -> str:
        parts: list[str] = [f"data: {self.data_root}"]
        output = self.ranker_output()
        if output:
            parts.append(f"last rank: {output.get('generated_at', '?')[:16]}")
            budget = (output.get("call_budget") or {}).get("hypertracker") or {}
            if budget:
                parts.append(f"HT budget {budget.get('used')}/{budget.get('limit')}")
        else:
            parts.append("no ranker_output.json — run positioning-rank")
        flow = self.flow_output()
        if flow:
            parts.append(f"last flow: {flow.get('generated_at', '?')[:16]}")
        return "  |  ".join(parts)


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    env = os.getenv("HYPERTUI_DATA_DIR", "").strip()
    if env:
        return Path(env)
    for candidate in (Path("data"), Path("..") / "data"):
        if (candidate / "positioning").exists() or candidate.exists():
            return candidate
    return Path("data")


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


__all__ = ["DataHub"]
