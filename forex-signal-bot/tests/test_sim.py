import pandas as pd

from fxbot.risk import BookState, OpenRisk, check_new_trade, size_units
from fxbot.sim import Trade, check_exit, run_backtest, slippage
from fxbot.metrics import report
from fxbot.spec import DEFAULT_SPEC, CostModel

from conftest import make_bar

S = DEFAULT_SPEC


def long_trade(entry=1.1000, stop=1.0950, target=1.1100):
    t = Trade("EUR_USD", "LONG", pd.Timestamp("2019-01-02", tz="UTC"), pd.Timestamp("2019-01-02 01:00", tz="UTC"),
              entry, 100_000)
    t.units, t.entry_price, t.stop, t.target, t.status = 100_000, entry, stop, target, "open"
    return t


def test_stop_first_when_both_touched():
    t = long_trade()
    px, why = check_exit(t, make_bar("2019-01-02 05:00", 1.1000, 1.1150, 1.0900, 1.1050), S, entry_bar=False)
    assert why == "stop" and px < 1.0950


def test_gap_through_stop_fills_at_open_not_stop():
    t = long_trade()
    px, why = check_exit(t, make_bar("2019-01-02 05:00", 1.0900, 1.0920, 1.0880, 1.0910), S, entry_bar=False)
    assert why == "stop_gap" and px <= 1.0900


def test_target_limit_fills_at_target():
    t = long_trade()
    px, why = check_exit(t, make_bar("2019-01-02 05:00", 1.1050, 1.1120, 1.1040, 1.1110), S, entry_bar=False)
    assert why == "target" and px == 1.1100


def test_short_exits_use_ask():
    t = long_trade()
    t.direction, t.stop, t.target = "SHORT", 1.1050, 1.0900
    bar = make_bar("2019-01-02 05:00", 1.1000, 1.10495, 1.0990, 1.1000, spread=0.0002)  # ask high 1.10515
    px, why = check_exit(t, bar, S, entry_bar=False)
    assert why == "stop"


def test_slippage_grows_with_size():
    assert slippage("EUR_USD", 10_000_000, 1.1, S) > slippage("EUR_USD", 10_000, 1.1, S)


def test_sizing_and_limits():
    units, risk = size_units("EUR_USD", 100_000, 1.1000, 1.0950, S.risk)
    assert units == 100_000 and abs(risk - 500) < 1e-6
    units, risk = size_units("USD_JPY", 100_000, 110.0, 109.5, S.risk)
    assert 0 < risk <= 500 and units % 1000 == 0
    book = BookState(100_000, 100_000, 100_000, [OpenRisk("EUR_USD", 500)])
    assert any("already" in r for r in check_new_trade(book, "EUR_USD", 500, S.risk))
    assert check_new_trade(book, "GBP_USD", 500, S.risk) == []
    book.open_positions.append(OpenRisk("GBP_USD", 500))
    assert check_new_trade(book, "USD_JPY", 500, S.risk)  # max 2 positions
    assert check_new_trade(BookState(97_900, 100_000, 100_000), "EUR_USD", 500, S.risk)  # daily loss
    assert check_new_trade(BookState(89_000, 100_000, 89_000), "EUR_USD", 500, S.risk)   # drawdown kill


def test_costs_reduce_returns_and_are_reported(bars):
    data = {"EUR_USD": bars["EUR_USD"]}
    free = report(run_backtest(data, S.with_costs(S.costs.scaled(0.0))))
    base = report(run_backtest(data, S))
    heavy = report(run_backtest(data, S.with_costs(S.costs.scaled(3.0))))
    assert free["trades"] > 0
    assert free["net_return"] >= base["net_return"] >= heavy["net_return"]
    for k in ("max_drawdown", "max_losing_streak", "return_by_year", "by_regime", "exposure_fraction",
              "turnover_x_equity_per_year", "profit_factor", "largest_losses_usd"):
        assert k in base


def test_partial_fill_and_rejections(bars):
    data = {"EUR_USD": bars["EUR_USD"]}
    costs = CostModel(max_units_per_fill=5_000, reject_prob=0.5)
    res = run_backtest(data, S.with_costs(costs))
    assert any("partial" in t.note for t in res.trades)
    assert any(t.status == "rejected" for t in res.trades)


def test_pending_entry_cancelled_on_data_gap(bars):
    df = bars["EUR_USD"]
    res = run_backtest({"EUR_USD": df}, S.with_costs(CostModel(reject_prob=0)))
    t0 = next(t for t in res.trades if t.status == "closed")
    holed = df[df["time"] != t0.signal_bar + pd.Timedelta(hours=1)].reset_index(drop=True)
    res2 = run_backtest({"EUR_USD": holed}, S.with_costs(CostModel(reject_prob=0)))
    same = [t for t in res2.trades if t.signal_bar == t0.signal_bar]
    assert same and same[0].status == "cancelled"
