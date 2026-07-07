from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..hyperliquid import HyperliquidClient
from .config import DEFAULT_POSITIONING_DIR, PositioningConfig
from .impact import estimate_impact
from .margin_model import (
    MARGIN_MODEL_VERSION,
    AccountBook,
    forced_flows,
    parse_clearinghouse_state,
    stress_account,
)


ACCOUNT_CACHE_DIR = DEFAULT_POSITIONING_DIR / "cache" / "accounts"


def select_accounts(
    positions_by_coin: Mapping[str, Iterable[Mapping[str, Any]]],
    config: PositioningConfig,
) -> list[str]:
    """Contagion universe: largest multi-position cross-margin accounts.

    Drawn from the mapped coins' full positions exports (the accounts we can
    see), ranked by wallet perp equity. This under-covers accounts that trade
    only unmapped coins — a documented limitation of the free-tier build.
    """
    candidates: dict[str, dict[str, float]] = {}
    for rows in positions_by_coin.values():
        for row in rows:
            address = str(row.get("address") or "").strip().lower()
            if not address.startswith("0x"):
                continue
            equity = _number(row.get("profile_perpEquity")) or 0.0
            open_count = _number(row.get("profile_countOpenPositions")) or 0.0
            cross = _number(row.get("crossLeverage")) or 0.0
            entry = candidates.setdefault(
                address, {"equity": 0.0, "open_count": 0.0, "cross": 0.0}
            )
            entry["equity"] = max(entry["equity"], equity)
            entry["open_count"] = max(entry["open_count"], open_count)
            entry["cross"] = max(entry["cross"], cross)
    selected = [
        address
        for address, stats in candidates.items()
        if stats["equity"] >= config.contagion_min_account_value
        and stats["open_count"] >= config.contagion_min_open_positions
        and stats["cross"] > 0
    ]
    selected.sort(key=lambda address: candidates[address]["equity"], reverse=True)
    return selected[: config.contagion_max_accounts]


def load_account_books(
    addresses: Iterable[str],
    *,
    hl: HyperliquidClient,
    marks: Mapping[str, float],
    config: PositioningConfig,
    cache_dir: str | Path = ACCOUNT_CACHE_DIR,
    max_cache_age_minutes: int = 60,
) -> tuple[list[AccountBook], dict[str, str]]:
    """Pull clearinghouseState per account (free HL calls) with disk caching."""
    cache_path = Path(cache_dir)
    cache_path.mkdir(parents=True, exist_ok=True)
    books: list[AccountBook] = []
    errors: dict[str, str] = {}
    now = datetime.now(timezone.utc)
    for address in addresses:
        state = _read_cache(cache_path / f"{address}.json", now, max_cache_age_minutes)
        if state is None:
            try:
                state = hl.clearinghouse_state(address)
                _write_cache(cache_path / f"{address}.json", now, state)
                time.sleep(config.contagion_sleep_seconds)
            except Exception as exc:
                errors[address] = str(exc)
                continue
        book = parse_clearinghouse_state(address, state, marks)
        if book is not None:
            books.append(book)
    return books, errors


def run_contagion(
    books: list[AccountBook],
    *,
    marks: Mapping[str, float],
    adv_by_coin: Mapping[str, float | None],
    config: PositioningConfig,
    sigma_by_coin: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """10.2: shock matrix -> breaching accounts -> forced flow per coin.

    Each scenario shocks BTC and ETH by the scenario move and every other coin
    by beta * move, re-margins every account (margin model versioned
    separately), and sums the FULL books of breaching accounts into per-coin
    forced flow — including coins hit purely via contagion.
    """
    scenarios: list[dict[str, Any]] = []
    for shock in config.contagion_shocks:
        moves: dict[str, float] = {}
        for book in books:
            for position in book.positions:
                coin = position.coin
                if coin in ("BTC", "ETH"):
                    moves[coin] = shock
                else:
                    moves.setdefault(coin, shock * config.contagion_alt_beta)
        breaches: list[dict[str, Any]] = []
        flows: dict[str, float] = {}
        for book in books:
            stressed = stress_account(book, moves)
            if not stressed["breach"]:
                continue
            breaches.append(stressed)
            for coin, flow in forced_flows(book, moves).items():
                flows[coin] = flows.get(coin, 0.0) + flow
        flow_rows = []
        for coin, flow in sorted(flows.items(), key=lambda kv: abs(kv[1]), reverse=True):
            impact = estimate_impact(
                abs(flow),
                coin=coin,
                adv_usd=adv_by_coin.get(coin),
                depth_usd_at_band=None,
                config=config,
                sigma_daily=(sigma_by_coin or {}).get(coin),
            )
            flow_rows.append(
                {
                    "coin": coin,
                    "forced_flow_usd": round(flow, 2),
                    "direction": "sell" if flow < 0 else "buy",
                    "impact": impact,
                }
            )
        scenarios.append(
            {
                "shock": shock,
                "shocked_coins": {"BTC": shock, "ETH": shock, "alts_beta": config.contagion_alt_beta},
                "breaching_accounts": len(breaches),
                "breached_equity_usd": round(
                    sum(b["equity_post"] for b in breaches), 2
                ),
                "forced_flows": flow_rows,
            }
        )
    return {
        "margin_model_version": MARGIN_MODEL_VERSION,
        "accounts_stressed": len(books),
        "total_notional_covered_usd": round(
            sum(book.total_notional for book in books), 2
        ),
        "scenarios": scenarios,
        "note": (
            "universe = largest cross-margin accounts visible in the mapped coins'"
            " positions exports; accounts trading only unmapped coins are not covered"
        ),
    }


def _read_cache(path: Path, now: datetime, max_age_minutes: int) -> Any | None:
    if not path.exists():
        return None
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        fetched_at = datetime.fromisoformat(envelope["fetched_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if (now - fetched_at).total_seconds() > max_age_minutes * 60:
        return None
    return envelope.get("payload")


def _write_cache(path: Path, now: datetime, payload: Any) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"fetched_at": now.isoformat(), "payload": payload}),
        encoding="utf-8",
    )
    temporary.replace(path)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


__all__ = ["load_account_books", "run_contagion", "select_accounts"]
