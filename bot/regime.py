""
from __future__ import annotations
import pandas as pd

from bot.swings import atr

def atr_regime_ratio(df: pd.DataFrame, fast: int = 14, slow: int = 50) -> float:
    ""
    if df is None or df.empty or len(df) < slow + 1:
        return 1.0
    atr_fast = float(atr(df, fast).iloc[-1])
    atr_slow = float(atr(df, slow).iloc[-1])
    if atr_slow <= 0:
        return 1.0
    return atr_fast / atr_slow

def is_sideways(df: pd.DataFrame, threshold: float = 0.7,
                fast: int = 14, slow: int = 50) -> bool:
    ""
    return atr_regime_ratio(df, fast, slow) < threshold
