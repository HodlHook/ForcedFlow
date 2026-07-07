from __future__ import annotations

import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import requests


API_URL = "https://api.nansen.ai/api/v1"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Fork note: the key file is searched in this repo's own root first, then one
# level up (so it also works in-place if nested inside another checkout).
DEFAULT_KEY_PATH = next(
    (
        candidate
        for candidate in (
            PROJECT_ROOT / "nansenAPIkey.md",
            PROJECT_ROOT.parent / "nansenAPIkey.md",
        )
        if candidate.exists()
    ),
    PROJECT_ROOT / "nansenAPIkey.md",
)
DEFAULT_STORE_PATH = PROJECT_ROOT / "data" / "smart_money" / "latest.json"
DEFAULT_TOKEN_STORE_PATH = PROJECT_ROOT / "data" / "onchain" / "latest.json"
SNAPSHOT_SCHEMA_VERSION = "qualla-smart-money.snapshot/v1"
STORE_SCHEMA_VERSION = "qualla-smart-money.store/v1"
TOKEN_STORE_SCHEMA_VERSION = "qualla-onchain-token.store/v1"
TOKEN_SNAPSHOT_SCHEMA_VERSION = "qualla-onchain-token.snapshot/v1"
MIN_REFRESH_SECONDS = max(
    300,
    int(os.getenv("QUALLA_SMART_MONEY_MIN_REFRESH_S", "14400")),
)
TOKEN_FLOW_LABELS = (
    "top_100_holders",
    "fresh_wallets",
    "smart_money",
    "public_figure",
    "whale",
    "exchange",
)


