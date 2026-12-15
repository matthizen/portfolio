import numpy as np

from fxbot.overfit import deflated_sharpe, pbo_cscv


def test_pbo_noise_is_high_and_real_edge_is_low():
    rng = np.random.default_rng(0)
    noise = rng.normal(0, 0.01, (1000, 20))
    assert pbo_cscv(noise)["pbo"] > 0.3
    edge = noise.copy()
    edge[:, 0] += 0.004
    assert pbo_cscv(edge)["pbo"] < 0.1


def test_dsr_penalises_many_trials():
    rng = np.random.default_rng(1)
    r = rng.normal(0.0008, 0.01, 1500)
    few = deflated_sharpe(r, 1, 0.0)["dsr"]
    many = deflated_sharpe(r, 500, 0.03 ** 2)["dsr"]
    assert few > many
