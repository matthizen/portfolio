import pandas as pd

from fxbot.data.validate import compare_feeds, is_evidence_grade, validate_bars


def test_clean_data_passes(bars):
    r = validate_bars(bars["EUR_USD"], "EUR_USD", {"source": "oanda", "price_type": "bid_ask"})
    assert r.ok, r.errors


def test_duplicates_and_out_of_order(bars):
    df = bars["EUR_USD"].copy()
    dup = pd.concat([df.iloc[:100], df.iloc[[50]], df.iloc[100:]]).reset_index(drop=True)
    assert any("duplicated" in e for e in validate_bars(dup, "EUR_USD").errors)
    swapped = df.copy()
    swapped.iloc[[10, 11]] = swapped.iloc[[11, 10]].to_numpy()
    assert any("out-of-order" in e for e in validate_bars(swapped, "EUR_USD").errors)


def test_timezone_and_alignment(bars):
    df = bars["EUR_USD"].copy()
    naive = df.copy()
    naive["time"] = naive["time"].dt.tz_localize(None)
    assert not validate_bars(naive, "EUR_USD").ok
    shifted = df.copy()
    shifted.loc[5, "time"] = shifted.loc[5, "time"] + pd.Timedelta(minutes=30)
    assert any("aligned" in e for e in validate_bars(shifted, "EUR_USD").errors)


def test_missing_bars_detected(bars):
    df = bars["EUR_USD"].drop(index=range(200, 260)).reset_index(drop=True)
    r = validate_bars(df, "EUR_USD")
    assert r.stats["missing_bars"] == 60
    assert not r.ok


def test_bad_prices(bars):
    df = bars["EUR_USD"].copy()
    df.loc[7, "ask_c"] = df.loc[7, "bid_c"] - 0.001
    df.loc[9, "bid_h"] = df.loc[9, "bid_l"] - 0.001
    df.loc[400, ["bid_c", "ask_c"]] = df.loc[400, ["bid_c", "ask_c"]] * 1.2
    errs = " ".join(validate_bars(df, "EUR_USD").errors)
    assert "ask < bid" in errs and "impossible bid OHLC" in errs and "one-bar moves" in errs


def test_incomplete_bars(bars):
    df = bars["EUR_USD"].copy()
    df.loc[len(df) - 1, "complete"] = False
    assert not validate_bars(df, "EUR_USD").ok           # historical: error
    assert validate_bars(df, "EUR_USD", live=True).ok    # live: newest may be forming
    df.loc[10, "complete"] = False
    assert not validate_bars(df, "EUR_USD", live=True).ok


def test_adjusted_and_synthetic_rejected(bars):
    assert not validate_bars(bars["EUR_USD"], "EUR_USD", {"adjusted": True}).ok
    assert not is_evidence_grade({"source": "synthetic"})[0]
    assert is_evidence_grade({"source": "oanda", "adjusted": False})[0]


def test_feed_comparison(bars):
    a = bars["EUR_USD"]
    assert compare_feeds(a, a.copy(), "EUR_USD").ok
    b = a.copy()
    b.loc[: len(b) // 5, ["bid_c", "ask_c"]] += 0.0010
    assert not compare_feeds(a, b, "EUR_USD").ok
