import json
import uuid
from dataclasses import replace

import pandas as pd
import pytest

from fxbot.data.model import Quote
from fxbot.live import ReplayFeed, SignalEngine, SimClock
from fxbot.registry import state_dir
from fxbot.spec import DEFAULT_SPEC
from fxbot.store import Store


def engine(bars, t, enforce_gate=False, mode="replay", feed=None):
    t = pd.Timestamp(t)
    clock = SimClock(t if t.tzinfo else t.tz_localize("UTC"))
    eng = SignalEngine(DEFAULT_SPEC, feed or ReplayFeed(bars, clock), mode=mode, clock=clock,
                       store=Store(state_dir() / uuid.uuid4().hex), enforce_gate=enforce_gate)
    eng.echo = False
    return eng, clock


def run_hours(eng, clock, hours):
    recs = []
    for _ in range(hours):
        recs += eng.step()
        clock.t += pd.Timedelta(seconds=45)
        recs += eng.step()
        clock.t += pd.Timedelta(hours=1) - pd.Timedelta(seconds=45)
    return recs


_FIRST = {}


def first_signal_time(bars):
    if "t" in _FIRST:
        return _FIRST["t"]
    _FIRST["t"] = _first_signal_time(bars)
    return _FIRST["t"]


def _first_signal_time(bars):
    eng, clock = engine(bars, "2019-03-04 00:01:30")
    for _ in range(24 * 40):
        for r in eng.step():
            if r["outcome"] == "SIGNAL":
                return pd.Timestamp(r["decision_time"])
        clock.t += pd.Timedelta(hours=1)
    raise AssertionError("no signal found in replay window")


def test_replay_produces_explained_alerts_and_tracks_them(bars):
    eng, clock = engine(bars, "2019-03-04 00:01:30")
    recs = run_hours(eng, clock, 24 * 12)
    sigs = [r for r in recs if r["outcome"] == "SIGNAL"]
    assert sigs
    a = sigs[0]["alert"]
    for k in ("instrument", "direction", "alerted_at", "spec_version", "spec_hash", "conditions",
              "proposed_entry", "stop", "target", "assumptions", "units", "checks"):
        assert a[k] not in (None, "", [])
    assert all(c["passed"] for c in a["checks"])
    closed = eng.store.trades("replay", "closed")
    assert closed and all("sim_r" in t["state"] and "market_r" in t["state"] for t in closed)
    # every decision is logged with inputs, rule version and validation
    lines = (eng.store.dir / "audit.jsonl").read_text().splitlines()
    rec = json.loads(lines[0])
    assert {"spec_hash", "validation", "outcome"} <= rec.keys()


def test_gate_enforced_means_no_signal(bars):
    eng, clock = engine(bars, "2019-03-04 00:01:30", enforce_gate=True, mode="paper")
    recs = run_hours(eng, clock, 24 * 4)
    assert not [r for r in recs if r["outcome"] == "SIGNAL"]
    blocked = [r for r in recs if r.get("checks")]
    assert blocked and all(any("strategy_enabled_and_tested" in x for x in r["reasons"]) for r in blocked)


def test_no_duplicate_alert_for_same_setup(bars):
    t = first_signal_time(bars)
    eng, clock = engine(bars, t + pd.Timedelta(seconds=90))
    first = eng.step()
    eng.store.db.execute("DELETE FROM processed")  # force re-evaluation of the same bar
    second = eng.step()
    assert sum(r["outcome"] == "SIGNAL" for r in first) == 1
    assert sum(r["outcome"] == "SIGNAL" for r in second) == 0
    assert any("not_duplicate" in " ".join(r.get("reasons", [])) for r in second)


def test_stale_data_kill_switch_and_closed_market(bars):
    t = first_signal_time(bars)
    # stale: the bar is evaluated 20 minutes after it closed
    eng, clock = engine(bars, t + pd.Timedelta(minutes=20))
    assert not [r for r in eng.step() if r["outcome"] == "SIGNAL"]
    # kill switch engaged
    eng, clock = engine(bars, t + pd.Timedelta(seconds=90))
    eng.store.kill("test")
    assert not [r for r in eng.step() if r["outcome"] == "SIGNAL"]
    eng.store.resume()

    # broker reports the instrument not tradeable
    class Closed(ReplayFeed):
        def quote(self, instrument):
            q = super().quote(instrument)
            return replace(q, tradeable=False)
    eng, clock = engine(bars, t + pd.Timedelta(seconds=90))
    eng.feed = Closed(bars, clock)
    eng.store.db.execute("DELETE FROM signals")
    eng.store.db.execute("DELETE FROM processed")
    recs = eng.step()
    assert not [r for r in recs if r["outcome"] == "SIGNAL"]


def test_wide_live_spread_blocks(bars):
    t = first_signal_time(bars)

    class Wide(ReplayFeed):
        def quote(self, instrument):
            q = super().quote(instrument)
            return replace(q, ask=q.bid + 0.05)
    eng, clock = engine(bars, t + pd.Timedelta(seconds=90))
    eng.feed = Wide(bars, clock)
    recs = eng.step()
    assert not [r for r in recs if r["outcome"] == "SIGNAL"]
    assert any("spread" in " ".join(r.get("reasons", [])) for r in recs if r.get("checks"))


def test_errors_engage_kill_switch(bars):
    class Broken(ReplayFeed):
        def candles(self, instrument, count):
            raise ConnectionError("feed down")
    eng, clock = engine(bars, "2019-03-04 10:01:30")
    eng.feed = Broken(bars, clock)
    eng.step()
    assert eng.store.killed() and "consecutive errors" in eng.store.killed()["reason"]


def test_forming_bar_never_used(bars):
    eng, clock = engine(bars, "2019-03-04 10:30:00")
    df = eng.feed.candles("EUR_USD", 1000)
    assert not df["complete"].iloc[-1]
    from fxbot.data.model import available_at
    assert available_at(df, clock.now())["time"].iloc[-1] == pd.Timestamp("2019-03-04 09:00", tz="UTC")
