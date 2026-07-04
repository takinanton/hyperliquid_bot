""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

import os

INITIAL_BUFFER_PCT = float(os.environ.get("INITIAL_BUFFER_PCT", "0.0001"))
_LONG_FACTOR = 1.0 - INITIAL_BUFFER_PCT
_SHORT_FACTOR = 1.0 + INITIAL_BUFFER_PCT

from bot.swings import (
    Swing,
    SwingKind,
    Trend,
    classify_trend,
    find_swings,
)

@dataclass
class Signal:
    ""
    coin: str
    timeframe: str
    pattern: str
    direction: str
    detected_at: str
    bar_index: int

    entry: float
    stop_loss: float
    take_profits: list[float] = field(default_factory=list)
    rr: float = 0.0

    higher_trend: str = ""
    correction_pct: float = 0.0
    swing_points: list[tuple[int, float, str]] = field(default_factory=list)
    notes: str = ""

def _rr_weighted(entry: float, stop: float, tps: list[float]) -> float:
    ""
    if not tps:
        return 0.0
    risk = abs(entry - stop)
    if risk == 0:
        return 0.0
    if len(tps) == 1:
        return abs(tps[0] - entry) / risk
    return (0.5 * abs(tps[0] - entry) + 0.5 * abs(tps[1] - entry)) / risk

