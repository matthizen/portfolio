"""Persistent state: sent signals (dedup), paper/virtual trades, audit log, kill switch."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pandas as pd

from .registry import now_iso, state_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
  setup_key TEXT PRIMARY KEY, instrument TEXT, direction TEXT, bar_time TEXT,
  decision_time TEXT, alerted_at TEXT, mode TEXT, spec_version TEXT, spec_hash TEXT,
  feed_consistent INTEGER, payload TEXT);
CREATE TABLE IF NOT EXISTS trades (
  setup_key TEXT PRIMARY KEY, instrument TEXT, mode TEXT, status TEXT,
  bar_time TEXT, alerted_at TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS processed (instrument TEXT, mode TEXT, last_bar TEXT,
  PRIMARY KEY (instrument, mode));
"""


class Store:
    def __init__(self, path: Path | None = None):
        self.dir = state_dir() if path is None else Path(path)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.dir / "signals.sqlite")
        self.db.executescript(SCHEMA)

    # -------------------------------------------------- dedup + signals
    @staticmethod
    def setup_key(instrument: str, direction: str, bar_time, spec_hash: str) -> str:
        return f"{instrument}|{direction}|{pd.Timestamp(bar_time).isoformat()}|{spec_hash[:16]}"

    def has_signal(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM signals WHERE setup_key=?", (key,)).fetchone() is not None

    def add_signal(self, key: str, payload: dict, mode: str, feed_consistent: bool) -> None:
        self.db.execute("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            key, payload["instrument"], payload["direction"], payload["bar_time"],
            payload["decision_time"], payload["alerted_at"], mode, payload["spec_version"],
            payload["spec_hash"], int(feed_consistent), json.dumps(payload, default=str)))
        self.db.commit()

    def signals(self, mode: str) -> list[dict]:
        cur = self.db.execute("SELECT payload, feed_consistent FROM signals WHERE mode=? ORDER BY alerted_at", (mode,))
        return [{**json.loads(p), "feed_consistent": bool(f)} for p, f in cur.fetchall()]

    # -------------------------------------------------- virtual trades
    def put_trade(self, key: str, instrument: str, mode: str, status: str, bar_time: str,
                  alerted_at: str, state: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO trades VALUES (?,?,?,?,?,?,?)",
                        (key, instrument, mode, status, bar_time, alerted_at, json.dumps(state, default=str)))
        self.db.commit()

    def trades(self, mode: str, status: str | None = None, instrument: str | None = None) -> list[dict]:
        q, args = "SELECT setup_key, instrument, status, bar_time, alerted_at, state FROM trades WHERE mode=?", [mode]
        if status:
            q, args = q + " AND status=?", args + [status]
        if instrument:
            q, args = q + " AND instrument=?", args + [instrument]
        rows = self.db.execute(q + " ORDER BY alerted_at", args).fetchall()
        return [{"setup_key": k, "instrument": i, "status": s, "bar_time": b, "alerted_at": a,
                 "state": json.loads(st)} for k, i, s, b, a, st in rows]

    # -------------------------------------------------- progress
    def last_processed(self, instrument: str, mode: str) -> pd.Timestamp | None:
        r = self.db.execute("SELECT last_bar FROM processed WHERE instrument=? AND mode=?",
                            (instrument, mode)).fetchone()
        return pd.Timestamp(r[0]) if r else None

    def set_processed(self, instrument: str, mode: str, bar_time) -> None:
        self.db.execute("INSERT OR REPLACE INTO processed VALUES (?,?,?)",
                        (instrument, mode, pd.Timestamp(bar_time).isoformat()))
        self.db.commit()

    # -------------------------------------------------- audit + alerts log
    def audit(self, record: dict) -> None:
        with open(self.dir / "audit.jsonl", "a") as f:
            f.write(json.dumps({"logged_at": now_iso(), **record}, default=str) + "\n")

    # -------------------------------------------------- kill switch
    @property
    def kill_path(self) -> Path:
        return self.dir / "KILL"

    def killed(self) -> dict | None:
        return json.loads(self.kill_path.read_text()) if self.kill_path.exists() else None

    def kill(self, reason: str, mode: str = "") -> None:
        if self.killed():
            return
        rec = {"at": now_iso(), "reason": reason, "mode": mode}
        self.kill_path.write_text(json.dumps(rec))
        with open(self.dir / "kill_events.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")

    def resume(self) -> None:
        if self.kill_path.exists():
            self.kill_path.unlink()

    def kill_events(self) -> list[dict]:
        p = self.dir / "kill_events.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
