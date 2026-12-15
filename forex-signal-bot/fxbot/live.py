"""Real-time signal engine for paper, live and replay modes. It never places orders.

On each poll, for each instrument:
  1. fetch recent H1 bid/ask candles and the current quote
  2. update virtual (paper) trades with any newly completed bars
  3. when a new bar has completed: keep only bars closed by now, validate, evaluate
     the rules, run every safety check, then send an alert or log "no signal" with reasons
  4. engage the kill switch on stale data, repeated errors or the drawdown limit
"""
from __future__ import annotations

import time
import traceback
from dataclasses import fields
from typing import Protocol

import pandas as pd

from .alerts import send
from .data.model import COLUMNS, LookAheadError, Quote, assert_no_future, available_at, data_hash
from .data.sources import OandaClient
from .data.validate import in_weekend_window, validate_bars
from .registry import Gate, load_criteria, now_iso, state_dir
from .risk import BookState, OpenRisk, check_new_trade, size_units
from .safety import all_passed, checks_dict, run_checks
from .sim import Trade, check_exit, close_trade, commission, market_exit_price, slippage
from .spec import Spec, pip_size, quote_to_usd
from .store import Store
from .strategy import compute_indicators, evaluate, levels


# ------------------------------------------------------------------ feeds and clocks
class Feed(Protocol):
    def candles(self, instrument: str, count: int) -> pd.DataFrame: ...
    def quote(self, instrument: str) -> Quote: ...


class OandaFeed:
    def __init__(self, client: OandaClient | None = None):
        self.client = client or OandaClient()

    def candles(self, instrument, count):
        return self.client.candles(instrument, count)

    def quote(self, instrument):
        return self.client.quote(instrument)


class WallClock:
    def now(self) -> pd.Timestamp:
        return pd.Timestamp.now(tz="UTC")


class SimClock:
    def __init__(self, t: pd.Timestamp):
        self.t = t

    def now(self) -> pd.Timestamp:
        return self.t


class ReplayFeed:
    """Serves stored history as if live. The forming bar exposes only its open."""

    def __init__(self, data: dict[str, pd.DataFrame], clock: SimClock):
        self.data, self.clock = data, clock

    def candles(self, instrument, count):
        df = self.data[instrument]
        now = self.clock.now()
        done = df[df["time"] + pd.Timedelta(hours=1) <= now].tail(count).copy()
        done["complete"] = True
        forming = df[(df["time"] <= now) & (df["time"] + pd.Timedelta(hours=1) > now)].copy()
        if len(forming):
            for side in ("bid", "ask"):
                for k in "hlc":
                    forming[f"{side}_{k}"] = forming[f"{side}_o"]
            forming["complete"] = False
            done = pd.concat([done, forming])
        return done[COLUMNS].reset_index(drop=True)

    def quote(self, instrument):
        df = self.data[instrument]
        now = self.clock.now()
        cur = df[df["time"] <= now].iloc[-1]
        open_ = cur["time"] + pd.Timedelta(hours=1) > now and not in_weekend_window(now)
        return Quote(instrument, now, float(cur["bid_o"] if open_ else cur["bid_c"]),
                     float(cur["ask_o"] if open_ else cur["ask_c"]), bool(open_), now)


# ------------------------------------------------------------------ virtual trades
def trade_from_dict(d: dict) -> Trade:
    kw = {f.name: d[f.name] for f in fields(Trade) if f.name in d}
    for k in ("signal_bar", "decision_time", "entry_time", "exit_time"):
        if kw.get(k) not in (None, "None"):
            kw[k] = pd.Timestamp(kw[k])
        else:
            kw[k] = None
    return Trade(**kw)


def step_leg(tr: Trade, bar: dict, spec: Spec, entry: float | None, use_alert_levels: bool) -> None:
    """Advance one virtual trade leg by one completed bar (same rules as the backtest)."""
    k = tr.instrument
    if tr.status == "pending":
        raw = bar["ask_o"] if tr.direction == "LONG" else bar["bid_o"]
        tr.units = tr.requested_units
        tr.entry_price = entry if entry is not None else raw + tr.sign * slippage(k, tr.units, raw, spec)
        if not use_alert_levels:
            tr.stop, tr.target = levels(tr.direction, tr.entry_price, tr.atr, spec)
        tr.entry_time, tr.status = bar["time"], "open"
        tr.commission_usd = commission(k, tr.units, tr.entry_price, spec)
        hit = check_exit(tr, bar, spec, entry_bar=True)
    elif tr.pending_exit:
        close_trade(tr, bar["time"], market_exit_price(tr, bar, spec), tr.pending_exit, spec)
        return
    else:
        hit = check_exit(tr, bar, spec, entry_bar=False)
    if hit:
        close_trade(tr, bar["time"], hit[0], hit[1], spec)
        return
    tr.bars_held += 1
    if bar["time"].hour == 21:
        nights = 3 if bar["time"].dayofweek == 2 else 1
        tr.financing_usd += spec.costs.financing_pips_per_night * pip_size(k) * tr.units \
            * quote_to_usd(k, bar["mid_c"]) * nights
    close_t = bar["time"] + pd.Timedelta(hours=1)
    if tr.bars_held >= spec.strategy.max_hold_bars:
        tr.pending_exit = "time_exit"
    elif close_t.dayofweek == 4 and close_t.hour >= spec.filters.friday_flat_hour_utc:
        tr.pending_exit = "weekend_flat"


