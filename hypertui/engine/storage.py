from __future__ import annotations

import re
from pathlib import Path

import pandas as pd

from .config import DEFAULT_DATA_DIR


def safe_coin(coin: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", coin)


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def universe_path(data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    return data_dir / "raw" / "universe_latest.csv"


def market_caps_path(data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    return data_dir / "raw" / "market_caps_latest.csv"


def candles_path(coin: str, interval: str, data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    return data_dir / "candles" / interval / f"{safe_coin(coin)}.csv"


def funding_path(coin: str, data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    return data_dir / "funding" / f"{safe_coin(coin)}.csv"


def save_universe(df: pd.DataFrame, data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    path = universe_path(data_dir)
    ensure_dir(path.parent)
    df.to_csv(path, index=False)
    return path


def load_universe(data_dir: Path = DEFAULT_DATA_DIR) -> pd.DataFrame:
    path = universe_path(data_dir)
    if not path.exists():
        return pd.DataFrame()
    return pd.read_csv(path)


def save_market_caps(df: pd.DataFrame, data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    path = market_caps_path(data_dir)
    ensure_dir(path.parent)
    df.to_csv(path, index=False)
    return path


def load_market_caps(data_dir: Path = DEFAULT_DATA_DIR) -> pd.DataFrame:
    path = market_caps_path(data_dir)
    if not path.exists():
        return pd.DataFrame()
    return pd.read_csv(path)


def save_candles(coin: str, interval: str, df: pd.DataFrame, data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    path = candles_path(coin, interval, data_dir)
    ensure_dir(path.parent)
    existing = pd.read_csv(path) if path.exists() else pd.DataFrame()
    combined = _merge_time_series(existing, df)
    combined.to_csv(path, index=False)
    return path


def load_candles(coin: str, interval: str, data_dir: Path = DEFAULT_DATA_DIR) -> pd.DataFrame:
    path = candles_path(coin, interval, data_dir)
    if not path.exists():
        return pd.DataFrame()
    return _parse_time_columns(pd.read_csv(path))


def save_funding(coin: str, df: pd.DataFrame, data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    path = funding_path(coin, data_dir)
    ensure_dir(path.parent)
    existing = pd.read_csv(path) if path.exists() else pd.DataFrame()
    combined = _merge_time_series(existing, df)
    combined.to_csv(path, index=False)
    return path


def load_funding(coin: str, data_dir: Path = DEFAULT_DATA_DIR) -> pd.DataFrame:
    path = funding_path(coin, data_dir)
    if not path.exists():
        return pd.DataFrame(columns=["coin", "time", "funding_rate", "premium"])
    return _parse_time_columns(pd.read_csv(path))


def available_coins(interval: str, data_dir: Path = DEFAULT_DATA_DIR) -> list[str]:
    root = data_dir / "candles" / interval
    if not root.exists():
        return []
    coins: list[str] = []
    for path in sorted(root.glob("*.csv")):
        df = pd.read_csv(path, nrows=1)
        if "coin" in df.columns and not df.empty:
            coins.append(str(df.iloc[0]["coin"]))
        else:
            coins.append(path.stem)
    return coins


def _merge_time_series(existing: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    if existing.empty:
        return _parse_time_columns(new).sort_values("time")
    if new.empty:
        return _parse_time_columns(existing).sort_values("time")
    combined = pd.concat([existing, new], ignore_index=True)
    combined = _parse_time_columns(combined)
    combined = combined.drop_duplicates(subset=["time"], keep="last")
    return combined.sort_values("time")


def _parse_time_columns(df: pd.DataFrame) -> pd.DataFrame:
    result = df.copy()
    for column in ["time", "end_time"]:
        if column in result.columns:
            try:
                result[column] = pd.to_datetime(result[column], utc=True, format="mixed")
            except TypeError:
                result[column] = pd.to_datetime(result[column], utc=True)
    return result
