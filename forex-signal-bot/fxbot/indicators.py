"""Causal indicators: the value at row i depends only on rows <= i."""
from __future__ import annotations

import pandas as pd


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=2.0 / (n + 1), adjust=False).mean()


def rsi(close: pd.Series, n: int) -> pd.Series:
    d = close.diff()
    gain = d.clip(lower=0).ewm(alpha=1.0 / n, adjust=False).mean()
    loss = (-d.clip(upper=0)).ewm(alpha=1.0 / n, adjust=False).mean()
    rs = gain / loss
    out = 100 - 100 / (1 + rs)
    out[loss == 0] = 100.0
    out.iloc[0] = float("nan")
    return out


def atr(high: pd.Series, low: pd.Series, close: pd.Series, n: int) -> pd.Series:
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    tr.iloc[0] = high.iloc[0] - low.iloc[0]
    return tr.ewm(alpha=1.0 / n, adjust=False).mean()
