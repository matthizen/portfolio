import json

import pandas as pd
import pytest

from fxbot import pipeline
from fxbot.registry import Gate, log_trial
from fxbot.spec import DEFAULT_SPEC
from fxbot.store import Store


@pytest.fixture
def criteria(tmp_path, monkeypatch):
    from fxbot.registry import CRITERIA_FILE
    c = json.loads(CRITERIA_FILE.read_text())
    p = tmp_path / "criteria.json"
    p.write_text(json.dumps(c))
    monkeypatch.setenv("FXBOT_CRITERIA", str(p))
    return p


def test_locked_criteria_cannot_change(criteria):
    g = Gate(DEFAULT_SPEC)
    g.lock()
    assert g.problems() == []
    c = json.loads(criteria.read_text())
    c["backtest_dev"]["min_profit_factor"] = 0.5  # loosening after the fact
    criteria.write_text(json.dumps(c))
    assert any("criteria changed" in p for p in Gate(DEFAULT_SPEC).problems())
    with pytest.raises(RuntimeError):
        Gate(DEFAULT_SPEC).lock()


def test_spec_change_invalidates_evidence(criteria):
    Gate(DEFAULT_SPEC).lock()
    other = DEFAULT_SPEC.with_strategy(stop_atr=2.0)
    g2 = Gate(other)
    assert any("spec changed" in p for p in g2.problems())


def test_signals_blocked_until_all_stages(criteria):
    g = Gate(DEFAULT_SPEC)
    g.lock()
    assert g.allowed("paper")
    for s in ("data", "backtest_dev", "stress", "holdout"):
        g.record(s, True, {})
    g.set_enabled(True)
    assert g.allowed("paper") == []
    assert any("paper" in r for r in g.allowed("live"))


def test_synthetic_data_fails_data_stage(criteria, bars):
    g = Gate(DEFAULT_SPEC)
    g.lock()
    ds = {k: (v, {"source": "synthetic", "price_type": "bid_ask"}) for k, v in bars.items()}
    r = pipeline.stage_data(g, ds)
    assert not r["passed"]
    with pytest.raises(RuntimeError):
        pipeline.stage_backtest_dev(g, ds)


def test_holdout_is_single_use_and_not_reusable_across_versions(criteria, bars, monkeypatch):
    c = json.loads(criteria.read_text())
    c["periods"].update(holdout_start="2019-06-01", holdout_end="2019-07-30")
    criteria.write_text(json.dumps(c))
    g = Gate(DEFAULT_SPEC)
    g.lock()
    g.record("stress", True, {})
    ds = {k: (v, {"source": "oanda"}) for k, v in bars.items()}
    pipeline.stage_holdout(g, ds)
    r2 = pipeline.stage_holdout(g, ds)
    assert not r2["passed"] and any("contaminated" in f for f in r2["failures"])
    # a tweaked rule version looking at the same holdout is not independent evidence
    g3 = Gate(DEFAULT_SPEC.with_strategy(target_atr=3.0))
    g3.lock()
    g3.record("stress", True, {})
    r3 = pipeline.stage_holdout(g3, ds)
    assert any("already viewed" in f for f in r3["failures"])


def test_trials_are_logged():
    from fxbot.registry import load_trials
    log_trial("explore", DEFAULT_SPEC, ["EUR_USD"], ["a", "b"], {}, {"sr_daily": 0.01})
    log_trial("explore", DEFAULT_SPEC, ["EUR_USD"], ["a", "b"], {}, {"sr_daily": 0.02})
    assert len(load_trials()) == 2


def test_kill_switch_roundtrip():
    s = Store()
    assert s.killed() is None
    s.kill("test")
    assert s.killed()["reason"] == "test"
    s.resume()
    assert s.killed() is None and len(s.kill_events()) == 1
