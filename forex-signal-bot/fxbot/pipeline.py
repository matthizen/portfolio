"""Pre-live stages. Each records pass/fail plus evidence in the gate.

Order: data → backtest_dev → stress → holdout → paper.
Stress runs on development data *before* the holdout is opened, so nothing
learned from the holdout can feed back into the rules.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from .data.model import data_hash
from .data.sources import load_csv
from .data.validate import is_evidence_grade, validate_bars
from .metrics import daily_returns, report
from .overfit import deflated_sharpe, pbo_cscv
from .registry import Gate, load_criteria, load_trials, log_trial
from .sim import run_backtest
from .spec import Spec


def ts(s: str) -> pd.Timestamp:
    return pd.Timestamp(s, tz="UTC")


def load_dataset(data_dir: str | Path, spec: Spec) -> dict[str, tuple[pd.DataFrame, dict]]:
    out = {}
    for inst in spec.instruments:
        p = Path(data_dir) / f"{inst}_H1.csv"
        if not p.exists():
            raise FileNotFoundError(f"{p} missing (run `fxbot fetch` or provide a bid/ask CSV)")
        out[inst] = load_csv(p)
    return out


def _check(metrics: dict, crit: dict) -> list[str]:
    fails = []
    if metrics["trades"] < crit.get("min_trades", 0):
        fails.append(f"trades {metrics['trades']} < {crit['min_trades']}")
    if metrics["net_return"] < crit.get("min_net_return", -1):
        fails.append(f"net return {metrics['net_return']:.2%} < {crit['min_net_return']:.2%}")
    if metrics["max_drawdown"] > crit.get("max_drawdown", 1):
        fails.append(f"max drawdown {metrics['max_drawdown']:.2%} > {crit['max_drawdown']:.2%}")
    if "min_profit_factor" in crit and metrics["profit_factor"] < crit["min_profit_factor"]:
        fails.append(f"profit factor {metrics['profit_factor']} < {crit['min_profit_factor']}")
    if "max_losing_streak" in crit and metrics["max_losing_streak"] > crit["max_losing_streak"]:
        fails.append(f"losing streak {metrics['max_losing_streak']} > {crit['max_losing_streak']}")
    if crit.get("must_not_halt") and metrics["halted_at"]:
        fails.append(f"drawdown kill switch fired at {metrics['halted_at']}")
    return fails


def _bt(dataset, spec, start, end, equity):
    data = {k: df[df["time"] < end] for k, (df, _) in dataset.items()}
    res = run_backtest(data, spec, equity, start=start, end=end)
    m = report(res)
    m["sr_daily"] = float(daily_returns(res.equity).pipe(
        lambda r: r.mean() / r.std() if len(r) > 1 and r.std() > 0 else 0.0))
    return res, m


# ---------------------------------------------------------------- stage 1
def stage_data(gate: Gate, dataset) -> dict:
    crit = load_criteria()
    per = crit["periods"]
    out, ok = {}, True
    for inst, (df, meta) in dataset.items():
        rep = validate_bars(df, inst, meta, max_missing_fraction=crit["data"]["max_missing_fraction"])
        grade_ok, why = is_evidence_grade(meta)
        if meta.get("source") not in crit["data"]["allowed_sources"]:
            grade_ok, why = False, f"source {meta.get('source')} not in allowed_sources"
        cover = df["time"].iloc[0] <= ts(per["dev_start"]) - pd.Timedelta(days=60) and \
            df["time"].iloc[-1] >= ts(per["holdout_end"]) - pd.Timedelta(days=7)
        inst_ok = rep.ok and grade_ok and cover
        ok &= inst_ok
        out[inst] = {"validation": rep.to_dict(), "evidence_grade": why, "covers_periods": bool(cover),
                     "data_hash": data_hash(df), "passed": inst_ok}
    gate.record("data", ok, out)
    return {"passed": ok, **out}


# ---------------------------------------------------------------- stage 2
def stage_backtest_dev(gate: Gate, dataset) -> dict:
    if not gate.passed("data"):
        raise RuntimeError("data stage has not passed")
    crit = load_criteria()
    per = crit["periods"]
    start, end = ts(per["dev_start"]), ts(per["dev_end"]) + pd.Timedelta(days=1)
    res, m = _bt(dataset, gate.spec, start, end, crit["initial_equity_usd"])
    fails = _check(m, crit["backtest_dev"])
    tid = log_trial("backtest_dev", gate.spec, list(dataset), [str(start), str(end)],
                    {k: data_hash(v[0]) for k, v in dataset.items()}, m)
    gate.record("backtest_dev", not fails, {"trial_id": tid, "metrics": m, "failures": fails})
    return {"passed": not fails, "failures": fails, "metrics": m, "trial_id": tid}


# ---------------------------------------------------------------- stage 3
def neighbours(spec: Spec, frac: float) -> list[tuple[str, Spec]]:
    p = spec.strategy
    out = []
    for name in ("ema_fast", "ema_slow", "stop_atr", "target_atr", "max_hold_bars"):
        base = getattr(p, name)
        for s in (1 - frac, 1 + frac):
            v = type(base)(round(base * s)) if isinstance(base, int) else round(base * s, 4)
            out.append((f"{name}={v}", spec.with_strategy(**{name: v})))
    dist = 50 - p.rsi_long_trigger
    for s in (1 - frac, 1 + frac):
        d = round(dist * s, 2)
        out.append((f"rsi_triggers={50 - d}/{50 + d}",
                    spec.with_strategy(rsi_long_trigger=50 - d, rsi_short_trigger=50 + d)))
    return out


def stage_stress(gate: Gate, dataset, progress=print) -> dict:
    if not gate.passed("backtest_dev"):
        raise RuntimeError("backtest_dev stage has not passed")
    crit = load_criteria()
    sc, per = crit["stress"], crit["periods"]
    start, end = ts(per["dev_start"]), ts(per["dev_end"]) + pd.Timedelta(days=1)
    eq0 = crit["initial_equity_usd"]
    hashes = {k: data_hash(v[0]) for k, v in dataset.items()}
    fails, ev = [], {}

    base_res, base_m = _bt(dataset, gate.spec, start, end, eq0)
    # cost sensitivity
    cost_curve = {}
    for mult in (0.0, 1.0, sc["cost_multiplier"], 3.0):
        s2 = gate.spec.with_costs(gate.spec.costs.scaled(mult))
        _, m = _bt(dataset, s2, start, end, eq0)
        log_trial("stress_cost", s2, list(dataset), [str(start), str(end)], hashes, m, mult)
        cost_curve[str(mult)] = m["net_return"]
        progress(f"  cost x{mult}: net return {m['net_return']:.2%}")
    ev["net_return_by_cost_multiplier"] = cost_curve
    if cost_curve[str(sc["cost_multiplier"])] < sc["min_net_return_at_stress_cost"]:
        fails.append(f"net return at {sc['cost_multiplier']}x costs is {cost_curve[str(sc['cost_multiplier'])]:.2%}")

    # parameter neighbourhood + PBO
    rets = {"base": daily_returns(base_res.equity)}
    neigh = {}
    for label, s2 in neighbours(gate.spec, sc["param_perturbation"]):
        res, m = _bt(dataset, s2, start, end, eq0)
        log_trial("stress_param", s2, list(dataset), [str(start), str(end)], hashes, m, note=label)
        neigh[label] = m["net_return"]
        rets[label] = daily_returns(res.equity)
        progress(f"  {label}: net return {m['net_return']:.2%}")
    frac_ok = float(np.mean([v > 0 for v in neigh.values()]))
    ev["neighbours"] = neigh
    ev["fraction_neighbours_profitable"] = frac_ok
    if frac_ok < sc["min_fraction_neighbors_profitable"]:
        fails.append(f"only {frac_ok:.0%} of perturbed configs profitable")
    mat = pd.DataFrame(rets).fillna(0.0).to_numpy()
    pbo = pbo_cscv(mat, n_splits=10)
    ev["pbo"] = pbo
    if pbo["pbo"] > sc["max_pbo"]:
        fails.append(f"PBO {pbo['pbo']:.2f} > {sc['max_pbo']}")

    # deflated Sharpe using every trial ever recorded
    trials = load_trials()
    srs = [t["metrics"].get("sr_daily") for t in trials if t["metrics"].get("sr_daily") is not None]
    dsr = deflated_sharpe(rets["base"].to_numpy(), len(trials), float(np.var(srs)) if len(srs) > 1 else 0.0)
    ev["deflated_sharpe"] = dsr
    if dsr["dsr"] < sc["min_dsr"]:
        fails.append(f"deflated Sharpe {dsr['dsr']:.2f} < {sc['min_dsr']} after {dsr['n_trials']} trials")

    # difficult periods
    worst = min(base_m["return_by_year"].values()) if base_m["return_by_year"] else 0.0
    ev["worst_year_return"] = worst
    ev["by_regime"] = base_m["by_regime"]
    if worst < sc["min_worst_year_return"]:
        fails.append(f"worst calendar year {worst:.2%} < {sc['min_worst_year_return']:.2%}")

    gate.record("stress", not fails, {**ev, "failures": fails})
    return {"passed": not fails, "failures": fails, **ev}


# ---------------------------------------------------------------- stage 4
def stage_holdout(gate: Gate, dataset) -> dict:
    if not gate.passed("stress"):
        raise RuntimeError("stress stage must pass before the holdout is opened")
    crit = load_criteria()
    per = crit["periods"]
    start, end = ts(per["holdout_start"]), ts(per["holdout_end"]) + pd.Timedelta(days=1)
    fails = []
    prior = [t for t in load_trials() if t["kind"] == "holdout" and t["spec_hash"] != gate.spec.hash()
             and pd.Timestamp(t["period"][0]) < end and pd.Timestamp(t["period"][1]) > start]
    if prior:
        fails.append(f"holdout period already viewed by {len(prior)} earlier rule version(s) "
                     "— it is no longer unseen; choose a new holdout period with fresh data")
    n = gate.note_holdout_evaluation()
    if n > 1:
        fails.append(f"holdout evaluated {n} times for this spec: contaminated")
    res, m = _bt(dataset, gate.spec, start, end, crit["initial_equity_usd"])
    fails += _check(m, crit["holdout"])
    tid = log_trial("holdout", gate.spec, list(dataset), [str(start), str(end)],
                    {k: data_hash(v[0]) for k, v in dataset.items()}, m)
    gate.record("holdout", not fails, {"trial_id": tid, "metrics": m, "failures": fails, "evaluation": n})
    return {"passed": not fails, "failures": fails, "metrics": m}


# ---------------------------------------------------------------- stage 5
def stage_paper(gate: Gate, store) -> dict:
    """Judge the paper-trading record against criteria fixed before it started."""
    for s in ("data", "backtest_dev", "stress", "holdout"):
        if not gate.passed(s):
            raise RuntimeError(f"stage '{s}' has not passed")
    crit = load_criteria()["paper"]
    sigs = store.signals("paper")
    closed = store.trades("paper", "closed")
    fails, ev = [], {"signals": len(sigs), "closed_trades": len(closed)}
    if len(sigs) < crit["min_signals"]:
        fails.append(f"{len(sigs)} paper signals < {crit['min_signals']}")
    days = 0.0
    if sigs:
        days = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sigs[0]["alerted_at"])).total_seconds() / 86400
    ev["days"] = round(days, 1)
    if days < crit["min_days"]:
        fails.append(f"paper period {days:.1f} days < {crit['min_days']}")
    eq0 = load_criteria()["initial_equity_usd"]
    pnl = sorted((t["state"]["market"]["exit_time"], t["state"]["market_net_usd"]) for t in closed)
    curve = eq0 + np.cumsum([p for _, p in pnl]) if pnl else np.array([eq0])
    peak = np.maximum.accumulate(np.concatenate([[eq0], curve]))
    dd = float((1 - np.concatenate([[eq0], curve]) / peak).max())
    ev.update(max_drawdown=round(dd, 4), net_usd=round(float(curve[-1] - eq0), 2))
    if dd > crit["max_drawdown"]:
        fails.append(f"paper drawdown {dd:.2%} > {crit['max_drawdown']:.2%}")
    slips = [abs(t["state"]["entry_slippage_pips"]) for t in closed if "entry_slippage_pips" in t["state"]]
    gaps = [abs(t["state"]["market_r"] - t["state"]["sim_r"]) for t in closed]
    ev["mean_abs_entry_slippage_pips"] = round(float(np.mean(slips)), 3) if slips else None
    ev["mean_abs_r_gap"] = round(float(np.mean(gaps)), 3) if gaps else None
    if slips and ev["mean_abs_entry_slippage_pips"] > crit["max_mean_abs_entry_slippage_pips"]:
        fails.append(f"mean entry slippage {ev['mean_abs_entry_slippage_pips']} pips too large")
    if gaps and ev["mean_abs_r_gap"] > crit["max_mean_abs_r_gap"]:
        fails.append(f"simulated vs observed R differ by {ev['mean_abs_r_gap']} on average")
    if not closed:
        fails.append("no closed paper trades to compare with simulation")
    mism = [not s["feed_consistent"] for s in sigs]
    ev["feed_mismatch_fraction"] = round(float(np.mean(mism)), 3) if mism else 0.0
    if mism and ev["feed_mismatch_fraction"] > crit["max_feed_mismatch_fraction"]:
        fails.append(f"feed mismatch {ev['feed_mismatch_fraction']:.1%} of signals")
    kills = [k for k in store.kill_events() if k.get("mode") == "paper"]
    ev["kill_events"] = len(kills)
    if len(kills) > crit["max_kill_events"]:
        fails.append(f"{len(kills)} kill-switch events during paper trading")
    gate.record("paper", not fails, {**ev, "failures": fails})
    return {"passed": not fails, "failures": fails, **ev}
