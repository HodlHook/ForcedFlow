from __future__ import annotations

import os
from typing import Any, Iterable

import requests

from .ranker import RankedCoin
from .store import PositioningStore


WEBHOOK_ENV = "QUALLA_POSITIONING_WEBHOOK_URL"
TELEGRAM_TOKEN_ENV = "QUALLA_TELEGRAM_BOT_TOKEN"
TELEGRAM_CHAT_ENV = "QUALLA_TELEGRAM_CHAT_ID"


def send_alerts(
    ranked: Iterable[RankedCoin],
    *,
    run_id: str,
    threshold: float,
    store: PositioningStore | None = None,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Fire webhook/Telegram alerts for non-neutral coins above the threshold.

    Channels are optional: nothing configured means no alerts, not an error.
    """

    webhook_url = os.getenv(WEBHOOK_ENV, "").strip()
    telegram_token = os.getenv(TELEGRAM_TOKEN_ENV, "").strip()
    telegram_chat = os.getenv(TELEGRAM_CHAT_ENV, "").strip()
    results: list[dict[str, Any]] = []

    for row in ranked:
        if row.direction == "neutral" or row.conviction < threshold:
            continue
        message = _format_message(row, run_id)
        if webhook_url:
            results.append(
                _dispatch(
                    store,
                    run_id,
                    row,
                    channel="webhook",
                    send=lambda: requests.post(
                        webhook_url,
                        json={
                            "source": "qualla-positioning",
                            "run_id": run_id,
                            "coin": row.coin,
                            "direction": row.direction,
                            "conviction": round(row.conviction, 1),
                            "top_factors": list(row.top_factors),
                            "text": message,
                        },
                        timeout=timeout,
                    ),
                )
            )
        if telegram_token and telegram_chat:
            results.append(
                _dispatch(
                    store,
                    run_id,
                    row,
                    channel="telegram",
                    send=lambda: requests.post(
                        f"https://api.telegram.org/bot{telegram_token}/sendMessage",
                        json={"chat_id": telegram_chat, "text": message},
                        timeout=timeout,
                    ),
                )
            )
    return results


def _dispatch(
    store: PositioningStore | None,
    run_id: str,
    row: RankedCoin,
    *,
    channel: str,
    send,
) -> dict[str, Any]:
    try:
        response = send()
        response.raise_for_status()
        status, detail = "sent", None
    except Exception as exc:
        status, detail = "failed", str(exc)
    if store is not None:
        store.record_alert(
            run_id=run_id,
            coin=row.coin,
            direction=row.direction,
            conviction=row.conviction,
            channel=channel,
            status=status,
            detail=detail,
        )
    return {"coin": row.coin, "channel": channel, "status": status, "detail": detail}


def _format_message(row: RankedCoin, run_id: str) -> str:
    factors = "\n".join(f"• {factor}" for factor in row.top_factors) or "• (no factors)"
    return (
        f"Qualla positioning: {row.direction.upper()} {row.coin}"
        f" (conviction {row.conviction:.0f}/100, coverage {row.coverage:.0%})\n"
        f"{factors}\nrun {run_id}"
    )


__all__ = ["send_alerts"]
