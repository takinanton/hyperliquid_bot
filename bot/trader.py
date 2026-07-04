""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone

from bot.config import (
    FORCE_TREND,
    LOW_LEV_MIN_RR,
    LOW_LEV_THRESHOLD,
    MID_LEV_MIN_RR,
    MID_LEV_THRESHOLD,
    PATTERN_MIN_RR,
    PYRAMID_EXCLUDED_PATTERNS,
    Settings,
)
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from bot.exchange import HLClient
from bot.journal import (
    _conn,
    already_traded,
    has_open_trade_for_tf_dir,
    insert_rejected,
    insert_trade,
    open_levels_for_tf_dir,
    update_trade_status,
)
from bot.sessions import is_session_open
from bot.risk import (
    check_liq_vs_sl,
    compute_size,
    is_countertrend,
    is_funding_blocked,
    required_rr,
)
from bot.swings import find_swings, SwingKind

log = logging.getLogger(__name__)

MIN_SL_DIST_PCT = float(os.getenv("MIN_SL_DIST_PCT", "0.005"))

_FRESHNESS_REJECT_UNTIL: dict[tuple, float] = {}
_FRESHNESS_DEDUPE_TTL_SEC = float(os.getenv("FRESHNESS_DEDUPE_TTL_SEC", "600"))

_COMBO_COUNTS_CACHE: dict[str, int] | None = None

def _normalize_combo_coin(coin: str) -> str:
    ""
    if "/" in coin:
        return coin.split("/", 1)[0]
    if coin.startswith("xyz:"):
        return coin.split(":", 1)[1]
    if coin.endswith("-PERP"):
        return coin[: -len("-PERP")]
    return coin

def _load_combo_counts() -> dict[str, int]:
    ""
    global _COMBO_COUNTS_CACHE
    if _COMBO_COUNTS_CACHE is not None:
        return _COMBO_COUNTS_CACHE
    try:
        from pathlib import Path
        path = Path(__file__).resolve().parent.parent / "data" / "kf_combo_counts.json"
        if not path.exists():
            log.warning("kf_combo_counts.json not found at %s — cold-combo cap disabled", path)
            _COMBO_COUNTS_CACHE = {}
            return _COMBO_COUNTS_CACHE
        with open(path) as f:
            _COMBO_COUNTS_CACHE = json.load(f)
        log.info("Loaded %d combo counts from kf_combo_counts.json", len(_COMBO_COUNTS_CACHE))
    except Exception as e:
        log.warning("Failed to load kf_combo_counts.json: %s — cold-combo cap disabled", e)
        _COMBO_COUNTS_CACHE = {}
    return _COMBO_COUNTS_CACHE

def cold_combo_risk_mult(pattern: str, coin: str) -> tuple[float, int]:
    ""
    min_n = int(os.getenv("KF_COLD_COMBO_MIN_N", "5"))
    if min_n <= 0:
        return 1.0, -1
    counts = _load_combo_counts()
    if not counts:
        return 1.0, -1
    norm_coin = _normalize_combo_coin(coin)
    key = f"{pattern}|{norm_coin}"
    n = counts.get(key, 0)
    if n < min_n:
        mult = float(os.getenv("KF_COLD_COMBO_MULT", "0.5"))
        return mult, n
    return 1.0, n

