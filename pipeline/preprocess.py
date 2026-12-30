"""Reusable preprocessing primitives for the shared factor base.

Every helper is vectorised or explicitly grouped.  Callers must pass only data
visible at the target date; these helpers never backfill or use future rows.
Missing values remain missing unless a documented event flag is separate.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def log_return(prices, window: int = 1):
    """Log return over ``window`` observations: ln(P_t / P_{t-window})."""
    if window < 1:
        raise ValueError("window must be >= 1")
    s = pd.DataFrame(prices) if isinstance(prices, pd.DataFrame) else pd.Series(prices)
    s = s.astype(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.log(s / s.shift(window))
    return out.where((s > 0) & (s.shift(window) > 0))


def trailing_log_return(prices, window: int = 1):
    """Alias with explicit name for multi-horizon factor construction."""
    return log_return(prices, window)


def mad_winsorize(values, k: float = 3.0, min_count: int = 10):
    """Cross-sectional MAD winsorisation; flags should not use this helper.

    If MAD is zero, a positive standard deviation is used as the fallback
    scale.  Constant or insufficient samples are returned unchanged.
    """
    if k <= 0:
        raise ValueError("k must be positive")
    s = pd.Series(values, dtype=float) if not isinstance(values, pd.Series) else values.astype(float)
    x = s.dropna()
    if len(x) < min_count:
        return s.copy()
    med = float(np.median(x))
    mad = float(np.median(np.abs(x - med)))
    scale = 1.4826 * mad
    if scale == 0:
        scale = float(np.std(x, ddof=1))
    if not np.isfinite(scale) or scale <= 0:
        return s.copy()
    return s.clip(med - k * scale, med + k * scale)


def percentile_rank(values, higher_is_better: bool = True, min_count: int = 1):
    """0-100 midrank percentile, preserving missing values."""
    s = pd.Series(values, dtype=float) if not isinstance(values, pd.Series) else values.astype(float)
    if s.notna().sum() < min_count:
        return pd.Series(np.nan, index=s.index, name=s.name)
    count = int(s.notna().sum())
    # Centered midrank percentile: (midrank - 0.5) / n.  This is bounded
    # strictly between 0 and 100 and matches the V0.2.1 stock implementation.
    p = (s.rank(method="average") - 0.5) / count * 100.0
    return p if higher_is_better else 100.0 - p


def group_percentile(frame: pd.DataFrame, value_col: str, group_cols: list[str],
                     higher_is_better: bool = True, min_count: int = 1,
                     output_col: str | None = None) -> pd.Series:
    """Date/industry/period conditional percentile with explicit missingness."""
    if not group_cols:
        raise ValueError("group_cols must not be empty")
    out = frame.groupby(group_cols, dropna=False)[value_col].transform(
        lambda s: percentile_rank(s, higher_is_better=higher_is_better, min_count=min_count)
    )
    out.name = output_col or f"{value_col}_pct"
    return out


def rolling_percentile_rank(values, window: int, min_periods: int = 20,
                            higher_is_better: bool = True):
    """Percentile of each observation within its own trailing window.

    Uses pandas' rolling rank (average ties) so large panels stay practical.
    The current observation is included; no future observation is used.
    """
    if window < 2 or min_periods < 2:
        raise ValueError("window and min_periods must be >= 2")
    s = pd.Series(values, dtype=float) if not isinstance(values, pd.Series) else values.astype(float)
    def last_midrank(window_values):
        x = window_values[np.isfinite(window_values)]
        if len(x) == 0 or not np.isfinite(window_values[-1]):
            return np.nan
        cur = window_values[-1]
        less = int(np.sum(x < cur))
        equal = int(np.sum(x == cur))
        avg_rank = less + (equal + 1) / 2.0
        return (avg_rank - 0.5) / len(x) * 100.0

    out = s.rolling(window=window, min_periods=min_periods).apply(last_midrank, raw=True)
    return out if higher_is_better else 100.0 - out


def zscore(values, min_count: int = 3):
    """Sample-standard-deviation z-score, preserving missing values."""
    s = pd.Series(values, dtype=float) if not isinstance(values, pd.Series) else values.astype(float)
    x = s.dropna()
    if len(x) < min_count:
        return pd.Series(np.nan, index=s.index, name=s.name)
    std = float(np.std(x, ddof=1))
    if std <= 1e-15:
        return pd.Series(np.nan, index=s.index, name=s.name)
    return (s - float(np.mean(x))) / std


def group_zscore(frame: pd.DataFrame, value_col: str, group_cols: list[str],
                 min_count: int = 3, output_col: str | None = None) -> pd.Series:
    """Z-score by date/industry; constant or too-small groups return NaN."""
    if not group_cols:
        raise ValueError("group_cols must not be empty")
    out = frame.groupby(group_cols, dropna=False)[value_col].transform(
        lambda s: zscore(s, min_count=min_count)
    )
    out.name = output_col or f"{value_col}_z"
    return out


def neutralize_by_group(values, groups, controls: pd.DataFrame | None = None,
                        min_count: int = 3) -> pd.Series:
    """Within-group demean or OLS residual for selected control variables.

    ``controls`` must be aligned to the same index as ``values``.  Groups with
    too few complete rows return NaN rather than a fabricated zero residual.
    This helper is only applied to factors whose definition calls for
    neutralisation (for example cross-industry financial factors).
    """
    s = pd.Series(values, dtype=float) if not isinstance(values, pd.Series) else values.astype(float)
    g = pd.Series(groups, index=s.index)
    if controls is None:
        X_controls = pd.DataFrame(index=s.index)
    else:
        X_controls = controls.copy()
        if X_controls.index.equals(s.index) is False:
            X_controls = X_controls.reindex(s.index)
    out = pd.Series(np.nan, index=s.index, dtype=float, name=s.name)
    if s.notna().sum() == 0:
        return out
    for key, idx in g.groupby(g, dropna=False).groups.items():
        yi = s.loc[idx]
        Xi = X_controls.loc[idx] if len(X_controls.columns) else X_controls.loc[idx]
        frame = pd.DataFrame({"y": yi})
        if len(Xi.columns):
            for col in Xi.columns:
                frame[col] = Xi[col]
        complete = frame.dropna()
        needed = len(Xi.columns) + 2 if len(Xi.columns) else min_count
        if len(complete) < max(min_count, needed):
            continue
        y = complete["y"].to_numpy(dtype=float)
        if len(Xi.columns):
            X = np.column_stack([np.ones(len(complete)), complete[list(Xi.columns)].to_numpy(dtype=float)])
        else:
            X = np.ones((len(complete), 1))
        beta, *_ = np.linalg.lstsq(X, y, rcond=None)
        resid = y - X @ beta
        out.loc[complete.index] = resid
    return out
