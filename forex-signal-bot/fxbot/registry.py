"""Append-only trial registry and the stage gate.

Every backtest variation (parameters, instruments, dates, costs) is recorded, so
the number of things tried is known when judging the best-looking result.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .spec import ROOT, Spec

STATE_DIR = Path(os.environ.get("FXBOT_STATE_DIR", ROOT / "state"))
CRITERIA_FILE = Path(os.environ.get("FXBOT_CRITERIA", ROOT / "config" / "acceptance_criteria.json"))
STAGES = ("data", "backtest_dev", "stress", "holdout", "paper")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def state_dir() -> Path:
    d = Path(os.environ.get("FXBOT_STATE_DIR", STATE_DIR))
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ trials
def log_trial(kind: str, spec: Spec, instruments: list[str], period: list[str],
              data_hashes: dict, metrics: dict, cost_multiplier: float = 1.0, note: str = "") -> str:
    tid = uuid.uuid4().hex[:12]
    rec = {"trial_id": tid, "at": now_iso(), "kind": kind, "spec_version": spec.version,
           "spec_hash": spec.hash(), "params": spec.to_dict()["strategy"],
           "instruments": instruments, "period": period, "data_hashes": data_hashes,
           "cost_multiplier": cost_multiplier, "metrics": metrics, "note": note}
    with open(state_dir() / "trials.jsonl", "a") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    return tid


def load_trials() -> list[dict]:
    p = state_dir() / "trials.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


# ------------------------------------------------------------------ criteria
def load_criteria() -> dict:
    return json.loads(Path(os.environ.get("FXBOT_CRITERIA", CRITERIA_FILE)).read_text())


def criteria_hash() -> str:
    return hashlib.sha256(Path(os.environ.get("FXBOT_CRITERIA", CRITERIA_FILE)).read_bytes()).hexdigest()


# ------------------------------------------------------------------ gate
class Gate:
    """Per-spec-hash record of which pre-live stages passed, with evidence."""

    def __init__(self, spec: Spec):
        self.spec = spec
        self.path = state_dir() / f"gate_{spec.version}.json"
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2, default=str))

    # -- locking
    def lock(self) -> None:
        if self.data.get("spec_hash") == self.spec.hash() and self.data.get("criteria_hash"):
            if self.data["criteria_hash"] != criteria_hash():
                raise RuntimeError("Criteria already locked for this spec and the file has since changed. "
                                   "Bump the spec version to start a new, honest evaluation.")
            return
        self.data = {"spec_version": self.spec.version, "spec_hash": self.spec.hash(),
                     "criteria_hash": criteria_hash(), "locked_at": now_iso(),
                     "stages": {}, "holdout_evaluations": 0, "enabled": False, "live_enabled": False}
        self.save()

    def problems(self) -> list[str]:
        out = []
        if not self.data:
            return ["criteria not locked (run `fxbot criteria lock`)"]
        if self.data.get("spec_hash") != self.spec.hash():
            out.append("spec changed since gate was created: evidence is stale, re-run all stages")
        if self.data.get("criteria_hash") != criteria_hash():
            out.append("acceptance criteria changed after lock: evidence invalid")
        return out

    def record(self, stage: str, passed: bool, evidence: dict) -> None:
        if self.problems():
            raise RuntimeError("; ".join(self.problems()))
        self.data["stages"][stage] = {"passed": passed, "at": now_iso(), "evidence": evidence}
        self.save()

    def passed(self, stage: str) -> bool:
        return bool(self.data.get("stages", {}).get(stage, {}).get("passed"))

    def note_holdout_evaluation(self) -> int:
        self.data["holdout_evaluations"] = self.data.get("holdout_evaluations", 0) + 1
        self.save()
        return self.data["holdout_evaluations"]

    def set_enabled(self, enabled: bool, live: bool = False) -> None:
        self.data["enabled"] = enabled
        self.data["live_enabled"] = live and enabled
        self.save()

    def allowed(self, mode: str) -> list[str]:
        """Reasons signals are NOT allowed in `mode` ('paper' or 'live'); empty = allowed."""
        reasons = self.problems()
        if reasons:
            return reasons
        need = STAGES[:4] if mode == "paper" else STAGES
        reasons += [f"stage '{s}' not passed" for s in need if not self.passed(s)]
        if not self.data.get("enabled"):
            reasons.append("strategy disabled (run `fxbot enable`)")
        if mode == "live" and not self.data.get("live_enabled"):
            reasons.append("live signals not enabled (run `fxbot enable --live` after paper passes)")
        return reasons

    def status(self) -> dict:
        return {"spec_version": self.spec.version, "spec_hash": self.spec.hash()[:16],
                "locked_at": self.data.get("locked_at"), "problems": self.problems(),
                "stages": {s: self.data.get("stages", {}).get(s, {}).get("passed") for s in STAGES},
                "holdout_evaluations": self.data.get("holdout_evaluations", 0),
                "enabled": self.data.get("enabled", False),
                "live_enabled": self.data.get("live_enabled", False)}
