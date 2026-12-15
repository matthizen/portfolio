"""Versioned strategy parameters. Must stay in step with STRATEGY.md."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

SPEC_VERSION = "1.0.0"
STRATEGY_NAME = "H1 Trend Pullback"
ROOT = Path(__file__).resolve().parent.parent
SPEC_DOC = ROOT / "STRATEGY.md"

INSTRUMENTS = ("EUR_USD", "GBP_USD", "USD_JPY")
GRANULARITY = "H1"
BAR_SECONDS = 3600


@dataclass(frozen=True)
class StrategyParams:
    ema_fast: int = 50
    ema_slow: int = 200
    rsi_len: int = 14
    atr_len: int = 14
    rsi_long_trigger: float = 40.0
    rsi_short_trigger: float = 60.0
    stop_atr: float = 1.5
    target_atr: float = 2.5
    max_hold_bars: int = 48
    warmup_bars: int = 600


@dataclass(frozen=True)
class RiskParams:
    risk_per_trade: float = 0.005
    max_open_positions: int = 2
    max_positions_per_instrument: int = 1
    max_total_open_risk: float = 0.015
    daily_loss_limit: float = 0.02
    max_drawdown_kill: float = 0.10
    min_units: int = 1000
    unit_step: int = 1000


@dataclass(frozen=True)
class MarketFilters:
    max_spread_pips: dict = field(
        default_factory=lambda: {"EUR_USD": 1.5, "GBP_USD": 2.0, "USD_JPY": 1.8}
    )
    max_spread_atr_frac: float = 0.10
    rollover_block_hours_utc: tuple = (21, 22)  # decision-time hours blocked
    friday_entry_cutoff_hour_utc: int = 18
    friday_flat_hour_utc: int = 20  # exit after bar closing at this hour
    bars_after_gap_blocked: int = 3
    max_data_age_seconds: int = 900
    max_quote_age_seconds: int = 60


@dataclass(frozen=True)
class CostModel:
    commission_per_million_usd: float = 35.0  # per side
    slippage_pips: float = 0.2
    slippage_pips_per_million: float = 0.1
    financing_pips_per_night: float = 0.3
    reject_prob: float = 0.01
    max_units_per_fill: int = 5_000_000
    seed: int = 7

    def scaled(self, mult: float) -> "CostModel":
        return replace(
            self,
            commission_per_million_usd=self.commission_per_million_usd * mult,
            slippage_pips=self.slippage_pips * mult,
            slippage_pips_per_million=self.slippage_pips_per_million * mult,
            financing_pips_per_night=self.financing_pips_per_night * mult,
        )


@dataclass(frozen=True)
class Spec:
    version: str = SPEC_VERSION
    strategy: StrategyParams = field(default_factory=StrategyParams)
    risk: RiskParams = field(default_factory=RiskParams)
    filters: MarketFilters = field(default_factory=MarketFilters)
    costs: CostModel = field(default_factory=CostModel)
    instruments: tuple = INSTRUMENTS

    def to_dict(self) -> dict:
        return asdict(self)

    def hash(self) -> str:
        """Hash of the written spec plus every parameter. Any change → new hash."""
        h = hashlib.sha256()
        h.update(SPEC_DOC.read_bytes() if SPEC_DOC.exists() else b"")
        h.update(json.dumps(self.to_dict(), sort_keys=True, default=list).encode())
        return h.hexdigest()

    def with_strategy(self, **kw) -> "Spec":
        return replace(self, strategy=replace(self.strategy, **kw))

    def with_costs(self, costs: CostModel) -> "Spec":
        return replace(self, costs=costs)


DEFAULT_SPEC = Spec()


def check_doc_version() -> None:
    text = SPEC_DOC.read_text()
    if f"Spec version: {SPEC_VERSION}" not in text:
        raise RuntimeError(
            f"STRATEGY.md does not declare spec version {SPEC_VERSION}; "
            "update the document and the code together."
        )


def pip_size(instrument: str) -> float:
    return 0.01 if instrument.endswith("JPY") else 0.0001


def quote_to_usd(instrument: str, price: float) -> float:
    """Multiplier converting an amount in the quote currency into USD."""
    base, quote = instrument.split("_")
    if quote == "USD":
        return 1.0
    if base == "USD":
        return 1.0 / price
    raise ValueError(f"{instrument} excluded: no USD leg")


def notional_usd(instrument: str, units: float, price: float) -> float:
    base, _ = instrument.split("_")
    return abs(units) if base == "USD" else abs(units) * price
