from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..nansen import NansenClient
from .budget import CallBudgeter
from .config import DEFAULT_POSITIONING_DIR, PositioningConfig


IDENTITY_STORE_PATH = DEFAULT_POSITIONING_DIR / "identity.json"
STORE_SCHEMA_VERSION = "qualla-positioning.identity/v1"


def load_identity_store(path: str | Path = IDENTITY_STORE_PATH) -> dict[str, Any]:
    store_path = Path(path)
    if store_path.exists():
        try:
            payload = json.loads(store_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                payload.setdefault("addresses", {})
                payload.setdefault("leaderboards", {})
                return payload
        except (OSError, ValueError):
            pass
    return {
        "schema_version": STORE_SCHEMA_VERSION,
        "addresses": {},
        "leaderboards": {},
    }


def save_identity_store(
    store: Mapping[str, Any], path: str | Path = IDENTITY_STORE_PATH
) -> None:
    store_path = Path(path)
    store_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = store_path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(dict(store), ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    temporary.replace(store_path)


def smart_override_addresses(store: Mapping[str, Any]) -> set[str]:
    """Addresses to fold into the smart cohort regardless of PnL segment:
    profiler-confirmed smart money plus leaderboard top earners."""
    overrides = {
        address
        for address, entry in (store.get("addresses") or {}).items()
        if isinstance(entry, Mapping) and entry.get("classification") == "smart"
    }
    for entry in (store.get("leaderboards") or {}).values():
        if isinstance(entry, Mapping):
            overrides.update(
                str(address).lower() for address in entry.get("smart_addresses") or ()
            )
    return overrides


def resolve_identities(
    candidates: Iterable[Mapping[str, Any]],
    *,
    nansen: NansenClient,
    config: PositioningConfig,
    store: dict[str, Any],
    budgeter: CallBudgeter | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Section 5 identity resolution: who is behind the big unlabeled wallets?

    For outsized positions whose wallet is NOT already cohort-classified as
    smart, pull Nansen Profiler labels (chain=all); wallets without smart
    labels optionally get a Related Wallets pass — a fresh wallet funded by a
    labeled fund is smart money in disguise and is reclassified. Results
    persist forever (labels rarely change), so each wallet costs credits once.
    """
    stamp = (now or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")
    addresses = store.setdefault("addresses", {})
    lookups = 0
    resolved: list[str] = []
    for candidate in candidates:
        if lookups >= config.identity_max_lookups_per_run:
            break
        address = str(candidate.get("address") or "").strip().lower()
        value = _number(candidate.get("value_usd"))
        if (
            not address.startswith("0x")
            or address in addresses
            or value is None
            or value < config.identity_min_position_usd
        ):
            continue
        entry: dict[str, Any] = {
            "resolved_at": stamp,
            "labels": [],
            "related_smart": None,
            "classification": "unknown",
        }
        try:
            if budgeter is not None:
                budgeter.acquire("nansen")
            labels = nansen.address_labels(address, chain="all")
            entry["labels"] = [
                {"label": row.get("label"), "category": row.get("category")}
                for row in labels
            ]
            lookups += 1
        except Exception as exc:
            entry["error"] = str(exc)
            addresses[address] = entry
            continue
        if _has_smart_label(labels, config):
            entry["classification"] = "smart"
        elif config.identity_resolve_related and lookups < config.identity_max_lookups_per_run:
            try:
                if budgeter is not None:
                    budgeter.acquire("nansen")
                related = nansen.address_related_wallets(address)
                lookups += 1
                smart_relations = [
                    row.get("address_label")
                    for row in related
                    if _label_is_smart(str(row.get("address_label") or ""), config)
                ]
                entry["related_smart"] = smart_relations or None
                if smart_relations:
                    # Fresh wallet linked to a labeled fund: smart in disguise.
                    entry["classification"] = "smart"
            except Exception as exc:
                entry["error"] = str(exc)
        addresses[address] = entry
        resolved.append(address)
    return {"lookups": lookups, "resolved": resolved}


def refresh_leaderboards(
    coins: Iterable[str],
    *,
    nansen: NansenClient,
    config: PositioningConfig,
    store: dict[str, Any],
    budgeter: CallBudgeter | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Weekly top-trader refresh per recurring coin (spec 2.2, amortized).

    Consistent top earners on a coin are treated as smart for cohort
    weighting even before profiler labels exist for them.
    """
    current = now or datetime.now(timezone.utc)
    leaderboards = store.setdefault("leaderboards", {})
    refreshed: dict[str, int] = {}
    for raw_coin in coins:
        coin = str(raw_coin).strip().upper()
        if not coin:
            continue
        entry = leaderboards.get(coin)
        fetched_at = _parse((entry or {}).get("fetched_at"))
        if fetched_at is not None and current - fetched_at < timedelta(
            days=config.identity_leaderboard_refresh_days
        ):
            continue
        try:
            if budgeter is not None:
                budgeter.acquire("nansen")
            rows = nansen.perp_pnl_leaderboard(
                coin, window_days=30, per_page=config.identity_leaderboard_top_n
            )
        except Exception:
            continue
        smart_addresses = [
            str(row.get("trader_address") or "").lower()
            for row in rows
            if (_number(row.get("pnl_usd_realised")) or 0.0) > 0
            and str(row.get("trader_address") or "").startswith("0x")
        ]
        leaderboards[coin] = {
            "fetched_at": current.isoformat().replace("+00:00", "Z"),
            "smart_addresses": smart_addresses,
        }
        refreshed[coin] = len(smart_addresses)
    return refreshed


def _has_smart_label(labels: Iterable[Mapping[str, Any]], config: PositioningConfig) -> bool:
    return any(
        _label_is_smart(f"{row.get('label') or ''} {row.get('category') or ''}", config)
        for row in labels
    )


def _label_is_smart(text: str, config: PositioningConfig) -> bool:
    lowered = text.casefold()
    return any(term in lowered for term in config.identity_smart_label_terms)


def _parse(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = [
    "IDENTITY_STORE_PATH",
    "load_identity_store",
    "refresh_leaderboards",
    "resolve_identities",
    "save_identity_store",
    "smart_override_addresses",
]