def detect_flag(
    df: pd.DataFrame,
    swings: list[Swing],
    higher_trend: Trend,
    coin: str,
    timeframe: str,
) -> Signal | None:
    ""
    if higher_trend not in (Trend.UP, Trend.DOWN):
        return None
    if len(swings) < 4:
        return None
    if df.empty:
        return None

    last_idx = len(df) - 1
    current_close = float(df["Close"].iloc[last_idx])
    detected_at = df["time"].iloc[last_idx].isoformat()

    if higher_trend == Trend.UP:

        if swings[-1].kind != SwingKind.LOW:

            return None
        flag_low = swings[-1]

        if len(swings) < 4:
            return None

        chain = swings[-6:] if len(swings) >= 6 else swings[-4:]

        if chain[0].kind != SwingKind.LOW:
            chain = chain[1:]
        if len(chain) < 3 or chain[0].kind != SwingKind.LOW:
            return None

        point_0 = chain[0]

        highs_after = [s for s in chain if s.kind == SwingKind.HIGH and s.idx > point_0.idx]
        if not highs_after:
            return None
        point_1 = max(highs_after, key=lambda s: s.price)
        impulse_size = point_1.price - point_0.price
        if impulse_size <= 0:
            return None

        if flag_low.price <= point_0.price:
            return None
        correction_size = point_1.price - flag_low.price

        impulse_bars = max(1, point_1.idx - point_0.idx)
        correction_bars = max(1, flag_low.idx - point_1.idx)
        if correction_bars > impulse_bars * 1.5:
            return None

        retr = correction_size / impulse_size
        if retr < 0.30 or retr > 0.85:
            return None

        flag_highs = [s for s in chain if s.kind == SwingKind.HIGH and point_1.idx < s.idx < flag_low.idx]
        if flag_highs:
            breakout_level = max(s.price for s in flag_highs) * 1.001
        else:
            breakout_level = point_1.price * 1.001

        if current_close < breakout_level * 0.97 or current_close > breakout_level * 1.03:
            return None
        entry = current_close

        stop_loss = flag_low.price * _LONG_FACTOR

        if entry <= stop_loss:
            return None

        tp1 = breakout_level + impulse_size * 0.618
        tp2 = breakout_level + impulse_size * 1.0

        rr = _rr_weighted(entry, stop_loss, [tp1, tp2])
        return Signal(
            coin=coin,
            timeframe=timeframe,
            pattern="flag_long",
            direction="long",
            detected_at=detected_at,
            bar_index=last_idx,
            entry=entry,
            stop_loss=stop_loss,
            take_profits=[tp1, tp2],
            rr=rr,
            higher_trend="up",
            correction_pct=retr,
            swing_points=[(point_0.idx, point_0.price, "0"), (point_1.idx, point_1.price, "1"),
                          (flag_low.idx, flag_low.price, "5")],
            notes=f"impulse={impulse_size:.4f} corr={correction_size:.4f}",
        )

    else:
        if swings[-1].kind != SwingKind.HIGH:
            return None
        flag_high = swings[-1]
        chain = swings[-6:] if len(swings) >= 6 else swings[-4:]
        if chain[0].kind != SwingKind.HIGH:
            chain = chain[1:]
        if len(chain) < 3 or chain[0].kind != SwingKind.HIGH:
            return None

        point_0 = chain[0]
        lows_after = [s for s in chain if s.kind == SwingKind.LOW and s.idx > point_0.idx]
        if not lows_after:
            return None
        point_1 = min(lows_after, key=lambda s: s.price)
        impulse_size = point_0.price - point_1.price
        if impulse_size <= 0:
            return None

        if flag_high.price >= point_0.price:
            return None
        correction_size = flag_high.price - point_1.price
        impulse_bars = max(1, point_1.idx - point_0.idx)
        correction_bars = max(1, flag_high.idx - point_1.idx)
        if correction_bars > impulse_bars * 1.5:
            return None
        retr = correction_size / impulse_size
        if retr < 0.30 or retr > 0.85:
            return None

        flag_lows = [s for s in chain if s.kind == SwingKind.LOW and point_1.idx < s.idx < flag_high.idx]
        if flag_lows:
            breakout_level = min(s.price for s in flag_lows) * 0.999
        else:
            breakout_level = point_1.price * 0.999

        if current_close > breakout_level * 1.03 or current_close < breakout_level * 0.97:
            return None
        entry = current_close

        stop_loss = flag_high.price * _SHORT_FACTOR

        if entry >= stop_loss:
            return None
        tp1 = breakout_level - impulse_size * 0.618
        tp2 = breakout_level - impulse_size * 1.0

        rr = _rr_weighted(entry, stop_loss, [tp1, tp2])
        return Signal(
            coin=coin,
            timeframe=timeframe,
            pattern="flag_short",
            direction="short",
            detected_at=detected_at,
            bar_index=last_idx,
            entry=entry,
            stop_loss=stop_loss,
            take_profits=[tp1, tp2],
            rr=rr,
            higher_trend="down",
            correction_pct=retr,
            swing_points=[(point_0.idx, point_0.price, "0"), (point_1.idx, point_1.price, "1"),
                          (flag_high.idx, flag_high.price, "5")],
            notes=f"impulse={impulse_size:.4f} corr={correction_size:.4f}",
        )

