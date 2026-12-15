# Strategy Specification — `H1 Trend Pullback`

**Spec version: 1.0.0** (must equal `SPEC_VERSION` in `fxbot/spec.py`)

Every backtest, trial, paper signal and live alert records this version **and** a
SHA-256 `spec_hash` computed from this file's text plus every numeric parameter in
`fxbot/spec.py`. Editing this document or any parameter changes the hash, which
invalidates all gate evidence: the strategy must be re-validated from stage 1.
Changing rules requires bumping the version (semver: MAJOR for rule changes,
MINOR for parameter changes, PATCH for wording-only edits).

---

## 1. What it trades

| Item | Rule |
|---|---|
| Instruments | Spot FX `EUR_USD`, `GBP_USD`, `USD_JPY` |
| Venue / price source | OANDA v20 REST API (bid and ask candles + live pricing). Historical CSVs are accepted only if they hold raw **bid and ask** OHLC |
| Account currency | USD (every instrument contains USD, so P&L converts exactly) |
| Exclusions | Crosses without USD, exotics, metals, CFDs, any instrument not listed above. Mid-only data is excluded from gate evidence because spread cannot be modelled from it |
| Corporate actions | Not applicable to spot FX. The FX equivalent—overnight financing (swap)—is modelled as a cost. Prices must be raw, never back-adjusted |

## 2. When it decides

* Timeframe: **H1** bars aligned to the UTC hour (`hh:00:00Z`).
* Decisions are made **only on completed bars**. A bar with open time `t` is
  available at decision time `T = t + 1h`. No intrabar decisions.
* A live decision must be made within `max_data_age_seconds` (default 900 s) of
  `T`; later than that the bar is considered stale and the bot says *no signal*.

## 3. Indicators (all computed on the **mid** price = (bid + ask) / 2)

| Name | Definition |
|---|---|
| `EMA(n)` | Exponential moving average of mid close, α = 2/(n+1), seeded with the first close (`adjust=False`) |
| `RSI(14)` | Wilder RSI: average gain / average loss via exponential smoothing α = 1/14 |
| `ATR(14)` | Wilder ATR of mid high/low/previous close, α = 1/14 |
| Warm-up | No signal until at least **600** bars of history precede the decision bar (EMA200 seed weight < 0.3 %) |

Parameters: `EMA_fast = 50`, `EMA_slow = 200`, `RSI_len = 14`, `ATR_len = 14`,
`RSI_long_trigger = 40`, `RSI_short_trigger = 60`.

## 4. What triggers a signal (evaluated at close of bar *i*)

**Long** — all must be true:
1. `EMA50[i] > EMA200[i]` (uptrend)
2. `mid_close[i] > EMA200[i]` (price on the trend side)
3. `RSI[i-1] < 40` **and** `RSI[i] >= 40` (pullback ends: RSI crosses back up)

**Short** — mirror image:
1. `EMA50[i] < EMA200[i]`
2. `mid_close[i] < EMA200[i]`
3. `RSI[i-1] > 60` **and** `RSI[i] <= 60`

Bars *i* and *i-1* must be contiguous (exactly one hour apart).

## 5. How a trade is managed

| Item | Rule |
|---|---|
| Entry | Market order at the next available price after `T`. Backtest models it as the **open of bar i+1**: ask + slippage for longs, bid − slippage for shorts |
| Stop | Stop-market at `entry ∓ 1.5 × ATR[i]`. Longs trigger on the bid, shorts on the ask. If price gaps through the stop, the fill is the gap open (worse), minus slippage |
| Target | Limit at `entry ± 2.5 × ATR[i]`. Fills at the limit price, or at the open if price gaps through it |
| Same-bar ambiguity | If the stop and target are both inside one bar's range, the **stop is assumed hit first** (conservative) |
| Time exit | If neither stop nor target fills within **48 bars**, exit at market on the open of the next bar |
| Weekend | Flat before the weekend: any open position exits at market at the open after the bar closing Friday 20:00 UTC. No new entries with decision time Friday ≥ 18:00 UTC |
| One position per instrument | A new signal on an instrument with an open position is ignored |

## 6. How much risk it allows

| Item | Limit |
|---|---|
| Position sizing | Fixed fractional: risk **0.5 %** of equity between entry and stop, converted to USD, rounded **down** to 1,000 units. Fewer than 1,000 units → no trade |
| Max open positions | 2 total, 1 per instrument |
| Max total open risk | 1.5 % of equity (sum of distance-to-stop risk) |
| Daily loss limit | If equity falls 2 % below the UTC-day starting equity, no new signals until the next UTC day |
| Drawdown kill | If equity falls 10 % below its peak, all signals stop and the kill switch engages. Manual review is required to resume |

For live and paper signals the bot does not place orders. It keeps a *virtual
book* that assumes every alert was taken as proposed, and applies these limits to it.

## 7. When it stays out (always "no signal")

* Fewer than 600 bars of warm-up, or any indicator is undefined.
* Data failed validation (see `fxbot/data/validate.py`): duplicate, out-of-order,
  misaligned or incomplete bars, impossible OHLC, ask < bid, unexplained gaps,
  price spikes.
* The newest completed bar is older than `max_data_age_seconds`, or the live
  quote is older than `max_quote_age_seconds` (60 s).
* Market closed: the broker reports the instrument not tradeable, or the decision
  time falls in the weekend window (Fri 21:00 → Sun 22:00 UTC).
* Liquidity windows: decision time 21:00–22:59 UTC (daily rollover, wide
  spreads), the first 3 bars after any gap longer than 1 hour (weekend and
  holiday opens), or Friday ≥ 18:00 UTC.
* Spread: current spread > per-instrument cap (EUR_USD 1.5, GBP_USD 2.0,
  USD_JPY 1.8 pips) **or** > 10 % of ATR(14).
* Kill switch engaged, strategy disabled, gate evidence stale (hash mismatch),
  or required test stages not passed.
* The same setup (instrument, direction, bar time, spec hash) was already alerted.

## 8. Cost and fill assumptions used by the simulator

| Item | Default |
|---|---|
| Spread | Taken from the actual bid/ask candles (not assumed) |
| Commission | USD 35 per USD 1 m notional per side |
| Slippage | 0.2 pip + 0.1 pip per USD 1 m notional (size impact) |
| Financing | 0.3 pip/night against the position at the 21:00 UTC rollover, ×3 on Wednesdays |
| Order rejection | 1 % random rejection (seeded), plus rejection if the spread at the fill bar's open exceeds the cap |
| Partial fills | Entries larger than 5 m units fill 5 m; the remainder is cancelled |
| Pending entry and data gap | If the next bar is not exactly one hour later, the pending entry is cancelled |

## 9. Evaluation periods

The development (in-sample) and holdout (out-of-sample) periods are fixed in
`config/acceptance_criteria.json`. That file is locked (hashed) **before** any
gate evidence is produced. The holdout may be evaluated **once** per spec hash;
a second evaluation marks it contaminated and the gate fails.