class NansenError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class NansenClient:
    api_url: str = API_URL
    api_key: str | None = None
    key_path: str | Path = DEFAULT_KEY_PATH
    timeout: float = 20.0
    retries: int = 3
    retry_sleep: float = 0.5
    last_pagination: dict[str, Any] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self.api_key = self.api_key or load_api_key(self.key_path)

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def smart_money_perp_trades(
        self,
        symbol: str,
        *,
        page: int = 1,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            raise ValueError("symbol is required")
        if not self.api_key:
            raise NansenError("On-chain data access is not configured.")
        payload = {
            "filters": {"token_symbol": symbol},
            "only_new_positions": False,
            "pagination": {
                "page": max(1, int(page)),
                "per_page": max(1, min(int(per_page), 100)),
            },
            "order_by": [
                {"field": "block_timestamp", "direction": "DESC"},
            ],
        }
        raw = self._post("/smart-money/perp-trades", payload)
        rows = raw.get("data") if isinstance(raw, Mapping) else None
        if not isinstance(rows, list):
            raise NansenError("Smart Money response did not contain a trade list.")
        pagination = raw.get("pagination") if isinstance(raw, Mapping) else None
        self.last_pagination = (
            dict(pagination) if isinstance(pagination, Mapping) else {}
        )
        return [
            normalized
            for item in rows
            if isinstance(item, Mapping)
            for normalized in [_normalize_trade(item, expected_symbol=symbol)]
            if normalized is not None
        ]

    def perp_screener(
        self,
        symbol: str,
        *,
        trader_type: str = "sm",
        window_hours: int = 24,
        end_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Per-token perp screener row (smart-money stance by default).

        Returns the row for `symbol`, or None when the token had no qualifying
        activity in the window.
        """
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            raise ValueError("symbol is required")
        end = end_at or datetime.now(timezone.utc)
        start = end - timedelta(hours=max(1, int(window_hours)))
        raw = self._post(
            "/perp-screener",
            {
                "date": {"from": _iso(start), "to": _iso(end)},
                "filters": {
                    "token_symbol": symbol,
                    "trader_type": str(trader_type),
                },
                "pagination": {"page": 1, "per_page": 10},
            },
        )
        rows = _response_rows(raw, "Perp screener response")
        for row in rows:
            if str(row.get("token_symbol") or "").strip().upper() == symbol:
                return row
        return None

    def smart_money_netflow(
        self,
        token: str,
        *,
        chains: Iterable[str] = ("all",),
        per_page: int = 25,
    ) -> list[dict[str, Any]]:
        """Smart-money spot netflow rows for a token (address or symbol)."""
        normalized = str(token or "").strip()
        if not normalized:
            raise ValueError("token is required")
        raw = self._post(
            "/smart-money/netflow",
            {
                "chains": [str(chain) for chain in chains],
                "filters": {"token_address": normalized},
                "pagination": {
                    "page": 1,
                    "per_page": max(1, min(int(per_page), 100)),
                },
            },
        )
        return _response_rows(raw, "Smart Money netflow response")

    def address_labels(
        self,
        address: str,
        *,
        chain: str = "all",
    ) -> list[dict[str, Any]]:
        """Entity/behaviour labels for a wallet ({label, category} rows)."""
        raw = self._post(
            "/profiler/address/labels",
            {
                "address": _address(address),
                "chain": _chain(chain),
                "pagination": {"page": 1, "per_page": 100},
            },
        )
        return _response_rows(raw, "Address labels response")

    def address_related_wallets(
        self,
        address: str,
        *,
        chain: str = "ethereum",
        per_page: int = 50,
    ) -> list[dict[str, Any]]:
        """Wallets funding/funded-by the address ({address, address_label, relation})."""
        raw = self._post(
            "/profiler/address/related-wallets",
            {
                "address": _address(address),
                "chain": _chain(chain),
                "pagination": {
                    "page": 1,
                    "per_page": max(1, min(int(per_page), 100)),
                },
            },
        )
        return _response_rows(raw, "Related wallets response")

    def perp_pnl_leaderboard(
        self,
        symbol: str,
        *,
        window_days: int = 30,
        per_page: int = 25,
        end_at: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Top perp traders for a token by realised PnL over the window."""
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            raise ValueError("symbol is required")
        end = end_at or datetime.now(timezone.utc)
        start = end - timedelta(days=max(1, int(window_days)))
        raw = self._post(
            "/tgm/perp-pnl-leaderboard",
            {
                "token_symbol": symbol,
                "date": {"from": _iso(start), "to": _iso(end)},
                "pagination": {
                    "page": 1,
                    "per_page": max(1, min(int(per_page), 100)),
                },
                "order_by": [
                    {"field": "pnl_usd_realised", "direction": "DESC"},
                ],
            },
        )
        return _response_rows(raw, "Perp PnL leaderboard response")

    def token_information(
        self,
        chain: str,
        token_address: str,
        *,
        timeframe: str = "1d",
    ) -> dict[str, Any]:
        raw = self._post(
            "/tgm/token-information",
            {
                "chain": _chain(chain),
                "token_address": _address(token_address),
                "timeframe": timeframe,
            },
        )
        data = raw.get("data") if isinstance(raw, Mapping) else None
        if not isinstance(data, Mapping):
            raise NansenError("Token information response did not contain token data.")
        return dict(data)

    def token_indicators(
        self,
        chain: str,
        token_address: str,
    ) -> dict[str, Any]:
        raw = self._post(
            "/tgm/indicators",
            {
                "chain": _chain(chain),
                "token_address": _address(token_address),
            },
        )
        if not isinstance(raw, Mapping):
            raise NansenError("Token indicator response was not an object.")
        return dict(raw)

    def token_flow_intelligence(
        self,
        chain: str,
        token_address: str,
        *,
        timeframe: str = "1d",
    ) -> list[dict[str, Any]]:
        raw = self._post(
            "/tgm/flow-intelligence",
            {
                "chain": _chain(chain),
                "token_address": _address(token_address),
                "timeframe": timeframe,
            },
        )
        return _response_rows(raw, "Token flow response")

    def token_flows(
        self,
        chain: str,
        token_address: str,
        *,
        label: str,
        start_at: datetime,
        end_at: datetime,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        raw = self._post(
            "/tgm/flows",
            {
                "chain": _chain(chain),
                "token_address": _address(token_address),
                "date": {"from": _iso(start_at), "to": _iso(end_at)},
                "label": label,
                "pagination": {
                    "page": 1,
                    "per_page": max(1, min(int(per_page), 100)),
                },
                # Keep the newest observations when the requested range exceeds
                # the endpoint's 100-row page cap; analysis sorts them ascending.
                "order_by": [{"field": "date", "direction": "DESC"}],
            },
        )
        return _response_rows(raw, f"{label} holder history response")

    def token_holders(
        self,
        chain: str,
        token_address: str,
        *,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        raw = self._post(
            "/tgm/holders",
            {
                "chain": _chain(chain),
                "token_address": _address(token_address),
                "aggregate_by_entity": False,
                "label_type": "all_holders",
                "premium_labels": True,
                "pagination": {
                    "page": 1,
                    "per_page": max(1, min(int(per_page), 100)),
                },
                "order_by": [
                    {"field": "token_amount", "direction": "DESC"},
                ],
            },
        )
        return _response_rows(raw, "Token holder response")

    def _post(self, endpoint: str, payload: Mapping[str, Any]) -> Any:
        if not self.api_key:
            raise NansenError("On-chain data access is not configured.")
        last_error: Exception | None = None
        for attempt in range(max(1, self.retries)):
            try:
                response = requests.post(
                    f"{self.api_url.rstrip('/')}/{endpoint.lstrip('/')}",
                    headers={
                        "accept": "application/json",
                        "content-type": "application/json",
                        "apikey": str(self.api_key),
                    },
                    json=dict(payload),
                    timeout=self.timeout,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    response.raise_for_status()
                if response.status_code == 401:
                    raise NansenError(
                        "Smart Money API key was rejected (401).",
                        status_code=401,
                    )
                if response.status_code == 402:
                    raise NansenError(
                        "Smart Money API credits or payment are required (402).",
                        status_code=402,
                    )
                if response.status_code == 403:
                    raise NansenError(
                        "Smart Money endpoint access was rejected by the current plan (403).",
                        status_code=403,
                    )
                response.raise_for_status()
                return response.json()
            except NansenError:
                raise
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt < max(1, self.retries) - 1:
                    time.sleep(self.retry_sleep * (attempt + 1))
        raise NansenError(f"Smart Money request failed: {type(last_error).__name__}") from last_error


def load_api_key(path: str | Path = DEFAULT_KEY_PATH) -> str | None:
    env_key = os.getenv("NANSEN_API_KEY", "").strip()
    if env_key:
        return env_key
    key_path = Path(path)
    if not key_path.exists():
        return None
    text = key_path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    fenced = re.sub(r"^```[^\n]*\n|```$", "", text, flags=re.MULTILINE).strip()
    if ":" in fenced:
        label, value = fenced.split(":", 1)
        if "key" in label.casefold():
            fenced = value.strip()
    return fenced.split()[0].strip("`'\"") or None


def collect_smart_money(
    symbols: Iterable[str],
    *,
    client: NansenClient | None = None,
    store_path: str | Path = DEFAULT_STORE_PATH,
    fetched_at: datetime | None = None,
    force: bool = False,
    min_refresh_seconds: int = MIN_REFRESH_SECONDS,
) -> dict[str, dict[str, Any]]:
    now = _utc_now(fetched_at)
    normalized_symbols = tuple(
        dict.fromkeys(str(symbol or "").strip().upper() for symbol in symbols if str(symbol or "").strip())
    )
    existing = load_smart_money_store(store_path)
    snapshots = dict(existing.get("snapshots") or {})
    api = client or NansenClient()

    for symbol in normalized_symbols:
        previous = snapshots.get(symbol)
        if (
            not force
            and isinstance(previous, Mapping)
            and _recently_attempted(previous, now, min_refresh_seconds)
        ):
            continue
        try:
            trades = api.smart_money_perp_trades(symbol)
            snapshots[symbol] = build_snapshot(
                symbol,
                trades,
                fetched_at=now,
                pagination=getattr(api, "last_pagination", None),
            )
        except Exception as exc:
            snapshots[symbol] = _failed_snapshot(
                symbol,
                attempted_at=now,
                previous=previous if isinstance(previous, Mapping) else None,
                error=exc,
                configured=api.configured,
            )

    payload = {
        "schema_version": STORE_SCHEMA_VERSION,
        "updated_at": _iso(now),
        "snapshots": snapshots,
    }
    save_smart_money_store(payload, store_path)
    return {
        symbol: dict(snapshots[symbol])
        for symbol in normalized_symbols
        if symbol in snapshots
    }


def build_snapshot(
    symbol: str,
    trades: Iterable[Mapping[str, Any]],
    *,
    fetched_at: datetime | None = None,
    pagination: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    now = _utc_now(fetched_at)
    normalized = [
        trade
        for item in trades
        for trade in [_normalize_trade(item, expected_symbol=symbol)]
        if trade is not None
    ]
    normalized.sort(key=lambda row: str(row.get("block_timestamp") or ""), reverse=True)
    buy_trades = [row for row in normalized if row["direction"] == "buy"]
    sell_trades = [row for row in normalized if row["direction"] == "sell"]
    unknown_trades = [row for row in normalized if row["direction"] == "unknown"]
    buy_value = sum(float(row.get("value_usd") or 0.0) for row in buy_trades)
    sell_value = sum(float(row.get("value_usd") or 0.0) for row in sell_trades)
    unknown_value = sum(float(row.get("value_usd") or 0.0) for row in unknown_trades)
    gross_value = buy_value + sell_value
    net_value = buy_value - sell_value
    imbalance = net_value / gross_value if gross_value > 0 else 0.0
    trader_count = len(
        {
            str(row.get("trader_address") or "").casefold()
            for row in normalized
            if row.get("trader_address")
        }
    )
    if gross_value <= 0:
        dominant = "no_activity"
    elif imbalance >= 0.15:
        dominant = "buying"
    elif imbalance <= -0.15:
        dominant = "selling"
    else:
        dominant = "mixed"
    normalized_pagination = _pagination(pagination, len(normalized))
    observed_window_hours = _observed_window_hours(normalized)
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "symbol": str(symbol).strip().upper(),
        "status": "available",
        "fetched_at": _iso(now),
        "last_attempt_at": _iso(now),
        "window_hours": observed_window_hours,
        "coverage_mode": "latest_page",
        "endpoint": "/api/v1/smart-money/perp-trades",
        "pagination": normalized_pagination,
        "dominant": dominant,
        "buy_value_usd": round(buy_value, 2),
        "sell_value_usd": round(sell_value, 2),
        "unknown_value_usd": round(unknown_value, 2),
        "gross_value_usd": round(gross_value, 2),
        "net_value_usd": round(net_value, 2),
        "flow_imbalance": round(imbalance, 6),
        "buy_count": len(buy_trades),
        "sell_count": len(sell_trades),
        "unknown_count": len(unknown_trades),
        "trade_count": len(normalized),
        "trader_count": trader_count,
        "latest_trade_at": normalized[0].get("block_timestamp") if normalized else None,
        "markers": chart_markers(normalized),
        "trades": normalized,
        "error": None,
    }


def analyze_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Derive page analytics from one persisted perp-trades response."""

    trades = [
        normalized
        for item in snapshot.get("trades") or ()
        if isinstance(item, Mapping)
        for normalized in [
            _normalize_trade(
                item,
                expected_symbol=str(snapshot.get("symbol") or item.get("token_symbol") or ""),
            )
        ]
        if normalized is not None
    ]
    timestamped_count = sum(
        _timestamp(row.get("block_timestamp")) is not None
        for row in trades
    )
    if timestamped_count:
        trades.sort(key=lambda row: str(row.get("block_timestamp") or ""))
    else:
        # The endpoint is requested newest-first. Older cached snapshots may
        # lack parseable timestamps, so reverse response order for cumulative
        # sequence charts without inventing clock times.
        trades.reverse()

    timeline: dict[str, dict[str, Any]] = {}
    wallets: dict[str, dict[str, Any]] = {}
    breakdowns: dict[str, dict[str, dict[str, Any]]] = {
        "direction": {},
        "side": {},
        "action": {},
        "order_type": {},
    }
    cumulative_net = 0.0
    for index, trade in enumerate(trades):
        timestamp = _timestamp(trade.get("block_timestamp"))
        value = float(trade.get("value_usd") or 0.0)
        direction = str(trade.get("direction") or "unknown")
        signed = value if direction == "buy" else -value if direction == "sell" else 0.0
        if timestamp is not None or not timestamped_count:
            bucket = (
                timestamp.replace(minute=0, second=0, microsecond=0)
                if timestamp is not None
                else None
            )
            key = _iso(bucket) if bucket is not None else f"sequence:{index + 1:04d}"
            row = timeline.setdefault(
                key,
                {
                    "time": _iso(bucket) if bucket is not None else None,
                    "sequence": index + 1,
                    "buy_value_usd": 0.0,
                    "sell_value_usd": 0.0,
                    "unknown_value_usd": 0.0,
                    "net_value_usd": 0.0,
                    "trade_count": 0,
                },
            )
            row[f"{direction if direction in {'buy', 'sell'} else 'unknown'}_value_usd"] += value
            row["net_value_usd"] += signed
            row["trade_count"] += 1

        address = str(trade.get("trader_address") or "").strip()
        label = str(trade.get("trader_address_label") or "").strip()
        wallet_key = address.casefold() or label.casefold() or f"unlabelled:{index}"
        wallet = wallets.setdefault(
            wallet_key,
            {
                "address": address or None,
                "label": label or "Unlabelled Smart Money",
                "buy_value_usd": 0.0,
                "sell_value_usd": 0.0,
                "unknown_value_usd": 0.0,
                "net_value_usd": 0.0,
                "gross_value_usd": 0.0,
                "trade_count": 0,
                "latest_trade_at": None,
            },
        )
        wallet[f"{direction if direction in {'buy', 'sell'} else 'unknown'}_value_usd"] += value
        wallet["net_value_usd"] += signed
        wallet["gross_value_usd"] += value
        wallet["trade_count"] += 1
        if str(trade.get("block_timestamp") or "") > str(wallet["latest_trade_at"] or ""):
            wallet["latest_trade_at"] = trade.get("block_timestamp")

        for group, raw_key in (
            ("direction", direction),
            ("side", trade.get("side") or "Unknown"),
            ("action", trade.get("action") or "Unknown"),
            ("order_type", trade.get("type") or "Unknown"),
        ):
            key = str(raw_key)
            item = breakdowns[group].setdefault(
                key,
                {"label": key, "trade_count": 0, "value_usd": 0.0},
            )
            item["trade_count"] += 1
            item["value_usd"] += value

    timeline_rows: list[dict[str, Any]] = []
    for key in sorted(timeline):
        row = timeline[key]
        cumulative_net += float(row["net_value_usd"])
        timeline_rows.append(
            {
                **row,
                "buy_value_usd": round(float(row["buy_value_usd"]), 2),
                "sell_value_usd": round(float(row["sell_value_usd"]), 2),
                "unknown_value_usd": round(float(row["unknown_value_usd"]), 2),
                "net_value_usd": round(float(row["net_value_usd"]), 2),
                "cumulative_net_value_usd": round(cumulative_net, 2),
            }
        )

    wallet_rows = []
    for wallet in wallets.values():
        net = float(wallet["net_value_usd"])
        wallet_rows.append(
            {
                **wallet,
                "buy_value_usd": round(float(wallet["buy_value_usd"]), 2),
                "sell_value_usd": round(float(wallet["sell_value_usd"]), 2),
                "unknown_value_usd": round(float(wallet["unknown_value_usd"]), 2),
                "net_value_usd": round(net, 2),
                "gross_value_usd": round(float(wallet["gross_value_usd"]), 2),
                "dominant": "buying" if net > 0 else "selling" if net < 0 else "mixed",
            }
        )
    wallet_rows.sort(
        key=lambda row: (float(row["gross_value_usd"]), int(row["trade_count"])),
        reverse=True,
    )

    pagination = _pagination(
        snapshot.get("pagination") if isinstance(snapshot.get("pagination"), Mapping) else None,
        len(trades),
    )
    return {
        "schema_version": "qualla-smart-money.analysis/v1",
        "timeline": timeline_rows,
        "wallets": wallet_rows,
        "breakdowns": {
            group: sorted(
                (
                    {
                        **item,
                        "value_usd": round(float(item["value_usd"]), 2),
                    }
                    for item in values.values()
                ),
                key=lambda item: (float(item["value_usd"]), int(item["trade_count"])),
                reverse=True,
            )
            for group, values in breakdowns.items()
        },
        "execution": _execution_summary(trades),
        "coverage": {
            "endpoint": str(
                snapshot.get("endpoint") or "/api/v1/smart-money/perp-trades"
            ),
            "rows_returned": len(trades),
            "page": pagination["page"],
            "per_page": pagination["per_page"],
            "is_last_page": pagination["is_last_page"],
            "complete": pagination["is_last_page"],
            "capped": len(trades) >= int(pagination["per_page"]),
            "observed_from": trades[0].get("block_timestamp") if trades else None,
            "observed_to": trades[-1].get("block_timestamp") if trades else None,
            "observed_window_hours": _observed_window_hours(trades),
            "ordering": "timestamp" if timestamped_count else "response_sequence",
        },
    }


def chart_markers(trades: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    markers: list[dict[str, Any]] = []
    for trade in trades:
        timestamp = _iso_timestamp(trade.get("block_timestamp"))
        price = _number(trade.get("price_usd"))
        direction = str(trade.get("direction") or "")
        if not timestamp or price is None or price <= 0 or direction not in {"buy", "sell"}:
            continue
        markers.append(
            {
                "time": timestamp,
                "price_usd": price,
                "direction": direction,
                "side": trade.get("side"),
                "action": trade.get("action"),
                "value_usd": _number(trade.get("value_usd")),
                "trader_label": trade.get("trader_address_label"),
                "transaction_hash": trade.get("transaction_hash"),
            }
        )
    return markers


def load_smart_money_snapshot(
    symbol: str,
    *,
    store_path: str | Path = DEFAULT_STORE_PATH,
) -> dict[str, Any] | None:
    snapshots = load_smart_money_store(store_path).get("snapshots") or {}
    wanted = str(symbol or "").strip().casefold()
    for key, value in snapshots.items():
        if str(key).strip().casefold() == wanted and isinstance(value, Mapping):
            return dict(value)
    return None


def load_smart_money_store(path: str | Path = DEFAULT_STORE_PATH) -> dict[str, Any]:
    store_path = Path(path)
    if not store_path.exists():
        return {
            "schema_version": STORE_SCHEMA_VERSION,
            "updated_at": None,
            "snapshots": {},
        }
    try:
        payload = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "schema_version": STORE_SCHEMA_VERSION,
            "updated_at": None,
            "snapshots": {},
        }
    if not isinstance(payload, Mapping) or not isinstance(payload.get("snapshots"), Mapping):
        return {
            "schema_version": STORE_SCHEMA_VERSION,
            "updated_at": None,
            "snapshots": {},
        }
    return dict(payload)


def save_smart_money_store(
    payload: Mapping[str, Any],
    path: str | Path = DEFAULT_STORE_PATH,
) -> None:
    store_path = Path(path)
    store_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = store_path.with_suffix(f"{store_path.suffix}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(store_path)


def collect_token_dossier(
    symbol: str,
    *,
    chain: str,
    token_address: str,
    client: NansenClient | None = None,
    store_path: str | Path = DEFAULT_TOKEN_STORE_PATH,
    fetched_at: datetime | None = None,
    history_days: int = 90,
    force: bool = False,
    min_refresh_seconds: int = MIN_REFRESH_SECONDS,
) -> dict[str, Any]:
    now = _utc_now(fetched_at)
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_chain = _chain(chain)
    normalized_address = _address(token_address)
    if not normalized_symbol:
        raise ValueError("symbol is required")
    store = load_token_store(store_path)
    snapshots = dict(store.get("snapshots") or {})
    previous = snapshots.get(normalized_symbol)
    same_identity = bool(
        isinstance(previous, Mapping)
        and str(previous.get("chain") or "") == normalized_chain
        and str(previous.get("token_address") or "").casefold()
        == normalized_address.casefold()
    )
    if (
        not force
        and same_identity
        and isinstance(previous, Mapping)
        and _recently_attempted(previous, now, min_refresh_seconds)
    ):
        return dict(previous)

    base = dict(previous) if same_identity and isinstance(previous, Mapping) else {}
    snapshot: dict[str, Any] = {
        **base,
        "schema_version": TOKEN_SNAPSHOT_SCHEMA_VERSION,
        "symbol": normalized_symbol,
        "chain": normalized_chain,
        "token_address": normalized_address,
        "last_attempt_at": _iso(now),
    }
    api = client or NansenClient()
    if not api.configured:
        snapshot.update(
            {
                "status": "stale" if base.get("fetched_at") else "unconfigured",
                "errors": {
                    "configuration": "On-chain holder data is not configured."
                },
                "request_count": 0,
            }
        )
        snapshots[normalized_symbol] = snapshot
        save_token_store(
            {
                "schema_version": TOKEN_STORE_SCHEMA_VERSION,
                "updated_at": _iso(now),
                "snapshots": snapshots,
            },
            store_path,
        )
        return snapshot

    start_at = now - timedelta(days=max(1, min(int(history_days), 365)))
    errors: dict[str, str] = {}
    successful = 0
    request_count = 0

    def collect(name: str, operation: Any) -> None:
        nonlocal successful, request_count
        request_count += 1
        try:
            snapshot[name] = operation()
            successful += 1
        except Exception as exc:
            errors[name] = str(exc)

    collect(
        "token_information",
        lambda: api.token_information(
            normalized_chain,
            normalized_address,
            timeframe="1d",
        ),
    )
    collect(
        "indicators",
        lambda: api.token_indicators(normalized_chain, normalized_address),
    )
    collect(
        "flow_intelligence",
        lambda: api.token_flow_intelligence(
            normalized_chain,
            normalized_address,
            timeframe="1d",
        ),
    )
    collect(
        "holders",
        lambda: api.token_holders(
            normalized_chain,
            normalized_address,
            per_page=100,
        ),
    )
    flows = dict(snapshot.get("flows") or {})
    for label in TOKEN_FLOW_LABELS:
        request_count += 1
        try:
            flows[label] = api.token_flows(
                normalized_chain,
                normalized_address,
                label=label,
                start_at=start_at,
                end_at=now,
                per_page=100,
            )
            successful += 1
        except Exception as exc:
            errors[f"flows.{label}"] = str(exc)
    snapshot["flows"] = flows
    snapshot["request_count"] = request_count
    snapshot["errors"] = errors
    if successful:
        snapshot["fetched_at"] = _iso(now)
        snapshot["status"] = "available" if not errors else "partial"
    elif base.get("fetched_at"):
        snapshot["status"] = "stale"
    else:
        snapshot["status"] = "unavailable"
    snapshots[normalized_symbol] = snapshot
    save_token_store(
        {
            "schema_version": TOKEN_STORE_SCHEMA_VERSION,
            "updated_at": _iso(now),
            "snapshots": snapshots,
        },
        store_path,
    )
    return snapshot


def analyze_token_dossier(snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        return _empty_token_analysis()
    information = snapshot.get("token_information")
    information = dict(information) if isinstance(information, Mapping) else {}
    details = information.get("token_details")
    details = dict(details) if isinstance(details, Mapping) else {}
    spot = information.get("spot_metrics")
    spot = dict(spot) if isinstance(spot, Mapping) else {}
    flows = snapshot.get("flows")
    flows = dict(flows) if isinstance(flows, Mapping) else {}
    normalized_flows = {
        label: _flow_rows(flows.get(label))
        for label in TOKEN_FLOW_LABELS
    }
    timeline = _merge_holder_timeline(normalized_flows)
    latest = {
        label: (rows[-1] if rows else None)
        for label, rows in normalized_flows.items()
    }
    top_100 = latest.get("top_100_holders") or {}
    total_supply = _number(details.get("total_supply"))
    top_amount = _number(top_100.get("token_amount"))
    concentration = (
        max(0.0, min(1.0, top_amount / total_supply))
        if top_amount is not None and total_supply and total_supply > 0
        else None
    )
    deployment = _timestamp(details.get("token_deployment_date"))
    fetched = _timestamp(snapshot.get("fetched_at")) or datetime.now(timezone.utc)
    age_days = (
        max(0, int((fetched - deployment).total_seconds() // 86400))
        if deployment is not None
        else None
    )
    first_price = next(
        (
            _number(row.get("price_usd"))
            for row in timeline
            if _number(row.get("price_usd")) is not None
        ),
        None,
    )
    last_price = next(
        (
            _number(row.get("price_usd"))
            for row in reversed(timeline)
            if _number(row.get("price_usd")) is not None
        ),
        None,
    )
    price_change = (
        last_price / first_price - 1.0
        if first_price not in {None, 0.0} and last_price is not None
        else None
    )
    holders = [
        dict(row)
        for row in snapshot.get("holders") or ()
        if isinstance(row, Mapping)
    ]
    flow_intelligence = [
        dict(row)
        for row in snapshot.get("flow_intelligence") or ()
        if isinstance(row, Mapping)
    ]
    indicators = snapshot.get("indicators")
    indicators = dict(indicators) if isinstance(indicators, Mapping) else {}
    safety_score = _first_nested_number(
        indicators,
        (
            "safety_score",
            "safety",
            "token_safety_score",
            "score_safety",
        ),
    )
    sniper_score = _first_nested_number(
        indicators,
        (
            "sniper_score",
            "snipers_score",
            "snipers",
            "sniper",
        ),
    )
    return {
        "schema_version": "qualla-onchain-token.analysis/v1",
        "status": snapshot.get("status") or "unavailable",
        "identity": {
            "symbol": information.get("symbol") or snapshot.get("symbol"),
            "name": information.get("name") or snapshot.get("symbol"),
            "chain": snapshot.get("chain"),
            "token_address": information.get("contract_address")
            or snapshot.get("token_address"),
            "logo": information.get("logo"),
            "website": details.get("website"),
        },
        "market": {
            "price_usd": last_price,
            "price_change": price_change,
            "age_days": age_days,
            "market_cap_usd": _number(details.get("market_cap_usd")),
            "fdv_usd": _number(details.get("fdv_usd")),
            "volume_usd": _number(spot.get("volume_total_usd")),
            "liquidity_usd": _number(spot.get("liquidity_usd")),
            "holders": int(_number(spot.get("total_holders")) or 0),
            "circulating_supply": _number(details.get("circulating_supply")),
            "total_supply": total_supply,
        },
        "distribution": {
            "score": (
                round((1.0 - concentration) * 100)
                if concentration is not None
                else None
            ),
            "top_100_supply_percentage": (
                round(concentration * 100, 2)
                if concentration is not None
                else None
            ),
            "fresh_wallet_supply_percentage": _supply_percentage(
                latest.get("fresh_wallets"),
                total_supply,
            ),
            "categories": [
                {
                    "key": label,
                    "label": _holder_label(label),
                    "token_amount": _number((latest.get(label) or {}).get("token_amount")),
                    "value_usd": _number((latest.get(label) or {}).get("value_usd")),
                    "holders_count": int(
                        _number((latest.get(label) or {}).get("holders_count")) or 0
                    ),
                }
                for label in TOKEN_FLOW_LABELS
            ],
        },
        "timeline": timeline,
        "holders": holders,
        "holder_behavior": _holder_behavior(
            flow_intelligence[0] if flow_intelligence else {}
        ),
        "safety": {
            "score": round(safety_score)
            if safety_score is not None
            else None,
        },
        "snipers": {
            "score": round(sniper_score)
            if sniper_score is not None
            else None,
        },
        "risk_indicators": [
            dict(row)
            for row in indicators.get("risk_indicators") or ()
            if isinstance(row, Mapping)
        ],
        "reward_indicators": [
            dict(row)
            for row in indicators.get("reward_indicators") or ()
            if isinstance(row, Mapping)
        ],
        "coverage": {
            "fetched_at": snapshot.get("fetched_at"),
            "status": snapshot.get("status"),
            "history_days": (
                round(
                    (
                        _timestamp(timeline[-1]["date"])
                        - _timestamp(timeline[0]["date"])
                    ).total_seconds()
                    / 86400,
                    1,
                )
                if len(timeline) > 1
                and _timestamp(timeline[0]["date"]) is not None
                and _timestamp(timeline[-1]["date"]) is not None
                else None
            ),
            "sections_available": tuple(
                name
                for name, present in (
                    ("market", bool(information)),
                    ("holder_history", bool(timeline)),
                    ("top_holders", bool(holders)),
                    ("holder_behavior", bool(flow_intelligence)),
                    (
                        "risk_indicators",
                        bool(
                            indicators.get("risk_indicators")
                            or indicators.get("reward_indicators")
                        ),
                    ),
                )
                if present
            ),
            "errors": dict(snapshot.get("errors") or {}),
        },
    }


def load_token_dossier(
    symbol: str,
    *,
    store_path: str | Path = DEFAULT_TOKEN_STORE_PATH,
) -> dict[str, Any] | None:
    snapshots = load_token_store(store_path).get("snapshots") or {}
    wanted = str(symbol or "").strip().casefold()
    for key, value in snapshots.items():
        if str(key).strip().casefold() == wanted and isinstance(value, Mapping):
            return dict(value)
    return None


def load_token_store(path: str | Path = DEFAULT_TOKEN_STORE_PATH) -> dict[str, Any]:
    return _load_store(path, TOKEN_STORE_SCHEMA_VERSION)


def save_token_store(
    payload: Mapping[str, Any],
    path: str | Path = DEFAULT_TOKEN_STORE_PATH,
) -> None:
    store_path = Path(path)
    store_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = store_path.with_suffix(f"{store_path.suffix}.tmp")
    temporary.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    temporary.replace(store_path)


def _load_store(path: str | Path, schema_version: str) -> dict[str, Any]:
    store_path = Path(path)
    if not store_path.exists():
        return {
            "schema_version": schema_version,
            "updated_at": None,
            "snapshots": {},
        }
    try:
        payload = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "schema_version": schema_version,
            "updated_at": None,
            "snapshots": {},
        }
    if not isinstance(payload, Mapping) or not isinstance(
        payload.get("snapshots"), Mapping
    ):
        return {
            "schema_version": schema_version,
            "updated_at": None,
            "snapshots": {},
        }
    return dict(payload)


def _response_rows(raw: Any, label: str) -> list[dict[str, Any]]:
    rows = raw.get("data") if isinstance(raw, Mapping) else None
    if not isinstance(rows, list):
        raise NansenError(f"{label} did not contain a data list.")
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def _chain(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", normalized):
        raise ValueError("a valid token chain is required")
    return normalized


def _address(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized or len(normalized) > 128 or any(
        character.isspace() for character in normalized
    ):
        raise ValueError("a valid token contract address is required")
    return normalized


def _flow_rows(value: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in value or ():
        if not isinstance(raw, Mapping):
            continue
        date = _timestamp(raw.get("date"))
        if date is None:
            continue
        rows.append(
            {
                **dict(raw),
                "date": _iso(date),
                "price_usd": _number(raw.get("price_usd")),
                "token_amount": _number(raw.get("token_amount")),
                "value_usd": _number(raw.get("value_usd")),
                "holders_count": int(_number(raw.get("holders_count")) or 0),
                "total_inflows_count": int(
                    _number(raw.get("total_inflows_count")) or 0
                ),
                "total_outflows_count": int(
                    _number(raw.get("total_outflows_count")) or 0
                ),
            }
        )
    rows.sort(key=lambda row: str(row["date"]))
    return rows


def _merge_holder_timeline(
    flows: Mapping[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for label, rows in flows.items():
        for row in rows:
            date = str(row["date"])
            target = merged.setdefault(
                date,
                {
                    "date": date,
                    "price_usd": None,
                },
            )
            if target["price_usd"] is None and row.get("price_usd") is not None:
                target["price_usd"] = row["price_usd"]
            target[label] = {
                "token_amount": row.get("token_amount"),
                "value_usd": row.get("value_usd"),
                "holders_count": row.get("holders_count"),
                "total_inflows_count": row.get("total_inflows_count"),
                "total_outflows_count": row.get("total_outflows_count"),
            }
    return [merged[key] for key in sorted(merged)]


def _holder_label(value: str) -> str:
    return {
        "top_100_holders": "Top 100 addresses",
        "fresh_wallets": "Fresh wallets",
        "smart_money": "Smart Money",
        "public_figure": "Public figures",
        "whale": "Whales",
        "exchange": "Exchanges",
    }.get(value, value.replace("_", " ").title())


def _supply_percentage(
    row: Mapping[str, Any] | None,
    total_supply: float | None,
) -> float | None:
    amount = _number((row or {}).get("token_amount"))
    if amount is None or not total_supply or total_supply <= 0:
        return None
    return round(max(0.0, amount / total_supply) * 100, 2)


def _first_nested_number(value: Any, names: Iterable[str]) -> float | None:
    wanted = {name.casefold() for name in names}
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            for key, nested in current.items():
                if str(key).casefold() in wanted:
                    found = _number(nested)
                    if found is not None:
                        return found
                stack.append(nested)
        elif isinstance(current, list):
            stack.extend(current)
    return None


def _holder_behavior(value: Mapping[str, Any]) -> list[dict[str, Any]]:
    groups = (
        ("public_figure", "Public figures"),
        ("top_pnl", "Top-performing wallets"),
        ("whale", "Whales"),
        ("smart_trader", "Smart Money"),
        ("exchange", "Exchanges"),
        ("fresh_wallets", "Fresh wallets"),
    )
    rows: list[dict[str, Any]] = []
    for key, label in groups:
        net_flow = _number(value.get(f"{key}_net_flow_usd"))
        average = _number(value.get(f"{key}_avg_flow_usd"))
        wallet_count = _number(value.get(f"{key}_wallet_count"))
        if net_flow is None and average is None and wallet_count is None:
            continue
        rows.append(
            {
                "key": key,
                "label": label,
                "net_flow_usd": net_flow,
                "avg_flow_usd": average,
                "wallet_count": int(wallet_count or 0),
            }
        )
    return rows


def _empty_token_analysis() -> dict[str, Any]:
    return {
        "schema_version": "qualla-onchain-token.analysis/v1",
        "status": "not_collected",
        "identity": {},
        "market": {},
        "distribution": {"score": None, "categories": []},
        "timeline": [],
        "holders": [],
        "holder_behavior": [],
        "safety": {"score": None},
        "snipers": {"score": None},
        "risk_indicators": [],
        "reward_indicators": [],
        "coverage": {
            "fetched_at": None,
            "status": "not_collected",
            "history_days": None,
            "sections_available": (),
            "errors": {},
        },
    }


def _pagination(
    value: Mapping[str, Any] | None,
    row_count: int,
) -> dict[str, Any]:
    source = value or {}
    page = max(1, int(_number(source.get("page")) or 1))
    per_page = max(1, min(100, int(_number(source.get("per_page")) or 100)))
    raw_last = source.get("is_last_page")
    is_last_page = (
        bool(raw_last)
        if isinstance(raw_last, bool)
        else row_count < per_page
    )
    return {
        "page": page,
        "per_page": per_page,
        "is_last_page": is_last_page,
    }


def _observed_window_hours(trades: Iterable[Mapping[str, Any]]) -> float | None:
    stamps = [
        stamp
        for trade in trades
        for stamp in [_timestamp(trade.get("block_timestamp"))]
        if stamp is not None
    ]
    if not stamps:
        return None
    return round(max(0.0, (max(stamps) - min(stamps)).total_seconds() / 3600), 2)


def _execution_summary(trades: list[Mapping[str, Any]]) -> dict[str, Any]:
    priced = [
        trade
        for trade in trades
        if (_number(trade.get("price_usd")) or 0.0) > 0
    ]

    def vwap(rows: Iterable[Mapping[str, Any]]) -> float | None:
        total_value = 0.0
        total_amount = 0.0
        for row in rows:
            amount = _number(row.get("token_amount")) or 0.0
            value = _number(row.get("value_usd")) or 0.0
            if amount > 0 and value > 0:
                total_amount += amount
                total_value += value
        return round(total_value / total_amount, 8) if total_amount > 0 else None

    largest = max(
        trades,
        key=lambda row: float(_number(row.get("value_usd")) or 0.0),
        default=None,
    )
    prices = [float(trade["price_usd"]) for trade in priced]
    return {
        "priced_trade_count": len(priced),
        "price_min": min(prices) if prices else None,
        "price_max": max(prices) if prices else None,
        "vwap": vwap(priced),
        "buy_vwap": vwap(
            row for row in priced if row.get("direction") == "buy"
        ),
        "sell_vwap": vwap(
            row for row in priced if row.get("direction") == "sell"
        ),
        "largest_trade": dict(largest) if largest is not None else None,
    }


def _failed_snapshot(
    symbol: str,
    *,
    attempted_at: datetime,
    previous: Mapping[str, Any] | None,
    error: Exception,
    configured: bool,
) -> dict[str, Any]:
    message = "Smart Money data is not configured." if not configured else str(error)
    if previous and previous.get("fetched_at"):
        snapshot = dict(previous)
        snapshot["status"] = "stale"
        snapshot["last_attempt_at"] = _iso(attempted_at)
        snapshot["error"] = message
        return snapshot
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "symbol": symbol,
        "status": "unconfigured" if not configured else "unavailable",
        "fetched_at": None,
        "last_attempt_at": _iso(attempted_at),
        "window_hours": None,
        "coverage_mode": "latest_page",
        "endpoint": "/api/v1/smart-money/perp-trades",
        "pagination": _pagination(None, 0),
        "dominant": "unknown",
        "buy_value_usd": 0.0,
        "sell_value_usd": 0.0,
        "unknown_value_usd": 0.0,
        "gross_value_usd": 0.0,
        "net_value_usd": 0.0,
        "flow_imbalance": 0.0,
        "buy_count": 0,
        "sell_count": 0,
        "unknown_count": 0,
        "trade_count": 0,
        "trader_count": 0,
        "latest_trade_at": None,
        "markers": [],
        "trades": [],
        "error": message,
    }


def _recently_attempted(
    snapshot: Mapping[str, Any],
    now: datetime,
    minimum_seconds: int,
) -> bool:
    attempted_at = _timestamp(snapshot.get("last_attempt_at") or snapshot.get("fetched_at"))
    if attempted_at is None:
        return False
    age_seconds = (now - attempted_at).total_seconds()
    return 0 <= age_seconds < max(0, int(minimum_seconds))


def _normalize_trade(
    item: Mapping[str, Any],
    *,
    expected_symbol: str,
) -> dict[str, Any] | None:
    symbol = str(item.get("token_symbol") or expected_symbol or "").strip().upper()
    if symbol != str(expected_symbol).strip().upper():
        return None
    side = str(item.get("side") or "").strip().title()
    action = str(item.get("action") or "").strip()
    direction = _trade_direction(side=side, action=action)
    timestamp = _iso_timestamp(
        item.get("block_timestamp")
        or item.get("timestamp")
        or item.get("time")
    )
    return {
        "trader_address_label": _text(item.get("trader_address_label")),
        "trader_address": _text(item.get("trader_address")),
        "token_symbol": symbol,
        "side": side or None,
        "action": action or None,
        "direction": direction,
        "token_amount": _number(item.get("token_amount")),
        "price_usd": _number(item.get("price_usd")),
        "value_usd": _number(item.get("value_usd")) or 0.0,
        "type": _text(item.get("type")),
        "block_timestamp": timestamp,
        "transaction_hash": _text(item.get("transaction_hash")),
    }


def _trade_direction(*, side: str, action: str) -> str:
    normalized = action.casefold().replace("_", " ").replace("-", " ")
    words = set(normalized.split())
    if "buy" in words:
        return "buy"
    if "sell" in words:
        return "sell"
    adding = bool(words & {"add", "open", "increase", "long"})
    reducing = bool(words & {"reduce", "close", "decrease", "exit"})
    side_key = side.casefold()
    if side_key == "long":
        if reducing:
            return "sell"
        if adding:
            return "buy"
    if side_key == "short":
        if reducing:
            return "buy"
        if adding:
            return "sell"
    return "unknown"


def _utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("fetched_at must be timezone-aware")
    return current.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_timestamp(value: Any) -> str | None:
    stamp = _timestamp(value)
    return _iso(stamp) if stamp is not None else None


def _timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        try:
            epoch = float(text)
            magnitude = abs(epoch)
            if magnitude >= 1e14:
                epoch /= 1_000_000
            elif magnitude >= 1e11:
                epoch /= 1_000
            return datetime.fromtimestamp(epoch, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        # Blockchain timestamps are UTC even when the provider omits an offset.
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


__all__ = [
    "DEFAULT_KEY_PATH",
    "DEFAULT_STORE_PATH",
    "DEFAULT_TOKEN_STORE_PATH",
    "NansenClient",
    "NansenError",
    "analyze_snapshot",
    "analyze_token_dossier",
    "build_snapshot",
    "chart_markers",
    "collect_smart_money",
    "collect_token_dossier",
    "load_api_key",
    "load_smart_money_snapshot",
    "load_smart_money_store",
    "load_token_dossier",
    "load_token_store",
    "save_smart_money_store",
    "save_token_store",
]
