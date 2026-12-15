import pandas as pd
import pytest

from fxbot.data.model import LookAheadError, assert_no_future, available_at
from fxbot.sim import run_backtest
from fxbot.spec import DEFAULT_SPEC
from fxbot.strategy import compute_indicators, evaluate


def test_indicators_and_decisions_are_causal(bars):
    df = bars["EUR_USD"]
    full = compute_indicators(df, DEFAULT_SPEC).to_dict("records")
    for i in range(650, len(df), 97):
        trunc = compute_indicators(df.iloc[: i + 1], DEFAULT_SPEC).to_dict("records")
        a = evaluate(full, i, "EUR_USD", DEFAULT_SPEC)
        b = evaluate(trunc, i, "EUR_USD", DEFAULT_SPEC)
        assert a.direction == b.direction and a.blockers == b.blockers
        assert abs(full[i]["rsi"] - trunc[i]["rsi"]) < 1e-12


def test_changing_the_future_does_not_change_past_trades(bars):
    data = {k: bars[k] for k in ("EUR_USD",)}
    cut = data["EUR_USD"]["time"].iloc[2500]
    res1 = run_backtest(data, DEFAULT_SPEC)
    poisoned = data["EUR_USD"].copy()
    after = poisoned["time"] > cut
    for c in [c for c in poisoned.columns if c[:4] in ("bid_", "ask_")]:
        poisoned.loc[after, c] = poisoned.loc[after, c] * 1.03
    res2 = run_backtest({"EUR_USD": poisoned}, DEFAULT_SPEC)
    # a trade decided before the cut may still be open across it; compare decisions + entries
    def early(res):
        return [(t.decision_time, t.direction, round(t.entry_price, 6)) for t in res.trades
                if t.entry_time is not None and t.entry_time <= cut]
    assert early(res1) and early(res1) == early(res2)


def test_available_at_and_guard(bars):
    df = bars["EUR_USD"].copy()
    t = df["time"].iloc[100]
    av = available_at(df, t + pd.Timedelta(minutes=59))
    assert av["time"].iloc[-1] == df["time"].iloc[99]   # bar 100 has not closed yet
    assert available_at(df, t + pd.Timedelta(hours=1))["time"].iloc[-1] == t
    with pytest.raises(LookAheadError):
        assert_no_future(df.iloc[:101], t + pd.Timedelta(minutes=30))
