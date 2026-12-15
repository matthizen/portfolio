"""Position sizing and portfolio limits (STRATEGY.md §6), shared by backtest and live."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .spec import RiskParams, quote_to_usd


@dataclass
class OpenRisk:
    instrument: str
    risk_usd: float


@dataclass
class BookState:
    equity: float
    peak_equity: float
    day_start_equity: float
    open_positions: list[OpenRisk] = field(default_factory=list)
    halted: bool = False


def size_units(instrument: str, equity: float, entry: float, stop: float, rp: RiskParams) -> tuple[int, float]:
    """Units so that a stop-out loses risk_per_trade of equity. Returns (units, risk_usd)."""
    per_unit = abs(entry - stop) * quote_to_usd(instrument, entry)
    if per_unit <= 0:
        return 0, 0.0
    raw = equity * rp.risk_per_trade / per_unit
    units = int(math.floor(raw / rp.unit_step + 1e-9) * rp.unit_step)
    if units < rp.min_units:
        return 0, 0.0
    return units, units * per_unit


def check_new_trade(book: BookState, instrument: str, risk_usd: float, rp: RiskParams) -> list[str]:
    """Reasons a new trade would breach limits; empty list means allowed."""
    reasons = []
    if book.halted:
        reasons.append("drawdown kill switch engaged")
    dd = 1 - book.equity / book.peak_equity if book.peak_equity > 0 else 0
    if dd >= rp.max_drawdown_kill:
        reasons.append(f"drawdown {dd:.2%} >= kill level {rp.max_drawdown_kill:.0%}")
    day_loss = 1 - book.equity / book.day_start_equity if book.day_start_equity > 0 else 0
    if day_loss >= rp.daily_loss_limit:
        reasons.append(f"daily loss {day_loss:.2%} >= limit {rp.daily_loss_limit:.0%}")
    if len(book.open_positions) >= rp.max_open_positions:
        reasons.append(f"{len(book.open_positions)} open positions >= max {rp.max_open_positions}")
    same = sum(1 for p in book.open_positions if p.instrument == instrument)
    if same >= rp.max_positions_per_instrument:
        reasons.append(f"already {same} position(s) in {instrument}")
    total = sum(p.risk_usd for p in book.open_positions) + risk_usd
    if book.equity > 0 and total / book.equity > rp.max_total_open_risk + 1e-12:
        reasons.append(f"total open risk {total / book.equity:.2%} > {rp.max_total_open_risk:.1%}")
    return reasons
