"""Backtest-overfitting diagnostics.

* Probability of Backtest Overfitting via CSCV — Bailey, Borwein, López de Prado
  & Zhu, "The Probability of Backtest Overfitting".
* Deflated Sharpe Ratio — Bailey & López de Prado (2014), adjusting for the
  number of trials recorded in the trial registry.
"""
from __future__ import annotations

import itertools
import math
from statistics import NormalDist

import numpy as np

N = NormalDist()
EULER_GAMMA = 0.5772156649


def pbo_cscv(returns: np.ndarray, n_splits: int = 10) -> dict:
    """returns: T x N matrix of per-period returns for N configurations."""
    T, n_cfg = returns.shape
    if n_cfg < 2:
        raise ValueError("PBO needs at least two configurations")
    n_splits -= n_splits % 2
    blocks = np.array_split(np.arange(T), n_splits)
    logits = []
    for is_idx in itertools.combinations(range(n_splits), n_splits // 2):
        is_rows = np.concatenate([blocks[i] for i in is_idx])
        oos_rows = np.concatenate([blocks[i] for i in range(n_splits) if i not in is_idx])
        is_sr = _sr(returns[is_rows])
        oos_sr = _sr(returns[oos_rows])
        best = int(np.argmax(is_sr))
        rank = (oos_sr < oos_sr[best]).sum() + 0.5 * ((oos_sr == oos_sr[best]).sum() - 1) + 1
        w = rank / (n_cfg + 1)
        logits.append(math.log(w / (1 - w)))
    logits = np.array(logits)
    return {"pbo": float((logits <= 0).mean()), "combinations": len(logits),
            "median_logit": float(np.median(logits)), "configs": n_cfg}


def _sr(m: np.ndarray) -> np.ndarray:
    sd = m.std(axis=0, ddof=1)
    sd[sd == 0] = np.inf
    return m.mean(axis=0) / sd


def deflated_sharpe(returns: np.ndarray, n_trials: int, trial_sr_variance: float) -> dict:
    """returns: per-period returns of the selected strategy (non-annualised SR used)."""
    r = np.asarray(returns, dtype=float)
    T = len(r)
    if T < 10 or r.std(ddof=1) == 0:
        return {"dsr": 0.0, "sr": 0.0, "sr0": float("nan"), "n_trials": n_trials}
    sr = r.mean() / r.std(ddof=1)
    z = (r - r.mean()) / r.std(ddof=0)
    skew, kurt = float((z ** 3).mean()), float((z ** 4).mean())
    n = max(n_trials, 1)
    if n > 1:
        sr0 = math.sqrt(max(trial_sr_variance, 1e-12)) * (
            (1 - EULER_GAMMA) * N.inv_cdf(1 - 1 / n) + EULER_GAMMA * N.inv_cdf(1 - 1 / (n * math.e)))
    else:
        sr0 = 0.0
    denom = math.sqrt(max(1 - skew * sr + (kurt - 1) / 4 * sr ** 2, 1e-12))
    dsr = N.cdf((sr - sr0) * math.sqrt(T - 1) / denom)
    return {"dsr": round(dsr, 4), "sr": round(sr, 5), "sr0": round(sr0, 5),
            "n_trials": n, "skew": round(skew, 3), "kurtosis": round(kurt, 3), "periods": T}
