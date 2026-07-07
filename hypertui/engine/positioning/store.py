from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..config import DEFAULT_DATA_DIR
from .ranker import RankedCoin


DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "positioning" / "positioning.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    config_json TEXT NOT NULL,
    budget_json TEXT,
    shared_errors_json TEXT
);
CREATE TABLE IF NOT EXISTS coin_runs (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    coin TEXT NOT NULL,
    created_at TEXT NOT NULL,
    direction TEXT NOT NULL,
    conviction REAL NOT NULL,
    long_score REAL NOT NULL,
    coverage REAL NOT NULL,
    mark_px REAL,
    metrics_json TEXT NOT NULL,
    ranks_json TEXT NOT NULL,
    contributions_json TEXT NOT NULL,
    factors_json TEXT NOT NULL,
    screener_hint_json TEXT,
    snapshot_errors_json TEXT,
    fwd_ret_1d REAL,
    fwd_ret_3d REAL,
    fwd_ret_7d REAL,
    PRIMARY KEY (run_id, coin)
);
CREATE INDEX IF NOT EXISTS idx_coin_runs_created ON coin_runs (created_at);
CREATE TABLE IF NOT EXISTS maps (
    run_id TEXT NOT NULL,
    coin TEXT NOT NULL,
    created_at TEXT NOT NULL,
    map_json TEXT NOT NULL,
    carry_json TEXT,
    PRIMARY KEY (run_id, coin)
);
CREATE TABLE IF NOT EXISTS flow_scenarios (
    scenario_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    coin TEXT NOT NULL,
    kind TEXT NOT NULL,
    trigger_price REAL,
    predicted_impact_mid REAL,
    payload_json TEXT NOT NULL,
    realized_return REAL,
    realized_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_flow_scenarios_coin ON flow_scenarios (coin, created_at);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    coin TEXT NOT NULL,
    created_at TEXT NOT NULL,
    direction TEXT NOT NULL,
    conviction REAL NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT
);
"""


class PositioningStore:
    """SQLite persistence for daily runs; the log is the long-term asset."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)

    def record_run(
        self,
        *,
        ranked: Iterable[RankedCoin],
        config_dump: Mapping[str, Any],
        budget_snapshot: Mapping[str, Any] | None = None,
        shared_errors: Mapping[str, str] | None = None,
        snapshot_errors: Mapping[str, Mapping[str, str]] | None = None,
        created_at: datetime | None = None,
    ) -> str:
        run_id = uuid.uuid4().hex[:12]
        stamp = _iso(created_at or datetime.now(timezone.utc))
        errors_by_coin = snapshot_errors or {}
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO runs (run_id, created_at, config_json, budget_json, shared_errors_json)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    run_id,
                    stamp,
                    json.dumps(dict(config_dump), sort_keys=True),
                    json.dumps(dict(budget_snapshot or {}), sort_keys=True),
                    json.dumps(dict(shared_errors or {}), sort_keys=True),
                ),
            )
            for row in ranked:
                connection.execute(
                    "INSERT INTO coin_runs (run_id, coin, created_at, direction, conviction,"
                    " long_score, coverage, mark_px, metrics_json, ranks_json,"
                    " contributions_json, factors_json, screener_hint_json, snapshot_errors_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        row.coin,
                        stamp,
                        row.direction,
                        row.conviction,
                        row.long_score,
                        row.coverage,
                        row.metrics.mark_px,
                        json.dumps(row.metrics.to_dict(), sort_keys=True),
                        json.dumps(row.ranks, sort_keys=True),
                        json.dumps(row.contributions, sort_keys=True),
                        json.dumps(list(row.top_factors)),
                        json.dumps(dict(row.screener_hint), sort_keys=True),
                        json.dumps(dict(errors_by_coin.get(row.coin) or {}), sort_keys=True),
                    ),
                )
        return run_id

    def record_map(
        self,
        *,
        run_id: str,
        coin: str,
        map_payload: Mapping[str, Any],
        carry: Mapping[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO maps (run_id, coin, created_at, map_json, carry_json)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    run_id,
                    coin,
                    _iso(created_at or datetime.now(timezone.utc)),
                    json.dumps(dict(map_payload), sort_keys=True),
                    json.dumps(dict(carry), sort_keys=True) if carry else None,
                ),
            )

    def record_flow_scenario(
        self,
        *,
        coin: str,
        kind: str,
        payload: Mapping[str, Any],
        trigger_price: float | None = None,
        predicted_impact_mid: float | None = None,
        created_at: datetime | None = None,
    ) -> str:
        """Log one mechanical-flow prediction for the forward-test loop.

        `realized_return`/`realized_at` stay null until a calibration job
        checks whether the trigger fired and what the realized impact was —
        that log is what eventually calibrates per-coin impact k.
        """
        scenario_id = uuid.uuid4().hex[:12]
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO flow_scenarios (scenario_id, created_at, coin, kind,"
                " trigger_price, predicted_impact_mid, payload_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    scenario_id,
                    _iso(created_at or datetime.now(timezone.utc)),
                    coin,
                    kind,
                    trigger_price,
                    predicted_impact_mid,
                    json.dumps(dict(payload), sort_keys=True),
                ),
            )
        return scenario_id

    def pending_flow_scenarios(
        self, *, min_age_days: float, now: datetime
    ) -> list[dict[str, Any]]:
        """Unresolved scenarios old enough to start checking against candles."""
        query = (
            "SELECT scenario_id, created_at, coin, kind, trigger_price,"
            " predicted_impact_mid, payload_json FROM flow_scenarios"
            " WHERE realized_at IS NULL"
            f" AND datetime(created_at, '+{float(min_age_days)} days') <= datetime(?)"
        )
        with self._connect() as connection:
            rows = connection.execute(query, (_iso(now),)).fetchall()
        return [
            {
                "scenario_id": row[0],
                "created_at": row[1],
                "coin": row[2],
                "kind": row[3],
                "trigger_price": row[4],
                "predicted_impact_mid": row[5],
                "payload": json.loads(row[6]) if row[6] else {},
            }
            for row in rows
        ]

    def resolve_flow_scenario(
        self,
        scenario_id: str,
        *,
        realized_return: float | None,
        realized_at: datetime,
    ) -> None:
        """Grade a scenario: realized_return None + realized_at set = expired untriggered."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE flow_scenarios SET realized_return = ?, realized_at = ?"
                " WHERE scenario_id = ?",
                (realized_return, _iso(realized_at), scenario_id),
            )

    def realized_flow_scenarios(self) -> list[dict[str, Any]]:
        """Triggered scenarios with realized outcomes, for impact-k calibration."""
        query = (
            "SELECT coin, kind, trigger_price, predicted_impact_mid, realized_return"
            " FROM flow_scenarios WHERE realized_return IS NOT NULL"
        )
        with self._connect() as connection:
            rows = connection.execute(query).fetchall()
        return [
            {
                "coin": row[0],
                "kind": row[1],
                "trigger_price": row[2],
                "predicted_impact_mid": row[3],
                "realized_return": row[4],
            }
            for row in rows
        ]

    def completed_coin_runs(self) -> list[dict[str, Any]]:
        """coin_runs with at least one realized forward return, for weight calibration."""
        query = (
            "SELECT run_id, coin, created_at, direction, conviction, long_score,"
            " metrics_json, fwd_ret_1d, fwd_ret_3d, fwd_ret_7d FROM coin_runs"
            " WHERE fwd_ret_1d IS NOT NULL OR fwd_ret_3d IS NOT NULL OR fwd_ret_7d IS NOT NULL"
        )
        with self._connect() as connection:
            rows = connection.execute(query).fetchall()
        return [
            {
                "run_id": row[0],
                "coin": row[1],
                "created_at": row[2],
                "direction": row[3],
                "conviction": row[4],
                "long_score": row[5],
                "metrics": json.loads(row[6]) if row[6] else {},
                "fwd_ret_1d": row[7],
                "fwd_ret_3d": row[8],
                "fwd_ret_7d": row[9],
            }
            for row in rows
        ]

    def record_alert(
        self,
        *,
        run_id: str,
        coin: str,
        direction: str,
        conviction: float,
        channel: str,
        status: str,
        detail: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO alerts (alert_id, run_id, coin, created_at, direction,"
                " conviction, channel, status, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    uuid.uuid4().hex[:12],
                    run_id,
                    coin,
                    _iso(datetime.now(timezone.utc)),
                    direction,
                    conviction,
                    channel,
                    status,
                    detail,
                ),
            )

    def pending_backfills(self, horizon_days: int, now: datetime) -> list[dict[str, Any]]:
        """coin_runs old enough for the horizon whose forward return is still null."""
        column = _return_column(horizon_days)
        cutoff = _iso(now)
        query = (
            f"SELECT run_id, coin, created_at, mark_px FROM coin_runs"
            f" WHERE {column} IS NULL AND mark_px IS NOT NULL"
            f" AND datetime(created_at, '+{int(horizon_days)} days') <= datetime(?)"
        )
        with self._connect() as connection:
            rows = connection.execute(query, (cutoff,)).fetchall()
        return [
            {
                "run_id": row[0],
                "coin": row[1],
                "created_at": row[2],
                "mark_px": row[3],
            }
            for row in rows
        ]

    def fill_return(
        self, run_id: str, coin: str, horizon_days: int, forward_return: float
    ) -> None:
        column = _return_column(horizon_days)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE coin_runs SET {column} = ? WHERE run_id = ? AND coin = ?",
                (forward_return, run_id, coin),
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.execute("PRAGMA journal_mode=WAL")
        return connection


def _return_column(horizon_days: int) -> str:
    if int(horizon_days) not in (1, 3, 7):
        raise ValueError(f"unsupported forward-return horizon: {horizon_days}")
    return f"fwd_ret_{int(horizon_days)}d"


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


__all__ = ["DEFAULT_DB_PATH", "PositioningStore"]
