"""Event-driven backtest at H1 resolution with bid/ask fills (STRATEGY.md §5, §8).

Order of events for each timestamp t:
  1. at bar open: fill pending entries / pending market exits (gap-aware)
  2. within bar: stop and target checks (stop first if both touched)
  3. at bar close: financing, mark-to-market, risk state, then decisions.
     A decision at close of bar i can only fill at the open of bar i+1.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from .risk import BookState, OpenRisk, check_new_trade, size_units
from .spec import Spec, notional_usd, pip_size, quote_to_usd
from .strategy import candidate_mask, compute_indicators, evaluate, levels


@dataclass
class Trade:
    instrument: str
    direction: str
    signal_bar: pd.Timestamp
    decision_time: pd.Timestamp
    expected_entry: float
    requested_units: int
    units: int = 0
    entry_time: pd.Timestamp | None = None
    entry_price: float = float("nan")
    stop: float = float("nan")
    target: float = float("nan")
    risk_usd: float = 0.0
    atr: float = float("nan")
    bars_held: int = 0
    exit_time: pd.Timestamp | None = None
    exit_price: float = float("nan")
    exit_reason: str = ""
    gross_usd: float = 0.0
    commission_usd: float = 0.0
    financing_usd: float = 0.0
    status: str = "pending"  # pending, open, closed, rejected, cancelled
    note: str = ""
    pending_exit: str = ""

    @property
    def sign(self) -> int:
        return 1 if self.direction == "LONG" else -1

    @property
    def net_usd(self) -> float:
        return self.gross_usd - self.commission_usd - self.financing_usd

    @property
    def r_multiple(self) -> float:
        return self.net_usd / self.risk_usd if self.risk_usd else float("nan")

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(net_usd=self.net_usd, r_multiple=self.r_multiple)
        return {k: (str(v) if isinstance(v, pd.Timestamp) else v) for k, v in d.items()}


def slippage(instrument: str, units: int, price: float, spec: Spec) -> float:
    c = spec.costs
    n_m = notional_usd(instrument, units, price) / 1e6
    return (c.slippage_pips + c.slippage_pips_per_million * n_m) * pip_size(instrument)


def commission(instrument: str, units: int, price: float, spec: Spec) -> float:
    return notional_usd(instrument, units, price) / 1e6 * spec.costs.commission_per_million_usd


def check_exit(tr: Trade, bar: dict, spec: Spec, entry_bar: bool) -> tuple[float, str] | None:
    """Stop/target fill for one bar. Longs exit on bid, shorts on ask."""
    side = "bid" if tr.direction == "LONG" else "ask"
    o, h, l = bar[f"{side}_o"], bar[f"{side}_h"], bar[f"{side}_l"]
    slip = slippage(tr.instrument, tr.units, o, spec)
    if tr.direction == "LONG":
        if not entry_bar and o <= tr.stop:
            return o - slip, "stop_gap"
        if not entry_bar and o >= tr.target:
            return o, "target_gap"
        if l <= tr.stop:
            return tr.stop - slip, "stop"
        if h >= tr.target:
            return tr.target, "target"
    else:
        if not entry_bar and o >= tr.stop:
            return o + slip, "stop_gap"
        if not entry_bar and o <= tr.target:
            return o, "target_gap"
        if h >= tr.stop:
            return tr.stop + slip, "stop"
        if l <= tr.target:
            return tr.target, "target"
    return None


def market_exit_price(tr: Trade, bar: dict, spec: Spec) -> float:
    if tr.direction == "LONG":
        return bar["bid_o"] - slippage(tr.instrument, tr.units, bar["bid_o"], spec)
    return bar["ask_o"] + slippage(tr.instrument, tr.units, bar["ask_o"], spec)


def close_trade(tr: Trade, t: pd.Timestamp, price: float, reason: str, spec: Spec) -> None:
    tr.exit_time, tr.exit_price, tr.exit_reason, tr.status = t, price, reason, "closed"
    tr.gross_usd = tr.sign * (price - tr.entry_price) * tr.units * quote_to_usd(tr.instrument, price)
    tr.commission_usd += commission(tr.instrument, tr.units, price, spec)


def unrealized(tr: Trade, bar: dict) -> float:
    px = bar["bid_c"] if tr.direction == "LONG" else bar["ask_c"]
    return tr.sign * (px - tr.entry_price) * tr.units * quote_to_usd(tr.instrument, px) \
        - tr.commission_usd - tr.financing_usd


@dataclass
class BacktestResult:
    spec_version: str
    spec_hash: str
    trades: list[Trade]
    equity: pd.Series  # indexed by bar close time
    initial_equity: float
    halted_at: str | None
    events: list[dict] = field(default_factory=list)
    indicators: dict = field(default_factory=dict)

    def closed(self) -> list[Trade]:
        return [t for t in self.trades if t.status == "closed"]


def run_backtest(data: dict[str, pd.DataFrame], spec: Spec, initial_equity: float = 100_000.0,
                 start: pd.Timestamp | None = None, end: pd.Timestamp | None = None) -> BacktestResult:
    """`data` holds full history per instrument; trading is restricted to [start, end).

    History before `start` is used only for indicator warm-up (it precedes every
    decision, so it is not look-ahead).
    """
    rng = np.random.default_rng(spec.costs.seed)
    ind = {k: compute_indicators(v, spec) for k, v in data.items()}
    rows = {k: {t: i for i, t in enumerate(v["time"])} for k, v in ind.items()}
    recs = {k: v.to_dict("records") for k, v in ind.items()}
    cand = {k: candidate_mask(v, spec).to_numpy() for k, v in ind.items()}
    times = sorted(set().union(*[set(v["time"]) for v in ind.values()]))
    if start is not None:
        times = [t for t in times if t >= start]
    if end is not None:
        times = [t for t in times if t < end]

    cash = initial_equity
    book = BookState(initial_equity, initial_equity, initial_equity)
    trades: list[Trade] = []
    active: dict[str, Trade] = {}     # open or pending, per instrument
    last_bar: dict[str, dict] = {}
    eq_t, eq_v, events = [], [], []
    halted_at = None
    current_day = None

    for t in times:
        bars = {k: recs[k][rows[k][t]] for k in ind if t in rows[k]}

        # 1–2. opens and intrabar exits
        for k, bar in bars.items():
            tr = active.get(k)
            if tr is None:
                continue
            if tr.status == "pending":
                if t - tr.signal_bar != pd.Timedelta(hours=1):
                    tr.status, tr.note = "cancelled", "data gap before fill"
                    del active[k]
                    continue
                spread = bar["ask_o"] - bar["bid_o"]
                cap = spec.filters.max_spread_pips[k] * pip_size(k)
                if spread > cap:
                    tr.status, tr.note = "rejected", f"spread at fill {spread / pip_size(k):.2f} pips > cap"
                    del active[k]
                    continue
                if rng.random() < spec.costs.reject_prob:
                    tr.status, tr.note = "rejected", "random broker rejection (modelled)"
                    del active[k]
                    continue
                raw = bar["ask_o"] if tr.direction == "LONG" else bar["bid_o"]
                tr.units = min(tr.requested_units, spec.costs.max_units_per_fill)
                if tr.units < tr.requested_units:
                    tr.note = f"partial fill {tr.units}/{tr.requested_units}; remainder cancelled"
                tr.entry_price = raw + tr.sign * slippage(k, tr.units, raw, spec)
                tr.entry_time, tr.status = t, "open"
                tr.stop, tr.target = levels(tr.direction, tr.entry_price, tr.atr, spec)
                tr.risk_usd = abs(tr.entry_price - tr.stop) * tr.units * quote_to_usd(k, tr.entry_price)
                tr.commission_usd = commission(k, tr.units, tr.entry_price, spec)
                cash -= tr.commission_usd
                hit = check_exit(tr, bar, spec, entry_bar=True)
            elif tr.pending_exit:
                px = market_exit_price(tr, bar, spec)
                cash -= commission(k, tr.units, px, spec)
                close_trade(tr, t, px, tr.pending_exit, spec)
                cash += tr.gross_usd
                del active[k]
                continue
            else:
                hit = check_exit(tr, bar, spec, entry_bar=False)
            if hit:
                px, reason = hit
                cash -= commission(k, tr.units, px, spec)
                close_trade(tr, t, px, reason, spec)
                cash += tr.gross_usd
                del active[k]

        # 3. close: financing, marking, risk state
        for k, bar in bars.items():
            last_bar[k] = bar
            tr = active.get(k)
            if tr and tr.status == "open":
                tr.bars_held += 1
                if t.hour == 21:  # bar spanning the 17:00 New York rollover
                    nights = 3 if t.dayofweek == 2 else 1
                    fin = spec.costs.financing_pips_per_night * pip_size(k) * tr.units \
                        * quote_to_usd(k, bar["mid_c"]) * nights
                    tr.financing_usd += fin
                    cash -= fin
        equity = cash + sum(unrealized(tr, last_bar[k]) + tr.commission_usd + tr.financing_usd
                            for k, tr in active.items() if tr.status == "open")
        close_t = t + pd.Timedelta(hours=1)
        if current_day != close_t.date():
            current_day, book.day_start_equity = close_t.date(), equity
        book.equity, book.peak_equity = equity, max(book.peak_equity, equity)
        eq_t.append(close_t)
        eq_v.append(equity)
        if not book.halted and 1 - equity / book.peak_equity >= spec.risk.max_drawdown_kill:
            book.halted, halted_at = True, str(close_t)
            events.append({"time": str(close_t), "event": "kill_switch", "equity": equity})
            for k, tr in list(active.items()):
                if tr.status == "pending":
                    tr.status, tr.note = "cancelled", "kill switch"
                    del active[k]
                else:
                    tr.pending_exit = "kill_switch"

        # time exits and weekend flattening (decided at close, filled next open)
        for k in bars:
            tr = active.get(k)
            if tr and tr.status == "open" and not tr.pending_exit:
                if tr.bars_held >= spec.strategy.max_hold_bars:
                    tr.pending_exit = "time_exit"
                elif close_t.dayofweek == 4 and close_t.hour >= spec.filters.friday_flat_hour_utc:
                    tr.pending_exit = "weekend_flat"

        # decisions
        if book.halted:
            continue
        for k, bar in bars.items():
            if k in active or not cand[k][rows[k][t]]:
                continue
            d = evaluate(recs[k], rows[k][t], k, spec)
            if not d.is_signal:
                continue
            expected = bar["ask_c"] if d.direction == "LONG" else bar["bid_c"]
            stop, _ = levels(d.direction, expected, d.atr, spec)
            units, risk_usd = size_units(k, book.equity, expected, stop, spec.risk)
            book.open_positions = [OpenRisk(x.instrument, x.risk_usd or risk_usd)
                                   for x in active.values()]
            reasons = check_new_trade(book, k, risk_usd, spec.risk) if units else ["size below minimum"]
            if reasons:
                events.append({"time": str(close_t), "instrument": k, "event": "signal_blocked_by_risk",
                               "direction": d.direction, "reasons": reasons})
                continue
            tr = Trade(k, d.direction, t, close_t, expected, units, atr=d.atr, risk_usd=risk_usd)
            trades.append(tr)
            active[k] = tr

    # anything still open is marked at the last close, labelled as such
    for k, tr in active.items():
        if tr.status == "open":
            bar = last_bar[k]
            px = bar["bid_c"] if tr.direction == "LONG" else bar["ask_c"]
            close_trade(tr, bar["time"] + pd.Timedelta(hours=1), px, "end_of_data", spec)
        elif tr.status == "pending":
            tr.status, tr.note = "cancelled", "end of data"

    return BacktestResult(spec.version, spec.hash(), trades,
                          pd.Series(eq_v, index=pd.DatetimeIndex(eq_t), name="equity"),
                          initial_equity, halted_at, events, ind)