def detect_triangle(
    df: pd.DataFrame,
    swings: list[Swing],
    higher_trend: Trend,
    coin: str,
    timeframe: str,
) -> Signal | None:
    if higher_trend not in (Trend.UP, Trend.DOWN) or len(swings) < 6 or df.empty:
        return None

    last_idx = len(df) - 1
    current_close = float(df["Close"].iloc[last_idx])
    detected_at = df["time"].iloc[last_idx].isoformat()

    s = swings[-6:]
    p0, p1, p2, p3, p4, p5 = s

    if higher_trend == Trend.UP:
        expected = [SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH]
    else:
        expected = [SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW]
    if [pt.kind for pt in s] != expected:
        return None

    moves = [abs(s[i + 1].price - s[i].price) for i in range(5)]
    if any(m == 0 for m in moves):
        return None
    for i in range(1, 5):
        if moves[i] < 0.5 * moves[i - 1]:
            return None

    if higher_trend == Trend.UP:
        breakout_level = p5.price * 1.001
        stop_loss = p4.price * _LONG_FACTOR
        target_size = abs(p1.price - p2.price)
        tp1 = breakout_level + 0.618 * target_size
        tp2 = breakout_level + 1.0 * target_size
        direction = "long"
    else:
        breakout_level = p5.price * 0.999
        stop_loss = p4.price * _SHORT_FACTOR
        target_size = abs(p1.price - p2.price)
        tp1 = breakout_level - 0.618 * target_size
        tp2 = breakout_level - 1.0 * target_size
        direction = "short"

    if direction == "long" and (current_close < breakout_level * 0.97 or current_close > breakout_level * 1.03):
        return None
    if direction == "short" and (current_close > breakout_level * 1.03 or current_close < breakout_level * 0.97):
        return None
    entry = current_close

    if direction == "long" and entry <= stop_loss:
        return None
    if direction == "short" and entry >= stop_loss:
        return None

    rr = _rr_weighted(entry, stop_loss, [tp1, tp2])
    return Signal(
        coin=coin, timeframe=timeframe,
        pattern=f"triangle_{direction}",
        direction=direction, detected_at=detected_at, bar_index=last_idx,
        entry=entry, stop_loss=stop_loss, take_profits=[tp1, tp2], rr=rr,
        higher_trend=higher_trend.value,
        swing_points=[(p.idx, p.price, str(i)) for i, p in enumerate(s)],
        notes=f"target_size(1-2)={target_size:.4f}",
    )

def detect_wedge_v2(
    df: pd.DataFrame,
    swings: list[Swing],
    higher_trend: Trend,
    coin: str,
    timeframe: str,
) -> Signal | None:
    if higher_trend not in (Trend.UP, Trend.DOWN) or len(swings) < 5 or df.empty:
        return None

    last_idx = len(df) - 1
    current_close = float(df["Close"].iloc[last_idx])
    detected_at = df["time"].iloc[last_idx].isoformat()

    s = swings[-5:]
    p1, p2, p3, p4, p5 = s

    if higher_trend == Trend.UP:

        if [pt.kind for pt in s] != [SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH]:
            return None
        if not (p1.price > p3.price > p5.price):
            return None
        if not (p2.price > p4.price):
            return None

        if abs(p3.price - p2.price) <= abs(p5.price - p4.price):
            return None
        entry = p3.price * 1.001
        stop_loss = p4.price * _LONG_FACTOR

        tp1 = p1.price

        wedge_size = p1.price - p4.price
        tp2 = entry + wedge_size
        direction = "long"
    else:
        if [pt.kind for pt in s] != [SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW]:
            return None
        if not (p1.price < p3.price < p5.price):
            return None
        if not (p2.price < p4.price):
            return None
        if abs(p3.price - p2.price) <= abs(p5.price - p4.price):
            return None
        entry = p3.price * 0.999
        stop_loss = p4.price * _SHORT_FACTOR
        tp1 = p1.price
        wedge_size = p4.price - p1.price
        tp2 = entry - wedge_size
        direction = "short"

    if direction == "long" and (current_close < entry * 0.97 or current_close > entry * 1.03):
        return None
    if direction == "short" and (current_close > entry * 1.03 or current_close < entry * 0.97):
        return None

    rr = _rr_weighted(entry, stop_loss, [tp1, tp2])
    return Signal(
        coin=coin, timeframe=timeframe,
        pattern=f"wedge_{direction}",
        direction=direction, detected_at=detected_at, bar_index=last_idx,
        entry=entry, stop_loss=stop_loss, take_profits=[tp1, tp2], rr=rr,
        higher_trend=higher_trend.value,
        swing_points=[(p.idx, p.price, str(i + 1)) for i, p in enumerate(s)],
    )

