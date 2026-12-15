"""Command line: `python -m fxbot <command>`."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

from . import pipeline
from .data.sources import SYNTHETIC_META, OandaClient, load_csv, save_csv, synthetic_bars
from .data.validate import compare_feeds, validate_bars
from .live import OandaFeed, ReplayFeed, SignalEngine, SimClock
from .metrics import report
from .registry import Gate, load_criteria, load_trials, log_trial, now_iso, state_dir
from .sim import run_backtest
from .spec import DEFAULT_SPEC, ROOT, check_doc_version
from .store import Store

DATA_DIR = ROOT / "data"


def out(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_spec(a):
    s = DEFAULT_SPEC
    out({"strategy": "H1 Trend Pullback", "version": s.version, "hash": s.hash(), "params": s.to_dict()})


def cmd_fetch(a):
    client = OandaClient()
    crit = load_criteria()["periods"]
    start = pd.Timestamp(a.start or crit["history_start"], tz="UTC")
    end = pd.Timestamp(a.end, tz="UTC") if a.end else pd.Timestamp.now(tz="UTC").floor("h")
    for inst in a.instruments or DEFAULT_SPEC.instruments:
        print(f"fetching {inst} {start} → {end} …", flush=True)
        df = client.candles_range(inst, start, end)
        df = df[df["complete"]]
        save_csv(df, Path(a.data) / f"{inst}_H1.csv",
                 {"source": "oanda", "price_type": "bid_ask", "adjusted": False,
                  "fetched_at": now_iso(), "granularity": "H1", "env": client.host})
        print(f"  {len(df)} bars", flush=True)


def cmd_synth(a):
    for n, inst in enumerate(DEFAULT_SPEC.instruments):
        df = synthetic_bars(inst, a.start, a.end, seed=a.seed + n)
        save_csv(df, Path(a.data) / f"{inst}_H1.csv", SYNTHETIC_META)
        print(f"{inst}: {len(df)} synthetic bars (labelled synthetic — cannot pass the gate)")


def cmd_validate(a):
    res = {}
    for inst in DEFAULT_SPEC.instruments:
        p = Path(a.data) / f"{inst}_H1.csv"
        if p.exists():
            df, meta = load_csv(p)
            res[inst] = {"meta": meta, **validate_bars(df, inst, meta).to_dict()}
    out(res)


def cmd_backtest(a):
    """Exploratory backtest. Logged as a trial (it counts toward overfitting stats)."""
    ds = pipeline.load_dataset(a.data, DEFAULT_SPEC)
    crit = load_criteria()
    start = pd.Timestamp(a.start or crit["periods"]["dev_start"], tz="UTC")
    end = pd.Timestamp(a.end or crit["periods"]["dev_end"], tz="UTC") + pd.Timedelta(days=1)
    if end > pd.Timestamp(crit["periods"]["holdout_start"], tz="UTC") and not a.i_understand_holdout:
        sys.exit("Refusing: this range reaches into the holdout period. Use `fxbot gate holdout` "
                 "(once), or pass --i-understand-holdout to explore anyway (it will be logged).")
    spec = DEFAULT_SPEC.with_costs(DEFAULT_SPEC.costs.scaled(a.cost_mult))
    data = {k: df[df["time"] < end] for k, (df, _) in ds.items()}
    res = run_backtest(data, spec, crit["initial_equity_usd"], start=start, end=end)
    m = report(res)
    kind = "explore_holdout" if end > pd.Timestamp(crit["periods"]["holdout_start"], tz="UTC") else "explore"
    tid = log_trial(kind, spec, list(ds), [str(start), str(end)], {}, m, a.cost_mult)
    if a.trades:
        pd.DataFrame([t.to_dict() for t in res.trades]).to_csv(a.trades, index=False)
    out({"trial_id": tid, "trials_recorded_so_far": len(load_trials()), **m})


def cmd_criteria(a):
    g = Gate(DEFAULT_SPEC)
    if a.action == "lock":
        g.lock()
        print(f"criteria locked for spec {DEFAULT_SPEC.version} at {g.data['locked_at']}")
    out(load_criteria())


def cmd_gate(a):
    check_doc_version()
    g = Gate(DEFAULT_SPEC)
    if a.stage == "status":
        out(g.status())
        return
    if g.problems():
        sys.exit("Gate problems: " + "; ".join(g.problems()))
    if a.stage == "paper":
        r = pipeline.stage_paper(g, Store())
    else:
        ds = pipeline.load_dataset(a.data, DEFAULT_SPEC)
        r = {"data": pipeline.stage_data, "backtest": pipeline.stage_backtest_dev,
             "stress": pipeline.stage_stress, "holdout": pipeline.stage_holdout}[a.stage](g, ds)
    out(r)
    print(f"\nSTAGE {a.stage.upper()}: {'PASSED' if r['passed'] else 'FAILED'}")


def cmd_enable(a):
    g = Gate(DEFAULT_SPEC)
    need = "live" if a.live else "paper"
    reasons = [r for r in g.allowed(need) if "disabled" not in r and "not enabled" not in r]
    if reasons and not a.disable:
        sys.exit("Cannot enable: " + "; ".join(reasons))
    g.set_enabled(not a.disable, live=a.live)
    out(g.status())


def cmd_run(a):
    check_doc_version()
    eng = SignalEngine(DEFAULT_SPEC, OandaFeed(), mode=a.mode)
    reasons = eng.gate.allowed(a.mode)
    if reasons:
        print("WARNING: gate not satisfied — every setup will be reported as NO SIGNAL:\n  - "
              + "\n  - ".join(reasons), flush=True)
    eng.run_forever(a.poll)


def cmd_replay(a):
    """Drive the real-time engine over stored history. Output is labelled REPLAY."""
    ds = pipeline.load_dataset(a.data, DEFAULT_SPEC)
    data = {k: df for k, (df, _) in ds.items()}
    t = pd.Timestamp(a.start, tz="UTC") + pd.Timedelta(seconds=90)
    end = pd.Timestamp(a.end, tz="UTC")
    clock = SimClock(t)
    store = Store(state_dir() / "replay")
    eng = SignalEngine(DEFAULT_SPEC, ReplayFeed(data, clock), mode="replay", clock=clock, store=store,
                       enforce_gate=False)
    n_sig = n = 0
    while clock.t < end:
        for rec in eng.step():
            n += 1
            n_sig += rec.get("outcome") == "SIGNAL"
        clock.t += pd.Timedelta(seconds=45)
        for rec in eng.step():  # second poll in the same bar captures the "reaction delay" quote
            n += 1
        clock.t += pd.Timedelta(hours=1) - pd.Timedelta(seconds=45)
    closed = store.trades("replay", "closed")
    out({"decisions": n, "signals": n_sig, "closed_virtual_trades": len(closed),
         "state_dir": str(store.dir), "kill": store.killed()})


def cmd_kill(a):
    Store().kill(a.reason or "manual", "manual")
    print("kill switch engaged")


def cmd_resume(a):
    Store().resume()
    print("kill switch cleared — review audit.jsonl before resuming")


def cmd_status(a):
    st = Store()
    out({"gate": Gate(DEFAULT_SPEC).status(), "kill_switch": st.killed(),
         "paper_signals": len(st.signals("paper")), "live_signals": len(st.signals("live")),
         "trials_recorded": len(load_trials())})


def cmd_compare(a):
    df_a, _ = load_csv(a.a)
    df_b, _ = load_csv(a.b)
    out(compare_feeds(df_a, df_b, a.instrument).__dict__)


def main(argv=None):
    p = argparse.ArgumentParser(prog="fxbot", description="Gated FX signal bot (no order placement)")
    p.add_argument("--data", default=str(DATA_DIR))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("spec").set_defaults(f=cmd_spec)
    s = sub.add_parser("fetch")
    s.add_argument("--start"), s.add_argument("--end"), s.add_argument("--instruments", nargs="*")
    s.set_defaults(f=cmd_fetch)
    s = sub.add_parser("synth")
    s.add_argument("--start", default="2015-01-01"), s.add_argument("--end", default="2025-12-31")
    s.add_argument("--seed", type=int, default=1)
    s.set_defaults(f=cmd_synth)
    sub.add_parser("validate").set_defaults(f=cmd_validate)
    s = sub.add_parser("backtest")
    s.add_argument("--start"), s.add_argument("--end"), s.add_argument("--cost-mult", type=float, default=1.0)
    s.add_argument("--trades", help="write trade list CSV")
    s.add_argument("--i-understand-holdout", action="store_true")
    s.set_defaults(f=cmd_backtest)
    s = sub.add_parser("criteria")
    s.add_argument("action", choices=["show", "lock"])
    s.set_defaults(f=cmd_criteria)
    s = sub.add_parser("gate")
    s.add_argument("stage", choices=["status", "data", "backtest", "stress", "holdout", "paper"])
    s.set_defaults(f=cmd_gate)
    s = sub.add_parser("enable")
    s.add_argument("--live", action="store_true"), s.add_argument("--disable", action="store_true")
    s.set_defaults(f=cmd_enable)
    s = sub.add_parser("run")
    s.add_argument("--mode", choices=["paper", "live"], default="paper")
    s.add_argument("--poll", type=int)
    s.set_defaults(f=cmd_run)
    s = sub.add_parser("replay")
    s.add_argument("--start", required=True), s.add_argument("--end", required=True)
    s.set_defaults(f=cmd_replay)
    s = sub.add_parser("kill")
    s.add_argument("--reason")
    s.set_defaults(f=cmd_kill)
    sub.add_parser("resume").set_defaults(f=cmd_resume)
    sub.add_parser("status").set_defaults(f=cmd_status)
    s = sub.add_parser("compare-feeds")
    s.add_argument("a"), s.add_argument("b"), s.add_argument("--instrument", required=True)
    s.set_defaults(f=cmd_compare)
    a = p.parse_args(argv)
    a.f(a)


if __name__ == "__main__":
    main()
