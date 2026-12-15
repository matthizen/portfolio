"""Performance report: beyond the headline return."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .sim import BacktestResult
from .spec import notional_usd

PERIODS_PER_YEAR = 260  # FX trading days


def daily_returns(equity: pd.Series) -> pd.Series:
    d = equity.resample("1D").last().dropna()
    return d.pct_change().dropna()


def drawdown_stats(equity: pd.Series) -> dict:
    peak = equity.cummax()
    dd = equity / peak - 1
    max_dd = float(-dd.min()) if len(dd) else 0.0
    # longest underwater spell and recovery time after the max drawdown
    under = dd < 0
    longest, cur_start = pd.Timedelta(0), None
    for t, u in under.items():
        if u and cur_start is None:
            cur_start = t
        elif not u and cur_start is not None:
            longest = max(longest, t - cur_start)
            cur_start = None
    still_under = cur_start is not None
    if still_under:
        longest = max(longest, equity.index[-1] - cur_start)
    recovery = None
    if max_dd > 0:
        trough = dd.idxmin()
        after = equity[trough:]
        rec = after[after >= peak[trough]]
        recovery = str(rec.index[0] - trough) if len(rec) else "not recovered"
    return {"max_drawdown": round(max_dd, 4),
            "longest_underwater_days": round(longest.total_seconds() / 86400, 1),
            "underwater_at_end": still_under,
            "max_dd_trough": str(dd.idxmin()) if len(dd) else None,
            "recovery_from_max_dd": recovery}


def sharpe(r: pd.Series) -> float:
    if len(r) < 2 or r.std() == 0:
        return 0.0
    return float(r.mean() / r.std() * math.sqrt(PERIODS_PER_YEAR))


def losing_streak(pnls: list[float]) -> int:
    best = cur = 0
    for p in pnls:
        cur = cur + 1 if p < 0 else 0
        best = max(best, cur)
    return best


def regime_labels(res: BacktestResult, tr) -> tuple[str, str]:
    ind = res.indicators[tr.instrument]
    row = ind.loc[ind["time"] == tr.signal_bar].iloc[0]
    i = row.name
    hist = ind["atr"].iloc[max(0, i - 2000):i + 1] / ind["mid_c"].iloc[max(0, i - 2000):i + 1]
    pct = float((hist <= hist.iloc[-1]).mean())
    vol = "high_vol" if pct > 0.7 else "low_vol" if pct < 0.3 else "mid_vol"
    strength = abs(row["ema_fast"] - row["ema_slow"]) / row["atr"]
    trend = "strong_trend" if strength > 3 else "weak_trend"
    return vol, trend


def report(res: BacktestResult) -> dict:
    eq = res.equity
    closed = res.closed()
    pnls = [t.net_usd for t in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    r = daily_returns(eq)
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9) if len(eq) else 1e-9
    final = float(eq.iloc[-1]) if len(eq) else res.initial_equity
    net_ret = final / res.initial_equity - 1

    # exposure and turnover
    in_mkt = pd.Series(False, index=eq.index)
    turnover = 0.0
    for t in closed:
        in_mkt[(eq.index > t.entry_time) & (eq.index <= t.exit_time + pd.Timedelta(hours=1))] = True
        turnover += notional_usd(t.instrument, t.units, t.entry_price) * 2
    avg_eq = float(eq.mean()) if len(eq) else res.initial_equity

    by_year = {}
    for y, g in eq.groupby(eq.index.year):
        prev = eq[eq.index < g.index[0]]
        base = float(prev.iloc[-1]) if len(prev) else res.initial_equity
        by_year[str(y)] = round(float(g.iloc[-1]) / base - 1, 4)

    regimes: dict[str, dict] = {}
    for t in closed:
        for lab in regime_labels(res, t):
            g = regimes.setdefault(lab, {"trades": 0, "net_usd": 0.0, "wins": 0, "sum_r": 0.0})
            g["trades"] += 1
            g["net_usd"] += t.net_usd
            g["wins"] += t.net_usd > 0
            g["sum_r"] += t.r_multiple
    for g in regimes.values():
        g["win_rate"] = round(g["wins"] / g["trades"], 3)
        g["avg_r"] = round(g.pop("sum_r") / g["trades"], 3)
        g["net_usd"] = round(g["net_usd"], 2)

    costs = sum(t.commission_usd + t.financing_usd for t in closed)
    spread_slip = sum(abs(t.entry_price - t.expected_entry) * t.units for t in closed)
    exits = pd.Series([t.exit_reason for t in closed]).value_counts().to_dict() if closed else {}
    not_filled = [t for t in res.trades if t.status in ("rejected", "cancelled")]

    return {
        "spec_version": res.spec_version,
        "spec_hash": res.spec_hash[:16],
        "period": [str(eq.index[0]) if len(eq) else None, str(eq.index[-1]) if len(eq) else None],
        "net_return": round(net_ret, 4),
        "cagr": round((1 + net_ret) ** (1 / years) - 1, 4) if net_ret > -1 else -1.0,
        "sharpe_daily_ann": round(sharpe(r), 3),
        **drawdown_stats(eq),
        "trades": len(closed),
        "signals_not_filled": len(not_filled),
        "partial_fills": sum("partial" in t.note for t in closed),
        "win_rate": round(len(wins) / len(closed), 3) if closed else 0.0,
        "avg_win_usd": round(float(np.mean(wins)), 2) if wins else 0.0,
        "avg_loss_usd": round(float(np.mean(losses)), 2) if losses else 0.0,
        "avg_r": round(float(np.mean([t.r_multiple for t in closed])), 3) if closed else 0.0,
        "profit_factor": round(sum(wins) / -sum(losses), 3) if losses and sum(losses) < 0 else float("inf") if wins else 0.0,
        "largest_losses_usd": sorted(round(p, 2) for p in losses)[:5],
        "max_losing_streak": losing_streak(pnls),
        "exit_reasons": exits,
        "commission_and_financing_usd": round(costs, 2),
        "entry_vs_expected_cost_usd_approx": round(spread_slip, 2),
        "exposure_fraction": round(float(in_mkt.mean()), 4) if len(in_mkt) else 0.0,
        "turnover_x_equity_per_year": round(turnover / avg_eq / years, 2),
        "return_by_year": by_year,
        "by_regime": regimes,
        "halted_at": res.halted_at,
        "risk_blocks": sum(1 for e in res.events if e.get("event") == "signal_blocked_by_risk"),
    }
