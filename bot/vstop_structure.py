""
from __future__ import annotations

import pandas as pd

from bot.swings import Swing, SwingKind

def find_structure_exit(
    df: pd.DataFrame,
    swings: list[Swing],
    direction: str,
    entry_idx: int,
    initial_stop: float,
    buffer_pct: float = 0.003,
    swing_confirm_lag: int = 3,
    max_holding_bars: int = 200,
) -> tuple[int, float, str]:
    ""
    if entry_idx >= len(df) - 1:
        return entry_idx, float(df.iloc[entry_idx]["Close"]), "timeout"

    current_stop = initial_stop

    swings_sorted = sorted(swings, key=lambda s: s.idx)
    next_swing_idx = 0

    end_bar = min(entry_idx + max_holding_bars, len(df))
    for i in range(entry_idx + 1, end_bar):

        confirm_cutoff = i - swing_confirm_lag
        while next_swing_idx < len(swings_sorted):
            s = swings_sorted[next_swing_idx]
            if s.idx > confirm_cutoff:
                break

            if s.idx > entry_idx:
                if direction == "long" and s.kind == SwingKind.LOW:
                    candidate = s.price * (1 - buffer_pct)
                    if candidate > current_stop:
                        current_stop = candidate
                elif direction == "short" and s.kind == SwingKind.HIGH:
                    candidate = s.price * (1 + buffer_pct)
                    if candidate < current_stop:
                        current_stop = candidate
            next_swing_idx += 1

        bar = df.iloc[i]
        o = float(bar["Open"])
        if direction == "long":
            if o < current_stop:
                return i, o, "gap_through_stop"
            l = float(bar["Low"])
            if l <= current_stop:
                return i, current_stop, "wick_stop"
        else:
            if o > current_stop:
                return i, o, "gap_through_stop"
            h = float(bar["High"])
            if h >= current_stop:
                return i, current_stop, "wick_stop"

    last_idx = end_bar - 1
    return last_idx, float(df.iloc[last_idx]["Close"]), "timeout"