def detect_hns_v2(
    df: pd.DataFrame,
    swings: list[Swing],
    higher_trend: Trend,
    coin: str,
    timeframe: str,
) -> Signal | None:
    if higher_trend not in (Trend.UP, Trend.DOWN) or len(swings) < 6 or df.empty:
        return None

    last_idx = len(df) - 1
    current_close = float(df["Close"].iloc[last_idx])
    detected_at = df["time"].iloc[last_idx].isoformat()

    s = swings[-6:]

    if higher_trend == Trend.DOWN:

        return None

    if higher_trend == Trend.UP:

        if len(s) < 5:
            return None

        lows = [(i, sw) for i, sw in enumerate(s) if sw.kind == SwingKind.LOW]
        if len(lows) < 3:
            return None
        head_pos, head_sw = min(lows, key=lambda x: x[1].price)

        rp_lows = [sw for i, sw in lows if i > head_pos]
        if not rp_lows:
            return None
        rp = rp_lows[-1]

        lp_lows = [sw for i, sw in lows if i < head_pos]
        if not lp_lows:
            return None
        lp = lp_lows[-1]

        highs_between = [sw for sw in s if sw.kind == SwingKind.HIGH and lp.idx < sw.idx < rp.idx]
        if len(highs_between) < 2:
            return None
        neck = sum(sw.price for sw in highs_between) / len(highs_between)
        head_to_neck = neck - head_sw.price
        if head_to_neck <= 0:
            return None
        lp_depth = (neck - lp.price) / head_to_neck
        rp_depth = (neck - rp.price) / head_to_neck
        if not (0.30 <= lp_depth <= 0.85) or not (0.30 <= rp_depth <= 0.85):
            return None

        entry = neck * 1.001
        stop_loss = rp.price * _LONG_FACTOR

        tp1 = entry + 0.618 * head_to_neck
        tp2 = entry + 1.0 * head_to_neck

        if current_close < entry * 0.97 or current_close > entry * 1.03:
            return None

        rr = _rr_weighted(entry, stop_loss, [tp1, tp2])
        return Signal(
            coin=coin, timeframe=timeframe,
            pattern="ihns_long",
            direction="long", detected_at=detected_at, bar_index=last_idx,
            entry=entry, stop_loss=stop_loss, take_profits=[tp1, tp2], rr=rr,
            higher_trend=higher_trend.value,
            swing_points=[(lp.idx, lp.price, "LP"), (head_sw.idx, head_sw.price, "head"), (rp.idx, rp.price, "RP")],
            notes=f"neck={neck:.4f} head_to_neck={head_to_neck:.4f}",
        )
    return None

def detect_double_v2(
    df: pd.DataFrame,
    swings: list[Swing],
    higher_trend: Trend,
    coin: str,
    timeframe: str,
) -> Signal | None:
    if higher_trend not in (Trend.UP, Trend.DOWN) or len(swings) < 4 or df.empty:
        return None

    last_idx = len(df) - 1
    current_close = float(df["Close"].iloc[last_idx])
    detected_at = df["time"].iloc[last_idx].isoformat()

    s = swings[-4:]

    if higher_trend == Trend.UP:

        if [p.kind for p in s] != [SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH]:
            return None
        p0, p1, p2, p3 = s

        leg_1_to_0 = p1.price - p0.price
        leg_1_to_2 = p1.price - p2.price
        if leg_1_to_0 <= 0 or leg_1_to_2 <= 0:
            return None
        ratio = leg_1_to_2 / leg_1_to_0
        if not (1.0 <= ratio <= 1.7):
            return None

        if p2.price <= p0.price * 0.98:

            return None

        leg_3_to_2 = p3.price - p2.price
        if leg_3_to_2 <= 0:
            return None
        entry = p3.price - 0.382 * leg_3_to_2
        stop_loss = p2.price * _LONG_FACTOR

        tp1 = entry + 1.0 * leg_3_to_2
        tp2 = entry + 1.618 * leg_3_to_2
        direction = "long"
    else:
        if [p.kind for p in s] != [SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW]:
            return None
        p0, p1, p2, p3 = s
        leg_1_to_0 = p0.price - p1.price
        leg_1_to_2 = p2.price - p1.price
        if leg_1_to_0 <= 0 or leg_1_to_2 <= 0:
            return None
        ratio = leg_1_to_2 / leg_1_to_0
        if not (1.0 <= ratio <= 1.7):
            return None
        if p2.price >= p0.price * 1.02:
            return None
        leg_3_to_2 = p2.price - p3.price
        if leg_3_to_2 <= 0:
            return None
        entry = p3.price + 0.382 * leg_3_to_2
        stop_loss = p2.price * _SHORT_FACTOR
        tp1 = entry - 1.0 * leg_3_to_2
        tp2 = entry - 1.618 * leg_3_to_2
        direction = "short"

    if direction == "long" and (current_close < entry * 0.97 or current_close > entry * 1.03):
        return None
    if direction == "short" and (current_close > entry * 1.03 or current_close < entry * 0.97):
        return None

    rr = _rr_weighted(entry, stop_loss, [tp1, tp2])
    pname = "double_bottom" if direction == "long" else "double_top"
    return Signal(
        coin=coin, timeframe=timeframe,
        pattern=pname, direction=direction,
        detected_at=detected_at, bar_index=last_idx,
        entry=entry, stop_loss=stop_loss, take_profits=[tp1, tp2], rr=rr,
        higher_trend=higher_trend.value,
        swing_points=[(p.idx, p.price, str(i)) for i, p in enumerate(s)],
    )

