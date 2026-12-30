"""Canonical all-market daily panel and shared derived factors.

Input is the raw market-wide table assembled by the unified fetcher.  This is
the only module that turns raw prices into adjusted prices and shared log
returns; market, industry and stock layers consume its output.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


REQUIRED_COLUMNS = ["ts_code", "trade_date", "close", "amount", "adj_factor"]
OPTIONAL_COLUMNS = [
    "open", "high", "low", "vol", "pre_close", "turnover_rate_f", "free_share",
    "circ_mv", "pe_ttm", "pb",
]
RETURN_WINDOWS = (1, 3, 5, 10, 20, 60)


def _group_shift(frame: pd.DataFrame, column: str, periods: int) -> pd.Series:
    return frame.groupby("ts_code", sort=False)[column].shift(periods)


def _rolling(grouped, column: str, window: int, minimum: int, how: str) -> pd.Series:
    fn = how

    def apply(s):
        rolling = s.rolling(window=window, min_periods=minimum)
        return getattr(rolling, fn)()

    return grouped[column].transform(apply)


def empty_panel() -> pd.DataFrame:
    return pd.DataFrame()


def build_daily_panel(raw: pd.DataFrame) -> pd.DataFrame:
    """Return sorted canonical daily rows with shared derived factors.

    No missing value is filled.  A suspended day produces missing returns and
    an explicit ``is_suspended`` flag; it is never silently turned into 0.
    ``ffmc`` is converted to亿元:
        close(元) × free_share(万股) / 10000
    ``amount`` remains in the source unit (千元) in this prototype and is
    explicitly documented so downstream ratios do not mix units.
    """
    missing = [c for c in REQUIRED_COLUMNS if c not in raw.columns]
    if missing:
        raise ValueError(f"raw daily panel missing columns: {missing}")
    df = raw.copy()
    for col in OPTIONAL_COLUMNS:
        if col not in df.columns:
            df[col] = np.nan
    df["ts_code"] = df["ts_code"].astype(str)
    df["trade_date"] = df["trade_date"].astype(str)
    numeric = [
        "open", "high", "low", "close", "pre_close", "vol", "amount", "adj_factor",
        "turnover_rate_f", "free_share", "circ_mv", "pe_ttm", "pb",
    ]
    for col in numeric:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.drop_duplicates(["ts_code", "trade_date"], keep="last")
    df = df.sort_values(["ts_code", "trade_date"], kind="mergesort").reset_index(drop=True)

    close = df["close"].where(df["close"] > 0)
    adj = df["adj_factor"].where(df["adj_factor"] > 0)
    for col in ("open", "high", "low", "close"):
        df[f"adj_{col}"] = df[col] * adj
    df["adj_close"] = df["adj_close"].where(df["adj_close"] > 0)
    df["is_suspended"] = ~(df["close"].notna() & (df["amount"] > 0))
    df["ffmc"] = (df["close"] * df["free_share"] / 10000.0).where(
        (df["close"] > 0) & (df["free_share"] > 0)
    )
    df["log_adj_close"] = np.log(df["adj_close"].where(df["adj_close"] > 0))

    grouped = df.groupby("ts_code", sort=False)
    for window in RETURN_WINDOWS:
        previous = grouped["adj_close"].shift(window)
        with np.errstate(divide="ignore", invalid="ignore"):
            ret = np.log(df["adj_close"] / previous)
        # A return spanning an explicit suspension row is not a valid traded
        # window.  Tushare normally omits suspended rows entirely; this guard
        # also protects panels that explicitly keep zero-turnover suspension.
        invalid = grouped["is_suspended"].transform(
            lambda s: s.astype(float).rolling(window + 1, min_periods=1).sum()
        )
        suffix = "1d" if window == 1 else str(window)
        df[f"ret_{suffix}"] = ret.where((df["adj_close"] > 0) & (previous > 0) & (invalid == 0))

    # Rebuild the grouping after adding return columns: pandas GroupBy keeps
    # the column selection from its construction time.
    grouped = df.groupby("ts_code", sort=False)
    df["adv_med_20"] = _rolling(grouped, "amount", 20, 15, "median")
    df["turnover_5"] = _rolling(grouped, "turnover_rate_f", 5, 4, "mean")
    df["rv_20"] = _rolling(grouped, "ret_1d", 20, 15, "std")
    rolling_max = _rolling(grouped, "log_adj_close", 20, 15, "max")
    df["dd_20"] = (rolling_max - df["log_adj_close"]).clip(lower=0)
    df["_abs_ret_1d"] = df["ret_1d"].abs()
    grouped = df.groupby("ts_code", sort=False)
    for window in (10, 20):
        path = _rolling(grouped, "_abs_ret_1d", window, window - 2, "sum")
        df[f"er_{window}"] = (df[f"ret_{window}"] / (path + 1e-12)).where(path > 0)
    df.drop(columns=["_abs_ret_1d"], inplace=True)

    # E2's upper-shadow ratio is shared by the stock risk layer and UI detail.
    high, low = df["adj_high"], df["adj_low"]
    top = np.maximum(df["adj_open"], df["adj_close"])
    with np.errstate(divide="ignore", invalid="ignore"):
        us = np.log(high / top) / np.log(high / low)
    df["us_ratio"] = us.where((high > low) & (high > 0) & (top > 0)).clip(0, 1)
    return df.reset_index(drop=True)


def panel_from_theme_snapshot(snapshot: dict) -> pd.DataFrame:
    """Adapt the existing theme-radar marketDays arrays to the canonical input.

    This adapter is for local validation and migration comparison.  The real
    unified fetcher should write the same input columns directly, including
    OHLC, volume, turnover and valuation fields when available.
    """
    blocks = []
    for day in sorted(snapshot.get("marketDays") or {}):
        block = snapshot["marketDays"][day]
        if not block.get("codes"):
            continue
        frame = pd.DataFrame({
            "ts_code": block["codes"],
            "trade_date": day,
            "close": block.get("close"),
            "amount": block.get("amount"),
            "adj_factor": block.get("adj_factor"),
            "free_share": block.get("free_share"),
        })
        if block.get("pre_close") is not None:
            frame["pre_close"] = block["pre_close"]
        blocks.append(frame)
    if not blocks:
        return empty_panel()
    return pd.concat(blocks, ignore_index=True)


def panel_from_unified_snapshot(snapshot: dict) -> pd.DataFrame:
    """Adapt the columnar marketDays output of fetch_core_market."""
    fields = ["open", "high", "low", "close", "pre_close", "vol", "amount", "adj_factor",
              "turnover_rate_f", "free_share", "circ_mv", "pe_ttm", "pb", "moneyflow_net_large"]
    blocks = []
    for day in sorted(snapshot.get("marketDays") or {}):
        block = snapshot["marketDays"][day]
        if block is None or not block.get("codes"):
            continue
        frame = pd.DataFrame({"ts_code": block["codes"], "trade_date": day})
        for name in fields:
            if name in block:
                frame[name] = block[name]
        blocks.append(frame)
    if not blocks:
        return empty_panel()
    return pd.concat(blocks, ignore_index=True)
