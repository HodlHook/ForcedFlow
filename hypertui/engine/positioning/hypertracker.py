from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from .budget import CallBudgeter
from .config import DEFAULT_POSITIONING_DIR


API_URL = "https://ht-api.coinmarketman.com/api/external"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_KEY_PATH = PROJECT_ROOT / "hypertrackerAPI.md"
# Fork note: fall back to the enclosing repo's key files so HyperTUI works
# in-place next to the Qualla checkout.
FALLBACK_KEY_PATHS = (
    PROJECT_ROOT / "hypertrackerAPIkey.md",
    PROJECT_ROOT.parent / "hypertrackerAPI.md",
    PROJECT_ROOT.parent / "hypertrackerAPIkey.md",
)
DEFAULT_CACHE_DIR = DEFAULT_POSITIONING_DIR / "cache" / "hypertracker"
PROVIDER = "hypertracker"


class HyperTrackerError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class HyperTrackerClient:
    """Aggregated-endpoint-only client for the HyperTracker external API.

    Never calls raw full-position snapshot endpoints (paginated at ~500/page)
    to stay within the 100-requests/day free tier. Every network call goes
    through the shared CallBudgeter first and is cached on disk so repeated
    runs within `cache_ttl_minutes` are free.
    """

    api_url: str = API_URL
    api_key: str | None = None
    key_path: str | Path = DEFAULT_KEY_PATH
    budgeter: CallBudgeter | None = None
    cache_dir: str | Path = DEFAULT_CACHE_DIR
    cache_ttl_minutes: int = 20
    timeout: float = 30.0
    retries: int = 2
    retry_sleep: float = 1.0
    last_from_cache: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.api_key = self.api_key or load_api_key(self.key_path)

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def segments(self) -> list[dict[str, Any]]:
        """Cohort legend. Pinned with a long TTL: definitions rarely change."""
        return self._get("segments", cache_key="segments", ttl_minutes=7 * 24 * 60)

    def segment_metrics(self, coin: str, window: str = "all") -> dict[str, Any]:
        """Per-cohort bias/value snapshots (~7d, 12h interval) for a coin."""
        suffix = "" if window in ("", "all") else f"-{window}"
        file_name = f"segment-metrics{suffix}"
        return self._get(
            f"exports/coins/{_coin(coin)}/{file_name}",
            cache_key=f"{file_name}-{_coin(coin)}",
        )

    def position_metrics(
        self,
        coin: str,
        *,
        start: datetime,
        end: datetime | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"start": _iso(start), "limit": int(limit)}
        if end is not None:
            params["end"] = _iso(end)
        return self._get(
            f"position-metrics/coin/{_coin(coin)}",
            params=params,
            cache_key=f"position-metrics-{_coin(coin)}",
        )

    def position_breakdown_by_size(self, coin: str) -> dict[str, Any]:
        return self._get(
            f"exports/coins/{_coin(coin)}/position-breakdown-by-size",
            cache_key=f"position-breakdown-{_coin(coin)}",
        )

    def liquidation_heatmap(self, coin: str) -> dict[str, Any]:
        return self._get(
            f"exports/coins/{_coin(coin)}/liquidation-heatmap",
            cache_key=f"liquidation-heatmap-{_coin(coin)}",
        )

    def orders_snapshot(self, coin: str) -> list[dict[str, Any]]:
        """Latest full 5-minute open-orders snapshot for one coin (single call)."""
        payload = self._get(
            f"orders/5m-snapshots/coins/{_coin(coin).lower()}/download",
            cache_key=f"orders-snapshot-{_coin(coin)}",
            ttl_minutes=max(5, self.cache_ttl_minutes),
            parse=_parse_orders_export,
        )
        return payload if isinstance(payload, list) else []

    def open_positions(self, coin: str) -> list[dict[str, Any]]:
        """Every open position for a coin in one export call (not paginated).

        Rows carry entryPrice, value, side, liquidationPrice and the wallet's
        size/PnL segment IDs — the entry-basis source for pain/defense lines.
        The export may be JSON or CSV depending on content negotiation.
        """
        payload = self._get(
            f"positions/open/coin/{_coin(coin)}",
            cache_key=f"open-positions-{_coin(coin)}",
            parse=_parse_positions_export,
        )
        return payload if isinstance(payload, list) else []

    def position_heatmap(self, opened_within: str = "24h") -> Any:
        return self._get(
            "positions/heatmap",
            params={"openedWithin": opened_within},
            cache_key=f"positions-heatmap-{opened_within}",
        )

    def market_open_interest(self) -> list[dict[str, Any]]:
        return self._get("positions/coins", cache_key="positions-coins")

    def _get(
        self,
        endpoint: str,
        *,
        cache_key: str,
        params: dict[str, Any] | None = None,
        ttl_minutes: int | None = None,
        parse=None,
    ) -> Any:
        cached = self._read_cache(cache_key, ttl_minutes)
        if cached is not None:
            self.last_from_cache = True
            return cached
        self.last_from_cache = False
        if not self.api_key:
            raise HyperTrackerError("HyperTracker API key is not configured.")
        if self.budgeter is not None:
            self.budgeter.acquire(PROVIDER)
        url = f"{self.api_url.rstrip('/')}/{endpoint.lstrip('/')}"
        last_error: Exception | None = None
        for attempt in range(max(1, self.retries)):
            try:
                response = requests.get(
                    url,
                    params=params,
                    headers={
                        "accept": "application/json",
                        "Authorization": f"Bearer {self.api_key}",
                    },
                    timeout=self.timeout,
                    # Export endpoints 302-redirect to a pre-signed S3 URL that
                    # expires in ~120s; requests follows redirects by default.
                    allow_redirects=True,
                )
                if response.status_code == 401:
                    raise HyperTrackerError(
                        "HyperTracker API key was rejected (401).", status_code=401
                    )
                if response.status_code == 429:
                    raise HyperTrackerError(
                        "HyperTracker rate limit exceeded (429).", status_code=429
                    )
                response.raise_for_status()
                payload = parse(response) if parse is not None else response.json()
                self._write_cache(cache_key, payload)
                return payload
            except HyperTrackerError:
                raise
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt < max(1, self.retries) - 1:
                    time.sleep(self.retry_sleep * (attempt + 1))
        raise HyperTrackerError(
            f"HyperTracker request failed for {endpoint}: {type(last_error).__name__}"
        ) from last_error

    def _cache_path(self, cache_key: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", cache_key)
        return Path(self.cache_dir) / f"{safe}.json"

    def _read_cache(self, cache_key: str, ttl_minutes: int | None) -> Any:
        path = self._cache_path(cache_key)
        if not path.exists():
            return None
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            fetched_at = datetime.fromisoformat(envelope["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        ttl = ttl_minutes if ttl_minutes is not None else self.cache_ttl_minutes
        if datetime.now(timezone.utc) - fetched_at > timedelta(minutes=ttl):
            return None
        return envelope.get("payload")

    def _write_cache(self, cache_key: str, payload: Any) -> None:
        path = self._cache_path(cache_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        envelope = {
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }
        temporary = path.with_suffix(f"{path.suffix}.tmp")
        temporary.write_text(json.dumps(envelope), encoding="utf-8")
        temporary.replace(path)


def _decode_body(content: bytes) -> Any:
    """Export files land as raw gzip bytes (application/gzip, no
    Content-Encoding header), so requests does not auto-decompress them."""
    import gzip

    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    text = content.decode("utf-8")
    try:
        return json.loads(text)
    except ValueError:
        import csv
        import io

        return [dict(row) for row in csv.DictReader(io.StringIO(text))]


def _follow_export(response: Any) -> Any:
    """Resolve an export response: gunzip/parse, following `downloadUrl`."""
    payload = _decode_body(response.content)
    if isinstance(payload, dict) and payload.get("downloadUrl"):
        follow = requests.get(str(payload["downloadUrl"]), timeout=120)
        follow.raise_for_status()
        payload = _decode_body(follow.content)
    return payload


def _parse_orders_export(response: Any) -> list[dict[str, Any]]:
    payload = _follow_export(response)
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = payload.get("orders") or payload.get("metrics") or []
    else:
        rows = []
    return [row for row in rows if isinstance(row, dict)]


def _parse_positions_export(response: Any) -> list[dict[str, Any]]:
    payload = _follow_export(response)
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("positions"), list):
        return [row for row in payload["positions"] if isinstance(row, dict)]
    return []


def load_api_key(path: str | Path = DEFAULT_KEY_PATH) -> str | None:
    env_key = os.getenv("HYPERTRACKER_API_KEY", "").strip()
    if env_key:
        return env_key
    key_path = Path(path)
    if not key_path.exists():
        key_path = next(
            (candidate for candidate in FALLBACK_KEY_PATHS if candidate.exists()),
            key_path,
        )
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


def _coin(value: str) -> str:
    normalized = str(value or "").strip().upper()
    if not normalized or not re.fullmatch(r"[A-Z0-9:._-]{1,32}", normalized):
        raise ValueError(f"invalid coin symbol: {value!r}")
    return normalized


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


__all__ = [
    "DEFAULT_KEY_PATH",
    "HyperTrackerClient",
    "HyperTrackerError",
    "PROVIDER",
    "load_api_key",
]