def detect_123(
    df: pd.DataFrame,
    swings: list[Swing],
    higher_trend: Trend,
    coin: str,
    timeframe: str,
) -> Signal | None:
    if higher_trend not in (Trend.UP, Trend.DOWN) or len(swings) < 3 or df.empty:
        return None

    last_idx = len(df) - 1
    current_close = float(df["Close"].iloc[last_idx])
    detected_at = df["time"].iloc[last_idx].isoformat()

    s = swings[-3:]

    if higher_trend == Trend.UP:

        if [pt.kind for pt in s] != [SwingKind.LOW, SwingKind.HIGH, SwingKind.LOW]:
            return None
        p0, p1, p2 = s
        impulse = p1.price - p0.price
        if impulse <= 0:
            return None

        retr = (p1.price - p2.price) / impulse
        if not (0.50 <= retr <= 0.85):
            return None

        if p2.price <= p0.price * _LONG_FACTOR:
            return None
        breakout_level = p1.price * 1.001
        stop_loss = p2.price * _LONG_FACTOR
        tp1 = breakout_level + impulse * 0.618
        tp2 = breakout_level + impulse * 1.0
        direction = "long"
    else:
        if [pt.kind for pt in s] != [SwingKind.HIGH, SwingKind.LOW, SwingKind.HIGH]:
            return None
        p0, p1, p2 = s
        impulse = p0.price - p1.price
        if impulse <= 0:
            return None
        retr = (p2.price - p1.price) / impulse
        if not (0.50 <= retr <= 0.85):
            return None
        if p2.price >= p0.price * _SHORT_FACTOR:
            return None
        breakout_level = p1.price * 0.999
        stop_loss = p2.price * _SHORT_FACTOR
        tp1 = breakout_level - impulse * 0.618
        tp2 = breakout_level - impulse * 1.0
        direction = "short"

    if direction == "long" and (current_close < breakout_level * 0.97 or current_close > breakout_level * 1.03):
        return None
    if direction == "short" and (current_close > breakout_level * 1.03 or current_close < breakout_level * 0.97):
        return None
    entry = current_close

    if direction == "long" and entry <= stop_loss:
        return None
    if direction == "short" and entry >= stop_loss:
        return None

    rr = _rr_weighted(entry, stop_loss, [tp1, tp2])
    return Signal(
        coin=coin, timeframe=timeframe,
        pattern=f"123_{direction}",
        direction=direction, detected_at=detected_at, bar_index=last_idx,
        entry=entry, stop_loss=stop_loss, take_profits=[tp1, tp2], rr=rr,
        higher_trend=higher_trend.value,
        correction_pct=retr,
        swing_points=[(p.idx, p.price, str(i)) for i, p in enumerate(s)],
    )

