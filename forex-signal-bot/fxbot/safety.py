"""Pre-alert safety checks (every one must pass, otherwise: no signal)."""
from __future__ import annotations

from dataclasses import asdict, dataclass

import pandas as pd

from .data.model import Quote
from .data.validate import ValidationReport
from .strategy import Decision


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


def run_checks(*, now: pd.Timestamp, decision: Decision, quote: Quote, validation: ValidationReport,
               gate_reasons: list[str], enforce_gate: bool, risk_reasons: list[str], units: int,
               duplicate: bool, killed: dict | None, no_lookahead: bool, feed_consistent: bool,
               feed_detail: str, spec) -> list[Check]:
    f = spec.filters
    bar_age = (now - decision.decision_time).total_seconds()
    quote_age = (now - quote.time).total_seconds()
    conds_ok = decision.direction is not None and decision.conditions and all(c.passed for c in decision.conditions)
    expl = decision.explain()
    return [
        Check("kill_switch_off", killed is None, f"engaged: {killed['reason']}" if killed else "not engaged"),
        Check("data_fresh", 0 <= bar_age <= f.max_data_age_seconds and quote_age <= f.max_quote_age_seconds,
              f"bar closed {bar_age:.0f}s ago (max {f.max_data_age_seconds}), quote {quote_age:.0f}s old "
              f"(max {f.max_quote_age_seconds})"),
        Check("data_validated", validation.ok, validation.summary() + ("; " + "; ".join(validation.errors[:3]) if validation.errors else "")),
        Check("strategy_enabled_and_tested", not gate_reasons or not enforce_gate,
              "gate OK" if not gate_reasons else ("NOT ENFORCED (replay): " if not enforce_gate else "") + "; ".join(gate_reasons)),
        Check("no_lookahead", no_lookahead, "only bars closed at or before decision time were used"),
        Check("conditions_satisfied", bool(conds_ok) and not decision.blockers,
              "all trigger conditions true" if conds_ok else "conditions not met"),
        Check("market_open_and_liquid", quote.tradeable and not decision.blockers,
              ("tradeable" if quote.tradeable else "broker reports NOT tradeable")
              + (f"; {'; '.join(decision.blockers)}" if decision.blockers else f"; spread {decision.spread_pips:.2f} pips")),
        Check("feed_consistent", feed_consistent, feed_detail),
        Check("within_risk_limits", not risk_reasons and units > 0,
              "; ".join(risk_reasons) if risk_reasons else f"{units} units"),
        Check("not_duplicate", not duplicate, "already alerted for this setup" if duplicate else "new setup"),
        Check("explainable", bool(expl) and all(c.name in expl for c in decision.conditions),
              f"{len(decision.conditions)} conditions documented"),
    ]


def all_passed(checks: list[Check]) -> bool:
    return all(c.passed for c in checks)


def checks_dict(checks: list[Check]) -> list[dict]:
    return [asdict(c) for c in checks]
