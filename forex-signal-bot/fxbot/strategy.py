"""Signal rules from STRATEGY.md §3–§4 and §7 (time/liquidity filters).

`evaluate()` returns a Decision for one bar with every condition and its
value, so each signal (and each "no signal") can be explained.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from .data.model import add_mid
from .data.validate import in_weekend_window
from .indicators import atr, ema, rsi
from .spec import Spec, pip_size


@dataclass
class Condition:
    name: str
    passed: bool
    detail: str


@dataclass
class Decision:
    instrument: str
    bar_time: pd.Timestamp          # open time of the decision bar
    decision_time: pd.Timestamp     # bar close: earliest moment the bar is known
    direction: str | None           # "LONG", "SHORT" or None
    conditions: list[Condition] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    atr: float = float("nan")
    mid_close: float = float("nan")
    spread_pips: float = float("nan")

    @property
    def is_signal(self) -> bool:
        return self.direction is not None and not self.blockers

    def explain(self) -> str:
        lines = [f"{c.name}: {'PASS' if c.passed else 'fail'} ({c.detail})" for c in self.conditions]
        lines += [f"BLOCKED: {b}" for b in self.blockers]
        return "\n".join(lines)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["bar_time"] = str(self.bar_time)
        d["decision_time"] = str(self.decision_time)
        return d


def compute_indicators(df: pd.DataFrame, spec: Spec) -> pd.DataFrame:
    p = spec.strategy
    out = add_mid(df).reset_index(drop=True)
    out["ema_fast"] = ema(out["mid_c"], p.ema_fast)
    out["ema_slow"] = ema(out["mid_c"], p.ema_slow)
    out["rsi"] = rsi(out["mid_c"], p.rsi_len)
    out["atr"] = atr(out["mid_h"], out["mid_l"], out["mid_c"], p.atr_len)
    gap = out["time"].diff() > pd.Timedelta(hours=1)
    gap.iloc[0] = True
    # bars since the most recent gap (0 = first bar after a gap)
    grp = gap.cumsum()
    out["bars_since_gap"] = out.groupby(grp).cumcount()
    out["contiguous"] = ~gap
    return out


def time_blockers(decision_time: pd.Timestamp, spec: Spec) -> list[str]:
    f = spec.filters
    out = []
    if in_weekend_window(decision_time - pd.Timedelta(minutes=1)):
        out.append("market closed (weekend window)")
    if decision_time.hour in f.rollover_block_hours_utc:
        out.append(f"rollover window {decision_time:%H:%M} UTC (wide spreads)")
    if decision_time.dayofweek == 4 and decision_time.hour >= f.friday_entry_cutoff_hour_utc:
        out.append("Friday entry cutoff (flat before weekend)")
    return out


def spread_blockers(instrument: str, spread_price: float, atr_value: float, spec: Spec) -> list[str]:
    f = spec.filters
    pips = spread_price / pip_size(instrument)
    out = []
    cap = f.max_spread_pips[instrument]
    if pips > cap:
        out.append(f"spread {pips:.2f} pips > cap {cap}")
    if atr_value > 0 and spread_price > f.max_spread_atr_frac * atr_value:
        out.append(f"spread {pips:.2f} pips > {f.max_spread_atr_frac:.0%} of ATR")
    return out


def evaluate(rows: list[dict], i: int, instrument: str, spec: Spec,
             spread_price: float | None = None) -> Decision:
    """Decide at the close of row i using rows <= i only.

    `rows` is `compute_indicators(...).to_dict("records")`.
    `spread_price` overrides the bar-close spread (live mode uses the live quote).
    """
    p = spec.strategy
    row = rows[i]
    t = row["time"]
    dt = t + pd.Timedelta(hours=1)
    d = Decision(instrument=instrument, bar_time=t, decision_time=dt, direction=None,
                 atr=float(row["atr"]), mid_close=float(row["mid_c"]))

    if instrument not in spec.instruments:
        d.blockers.append(f"{instrument} not in the traded universe")
        return d
    if i < p.warmup_bars:
        d.blockers.append(f"warm-up: {i} bars < {p.warmup_bars}")
        return d
    prev = rows[i - 1]
    vals = [row["ema_fast"], row["ema_slow"], row["rsi"], prev["rsi"], row["atr"]]
    if any(not np.isfinite(v) for v in vals):
        d.blockers.append("indicator undefined")
        return d
    if not bool(row["contiguous"]):
        d.blockers.append("bar i-1 and i not contiguous")
    if int(row["bars_since_gap"]) < spec.filters.bars_after_gap_blocked:
        d.blockers.append(f"within {spec.filters.bars_after_gap_blocked} bars after a gap (session open)")

    ef, es, r0, r1, c = row["ema_fast"], row["ema_slow"], prev["rsi"], row["rsi"], row["mid_c"]
    long_c = [
        Condition("trend_up", ef > es, f"EMA{p.ema_fast}={ef:.5f} vs EMA{p.ema_slow}={es:.5f}"),
        Condition("close_above_slow", c > es, f"close={c:.5f} vs EMA{p.ema_slow}={es:.5f}"),
        Condition("rsi_cross_up", r0 < p.rsi_long_trigger <= r1,
                  f"RSI {r0:.2f} → {r1:.2f} across {p.rsi_long_trigger}"),
    ]
    short_c = [
        Condition("trend_down", ef < es, f"EMA{p.ema_fast}={ef:.5f} vs EMA{p.ema_slow}={es:.5f}"),
        Condition("close_below_slow", c < es, f"close={c:.5f} vs EMA{p.ema_slow}={es:.5f}"),
        Condition("rsi_cross_down", r0 > p.rsi_short_trigger >= r1,
                  f"RSI {r0:.2f} → {r1:.2f} across {p.rsi_short_trigger}"),
    ]
    if all(x.passed for x in long_c):
        d.direction, d.conditions = "LONG", long_c
    elif all(x.passed for x in short_c):
        d.direction, d.conditions = "SHORT", short_c
    else:
        d.conditions = long_c if ef >= es else short_c
        return d

    sp = float(row["ask_c"] - row["bid_c"]) if spread_price is None else spread_price
    d.spread_pips = sp / pip_size(instrument)
    d.blockers += time_blockers(dt, spec)
    d.blockers += spread_blockers(instrument, sp, float(row["atr"]), spec)
    return d


def levels(direction: str, entry: float, atr_value: float, spec: Spec) -> tuple[float, float]:
    s, k = spec.strategy.stop_atr * atr_value, spec.strategy.target_atr * atr_value
    if direction == "LONG":
        return entry - s, entry + k
    return entry + s, entry - k


def candidate_mask(ind: pd.DataFrame, spec: Spec) -> pd.Series:
    """Bars where an RSI trigger crossed; evaluate() can only signal on these.

    Used by the backtest to skip obviously-flat bars. Causal: uses rows i-1, i.
    """
    p = spec.strategy
    r0, r1 = ind["rsi"].shift(1), ind["rsi"]
    return ((r0 < p.rsi_long_trigger) & (r1 >= p.rsi_long_trigger)) | \
           ((r0 > p.rsi_short_trigger) & (r1 <= p.rsi_short_trigger))
