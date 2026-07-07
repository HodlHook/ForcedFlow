from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd
import requests

from .config import HYPERLIQUID_CANDLE_LIMIT, INTERVAL_MS


API_URL = "https://api.hyperliquid.xyz/info"


class HyperliquidError(RuntimeError):
    pass


@dataclass
class HyperliquidClient:
    api_url: str = API_URL
    timeout: float = 30.0
    retries: int = 3
    retry_sleep: float = 0.5

    def post_info(self, payload: dict[str, Any]) -> Any:
        last_error: Exception | None = None
        for attempt in range(self.retries):
            try:
                response = requests.post(self.api_url, json=payload, timeout=self.timeout)
                response.raise_for_status()
                return response.json()
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt < self.retries - 1:
                    time.sleep(self.retry_sleep * (attempt + 1))
        raise HyperliquidError(f"Hyperliquid request failed: {last_error}") from last_error

    def meta_and_asset_contexts(self) -> pd.DataFrame:
        raw = self.post_info({"type": "metaAndAssetCtxs"})
        if not isinstance(raw, list) or len(raw) != 2:
            raise HyperliquidError("Unexpected metaAndAssetCtxs response shape")
        universe = raw[0].get("universe", [])
        contexts = raw[1]
        rows: list[dict[str, Any]] = []
        for index, asset in enumerate(universe):
            context = contexts[index] if index < len(contexts) else {}
            row = {"asset_index": index, **asset, **context}
            row["impact_spread_bps"] = _impact_spread_bps(context)
            rows.append(row)
        df = pd.DataFrame(rows)
        for column in [
            "dayNtlVlm",
            "dayBaseVlm",
            "funding",
            "markPx",
            "midPx",
            "openInterest",
            "oraclePx",
            "premium",
            "prevDayPx",
            "impact_spread_bps",
        ]:
            if column in df.columns:
                df[column] = pd.to_numeric(df[column], errors="coerce")
        if {"openInterest", "markPx"}.issubset(df.columns):
            df["open_interest_notional"] = df["openInterest"] * df["markPx"]
        return df

    def candle_snapshot(
        self,
        coin: str,
        interval: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> pd.DataFrame:
        if interval not in INTERVAL_MS and interval != "1M":
            raise ValueError(f"Unsupported interval: {interval}")
        payload = {
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": interval,
                "startTime": int(start_time_ms),
                "endTime": int(end_time_ms),
            },
        }
        raw = self.post_info(payload)
        if not isinstance(raw, list):
            raise HyperliquidError(f"Unexpected candleSnapshot response for {coin}")
        if len(raw) > HYPERLIQUID_CANDLE_LIMIT:
            raw = raw[-HYPERLIQUID_CANDLE_LIMIT:]
        return normalize_candles(raw, coin=coin)

    def funding_history(
        self,
        coin: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> pd.DataFrame:
        raw = self.post_info(
            {
                "type": "fundingHistory",
                "coin": coin,
                "startTime": int(start_time_ms),
                "endTime": int(end_time_ms),
            }
        )
        if not isinstance(raw, list):
            raise HyperliquidError(f"Unexpected fundingHistory response for {coin}")
        df = pd.DataFrame(raw)
        if df.empty:
            return pd.DataFrame(columns=["coin", "time", "funding_rate", "premium"])
        df = df.rename(columns={"fundingRate": "funding_rate"})
        df["time"] = pd.to_datetime(df["time"], unit="ms", utc=True)
        for column in ["funding_rate", "premium"]:
            if column in df.columns:
                df[column] = pd.to_numeric(df[column], errors="coerce")
        if "coin" not in df.columns:
            df["coin"] = coin
        return df[["coin", "time", "funding_rate", "premium"]].sort_values("time")

    def clearinghouse_state(self, user: str) -> dict[str, Any]:
        """Return the raw clearinghouse state (open perp positions) for an address."""
        address = str(user or "").strip()
        if not address.startswith("0x") or len(address) != 42:
            raise ValueError(f"invalid user address: {user!r}")
        raw = self.post_info({"type": "clearinghouseState", "user": address})
        if not isinstance(raw, dict):
            raise HyperliquidError(f"Unexpected clearinghouseState response for {address}")
        return raw

    def l2_book(
        self,
        coin: str,
        *,
        n_sig_figs: int | None = None,
        mantissa: int | None = None,
    ) -> pd.DataFrame:
        """Return one normalized L2 snapshot with exact Decimal price and size."""
        if n_sig_figs not in {None, 2, 3, 4, 5}:
            raise ValueError("n_sig_figs must be one of 2, 3, 4, 5, or None")
        if mantissa is not None:
            if n_sig_figs != 5:
                raise ValueError("mantissa is only valid when n_sig_figs is 5")
            if mantissa not in {1, 2, 5}:
                raise ValueError("mantissa must be one of 1, 2, or 5")

        payload: dict[str, Any] = {"type": "l2Book", "coin": coin}
        if n_sig_figs is not None:
            payload["nSigFigs"] = n_sig_figs
        if mantissa is not None:
            payload["mantissa"] = mantissa
        raw = self.post_info(payload)
        return normalize_l2_book(raw, coin=coin)

    def recent_trades(self, coin: str) -> pd.DataFrame:
        """Return the current public recent-trades window for a coin."""
        raw = self.post_info({"type": "recentTrades", "coin": coin})
        if not isinstance(raw, list):
            raise HyperliquidError(f"Unexpected recentTrades response for {coin}")
        return normalize_recent_trades(raw, coin=coin)

    def spot_meta(self) -> pd.DataFrame:
        raw = self.post_info({"type": "spotMeta"})
        if not isinstance(raw, dict):
            raise HyperliquidError("Unexpected spotMeta response shape")
        return normalize_spot_meta(raw)

    def spot_meta_and_asset_contexts(self) -> pd.DataFrame:
        raw = self.post_info({"type": "spotMetaAndAssetCtxs"})
        if not isinstance(raw, list) or len(raw) != 2:
            raise HyperliquidError("Unexpected spotMetaAndAssetCtxs response shape")
        meta, contexts = raw
        if not isinstance(meta, dict) or not isinstance(contexts, list):
            raise HyperliquidError("Unexpected spotMetaAndAssetCtxs response shape")
        return normalize_spot_meta(meta, contexts=contexts)

    def perps_at_open_interest_cap(self, dex: str = "") -> tuple[str, ...]:
        raw = self.post_info({"type": "perpsAtOpenInterestCap", "dex": dex})
        if not isinstance(raw, list) or any(not isinstance(coin, str) for coin in raw):
            raise HyperliquidError("Unexpected perpsAtOpenInterestCap response shape")
        return tuple(dict.fromkeys(raw))

    def predicted_fundings(self) -> pd.DataFrame:
        raw = self.post_info({"type": "predictedFundings"})
        if not isinstance(raw, list):
            raise HyperliquidError("Unexpected predictedFundings response shape")
        return normalize_predicted_fundings(raw)


def normalize_candles(raw: list[dict[str, Any]], coin: str | None = None) -> pd.DataFrame:
    if not raw:
        return pd.DataFrame(columns=["coin", "time", "open", "high", "low", "close", "volume"])
    df = pd.DataFrame(raw)
    rename_map = {
        "t": "time",
        "T": "end_time",
        "o": "open",
        "h": "high",
        "l": "low",
        "c": "close",
        "v": "volume",
        "s": "coin",
        "n": "trades",
    }
    df = df.rename(columns=rename_map)
    if "coin" not in df.columns:
        df["coin"] = coin
    df["time"] = pd.to_datetime(df["time"], unit="ms", utc=True)
    if "end_time" in df.columns:
        df["end_time"] = pd.to_datetime(df["end_time"], unit="ms", utc=True)
    for column in ["open", "high", "low", "close", "volume", "trades"]:
        if column in df.columns:
            df[column] = pd.to_numeric(df[column], errors="coerce")
    columns = ["coin", "time", "open", "high", "low", "close", "volume"]
    if "end_time" in df.columns:
        columns.append("end_time")
    if "trades" in df.columns:
        columns.append("trades")
    return df[columns].dropna(subset=["time", "open", "high", "low", "close"]).sort_values("time")


def normalize_l2_book(raw: Any, coin: str | None = None) -> pd.DataFrame:
    columns = [
        "coin",
        "time",
        "side",
        "level",
        "price",
        "size",
        "notional",
        "order_count",
    ]
    if not isinstance(raw, dict):
        raise HyperliquidError("Unexpected l2Book response shape")
    levels = raw.get("levels")
    if not isinstance(levels, list) or len(levels) != 2:
        raise HyperliquidError("Unexpected l2Book levels shape")
    snapshot_coin = raw.get("coin", coin)
    if not isinstance(snapshot_coin, str) or not snapshot_coin:
        raise HyperliquidError("l2Book response is missing coin")
    try:
        snapshot_time = pd.to_datetime(raw["time"], unit="ms", utc=True)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise HyperliquidError("l2Book response has invalid time") from exc

    rows: list[dict[str, Any]] = []
    for side, side_levels in zip(("bid", "ask"), levels):
        if not isinstance(side_levels, list):
            raise HyperliquidError("Unexpected l2Book side shape")
        for level_index, level in enumerate(side_levels):
            if not isinstance(level, dict):
                raise HyperliquidError("Unexpected l2Book level shape")
            price = _to_decimal(level.get("px"))
            size = _to_decimal(level.get("sz"))
            order_count = level.get("n")
            if price is None or size is None or price <= 0 or size < 0:
                raise HyperliquidError("l2Book contains invalid price or size")
            if isinstance(order_count, bool) or not isinstance(order_count, int) or order_count < 0:
                raise HyperliquidError("l2Book contains invalid order count")
            rows.append(
                {
                    "coin": snapshot_coin,
                    "time": snapshot_time,
                    "side": side,
                    "level": level_index,
                    "price": price,
                    "size": size,
                    "notional": price * size,
                    "order_count": order_count,
                }
            )
    return pd.DataFrame(rows, columns=columns)


def normalize_recent_trades(
    raw: list[dict[str, Any]],
    coin: str | None = None,
) -> pd.DataFrame:
    columns = [
        "coin",
        "time",
        "side",
        "aggressor_side",
        "price",
        "size",
        "notional",
        "trade_id",
        "hash",
        "users",
    ]
    rows: list[dict[str, Any]] = []
    for trade in raw:
        if not isinstance(trade, dict):
            raise HyperliquidError("Unexpected recentTrades row shape")
        price = _to_float(trade.get("px"))
        size = _to_float(trade.get("sz"))
        side = trade.get("side")
        if price is None or size is None or price <= 0 or size < 0:
            raise HyperliquidError("recentTrades contains invalid price or size")
        if side not in {"A", "B"}:
            raise HyperliquidError("recentTrades contains invalid side")
        try:
            trade_time = pd.to_datetime(trade["time"], unit="ms", utc=True)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise HyperliquidError("recentTrades contains invalid time") from exc
        users = trade.get("users")
        rows.append(
            {
                "coin": trade.get("coin", coin),
                "time": trade_time,
                "side": side,
                "aggressor_side": "sell" if side == "A" else "buy",
                "price": price,
                "size": size,
                "notional": price * size,
                "trade_id": trade.get("tid"),
                "hash": trade.get("hash"),
                "users": tuple(users) if isinstance(users, list) else (),
            }
        )
    return pd.DataFrame(rows, columns=columns).sort_values("time").reset_index(drop=True)


def normalize_spot_meta(
    meta: dict[str, Any],
    *,
    contexts: list[dict[str, Any]] | None = None,
) -> pd.DataFrame:
    universe = meta.get("universe")
    tokens = meta.get("tokens")
    if not isinstance(universe, list) or not isinstance(tokens, list):
        raise HyperliquidError("Unexpected spot metadata shape")

    token_by_index: dict[int, dict[str, Any]] = {}
    for token in tokens:
        if not isinstance(token, dict):
            raise HyperliquidError("Unexpected spot token metadata shape")
        index = token.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise HyperliquidError("Spot token metadata is missing a valid index")
        token_by_index[index] = token

    if contexts is not None and len(contexts) > len(universe):
        raise HyperliquidError("Spot context count exceeds universe count")
    rows: list[dict[str, Any]] = []
    for position, pair in enumerate(universe):
        if not isinstance(pair, dict):
            raise HyperliquidError("Unexpected spot universe row shape")
        pair_tokens = pair.get("tokens")
        if (
            not isinstance(pair_tokens, list)
            or len(pair_tokens) != 2
            or any(isinstance(item, bool) or not isinstance(item, int) for item in pair_tokens)
        ):
            raise HyperliquidError("Spot pair has invalid token indexes")
        base = token_by_index.get(pair_tokens[0])
        quote = token_by_index.get(pair_tokens[1])
        if base is None or quote is None:
            raise HyperliquidError("Spot pair references unknown token index")
        row: dict[str, Any] = {
            "asset_index": position,
            "pair_index": pair.get("index", position),
            "name": pair.get("name"),
            "isCanonical": pair.get("isCanonical"),
            "base_token_index": pair_tokens[0],
            "quote_token_index": pair_tokens[1],
            "base_token": base.get("name"),
            "quote_token": quote.get("name"),
            "base_sz_decimals": base.get("szDecimals"),
            "base_wei_decimals": base.get("weiDecimals"),
            "base_token_id": base.get("tokenId"),
            "base_evm_contract": base.get("evmContract"),
            "quote_sz_decimals": quote.get("szDecimals"),
            "quote_wei_decimals": quote.get("weiDecimals"),
            "quote_token_id": quote.get("tokenId"),
        }
        if contexts is not None and position < len(contexts):
            context = contexts[position]
            if not isinstance(context, dict):
                raise HyperliquidError("Unexpected spot context row shape")
            row.update(context)
        rows.append(row)
    frame = pd.DataFrame(rows)
    for column in [
        "dayNtlVlm",
        "dayBaseVlm",
        "markPx",
        "midPx",
        "prevDayPx",
        "circulatingSupply",
    ]:
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def normalize_predicted_fundings(raw: list[Any]) -> pd.DataFrame:
    columns = [
        "coin",
        "venue",
        "funding_rate",
        "next_funding_time",
        "funding_interval_hours",
    ]
    rows: list[dict[str, Any]] = []
    for coin_row in raw:
        if not isinstance(coin_row, list) or len(coin_row) != 2:
            raise HyperliquidError("Unexpected predictedFundings coin shape")
        coin, venues = coin_row
        if not isinstance(coin, str) or not isinstance(venues, list):
            raise HyperliquidError("Unexpected predictedFundings coin shape")
        for venue_row in venues:
            if not isinstance(venue_row, list) or len(venue_row) != 2:
                raise HyperliquidError("Unexpected predictedFundings venue shape")
            venue, values = venue_row
            if not isinstance(venue, str):
                raise HyperliquidError("Unexpected predictedFundings venue name")
            values = values if isinstance(values, dict) else {}
            next_time = values.get("nextFundingTime")
            rows.append(
                {
                    "coin": coin,
                    "venue": venue,
                    "funding_rate": _to_float(values.get("fundingRate")),
                    "next_funding_time": (
                        pd.to_datetime(next_time, unit="ms", utc=True)
                        if next_time is not None
                        else pd.NaT
                    ),
                    "funding_interval_hours": _to_float(values.get("fundingIntervalHours")),
                }
            )
    frame = pd.DataFrame(rows, columns=columns)
    if not frame.empty:
        frame["funding_rate"] = pd.to_numeric(frame["funding_rate"], errors="coerce")
        frame["funding_interval_hours"] = pd.to_numeric(
            frame["funding_interval_hours"],
            errors="coerce",
        )
    return frame.sort_values(["coin", "venue"]).reset_index(drop=True)


def _impact_spread_bps(context: dict[str, Any]) -> float | None:
    impact = context.get("impactPxs")
    if not impact or len(impact) != 2:
        return None
    bid = _to_float(impact[0])
    ask = _to_float(impact[1])
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return None
    mid = (bid + ask) / 2.0
    return ((ask - bid) / mid) * 10_000.0


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_decimal(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None