# ------------------------------------------------------------------ engine
class SignalEngine:
    def __init__(self, spec: Spec, feed: Feed, mode: str = "paper", clock=None, store: Store | None = None,
                 enforce_gate: bool = True, initial_equity: float | None = None):
        assert mode in ("paper", "live", "replay")
        self.spec, self.feed, self.mode = spec, feed, mode
        self.clock = clock or WallClock()
        self.store = store or Store()
        self.crit = load_criteria()
        self.enforce_gate = enforce_gate
        self.equity0 = initial_equity or self.crit["initial_equity_usd"]
        self.errors = 0
        self.echo = True
        self.gate = Gate(spec)

    # -------------------------------------------------- virtual book
    def book(self, now: pd.Timestamp) -> BookState:
        closed = self.store.trades(self.mode, "closed")
        pnl = [(pd.Timestamp(t["state"]["market"]["exit_time"]), t["state"]["market_net_usd"]) for t in closed]
        pnl.sort()
        eq, peak = self.equity0, self.equity0
        day0 = now.normalize()
        day_start = self.equity0
        for t, p in pnl:
            eq += p
            peak = max(peak, eq)
            if t < day0:
                day_start = eq
        opens = [OpenRisk(t["instrument"], t["state"]["risk_usd"])
                 for t in self.store.trades(self.mode) if t["status"] in ("pending", "open")]
        return BookState(eq, peak, day_start, opens)

    # -------------------------------------------------- per-bar updates of virtual trades
    def update_trades(self, instrument: str, ind: pd.DataFrame | None, quote: Quote, now: pd.Timestamp) -> None:
        """Capture market-offered entries; when `ind` is given, step trades through new bars."""
        delay = pd.Timedelta(seconds=self.crit["paper"]["reaction_delay_seconds"])
        by_time = {r["time"]: r for r in ind.tail(200).to_dict("records")} if ind is not None else {}
        for t in self.store.trades(self.mode, instrument=instrument):
            if t["status"] not in ("pending", "open"):
                continue
            st = t["state"]
            # market-offered entry: the first live quote at least `delay` after the alert
            if st.get("market_entry") is None and now >= pd.Timestamp(st["alerted_at"]) + delay \
                    and quote.tradeable:
                st["market_entry"] = quote.ask if st["direction"] == "LONG" else quote.bid
                st["market_entry_at"] = str(quote.time)
            last_seen = pd.Timestamp(st.get("last_bar_seen", st["bar_time"]))
            for bt in sorted(x for x in by_time if x > last_seen):
                bar = by_time[bt]
                legs = {n: trade_from_dict(st[n]) for n in ("market", "sim")}
                if legs["sim"].status == "pending" and bt - pd.Timestamp(st["bar_time"]) != pd.Timedelta(hours=1):
                    st["status_note"] = "cancelled: data gap before fill"
                    t["status"] = "cancelled"
                    break
                step_leg(legs["sim"], bar, self.spec, None, use_alert_levels=False)
                m_entry = st.get("market_entry")
                if legs["market"].status == "pending" and m_entry is None:
                    st["market_entry_missing"] = True  # no quote captured in time: use bar open
                step_leg(legs["market"], bar, self.spec, m_entry, use_alert_levels=True)
                st["market"], st["sim"] = legs["market"].to_dict(), legs["sim"].to_dict()
                st["last_bar_seen"] = str(bt)
                if legs["market"].status == "closed" and legs["sim"].status == "closed":
                    t["status"] = "closed"
                    st["market_net_usd"] = legs["market"].net_usd
                    st["market_r"] = legs["market"].net_usd / st["risk_usd"]
                    st["sim_r"] = legs["sim"].r_multiple
                    st["entry_slippage_pips"] = (legs["market"].entry_price - st["expected_entry"]) \
                        * (1 if st["direction"] == "LONG" else -1) / pip_size(instrument)
                    break
                t["status"] = "open"
            self.store.put_trade(t["setup_key"], instrument, self.mode, t["status"], t["bar_time"],
                                 t["alerted_at"], st)

    # -------------------------------------------------- one decision
    def decide(self, instrument: str, df: pd.DataFrame, quote: Quote, now: pd.Timestamp,
               ind: pd.DataFrame | None = None) -> dict:
        spec = self.spec
        avail = available_at(df, now).reset_index(drop=True)
        no_look = True
        try:
            assert_no_future(avail, now)
        except LookAheadError:
            no_look = False
        validation = validate_bars(avail, instrument, {"source": "oanda", "price_type": "bid_ask"}, live=True,
                                   max_missing_fraction=0.02)
        if ind is None or len(ind) != len(avail) or ind["time"].iloc[-1] != avail["time"].iloc[-1]:
            ind = compute_indicators(avail, spec)
        recs = ind.to_dict("records")
        live_spread = quote.ask - quote.bid
        d = evaluate(recs, len(recs) - 1, instrument, spec, spread_price=live_spread)
        last = recs[-1]

        record = {"mode": self.mode, "instrument": instrument, "now": str(now), "bar_time": str(d.bar_time),
                  "decision_time": str(d.decision_time), "spec_version": spec.version, "spec_hash": spec.hash(),
                  "input_data_hash": data_hash(avail), "bars_used": len(avail),
                  "last_bars": [{k: (str(v) if isinstance(v, pd.Timestamp) else v) for k, v in r.items()
                                 if k in COLUMNS or k in ("rsi", "ema_fast", "ema_slow", "atr")} for r in recs[-3:]],
                  "quote": {"bid": quote.bid, "ask": quote.ask, "time": str(quote.time), "tradeable": quote.tradeable},
                  "validation": validation.to_dict(), "decision": d.to_dict()}

        if d.direction is None:
            record.update(outcome="NO_SIGNAL", reasons=d.blockers or ["trigger conditions not met"])
            self.store.audit(record)
            return record

        # proposal
        quote_px = quote.ask if d.direction == "LONG" else quote.bid
        sign = 1 if d.direction == "LONG" else -1
        book = self.book(now)
        stop0, _ = levels(d.direction, quote_px, d.atr, spec)
        units, risk_usd = size_units(instrument, book.equity, quote_px, stop0, spec.risk)
        proposed = quote_px + sign * slippage(instrument, max(units, 1), quote_px, spec)
        stop, target = levels(d.direction, proposed, d.atr, spec)
        risk_reasons = check_new_trade(book, instrument, risk_usd, spec.risk)
        key = self.store.setup_key(instrument, d.direction, d.bar_time, spec.hash())
        tol = max(0.5 * d.atr, 5 * pip_size(instrument))
        qmid = (quote.bid + quote.ask) / 2
        feed_ok = abs(qmid - last["mid_c"]) <= tol
        gate_reasons = self.gate.allowed("live" if self.mode == "live" else "paper")
        checks = run_checks(now=now, decision=d, quote=quote, validation=validation, gate_reasons=gate_reasons,
                            enforce_gate=self.enforce_gate, risk_reasons=risk_reasons, units=units,
                            duplicate=self.store.has_signal(key), killed=self.store.killed(), no_lookahead=no_look,
                            feed_consistent=feed_ok,
                            feed_detail=f"quote mid {qmid:.5f} vs bar close {last['mid_c']:.5f} (tol {tol:.5f})",
                            spec=spec)
        record["checks"] = checks_dict(checks)
        if not all_passed(checks):
            record.update(outcome="NO_SIGNAL", reasons=[f"{c.name}: {c.detail}" for c in checks if not c.passed])
            self.store.audit(record)
            return record

        time_exit_by = d.decision_time + pd.Timedelta(hours=spec.strategy.max_hold_bars + 1)
        alert = {
            "mode": self.mode, "instrument": instrument, "direction": d.direction, "strategy": "H1 Trend Pullback",
            "spec_version": spec.version, "spec_hash": spec.hash(), "setup_key": key,
            "bar_time": str(d.bar_time), "decision_time": str(d.decision_time), "alerted_at": str(now),
            "quote_bid": quote.bid, "quote_ask": quote.ask, "quote_time": str(quote.time),
            "proposed_entry": proposed, "stop": stop, "target": target,
            "time_exit_bars": spec.strategy.max_hold_bars, "time_exit_by": str(time_exit_by),
            "units": units, "risk_usd": round(risk_usd, 2), "risk_pct": risk_usd / book.equity,
            "atr": d.atr, "spread_pips": round(d.spread_pips, 3),
            "conditions": [c.__dict__ for c in d.conditions], "checks": checks_dict(checks),
            "assumptions": [
                f"market order at the current {'ask' if sign > 0 else 'bid'} plus "
                f"{slippage(instrument, max(units, 1), quote_px, spec) / pip_size(instrument):.2f} pip modelled slippage",
                f"stop {spec.strategy.stop_atr}xATR, target {spec.strategy.target_atr}xATR from the fill; "
                "if both are touched in one bar the stop is assumed first",
                "virtual equity assumes every earlier alert was taken as proposed",
                "no order is placed by this bot",
            ],
        }
        errs = send(alert, self.store.dir, echo=self.echo)
        if errs:
            self.errors += 1
            record["delivery_errors"] = errs
        self.store.add_signal(key, alert, self.mode, feed_ok)
        leg = Trade(instrument, d.direction, d.bar_time, d.decision_time, proposed, units, atr=d.atr,
                    risk_usd=risk_usd, stop=stop, target=target)
        self.store.put_trade(key, instrument, self.mode, "pending", str(d.bar_time), str(now), {
            "direction": d.direction, "bar_time": str(d.bar_time), "alerted_at": str(now),
            "expected_entry": proposed, "risk_usd": risk_usd, "market_entry": None,
            "market": leg.to_dict(), "sim": leg.to_dict(), "last_bar_seen": str(d.bar_time)})
        record.update(outcome="SIGNAL", alert=alert)
        self.store.audit(record)
        return record

    # -------------------------------------------------- one poll
    def step(self) -> list[dict]:
        now = self.clock.now()
        out = []
        killed = self.store.killed()
        for inst in self.spec.instruments:
            try:
                df = self.feed.candles(inst, self.crit["live"]["history_bars"])
                quote = self.feed.quote(inst)
                done = df[df["complete"].astype(bool)]
                if done.empty:
                    raise RuntimeError("no completed bars returned")
                last_bar = done["time"].iloc[-1]
                prev = self.store.last_processed(inst, self.mode)
                new_bar = prev is None or last_bar > prev
                ind = compute_indicators(available_at(df, now).reset_index(drop=True), self.spec) \
                    if new_bar else None
                self.update_trades(inst, ind, quote, now)
                bar_age = (now - (last_bar + pd.Timedelta(hours=1))).total_seconds()
                limit = self.spec.filters.max_data_age_seconds * self.crit["live"]["stale_kill_multiplier"]
                if quote.tradeable and bar_age > limit and self.mode != "replay":
                    self.store.kill(f"{inst} data stale: last bar closed {bar_age:.0f}s ago", self.mode)
                if not new_bar:
                    continue
                self._record_live_bar(inst, done[done["time"] > prev] if prev is not None else done.tail(1))
                if killed:
                    rec = {"mode": self.mode, "instrument": inst, "bar_time": str(last_bar),
                           "outcome": "NO_SIGNAL", "reasons": [f"kill switch: {killed['reason']}"]}
                    self.store.audit(rec)
                else:
                    rec = self.decide(inst, df, quote, now, ind)
                self.store.set_processed(inst, self.mode, last_bar)
                out.append(rec)
                self.errors = 0
            except Exception as e:  # noqa: BLE001 - any failure means "no signal"
                self.errors += 1
                self.store.audit({"mode": self.mode, "instrument": inst, "now": str(now), "outcome": "ERROR",
                                  "error": repr(e), "trace": traceback.format_exc(limit=3)})
                if self.errors >= self.crit["live"]["max_consecutive_errors"]:
                    self.store.kill(f"{self.errors} consecutive errors, last: {e!r}", self.mode)
        b = self.book(now)
        if b.peak_equity and 1 - b.equity / b.peak_equity >= self.spec.risk.max_drawdown_kill:
            self.store.kill(f"virtual drawdown {1 - b.equity / b.peak_equity:.2%} hit the kill level", self.mode)
        return out

    def _record_live_bars_path(self, inst):
        return state_dir() / f"live_bars_{self.mode}_{inst}.csv"

    def _record_live_bar(self, inst: str, bars: pd.DataFrame) -> None:
        p = self._record_live_bars_path(inst)
        out = bars[COLUMNS].copy()
        out["time"] = out["time"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        out.to_csv(p, mode="a", header=not p.exists(), index=False, float_format="%.6f")

    def run_forever(self, poll_seconds: int | None = None) -> None:
        poll = poll_seconds or self.crit["live"]["poll_seconds"]
        print(f"[{now_iso()}] {self.mode} engine started for {', '.join(self.spec.instruments)}; "
              f"spec v{self.spec.version} {self.spec.hash()[:12]}; Ctrl-C to stop", flush=True)
        while True:
            for rec in self.step():
                if rec.get("outcome") != "SIGNAL":
                    print(f"[{now_iso()}] {rec['instrument']} bar {rec.get('bar_time')}: no signal — "
                          f"{'; '.join(rec.get('reasons', []))[:200]}", flush=True)
            time.sleep(poll)
