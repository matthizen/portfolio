import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fxbot.data.sources import synthetic_bars  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("FXBOT_STATE_DIR", str(tmp_path / "state"))
    yield tmp_path / "state"


@pytest.fixture(scope="session")
def bars():
    return {k: synthetic_bars(k, "2019-01-01", "2019-07-31", seed=i + 3)
            for i, k in enumerate(("EUR_USD", "GBP_USD", "USD_JPY"))}


def make_bar(t, o, h, l, c, spread=0.0001):
    return {"time": pd.Timestamp(t, tz="UTC"),
            "bid_o": o, "bid_h": h, "bid_l": l, "bid_c": c,
            "ask_o": o + spread, "ask_h": h + spread, "ask_l": l + spread, "ask_c": c + spread,
            "mid_c": c + spread / 2, "volume": 100, "complete": True}
