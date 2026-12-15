"""Alert delivery: console, JSONL file, optional webhook and Telegram."""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

from .registry import state_dir


def _px(a: dict, v: float) -> str:
    return f"{v:.3f}" if a["instrument"].endswith("JPY") else f"{v:.5f}"


def format_alert(a: dict) -> str:
    banner = {"live": "LIVE SIGNAL", "paper": "PAPER SIGNAL (do not trade)",
              "replay": "REPLAY — NOT A SIGNAL"}[a["mode"]]
    lines = [
        f"=== {banner}: {a['direction']} {a['instrument']} ===",
        f"Bar {a['bar_time']} closed {a['decision_time']} · alerted {a['alerted_at']}",
        f"Strategy {a['strategy']} v{a['spec_version']} (hash {a['spec_hash'][:12]})",
        f"Proposed entry {_px(a, a['proposed_entry'])} (market; quote {_px(a, a['quote_bid'])}/{_px(a, a['quote_ask'])})",
        f"Stop {_px(a, a['stop'])} · Target {_px(a, a['target'])} · Time exit after {a['time_exit_bars']} bars "
        f"(by {a['time_exit_by']}) · flat before weekend",
        f"Size {a['units']:,} units · risk ${a['risk_usd']:,.2f} ({a['risk_pct']:.2%} of virtual equity)",
        "Why:",
        *[f"  - {c['name']}: {c['detail']}" for c in a["conditions"]],
        "Assumptions:",
        *[f"  - {x}" for x in a["assumptions"]],
        "Checks passed: " + ", ".join(c["name"] for c in a["checks"] if c["passed"]),
        *[f"  NOTE {c['name']}: {c['detail']}" for c in a["checks"] if "NOT ENFORCED" in c["detail"]],
    ]
    return "\n".join(lines)


def send(alert: dict, log_dir=None, echo: bool = True) -> list[str]:
    """Deliver an alert. Returns delivery errors (empty if all channels succeeded)."""
    errors = []
    text = format_alert(alert)
    if echo:
        print(text, flush=True)
    with open((log_dir or state_dir()) / "alerts.jsonl", "a") as f:
        f.write(json.dumps(alert, default=str) + "\n")
    if alert["mode"] == "replay":
        return errors
    hook = os.environ.get("FXBOT_WEBHOOK_URL")
    if hook:
        try:
            req = urllib.request.Request(hook, data=json.dumps({"text": text, "alert": alert}, default=str).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # noqa: BLE001
            errors.append(f"webhook: {e}")
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=10).read()
        except Exception as e:  # noqa: BLE001
            errors.append(f"telegram: {e}")
    return errors
