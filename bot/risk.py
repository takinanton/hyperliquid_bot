""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import pandas as pd

from bot.config import EMA_LENGTH, Settings
from bot.detector import PatternSignal
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from bot.exchange import AssetMeta

log = logging.getLogger(__name__)

def higher_tf_trend(df_higher: pd.DataFrame) -> str:
    ""
    if df_higher is None or df_higher.empty or len(df_higher) < EMA_LENGTH:
        return "unknown"
    ema = df_higher["Close"].ewm(span=EMA_LENGTH, adjust=False).mean()
    last_close = float(df_higher["Close"].iloc[-1])
    last_ema = float(ema.iloc[-1])
    return "long" if last_close > last_ema else "short"

def is_funding_blocked(funding_hourly: float, direction: str, threshold: float) -> bool:
    ""
    if abs(funding_hourly * 8) <= threshold:
        return False
    if funding_hourly > 0 and direction == "long":
        return True
    if funding_hourly < 0 and direction == "short":
        return True
    return False

def is_countertrend(direction: str, higher_trend: str) -> bool:
    return higher_trend != "unknown" and direction != higher_trend

def required_rr(direction: str, higher_trend: str, settings: Settings) -> float:
    return settings.min_rr_countertrend if is_countertrend(direction, higher_trend) else settings.min_rr

_BTC_BULL_BLOCKED_PATTERNS: frozenset[str] = frozenset({"flag_short", "123_short"})

def is_btc_regime_blocked(pattern: str, coin: str, btc_4h_trend: str) -> tuple[bool, str | None]:
    ""
    if pattern not in _BTC_BULL_BLOCKED_PATTERNS:
        return False, None
    if coin.startswith("xyz:"):
        return False, None
    if btc_4h_trend != "long":
        return False, None
    return True, "..."

@dataclass
class SizeResult:
    size: float
    risk_dollars: float
    leverage: int
    notional: float

def compute_size(
    signal: PatternSignal,
    asset: AssetMeta,
    account_value: float,
    settings: Settings,
    risk_multiplier: float = 1.0,
    liquidity_cap_notional: float | None = None,
) -> SizeResult | None:
    ""
    risk_per_unit = abs(signal.entry - signal.stop_loss)
    if risk_per_unit <= 0 or signal.entry <= 0:
        return None

    risk_dollars = account_value * settings.risk_per_trade * risk_multiplier
    leverage = asset.max_leverage if settings.leverage_mode == "max" else 1

    size_by_risk = risk_dollars / risk_per_unit
    size_by_leverage = (account_value * leverage) / signal.entry

    size = min(size_by_risk, size_by_leverage)

    if liquidity_cap_notional is not None and liquidity_cap_notional > 0:
        size_by_liquidity = liquidity_cap_notional / signal.entry
        size = min(size, size_by_liquidity)

    size = _round_size(size, asset.sz_decimals)

    if size <= 0:
        return None

    notional = size * signal.entry

    actual_risk = size * risk_per_unit
    return SizeResult(size=size, risk_dollars=actual_risk, leverage=leverage, notional=notional)

def _round_size(size: float, sz_decimals: int) -> float:
    if size <= 0:
        return 0.0
    factor = 10**sz_decimals
    return math.floor(size * factor) / factor

def check_liq_vs_sl(
    direction: str,
    sl_px: float,
    liq_px: float | None,
    margin_mode: str,
    entry_px: float,
    buffer_pct: float = 0.3,
) -> tuple[str, str]:
    ""
    if liq_px is None or liq_px <= 0:
        return "ok", "..."
    sl_dist = abs(entry_px - sl_px)
    if sl_dist <= 0:
        return "ok", "..."

    if direction == "long":
        sl_minus_liq = sl_px - liq_px
    else:
        sl_minus_liq = liq_px - sl_px
    is_isolated = margin_mode.lower() == "isolated"
    if sl_minus_liq <= 0:
        sev = "critical" if is_isolated else "warn"
        return sev, (
            "..."
            "..."
        )
    buffer_ratio = sl_minus_liq / sl_dist
    if buffer_ratio < buffer_pct:
        sev = "critical" if is_isolated else "warn"
        return sev, (
            f"{margin_mode} {direction}: SL→liq buffer {buffer_ratio*100:.0f}% < "
            "..."
            f"entry={entry_px:.6f})"
        )
    return "ok", f"SL→liq buffer {buffer_ratio*100:.0f}% ≥ {buffer_pct*100:.0f}%"