def detect_all_v2(
    df: pd.DataFrame,
    df_higher: pd.DataFrame,
    coin: str,
    timeframe: str,
    swing_k: int = 3,
    swing_atr_mult: float = 1.0,
) -> list[Signal]:
    ""
    if df is None or df.empty or len(df) < 30:
        return []
    if df_higher is None or df_higher.empty:
        return []

    swings_higher = find_swings(df_higher, k=swing_k, min_atr_mult=swing_atr_mult)
    higher_trend = classify_trend(swings_higher)
    if higher_trend in (Trend.UNKNOWN, Trend.SIDEWAYS):
        return []

    if len(df_higher) >= 6:
        recent3 = df_higher["Close"].iloc[-3:].mean()
        prev3 = df_higher["Close"].iloc[-6:-3].mean()
        if higher_trend == Trend.UP and recent3 <= prev3:
            return []
        if higher_trend == Trend.DOWN and recent3 >= prev3:
            return []

    import os
    from bot.regime import is_sideways
    threshold = float(os.getenv("ATR_REGIME_THRESHOLD", "0.7"))
    if is_sideways(df, threshold=threshold) or is_sideways(df_higher, threshold=threshold):
        return []

    swings = find_swings(df, k=swing_k, min_atr_mult=swing_atr_mult)
    if len(swings) < 4:
        return []

    signals: list[Signal] = []

    detectors = [
        detect_flag,
        detect_triangle,
        detect_123,
    ]

    qf_h_ema50 = qf_h_ema200 = qf_h_close = None
    if len(df_higher) >= 200:
        h_close = df_higher["Close"]
        qf_h_ema50 = float(h_close.ewm(span=50, adjust=False).mean().iloc[-1])
        qf_h_ema200 = float(h_close.ewm(span=200, adjust=False).mean().iloc[-1])
        qf_h_close = float(h_close.iloc[-1])

    qf_vol_usd_min = float(os.getenv("QF_VOL_USD_MIN", "0"))
    qf_vol_usd = None
    if len(df) >= 24:
        avg_vol_24 = float(df["Volume"].iloc[-24:].mean())
        last_close = float(df["Close"].iloc[-1])
        qf_vol_usd = avg_vol_24 * last_close

    for fn in detectors:
        try:
            sig = fn(df, swings, higher_trend, coin, timeframe)
            if sig is not None:

                bad_sl = False
                if sig.direction == 'long' and sig.stop_loss >= sig.entry:
                    bad_sl = True
                elif sig.direction == 'short' and sig.stop_loss <= sig.entry:
                    bad_sl = True
                if bad_sl:

                    import logging
                    import time as _time
                    cache = getattr(detect_all_v2, "_bad_sl_warn_cache", None)
                    if cache is None:
                        cache = {}
                        detect_all_v2._bad_sl_warn_cache = cache
                    key = f"{coin}|{sig.pattern}|{timeframe}"
                    last = cache.get(key, 0)
                    now = _time.time()
                    if now - last >= 3600:
                        logging.getLogger(__name__).warning(
                            'BAD SL skipped %s %s %s: dir=%s entry=%.6f sl=%.6f (SL on wrong side)',
                            coin, sig.pattern, timeframe, sig.direction, sig.entry, sig.stop_loss,
                        )
                        cache[key] = now
                    continue

                if qf_h_ema50 is not None and qf_h_ema200 is not None:
                    if sig.direction == 'long' and not (qf_h_close > qf_h_ema50 > qf_h_ema200):
                        continue
                    if sig.direction == 'short' and not (qf_h_close < qf_h_ema50 < qf_h_ema200):
                        continue

                if qf_vol_usd is not None and qf_vol_usd < qf_vol_usd_min:
                    continue
                signals.append(sig)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("Detector %s failed: %s", fn.__name__, e)

    return signals
