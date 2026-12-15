# fxbot — a gated FX signal bot

Real-time **signals** for EUR/USD, GBP/USD and USD/JPY on the H1 timeframe. The
bot **never places orders**. Every alert names the instrument, direction,
timestamps, rule version, trigger conditions, proposed entry/stop/target, size
and assumptions. When data, test status or risk checks are uncertain, it says
**no signal** and logs why.

> **Not financial advice.** The bundled strategy (*H1 Trend Pullback*) is a
> plain, well-defined baseline. It is not a claim of edge. Most strategies
> fail an honest gate; this framework is built so that one that fails is
> stopped before it reaches you.

## Layout

| Requirement | Where |
|---|---|
| 1. Written, versioned strategy spec | [`STRATEGY.md`](STRATEGY.md) + `fxbot/spec.py` (version + SHA-256 `spec_hash` recorded on every trial, signal and log line) |
| 2. Data pipeline + validation | `fxbot/data/sources.py` (OANDA v20 bid/ask candles + live pricing, CSV, labelled synthetic), `fxbot/data/validate.py` (missing/duplicate/out-of-order/misaligned/incomplete bars, timezone, impossible OHLC, ask<bid, spikes, spread, adjusted prices, historical-vs-live feed comparison), `fxbot/data/model.py` (`available_at` / `assert_no_future` look-ahead guard) |
| 3. Realistic simulation | `fxbot/sim.py`: bid/ask fills, next-bar-open market entries, stop-market with gap fills, limit targets, stop-first on ambiguous bars, commission, size-dependent slippage, financing (×3 Wednesday), random + spread rejections, partial fills, cancel on data gaps, risk limits and drawdown kill |
| 4. Evaluation + overfitting control | `fxbot/metrics.py` (net return, CAGR, Sharpe, max DD, underwater time, recovery, trades, win/loss, profit factor, largest losses, losing streak, by year, by vol/trend regime, exposure, turnover, cost sensitivity), `fxbot/registry.py` (append-only trial registry), `fxbot/overfit.py` (PBO via CSCV, Deflated Sharpe Ratio using the number of recorded trials) |
| 5. Safety checks before an alert | `fxbot/safety.py`: kill switch, data freshness, validation, gate/test status, no look-ahead, conditions, market open + spread, feed consistency, risk limits, de-duplication, explainability |
| Pre-live stages + stop switch | `fxbot/pipeline.py`, `fxbot/live.py`, `fxbot/store.py` |

## Install

```bash
cd forex-signal-bot
```

```bash
python -m pip install -e '.[test]'
```

```bash
python -m pytest
```

You need an OANDA account (a free **practice** account is enough: the bot only
reads candles and prices):

```bash
export OANDA_API_TOKEN=...   OANDA_ACCOUNT_ID=...   OANDA_ENV=practice
```

Optional alert channels: `FXBOT_WEBHOOK_URL` (JSON POST, e.g. Slack/Discord
incoming webhook) and `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`. Alerts are always
printed and written to `state/alerts.jsonl`.

## The road to a first live signal

Every step records its evidence in `state/gate_<version>.json`. `fxbot status`
shows where you are.

**0. Fix the pass/fail criteria first.** Edit `config/acceptance_criteria.json`
(periods, minimum trades, drawdown, paper-trading thresholds…) *before* looking
at results, then lock it:

```bash
fxbot criteria lock
```

Editing the file afterwards invalidates the gate. To change it honestly, bump
the spec version and start over.

**1. Get and validate the data.**

```bash
fxbot fetch
```

```bash
fxbot gate data
```

Synthetic or mid-only data never passes. Data must cover the development and
holdout periods.

**2. Backtest on the development period** (realistic costs, order timing, risk rules):

```bash
fxbot gate backtest
```

Exploratory runs (`fxbot backtest --cost-mult 2 --trades trades.csv`) are
allowed, and each one is logged in `state/trials.jsonl`. They raise the trial
count that the Deflated Sharpe Ratio penalises. `fxbot backtest` refuses date
ranges that reach into the holdout.

**3. Stress the assumptions** (still development data only): 2× and 3× costs,
±20 % on every parameter, PBO across the neighbourhood, DSR against all recorded
trials, worst calendar year, results by volatility/trend regime.

```bash
fxbot gate stress
```

**4. Open the holdout once.**

```bash
fxbot gate holdout
```

A second evaluation for the same spec is marked *contaminated*. A new rule
version that looks at a holdout an earlier version already saw also fails: the
period is no longer unseen.

**5. Paper mode.** Real-time signals labelled `PAPER`, with no trading:

```bash
fxbot enable
```

```bash
fxbot run --mode paper
```

Each paper alert is tracked on live candles twice: (a) as the simulator would
fill it, and (b) at the quote actually offered `reaction_delay_seconds` after
the alert, against the alert's own stop and target. Run it for at least the
minimum days and signals in the criteria, then:

```bash
fxbot gate paper
```

This checks signal count, duration, paper drawdown, entry slippage versus the
alert, simulated-vs-observed R gap, feed mismatches and kill events.

**6. Live signals** (still no orders):

```bash
fxbot enable --live
```

```bash
fxbot run --mode live
```

**7. Logs and the stop switch.** Every decision, signal or not, is appended to
`state/audit.jsonl` with the input data hash, last bars, quote, validation
report, rule version, every check and the reasons. The kill switch engages
automatically on repeated errors, stale data while the market is open, or the
virtual-book drawdown limit:

```bash
fxbot kill --reason "manual"
```

```bash
fxbot resume
```

Only resume after reviewing the audit log. Live bars are also recorded to
`state/live_bars_*.csv`; compare them with a later historical download:

```bash
fxbot compare-feeds data/EUR_USD_H1.csv state/live_bars_paper_EUR_USD.csv --instrument EUR_USD
```

## Trying it offline

```bash
fxbot --data /tmp/fxdata synth
```

```bash
fxbot --data /tmp/fxdata backtest
```

```bash
fxbot --data /tmp/fxdata replay --start 2019-03-04 --end 2019-03-20
```

`replay` drives the real-time engine over stored history with a simulated
clock. Its output is labelled `REPLAY — NOT A SIGNAL`, goes to `state/replay/`,
and reports the gate as "not enforced". Synthetic data is a random walk, so expect
the strategy to lose money there and the drawdown kill to fire.

## Design decisions worth knowing

* **Completed bars only.** A bar is used only once `bar open + 1h <= now` and
  the broker marks it complete. The replay feed exposes only the forming bar's
  open, and `available_at` drops it anyway. Tests check that altering future
  bars never changes earlier decisions.
* **Virtual book.** Because the bot doesn't trade, risk limits (positions,
  open risk, daily loss, drawdown kill) apply to a virtual book that assumes
  every alert was taken as proposed.
* **Stage order** is data → dev backtest → stress → holdout → paper. Stress
  runs before the holdout is opened, so nothing learned from the holdout can
  shape the rules.
* **Corporate actions** don't exist in spot FX. Overnight financing is the
  relevant equivalent and is modelled as a cost.