def execute_signal(
    *,
    client: HLClient,
    settings: Settings,
    signal,
    funding_hourly: float,
    higher_trend: str,
    account_value: float,
    dry_run: bool,
) -> int | None:
    coin = signal.coin
    tf = signal.timeframe

    if _FRESHNESS_DEDUPE_TTL_SEC > 0:
        import time as _time
        _fresh_key = (coin, signal.pattern, tf, signal.direction, round(float(signal.entry), 6))
        _now = _time.time()
        _suppress_until = _FRESHNESS_REJECT_UNTIL.get(_fresh_key, 0.0)
        if _now < _suppress_until:
            return None
        _FRESHNESS_REJECT_UNTIL[_fresh_key] = _now + _FRESHNESS_DEDUPE_TTL_SEC

    if FORCE_TREND == "neutral":
        log.info("...", coin, signal.pattern)
        return None
    if FORCE_TREND == "up" and signal.direction != "long":
        log.info("...", coin, signal.pattern)
        return None
    if FORCE_TREND == "down" and signal.direction != "short":
        log.info("...", coin, signal.pattern)
        return None

    if already_traded(coin, signal.pattern, tf, signal.detected_at):
        log.info("SKIP duplicate %s %s %s @ %s", coin, signal.pattern, tf, signal.detected_at)
        return None

    try:
        ex_positions = client.open_positions()
        if coin in ex_positions:
            from bot.journal import open_trades_for
            if not open_trades_for(coin):
                reason = (f"exchange-side orphan position present "
                          f"(qty={ex_positions[coin].get('size','?')}) — manual cleanup needed, "
                          f"bot will not auto-add")
                insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                                direction=signal.direction, rr=signal.rr, reason=reason)
                log.warning("REJECT %s: %s", coin, reason)
                return None
    except (AttributeError, NotImplementedError, ImportError):
        pass
    except Exception as e:
        log.warning("exchange-side dedup probe failed for %s: %s — proceeding", coin, e)

    pyramid_level = 0
    parent_trade_id: int | None = None
    if not settings.pyramid_enabled:
        if has_open_trade_for_tf_dir(coin, tf, signal.direction):
            log.info("...",
                     coin, signal.pattern, tf, signal.direction)
            return None
    else:
        open_levels = open_levels_for_tf_dir(coin, tf, signal.direction)
        if open_levels:
            if signal.pattern in PYRAMID_EXCLUDED_PATTERNS:
                reason = ("..."
                          f"PYRAMID_EXCLUDED_PATTERNS (avgR addon < initial in backtest)")
                insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                                direction=signal.direction, rr=signal.rr, reason=reason)
                log.info("REJECT %s: %s", coin, reason)
                return None
            if len(open_levels) >= settings.max_pyramid_levels:
                reason = (f"pyramid blocked: levels={len(open_levels)} >= "
                          f"MAX_PYRAMID_LEVELS={settings.max_pyramid_levels}")
                insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                                direction=signal.direction, rr=signal.rr, reason=reason)
                log.info("REJECT %s: %s", coin, reason)
                return None
            last_level = open_levels[-1]
            risk_unit = abs(float(last_level["entry"]) - float(last_level["stop_loss"]))
            if risk_unit <= 0:
                log.info("SKIP %s — last level risk_unit=0, skipping pyramid", coin)
                return None
            try:
                mark_now_for_pyr = client.mark_price(coin)
            except Exception as exc:
                log.warning("SKIP pyramid trigger check: mark_price failed for %s: %s", coin, exc)
                return None
            if signal.direction == "long":
                unreal_R = (mark_now_for_pyr - float(last_level["entry"])) / risk_unit
            else:
                unreal_R = (float(last_level["entry"]) - mark_now_for_pyr) / risk_unit
            if unreal_R < settings.pyramid_trigger_r:
                reason = (f"pyramid wait: unrealized_R={unreal_R:.2f} < "
                          f"trigger={settings.pyramid_trigger_r:.2f} "
                          f"(level {len(open_levels)} vs last entry {last_level['entry']})")
                insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                                direction=signal.direction, rr=signal.rr, reason=reason)
                log.info("WAIT %s: %s", coin, reason)
                return None
            pyramid_level = len(open_levels)
            parent_trade_id = int(open_levels[0]["id"])
            log.info("PYRAMID OK %s %s %s — level %d, unrealized_R=%.2f from last entry %.4f",
                     coin, signal.pattern, signal.direction, pyramid_level, unreal_R,
                     float(last_level["entry"]))

    try:
        asset = client.asset(coin)
    except KeyError:
        log.warning("No meta for %s", coin)
        return None

    sess_open, sess_reason = is_session_open(asset.sec_type)
    if not sess_open:
        reason = f"market_closed:{sess_reason}"
        insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                        direction=signal.direction, rr=signal.rr, reason=reason)
        log.info("SKIP %s %s %s — %s", coin, signal.pattern, tf, reason)
        return None

    rr_min_base = required_rr(signal.direction, higher_trend, settings)
    rr_min = rr_min_base
    if asset.max_leverage <= LOW_LEV_THRESHOLD:
        rr_min = max(rr_min, LOW_LEV_MIN_RR)
    elif asset.max_leverage <= MID_LEV_THRESHOLD:
        rr_min = max(rr_min, MID_LEV_MIN_RR)

    pattern_rr = PATTERN_MIN_RR.get(signal.pattern)
    if pattern_rr is not None:
        rr_min = max(rr_min, pattern_rr)
    if signal.rr < rr_min:
        reason = f"R/R {signal.rr:.2f} < {rr_min:.2f} (leverage={asset.max_leverage}x)"
        insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                        direction=signal.direction, rr=signal.rr, reason=reason)
        log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
        return None

    if is_funding_blocked(funding_hourly, signal.direction, settings.funding_block_threshold):
        reason = "..."
        insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                        direction=signal.direction, rr=signal.rr, reason=reason)
        log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
        return None

    sl_dist_pct = abs(signal.entry - signal.stop_loss) / signal.entry if signal.entry else 0.0
    if sl_dist_pct < MIN_SL_DIST_PCT:
        reason = f"SL_DIST {sl_dist_pct*100:.4f}% < min {MIN_SL_DIST_PCT*100:.2f}% — dead coin / detector noise"
        insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                        direction=signal.direction, rr=signal.rr, reason=reason)
        log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
        return None

    if coin.startswith("xyz:") and os.getenv("HIP3_MARKET_HOURS_ONLY", "0") == "1":
        now = datetime.now(timezone.utc)
        is_weekend = now.weekday() >= 5
        in_us_hours = (
            (now.hour > 14 or (now.hour == 14 and now.minute >= 30))
            and now.hour < 21
        )
        if is_weekend or not in_us_hours:
            ts_str = now.strftime('%a %H:%M UTC')
            reason = (f'HIP-3 outside US market hours ({ts_str}); '
                      f'after-hours = stale prices + instant-SL')
            insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                            direction=signal.direction, rr=signal.rr, reason=reason)
            log.info("REJECT %s %s: %s", coin, signal.pattern, reason)
            return None

    cascade_window_min = int(os.getenv("CASCADE_WINDOW_MIN", "60"))
    cascade_threshold = int(os.getenv("CASCADE_THRESHOLD", "3"))
    if cascade_window_min > 0 and cascade_threshold > 0:
        try:
            from bot.journal import _conn
            from datetime import timedelta
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=cascade_window_min)).isoformat()
            with _conn() as con:
                row = con.execute(
                    "SELECT COUNT(*) AS n FROM trades WHERE closed_at > ? "
                    "AND status NOT IN ('cancelled','closed_reconcile') "
                    "AND pnl_dollars IS NOT NULL AND pnl_dollars < 0",
                    (cutoff,),
                ).fetchone()
                recent_losses = int(row["n"]) if row else 0
            if recent_losses >= cascade_threshold:
                reason = ("..."
                          f"{cascade_window_min}m (threshold {cascade_threshold}) — slip risk")
                insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                                direction=signal.direction, rr=signal.rr, reason=reason)
                log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
                return None
        except Exception as e:
            log.warning("cascade filter check failed: %s — proceeding", e)

    liquidity_cap_notional: float | None = None
    liquidity_risk_mult: float = 1.0
    last_vol_usd_for_log: float = 0

    try:
        vol_4h_usd = client.last_4h_volume_usd(coin)
        if vol_4h_usd and vol_4h_usd > 0:
            hourly_vol_est = vol_4h_usd / 4.0
            last_vol_usd_for_log = hourly_vol_est
            if coin.startswith("xyz:"):
                ratio = float(os.getenv("MIN_1H_LIQUIDITY_RATIO_HIP3", "5"))
            else:
                ratio = float(os.getenv("MIN_1H_LIQUIDITY_RATIO", "5"))
            if hourly_vol_est > 0 and ratio > 0:
                liquidity_cap_notional = hourly_vol_est / ratio
            tier_high = float(os.getenv("LIQUIDITY_TIER_HIGH_USD", "0"))
            tier_mid = float(os.getenv("LIQUIDITY_TIER_MID_USD", "0"))
            mult_high = float(os.getenv("LIQUIDITY_RISK_MULT_HIGH", "2.0"))
            mult_mid = float(os.getenv("LIQUIDITY_RISK_MULT_MID", "1.5"))
            if hourly_vol_est >= tier_high:
                liquidity_risk_mult = mult_high
            elif hourly_vol_est >= tier_mid:
                liquidity_risk_mult = mult_mid
    except Exception as e:
        log.warning("liquidity probe %s failed: %s — no liquidity adjust", coin, e)

    base_mult = 1.0

    pattern_boost_mult = 1.0
    boosts = os.getenv("PATTERN_BOOST_MULT", "")
    if boosts:
        for kv in boosts.split(","):
            kv = kv.strip()
            if ":" in kv:
                k, v = kv.split(":", 1)
                if k.strip() == signal.pattern:
                    try:
                        pattern_boost_mult = float(v)
                        log.info("PATTERN BOOST %s (%s): ×%.2f", coin, signal.pattern, pattern_boost_mult)
                    except ValueError:
                        pass

    cold_mult, bt_n = cold_combo_risk_mult(signal.pattern, coin)
    if cold_mult < 1.0:
        log.info("COLD_COMBO: %s %s (bt_n=%d), risk reduced ×%.2f",
                 signal.pattern, coin, bt_n, cold_mult)

    try:
        from bot.external_data import vix_size_multiplier
        vix_mult = vix_size_multiplier(settings)
    except Exception:
        vix_mult = 1.0

    risk_mult = base_mult * liquidity_risk_mult * pattern_boost_mult * cold_mult * vix_mult
    if liquidity_risk_mult > 1.0 or pattern_boost_mult > 1.0 or cold_mult < 1.0 or vix_mult != 1.0:
        log.info("RISK MULT %s: liquidity=%.1f × pattern_boost=%.1f × cold=%.2f × vix=%.2f → final %.2f",
                 coin, liquidity_risk_mult, pattern_boost_mult, cold_mult, vix_mult, risk_mult)
    size_res = compute_size(
        signal, asset, account_value, settings,
        risk_multiplier=risk_mult,
        liquidity_cap_notional=liquidity_cap_notional,
    )
    if size_res is None or size_res.size <= 0:
        reason = "size=0"
        insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                        direction=signal.direction, rr=signal.rr, reason=reason)
        return None

    min_notional = float(os.getenv("MIN_NOTIONAL_USD", "10"))
    min_sl_notional = float(os.getenv("MIN_SL_NOTIONAL_USD", "100"))
    effective_min = max(min_notional, min_sl_notional)
    if size_res.notional < effective_min:
        reason = (f"notional ${size_res.notional:.2f} < min ${effective_min:.0f} "
                  "..."
                  "...")
        insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                        direction=signal.direction, rr=signal.rr, reason=reason)
        log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
        return None
    if liquidity_cap_notional and size_res.notional < (account_value * settings.risk_per_trade / 0.01):
        log.info("ADAPTIVE %s: notional $%.0f scaled down by liquidity (1h vol $%s, cap $%.0f)",
                 coin, size_res.notional, f"{last_vol_usd_for_log:,.0f}", liquidity_cap_notional)

    try:
        max_mm_pct = float(os.getenv("MAX_MARGIN_USED_PCT", "0.50"))
        state = client.info.user_state(client.settings.account_address)

        used_maint = float(state.get("crossMaintenanceMarginUsed", 0) or 0)

        new_notional = signal.entry * size_res.size
        new_initial = new_notional / max(asset.max_leverage, 1)
        new_maint = new_initial / 2.0
        future_maint = used_maint + new_maint
        mm_pct = future_maint / max(account_value, 1e-9)
        if mm_pct > max_mm_pct:
            reason = (f"MM cap: used ${used_maint:.0f} + new ${new_maint:.0f} "
                      f"= ${future_maint:.0f} ({mm_pct*100:.0f}%) > {max_mm_pct*100:.0f}%")
            insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                            direction=signal.direction, rr=signal.rr, reason=reason)
            log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
            return None
    except Exception as e:
        log.warning("MM cap check failed: %s — proceeding", e)

    if coin.startswith("xyz:"):
        hip3_min_sl_pct = float(os.getenv("HIP3_MIN_SL_PCT", "0.015"))
        sl_dist_pct = abs(signal.entry - signal.stop_loss) / signal.entry
        if sl_dist_pct < hip3_min_sl_pct:
            reason = (f"HIP-3 SL distance {sl_dist_pct*100:.2f}% < min "
                      "...")
            insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                            direction=signal.direction, rr=signal.rr, reason=reason)
            log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
            return None

    try:
        mark_now = client.mark_price(coin)
        if mark_now and signal.entry > 0:
            drift_pct = abs(mark_now - signal.entry) / signal.entry
            max_drift_pct = float(os.getenv("SIGNAL_MAX_DRIFT_PCT", "0.01"))

            thesis_broken = False
            if signal.direction == "long" and mark_now < signal.entry * (1 - max_drift_pct):
                thesis_broken = True
            elif signal.direction == "short" and mark_now > signal.entry * (1 + max_drift_pct):
                thesis_broken = True

            if drift_pct > max_drift_pct or thesis_broken:
                reason = (
                    f"FRESHNESS: signal.entry={signal.entry:.6f} mark={mark_now:.6f} "
                    f"drift={drift_pct*100:.2f}% > {max_drift_pct*100:.2f}% "
                    "..."
                )
                insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                                direction=signal.direction, rr=signal.rr, reason=reason)
                log.warning("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
                return None
    except (AttributeError, NotImplementedError):
        pass
    except Exception as e:
        log.warning("freshness gate failed for %s: %s — proceeding", coin, e)

    try:
        slip_per_side = client.slip_per_side(coin, size_res.notional)
        fee_rt = getattr(client, "_fee_rt_estimate", 0.001)
        stop_pct_actual = abs(signal.entry - signal.stop_loss) / signal.entry
        drag_R = (fee_rt + 2 * slip_per_side) / stop_pct_actual if stop_pct_actual > 0 else 9.99
        effective_rr = signal.rr - drag_R
        if effective_rr < settings.min_rr:
            reason = (f"LIQUIDITY: slip {slip_per_side*100:.2f}%/side × stop {stop_pct_actual*100:.2f}% "
                      f"→ drag {drag_R:.2f}R, eff_RR {effective_rr:.2f} < {settings.min_rr}")
            insert_rejected(coin=coin, pattern=signal.pattern, timeframe=tf,
                            direction=signal.direction, rr=signal.rr, reason=reason)
            log.info("REJECT %s %s %s: %s", coin, signal.pattern, tf, reason)
            return None
    except (AttributeError, NotImplementedError):
        pass
    except Exception as e:
        log.warning("liquidity drag check failed for %s: %s — proceeding", coin, e)

    counter = is_countertrend(signal.direction, higher_trend)
    log.info(
        "SIGNAL %s %s %s | %s | entry=%.6f SL=%.6f | size=%.6f risk=$%.2f R/R=%.2f | "
        "leverage=%dx counter=%s funding=%.6f trend=%s",
        coin, signal.pattern, tf, signal.direction,
        signal.entry, signal.stop_loss,
        size_res.size, size_res.risk_dollars, signal.rr,
        size_res.leverage, counter, funding_hourly, higher_trend,
    )

    initial_notes = {"current_stop": float(signal.stop_loss), "exit_mode": "vstop"}
    trade_id = insert_trade(
        coin=coin, pattern=signal.pattern, timeframe=tf,
        direction=signal.direction, detected_at=signal.detected_at,
        entry=signal.entry, stop_loss=signal.stop_loss,
        take_profits=[],
        size=size_res.size, risk_dollars=size_res.risk_dollars, rr=signal.rr,
        higher_tf_trend=higher_trend, funding_at_entry=funding_hourly,
        notes=("dry-run" if dry_run else json.dumps(initial_notes)),
        pyramid_level=pyramid_level,
        parent_trade_id=parent_trade_id,
    )

    if dry_run:
        log.info("DRY-RUN: skip orders. trade_id=%d", trade_id)
        return trade_id

    if settings.leverage_mode == "max":
        lev_resp = client.update_leverage(coin, asset.max_leverage, is_cross=True)
        if lev_resp is None:

            log.error(
                "...",
                coin,
            )
            update_trade_status(
                trade_id, "cancelled",
                notes="aborted: update_leverage failed after retries",
            )
            return trade_id

    is_buy = signal.direction == "long"
    filled_px: float | None = None
    slippage_pct: float | None = None
    market_open_ok = False
    try:
        resp = client.market_open(coin, is_buy=is_buy, sz=size_res.size)
        log.info("OPEN response: %s", _short(resp))

        filled_sz = None
        try:
            statuses = resp.get("response", {}).get("data", {}).get("statuses", [])
            if statuses and isinstance(statuses[0], dict):
                st = statuses[0]
                if "error" in st:
                    log.error("...", coin, st["error"])

                else:
                    filled = st.get("filled")
                    if filled:
                        filled_px = float(filled.get("avgPx", 0)) or None
                        try:
                            filled_sz = float(filled.get("totalSz", 0)) or None
                        except (TypeError, ValueError):
                            filled_sz = None
                        market_open_ok = True
                        if filled_px and signal.entry > 0:

                            if is_buy:
                                slippage_pct = (filled_px - signal.entry) / signal.entry
                            else:
                                slippage_pct = (signal.entry - filled_px) / signal.entry
                            log.info(
                                "ENTRY %s: detected=%.6f filled=%.6f sz_intended=%.6f sz_filled=%s slippage=%.4f%%",
                                coin, signal.entry, filled_px, size_res.size,
                                f"{filled_sz:.6f}" if filled_sz else "?",
                                slippage_pct * 100,
                            )

                            slip_warn_pct = float(os.getenv("ENTRY_SLIP_WARN_PCT", "0.5"))
                            if abs(slippage_pct) * 100 >= slip_warn_pct:
                                log.warning(
                                    "HIGH SLIP %s: %.4f%% (|slip| ≥ %.2f%%) — detected=%.6f filled=%.6f. "
                                    "...",
                                    coin, slippage_pct * 100, slip_warn_pct,
                                    signal.entry, filled_px,
                                )

                            slip_abort_pct = float(os.getenv("MAX_FILL_SLIP_PCT", "1.5"))
                            if abs(slippage_pct) * 100 >= slip_abort_pct:
                                log.warning(
                                    "SLIP ABORT %s: |slip| %.4f%% ≥ %.2f%% — emergency close",
                                    coin, abs(slippage_pct) * 100, slip_abort_pct,
                                )
                                try:
                                    close_resp = client.market_close(coin)
                                    log.warning("Slip-abort close %s: %s", coin, _short(close_resp))
                                except Exception as e:
                                    log.exception("Slip-abort close %s failed: %s", coin, e)
                                update_trade_status(
                                    trade_id, "cancelled",
                                    notes=(f"slip abort: {slippage_pct*100:.4f}% ≥ {slip_abort_pct}% "
                                           f"(detected={signal.entry:.6f} filled={filled_px:.6f}) — closed"),
                                )
                                client.invalidate_positions_cache()
                                return trade_id
                    elif "resting" in st:

                        if resp.get("_status") in ("Cancelled", "ApiCancelled", "Inactive", "ApiPending"):
                            log.error("OPEN %s ABORT: order %s (resting payload but cancelled)",
                                      coin, resp.get("_status"))

                        else:

                            log.warning("OPEN %s in resting state, not filled yet", coin)
                            market_open_ok = True
        except Exception as e:
            log.warning("OPEN response parse failed for %s: %s", coin, e)

        if filled_sz is not None and abs(filled_sz - size_res.size) / max(size_res.size, 1e-9) > 0.01:
            fill_ratio = filled_sz / max(size_res.size, 1e-9)
            log.warning(
                "Size mismatch %s: intended=%.6f filled=%.6f (%.1f%% diff) — updating DB",
                coin, size_res.size, filled_sz,
                100 * (filled_sz - size_res.size) / size_res.size,
            )

            min_fill_ratio = float(os.getenv(
                "HIP3_MIN_FILL_RATIO" if coin.startswith("xyz:") else "MIN_FILL_RATIO",
                "0.5" if coin.startswith("xyz:") else "0.0",
            ))
            if min_fill_ratio > 0 and fill_ratio < min_fill_ratio:
                log.warning(
                    "PARTIAL FILL ABORT %s: fill_ratio=%.1f%% < %.0f%% — emergency close",
                    coin, fill_ratio * 100, min_fill_ratio * 100,
                )
                try:
                    close_resp = client.market_close(coin)
                    log.warning("Partial-fill close %s: %s", coin, _short(close_resp))
                except Exception as e:
                    log.exception("Partial-fill close %s failed: %s", coin, e)
                update_trade_status(
                    trade_id, "cancelled",
                    notes=(f"partial fill {fill_ratio*100:.1f}% < {min_fill_ratio*100:.0f}% "
                           f"(filled {filled_sz} of intended {size_res.size}) — closed"),
                )
                client.invalidate_positions_cache()
                return trade_id
            try:
                from bot.journal import update_trade_size, update_trade_risk_dollars
                from bot.risk import SizeResult
                update_trade_size(trade_id, filled_sz)

                actual_entry = filled_px or signal.entry
                actual_risk_per_unit = abs(actual_entry - signal.stop_loss)
                actual_risk_dollars = filled_sz * actual_risk_per_unit

                if actual_risk_dollars < 0.5 * size_res.risk_dollars:
                    log.warning(
                        "RISK DRIFT %s: intended_risk=$%.2f actual_risk=$%.2f "
                        "(filled %.4f vs intended %.4f) — partial fill or stale price",
                        coin, size_res.risk_dollars, actual_risk_dollars,
                        filled_sz, size_res.size,
                    )
                update_trade_risk_dollars(trade_id, actual_risk_dollars)
                size_res = SizeResult(
                    size=filled_sz,
                    risk_dollars=actual_risk_dollars,
                    leverage=size_res.leverage,
                    notional=filled_sz * actual_entry,
                )
            except Exception as e:
                log.warning("update_trade_size failed: %s", e)

        client.invalidate_positions_cache()
    except Exception as e:
        log.exception("market_open failed: %s", e)

    if not market_open_ok:

        log.error(
            "...",
            coin, trade_id,
        )
        update_trade_status(
            trade_id, "cancelled",
            notes="market_open did not confirm fill (rejected/error/no fill data)",
        )
        return trade_id

    is_buy_to_close = not is_buy

    sl_size = size_res.size
    if pyramid_level > 0:
        try:
            _live_pos = client.open_positions().get(coin) or {}
            _live_sz = abs(float(_live_pos.get("size") or _live_pos.get("szi", 0) or 0))
            if _live_sz > sl_size * 1.001:
                log.info(
                    "pyramid SL upsize %s: lvl=%d delta_sz=%.6f → full_pos_sz=%.6f",
                    coin, pyramid_level, sl_size, _live_sz,
                )
                sl_size = _live_sz
        except Exception as e:
            log.warning("pyramid SL size lookup %s failed: %s — using delta size", coin, e)
    sl_oid = _place_sl(client, coin, is_buy_to_close, sl_size, signal.stop_loss)

    if sl_oid is None:

        log.error("...", coin)
        try:
            close_resp = client.market_close(coin)
            log.warning("Emergency close %s: %s", coin, _short(close_resp))

            close_pnl, close_exit_px = _try_compute_close_pnl(
                client, coin, signal.direction, size_res.size,
                trade_open_iso=None,
            )
            note = f"FORCE_CLOSED: SL placement failed at {signal.stop_loss}"
            if close_exit_px is not None:
                note += f"; exit_px={close_exit_px:.6f}"
            close_pnl_pct = None
            if close_pnl is not None and signal.entry > 0 and size_res.size > 0:
                try:
                    close_pnl_pct = close_pnl / (signal.entry * size_res.size)
                except Exception:
                    pass
            update_trade_status(trade_id, "closed_no_sl",
                                pnl_dollars=close_pnl, pnl_pct=close_pnl_pct,
                                notes=note)
        except Exception as e:
            log.exception("...", coin, e)
            update_trade_status(trade_id, "open_no_sl",
                                notes=f"DANGER: position open without SL, market_close failed: {e}")
        return trade_id

    state = {
        "current_stop": float(signal.stop_loss),
        "sl_oid": sl_oid,
        "exit_mode": "vstop",
    }
    if filled_px is not None:
        state["entry_filled_px"] = filled_px
    if slippage_pct is not None:
        state["entry_slippage_pct"] = slippage_pct
    _set_trade_notes(trade_id, json.dumps(state))

    return trade_id

def _cancel_all_sl_orders(client: HLClient, coin: str) -> int:
    ""
    cancelled = 0
    try:
        if not hasattr(client, "list_open_sl_orders"):
            return 0
        orphans = client.list_open_sl_orders(coin)
        cancel_fn = getattr(client, "cancel_sl_order", None) or (
            lambda c, o: client.exchange.cancel(c, o)
        )
        for oid in orphans:
            try:
                cancel_fn(coin, oid)
                cancelled += 1
                log.info("Pre-place: cancelled stale SL %s oid=%s", coin, oid)
            except Exception as e:
                log.warning("Pre-place: cancel SL %s oid=%s failed: %s", coin, oid, e)
    except Exception as e:
        log.warning("Pre-place SL scan %s failed: %s", coin, e)
    return cancelled

def _place_sl_no_cancel(client, coin: str, is_buy_to_close: bool, size: float, trigger_px: float):
    ""
    try:
        resp = client.trigger_sl(coin, is_buy=is_buy_to_close, sz=size, trigger_px=trigger_px)
        log.info("SL response (no-cancel) %s: %s", coin, _short(resp))
        statuses = resp.get("response", {}).get("data", {}).get("statuses", [])
        if not statuses or not isinstance(statuses[0], dict):
            log.error("...", coin)
            return None
        st = statuses[0]
        if "error" in st:
            log.error("...", coin, st["error"])
            return None
        oid = st.get("resting", {}).get("oid")
        if oid is None:
            log.error("...", coin, st.get("resting"))
            return None
        try: return int(oid)
        except (TypeError, ValueError): return oid
    except Exception as e:
        log.exception("trigger_sl (no-cancel) (%s) failed: %s", coin, e)
        return None

def _place_sl(client: HLClient, coin: str, is_buy_to_close: bool, size: float, trigger_px: float):
    ""

    n_cancelled = _cancel_all_sl_orders(client, coin)
    if n_cancelled > 0:
        log.info("SL %s: pre-place cancelled %d stale order(s)", coin, n_cancelled)
    try:
        resp = client.trigger_sl(coin, is_buy=is_buy_to_close, sz=size, trigger_px=trigger_px)
        log.info("SL response %s: %s", coin, _short(resp))
        statuses = resp.get("response", {}).get("data", {}).get("statuses", [])
        if not statuses or not isinstance(statuses[0], dict):
            log.error("...", coin)
            return None
        st = statuses[0]
        if "error" in st:
            log.error("...", coin, st["error"])
            return None
        oid = st.get("resting", {}).get("oid")
        if oid is None:
            log.error("...", coin, st.get("resting"))
            return None

        try:
            return int(oid)
        except (TypeError, ValueError):
            return oid
    except Exception as e:
        log.exception("trigger_sl(%s) failed: %s", coin, e)
        return None

def _compute_struct_stop(
    df, direction: str, entry_time, current_stop: float, buffer_pct: float
) -> float:
    ""
    if df is None or df.empty or len(df) < 20:
        return current_stop
    swings = find_swings(df, k=3, min_atr_mult=1.0)
    if not swings:
        return current_stop
    confirmed_cutoff = len(df) - 4

    if entry_time.tzinfo is None:
        entry_time = entry_time.tz_localize("UTC")
    candidate = current_stop
    for s in swings:
        if s.idx > confirmed_cutoff:
            continue
        s_time = s.time if s.time.tzinfo else s.time.tz_localize("UTC")
        if s_time <= entry_time:
            continue
        if direction == "long" and s.kind == SwingKind.LOW:
            new = s.price * (1 - buffer_pct)
            if new > candidate:
                candidate = new
        elif direction == "short" and s.kind == SwingKind.HIGH:
            new = s.price * (1 + buffer_pct)
            if new < candidate:
                candidate = new

    if candidate == current_stop:
        try:
            from bot.swings import atr as _atr
            atr_val = float(_atr(df, 14).iloc[-1])
            last_close = float(df["Close"].iloc[-1])
            atr_mult = float(__import__("os").environ.get("VSTOP_ATR_MULT", "2.5"))
            if direction == "long":
                atr_stop = last_close - atr_mult * atr_val
                if atr_stop > candidate:
                    candidate = atr_stop
            else:
                atr_stop = last_close + atr_mult * atr_val
                if atr_stop < candidate:
                    candidate = atr_stop
        except Exception:
            pass
    return candidate

def manage_open_positions(client: HLClient, atr_mult: float = 2.5) -> None:
    ""

    with _conn() as con:
        rows = con.execute(
            "SELECT id, coin, direction, size, stop_loss, notes, entry, detected_at, created_at "
            "FROM trades WHERE status = 'open'"
        ).fetchall()
        open_trades = [dict(r) for r in rows]

    if not open_trades:
        return

    positions = client.open_positions()

    fills_cache: list[dict] | None = None

    from collections import defaultdict
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for tr in open_trades:
        groups[(tr["coin"], tr["direction"])].append(tr)
    for grp in groups.values():
        grp.sort(key=lambda t: t["id"])

    for tr in open_trades:
        coin = tr["coin"]
        direction = tr["direction"]

        if coin not in positions:

            try:
                client.invalidate_positions_cache()
                positions_recheck = client.open_positions()
            except Exception:
                positions_recheck = positions
            if coin in positions_recheck:

                log.warning(
                    "Position %s seemed missing in first pass but found on retry — skip close",
                    coin,
                )
                positions = positions_recheck
                continue

            if len(positions_recheck) == 0 and len(open_trades) > 1:
                log.error(
                    "open_positions returned 0 positions but DB has %d open trades — "
                    "likely API issue, SKIP closing on this cycle",
                    len(open_trades),
                )
                continue

            if fills_cache is None:
                try:
                    fills_cache = client.user_fills(ttl_sec=0.0)
                except TypeError:

                    fills_cache = client.user_fills()

            if hasattr(client, "compute_realized_pnl"):
                pnl, exit_px = client.compute_realized_pnl(
                    fills_cache, coin, direction,
                    size=float(tr["size"]),
                    trade_open_iso=tr.get("created_at") or tr.get("detected_at"),
                )
            else:
                pnl, exit_px = _compute_realized_pnl(
                    fills_cache, coin, direction,
                    size=float(tr["size"]),
                    trade_open_iso=tr.get("created_at") or tr.get("detected_at"),
                )

            if pnl is None:
                try:
                    time.sleep(2)
                    try:
                        fills_retry = client.user_fills(ttl_sec=0.0)
                    except TypeError:
                        fills_retry = client.user_fills()
                    if hasattr(client, "compute_realized_pnl"):
                        pnl_r, exit_px_r = client.compute_realized_pnl(
                            fills_retry, coin, direction,
                            size=float(tr["size"]),
                            trade_open_iso=tr.get("created_at") or tr.get("detected_at"),
                        )
                    else:
                        pnl_r, exit_px_r = _compute_realized_pnl(
                            fills_retry, coin, direction,
                            size=float(tr["size"]),
                            trade_open_iso=tr.get("created_at") or tr.get("detected_at"),
                        )
                    if pnl_r is not None:
                        pnl, exit_px = pnl_r, exit_px_r
                        fills_cache = fills_retry
                        log.info("Fills retry succeeded for %s — pnl=$%.2f", coin, pnl)
                except Exception as e:
                    log.warning("Fills retry failed for %s: %s", coin, e)

            if pnl is None and exit_px is not None and tr.get("entry"):
                try:
                    e_entry = float(tr["entry"])
                    e_exit = float(exit_px)
                    e_size = float(tr["size"])
                    if direction == "long":
                        gross = (e_exit - e_entry) * e_size
                    else:
                        gross = (e_entry - e_exit) * e_size
                    fees_rt = (e_entry + e_exit) / 2.0 * e_size * 0.001
                    pnl = gross - fees_rt
                    log.info(
                        "PnL fallback (DB entry, opens beyond fills window) for %s "
                        "trade_id=%d: gross=$%.2f fees=$%.2f net=$%.2f",
                        coin, tr["id"], gross, fees_rt, pnl,
                    )
                except Exception as e:
                    log.warning("PnL fallback failed for %s: %s", coin, e)

            pnl_pct = None
            if pnl is not None and tr.get("entry"):
                try:
                    notional = float(tr["size"]) * float(tr["entry"])
                    if notional > 0:
                        pnl_pct = pnl / notional
                except Exception:
                    pass

            close_info = {"close_reason": "closed externally / by SL trigger"}
            if exit_px is not None:
                close_info["exit_px"] = float(exit_px)
            try:
                merged = json.loads(tr.get("notes") or "")
                if not isinstance(merged, dict):
                    merged = {"prior_notes": str(tr.get("notes") or "")}
            except Exception:
                merged = {"prior_notes": str(tr.get("notes") or "")} if tr.get("notes") else {}
            merged.update(close_info)
            note_extra = json.dumps(merged)
            if pnl is not None:
                log.info(
                    "...",
                    coin, tr["id"], pnl, f"{exit_px:.6f}" if exit_px else "?",
                )
            else:
                log.info(
                    "...",
                    coin, tr["id"],
                )
            update_trade_status(
                tr["id"],
                "closed_vstop",
                pnl_dollars=pnl,
                pnl_pct=pnl_pct,
                notes=note_extra,
            )
            continue

        settings = Settings.from_env()
        tf = "4h"
        try:
            df = client.candles(coin, tf, 200)
        except Exception as e:
            log.warning("candles for %s failed: %s", coin, e)
            continue
        if df.empty or len(df) < 20:
            continue

        group = groups[(coin, direction)]
        lead = group[0]
        if tr["id"] != lead["id"]:

            lead_notes = lead.get("notes")
            if lead_notes:
                try:
                    d = json.loads(lead_notes)
                    if d.get("sl_oid"):
                        my_state = {
                            "current_stop": d.get("current_stop", tr["stop_loss"]),
                            "sl_oid": d["sl_oid"],
                            "exit_mode": "vstop",
                            "managed_by_lead": lead["id"],
                        }
                        _set_trade_notes(tr["id"], json.dumps(my_state))
                except Exception:
                    pass
            continue

        last_close = float(df["Close"].iloc[-1])
        old_stop = _parse_current_stop(tr["notes"], tr["stop_loss"])

        _check_liq_vs_sl_for_position(client, coin, direction, float(tr["entry"]), old_stop)

        entry_iso = tr.get("created_at") or tr.get("detected_at")
        try:
            import pandas as pd
            entry_time = pd.to_datetime(entry_iso, utc=True)
        except Exception:
            entry_time = df["time"].iloc[-1]
        new_stop = _compute_struct_stop(
            df, direction, entry_time, old_stop, settings.struct_buffer_pct
        )
        stop_method = f"struct buf={settings.struct_buffer_pct*100:.1f}%"

        _pos = positions[coin] if coin in positions else {}
        position_size = abs(float(_pos.get("size") or _pos.get("szi", 0) or 0))
        if position_size <= 0:
            position_size = float(tr["size"])

        if abs(new_stop - old_stop) / max(abs(old_stop), 1e-9) < 0.0005:
            continue

        log.info(
            "Stop %s %s [%s]: %.6f → %.6f (close=%.6f) lead_trade=%d size=%.6f",
            coin, direction, stop_method, old_stop, new_stop, last_close,
            tr["id"], position_size,
        )

        sl_oid = _parse_sl_oid(tr["notes"])
        cancel_fn = getattr(client, "cancel_sl_order", None) or (
            lambda c, o: client.exchange.cancel(c, o)
        )
        is_buy_to_close = direction == "short"

        new_oid = _place_sl_no_cancel(
            client, coin, is_buy_to_close, position_size, new_stop
        )

        if new_oid:
            if sl_oid is not None and sl_oid != new_oid:
                try:
                    cancel_fn(coin, sl_oid)
                except Exception as e:
                    log.warning("cancel old SL %s oid=%s failed: %s", coin, sl_oid, e)

            try:
                if hasattr(client, "list_open_sl_orders"):
                    orphans = client.list_open_sl_orders(coin)
                    for oid in orphans:
                        if str(oid) != str(new_oid):
                            try:
                                cancel_fn(coin, oid)
                                log.info("Cancelled stale SL %s oid=%s", coin, oid)
                            except Exception as e:
                                log.warning("cancel stale SL %s oid=%s failed: %s",
                                          coin, oid, e)
            except Exception as e:
                log.warning("orphan SL scan %s failed: %s", coin, e)
        else:
            log.error(
                "FAILED to place new SL %s — keeping old SL active for safety",
                coin,
            )
        new_state = {"current_stop": new_stop, "sl_oid": new_oid, "exit_mode": "vstop_struct"}
        _set_trade_notes(tr["id"], json.dumps(new_state))

        for follower in group[1:]:
            follower_state = {
                "current_stop": new_stop,
                "sl_oid": new_oid,
                "exit_mode": "vstop",
                "managed_by_lead": tr["id"],
            }
            _set_trade_notes(follower["id"], json.dumps(follower_state))

def _check_liq_vs_sl_for_position(
    client, coin: str, direction: str, entry_px: float, current_sl: float
) -> None:
    ""
    if not hasattr(client, "position_liquidation"):
        return
    try:
        info = client.position_liquidation(coin)
    except Exception as e:
        log.warning("position_liquidation(%s) failed: %s", coin, e)
        return
    if info is None:
        return
    liq_px = info.get("liq_px")
    margin_mode = info.get("margin_mode", "cross")
    leverage = info.get("leverage", 0) or 0
    try:
        buffer = float(os.getenv("LIQ_SL_BUFFER", "0.3"))
    except (TypeError, ValueError):
        buffer = 0.3
    sev, msg = check_liq_vs_sl(
        direction=direction,
        sl_px=current_sl,
        liq_px=liq_px,
        margin_mode=margin_mode,
        entry_px=entry_px,
        buffer_pct=buffer,
    )
    if sev == "ok":
        return
    log_fn = log.error if sev == "critical" else log.warning
    log_fn("LIQ-RISK %s %s: %s", sev.upper(), coin, msg)

    try:
        from bot.notifier import Notifier
        n = Notifier()
        n.critical(
            f"LIQ-RISK {sev.upper()} {coin}: {msg}",
            dedup_key=f"liq_risk_{coin}",
        )
    except Exception:
        pass

    if margin_mode == "isolated" and hasattr(client, "update_leverage"):
        try:
            new_lev = leverage if leverage > 0 else None
            if new_lev is None:

                try:
                    new_lev = client.asset(coin).max_leverage
                except Exception:
                    new_lev = 1
            resp = client.update_leverage(coin, new_lev, is_cross=True)
            if resp is not None:
                log.warning(
                    "LIQ-RISK %s: switched isolated→cross @ %dx (resp ok)",
                    coin, new_lev,
                )
            else:
                log.error(
                    "..."
                    "...",
                    coin,
                )
        except Exception as e:
            log.exception("LIQ-RISK %s: cross switch exception: %s", coin, e)

def _try_compute_close_pnl(client, coin, direction, size, trade_open_iso=None):
    ""
    try:
        fills = client.user_fills()
    except Exception as e:
        log.warning("user_fills() failed in emergency close: %s", e)
        return None, None
    try:
        if hasattr(client, "compute_realized_pnl"):
            return client.compute_realized_pnl(
                fills, coin, direction, size=size, trade_open_iso=trade_open_iso
            )
        return _compute_realized_pnl(
            fills, coin, direction, size=size, trade_open_iso=trade_open_iso
        )
    except Exception as e:
        log.warning("compute_realized_pnl failed in emergency close: %s", e)
        return None, None

def _compute_realized_pnl(
    fills: list[dict],
    coin: str,
    direction: str,
    size: float,
    trade_open_iso: str | None,
) -> tuple[float | None, float | None]:
    ""
    if not fills:
        return None, None

    open_ms = 0
    if trade_open_iso:
        try:
            from datetime import datetime as _dt, timezone as _tz
            dt = _dt.fromisoformat(trade_open_iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz.utc)
            open_ms = int(dt.timestamp() * 1000) - 60000
        except Exception:
            open_ms = 0

    expected_dir_substr = "Close Long" if direction == "long" else "Close Short"

    matching = []
    for f in fills:
        if f.get("coin") != coin:
            continue
        d = f.get("dir", "")
        if expected_dir_substr not in d:
            continue
        try:
            t_ms = int(f.get("time", 0))
        except Exception:
            t_ms = 0
        if open_ms and t_ms < open_ms:
            continue
        matching.append(f)

    if not matching:
        return None, None

    total_pnl = 0.0
    total_sz = 0.0
    weighted_px_sum = 0.0
    for f in matching:
        try:
            pnl = float(f.get("closedPnl", 0))
            sz = float(f.get("sz", 0))
            px = float(f.get("px", 0))
        except (TypeError, ValueError):
            continue
        total_pnl += pnl
        total_sz += sz
        weighted_px_sum += px * sz

    avg_px = weighted_px_sum / total_sz if total_sz > 0 else None

    return total_pnl, avg_px

def _parse_current_stop(notes: str | None, fallback: float) -> float:
    if not notes:
        return float(fallback)
    try:
        d = json.loads(notes)
        return float(d.get("current_stop", fallback))
    except Exception:
        return float(fallback)

def _parse_sl_oid(notes: str | None) -> int | None:
    if not notes:
        return None
    try:
        d = json.loads(notes)
        return d.get("sl_oid")
    except Exception:
        return None

def _set_trade_notes(trade_id: int, notes: str) -> None:
    with _conn() as con:
        con.execute("UPDATE trades SET notes = ? WHERE id = ?", (notes, trade_id))

def _short(resp) -> str:
    s = str(resp)
    return s if len(s) < 400 else s[:400] + "...(truncated)"
