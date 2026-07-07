from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping


class BudgetExhausted(RuntimeError):
    def __init__(self, provider: str, used: int, limit: int) -> None:
        super().__init__(
            f"{provider} daily call budget exhausted ({used}/{limit}); refusing further calls."
        )
        self.provider = provider
        self.used = used
        self.limit = limit


class CallBudgeter:
    """Hard daily per-provider call counter persisted to disk.

    Counts reset at UTC midnight. `acquire` must be called BEFORE each request;
    it raises BudgetExhausted instead of letting the request through.
    """

    def __init__(self, path: str | Path, limits: Mapping[str, int]) -> None:
        self.path = Path(path)
        self.limits = {str(key): int(value) for key, value in limits.items()}

    def acquire(self, provider: str, calls: int = 1) -> int:
        state = self._load()
        used = int(state["counts"].get(provider, 0))
        limit = self.limits.get(provider)
        if limit is not None and used + calls > limit:
            raise BudgetExhausted(provider, used, limit)
        state["counts"][provider] = used + calls
        self._save(state)
        return used + calls

    def used(self, provider: str) -> int:
        return int(self._load()["counts"].get(provider, 0))

    def remaining(self, provider: str) -> int | None:
        limit = self.limits.get(provider)
        if limit is None:
            return None
        return max(0, limit - self.used(provider))

    def snapshot(self) -> dict[str, dict[str, int | None]]:
        state = self._load()
        providers = set(self.limits) | set(state["counts"])
        return {
            provider: {
                "used": int(state["counts"].get(provider, 0)),
                "limit": self.limits.get(provider),
            }
            for provider in sorted(providers)
        }

    def _load(self) -> dict:
        today = _utc_date()
        if self.path.exists():
            try:
                state = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(state, dict) and state.get("date") == today:
                    counts = state.get("counts")
                    return {
                        "date": today,
                        "counts": dict(counts) if isinstance(counts, dict) else {},
                    }
            except (OSError, ValueError):
                pass
        return {"date": today, "counts": {}}

    def _save(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        temporary.replace(self.path)


def _utc_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


__all__ = ["BudgetExhausted", "CallBudgeter"]
