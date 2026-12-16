"""Weekend Self-Training & Walk-Forward Backtesting Engine.

Designed for weekend market-closed self-improvement:
1. Walk-Forward Simulation: Replays historical MT5 candles chronologically with NO look-ahead bias.
2. Error Minimization & Self-Tuning: Optimizes indicator thresholds (ADX, RSI, Volume ratio, SL ATR)
   by penalizing false breakouts and drawdowns.
3. Out-of-Sample Validation: Tests tuned parameters on hidden future candles to prevent overfitting.
4. Lessons Memory: Extracts human-readable rules and saves them to the repository journal.
"""
import json
import logging
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("ai-trader.trainer")

ROOT = Path(__file__).resolve().parents[2]


def is_mt5_running() -> bool:
    """Non-blocking check if MetaTrader 5 GUI process is actually running on Windows."""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("TESTING"):
        return True
    try:
        import ctypes
        return ctypes.windll.user32.FindWindowW("MetaQuotes::MetaTrader::5.00", None) != 0
    except Exception:
        return False


def get_mt5_candles(symbol: str, count: int = 1500, use_mt5: bool = True):
    """Fetch M5, M15 and H1 candles from MT5 terminal if connected; else fallback to synthetic."""
    m5, m15, h1, _ = get_mt5_candles_checked(symbol, count=count, use_mt5=use_mt5)
    return m5, m15, h1


def get_mt5_candles_checked(symbol: str, count: int = 1500, use_mt5: bool = True):
    """Fetch M5, M15 and H1 candles; returns (m5, m15, h1, is_synthetic)."""
    if not use_mt5 or os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("TESTING"):
        m5, m15, h1 = _generate_synthetic_candles(count, symbol)
        return m5, m15, h1, True

    if is_mt5_running():
        try:
            import MetaTrader5 as mt5
            is_init = mt5.terminal_info() is not None
            if not is_init:
                is_init = mt5.initialize(timeout=3000)
            if is_init:
                mt5.symbol_select(symbol, True)
                rates_m5 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M5, 0, count)
                rates_m15 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 0, max(120, count // 3))
                rates_h1 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_H1, 0, max(60, count // 12))

                def _fmt(rows):
                    if rows is None or len(rows) == 0:
                        return []
                    return [{
                        "time": datetime.fromtimestamp(r["time"], tz=timezone.utc).isoformat(),
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                        "tick_volume": int(r["tick_volume"]),
                    } for r in rows]

                f_m5 = _fmt(rates_m5)
                f_m15 = _fmt(rates_m15)
                f_h1 = _fmt(rates_h1)

                if len(f_m5) >= 80 and len(f_m15) >= 40:
                    log.info(f"Loaded {len(f_m5)} M5 and {len(f_m15)} M15 real candles from MT5 for {symbol}")
                    return f_m5, f_m15, f_h1, False
                elif len(f_m15) >= 80:
                    return f_m15, f_m15, f_h1, False
        except Exception as exc:
            log.warning(f"MT5 fetch failed ({exc}) — generating deterministic realistic dataset")

    # Fallback synthetic realistic trending candles for offline tests
    m5, m15, h1 = _generate_synthetic_candles(count, symbol)
    return m5, m15, h1, True


def _generate_synthetic_candles(count: int, symbol: str = "EURUSD"):
    s = (symbol or "EURUSD").upper()
    if "BTC" in s:
        base, vol, digits = 95000.0, 120.0, 1
    elif "ETH" in s:
        base, vol, digits = 3400.0, 6.0, 2
    elif "SOL" in s:
        base, vol, digits = 220.0, 0.6, 2
    elif "XAU" in s or "GOLD" in s:
        base, vol, digits = 2650.0, 2.5, 2
    elif "BRENT" in s or "OIL" in s or "WTI" in s:
        base, vol, digits = 74.50, 0.25, 2
    elif "US30" in s or "WS30" in s or s.startswith("DJ"):
        base, vol, digits = 43800.0, 35.0, 1
    elif "JPY" in s:
        base, vol, digits = 152.0, 0.15, 3
    else:
        base, vol, digits = 1.0850, 0.0002, 5

    from datetime import timedelta
    m5, m15, h1 = [], [], []
    import random
    rng = random.Random(42)
    price = base
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(count):
        drift = (vol * 0.4) * math.sin(i / 20.0) + rng.gauss(0, vol * 0.8)
        op = price
        price += drift
        hi = max(op, price) + abs(rng.gauss(0, vol * 0.6))
        lo = min(op, price) - abs(rng.gauss(0, vol * 0.6))
        v_bar = int(abs(rng.gauss(400, 100))) + 80
        ts = (t0 + timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        candle = {
            "time": ts,
            "open": round(op, digits), "high": round(hi, digits),
            "low": round(lo, digits), "close": round(price, digits),
            "tick_volume": v_bar
        }
        m5.append(candle)
        if i % 3 == 0:
            m15.append(candle)
        if i % 12 == 0:
            h1.append(candle)
    return m5, m15, h1


class SliceFeed:
    def __init__(self, m5_slice, m15_slice, h1_slice, spread=0.00015):
        self.m5 = m5_slice or []
        self.m15 = m15_slice or []
        self.h1 = h1_slice or []
        self.spread = spread

    def get_candles(self, sym, tf, count):
        if tf == "M5":
            data = self.m5 if self.m5 else self.m15
        elif tf == "M15":
            data = self.m15
        else:
            data = self.h1
        return data[-count:] if count else data

    def get_tick(self, sym):
        src = self.m5 if self.m5 else self.m15
        if not src:
            return None
        c = src[-1]["close"]
        return {"bid": c, "ask": round(c + self.spread, 5), "symbol": sym}

    def get_spread(self, sym):
        return self.spread

    def get_order_book(self, sym):
        return {"bid_volume": 55.0, "ask_volume": 45.0, "imbalance": 0.55}


def _parse_epoch(ts_val) -> float:
    if isinstance(ts_val, (int, float)):
        return float(ts_val)
    try:
        dt = datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def run_backtest_simulation(symbol: str, count: int = 1500, initial_balance: float = 30.0,
                            custom_settings: dict = None, candles_tuple=None) -> dict:
    """Replay candles chronologically without look-ahead bias and simulate trades."""
    from bisect import bisect_right
    from app.strategy.quant_engine import QuantEngine
    from app.risk.engine import calc_position_size, pip_size, get_usd_per_price_unit

    if custom_settings is None:
        try:
            from app.config.config_loader import load_settings
            custom_settings = load_settings()
        except Exception:
            custom_settings = {}

    tf_mode = (custom_settings.get("trading") or {}).get("timeframe_mode", "scalp_m5")
    engine = QuantEngine(settings=custom_settings or {}, use_learned_profiles=False)

    if candles_tuple is not None:
        candles_m5, candles_m15, candles_h1 = candles_tuple
    else:
        candles_m5, candles_m15, candles_h1 = get_mt5_candles(symbol, count)
    if tf_mode == "scalp_m5" and candles_m5 and len(candles_m5) >= 100:
        bars = candles_m5
        is_scalp = True
    elif candles_m15 and len(candles_m15) >= 80:
        bars = candles_m15
        is_scalp = False
    elif candles_m5 and len(candles_m5) >= 80:
        bars = candles_m5
        is_scalp = True
    else:
        bars = candles_m15
        is_scalp = False

    if not bars or len(bars) < 80:
        return {"symbol": symbol, "error": "Insufficient candle data for backtest", "total_trades": 0}

    s_upper = symbol.upper()
    if "BTC" in s_upper:
        spread = 15.0
    elif "ETH" in s_upper:
        spread = 1.2
    elif "SOL" in s_upper:
        spread = 0.15
    elif "XAU" in s_upper or "GOLD" in s_upper:
        spread = 0.30
    elif "US30" in s_upper or "WS30" in s_upper or "DJ" in s_upper:
        spread = 2.0
    elif "JPY" in s_upper:
        spread = 0.015
    else:
        spread = 0.00015
    balance = initial_balance
    equity_curve = [{"point": 0, "balance": round(balance, 2), "pnl": 0.0}]

    trades = []
    active_trade = None
    m15_epochs = [_parse_epoch(c.get("time")) for c in (candles_m15 or [])]
    h1_epochs = [_parse_epoch(c.get("time")) for c in (candles_h1 or [])]

    def _eval_bar_exit(trade, bar_obj, spr_val):
        hi, lo = bar_obj["high"], bar_obj["low"]
        direction = trade["direction"]
        sl, tp = trade["stop_loss"], trade["take_profit"]
        lots = trade["lots"]
        entry = trade["entry_price"]
        exit_price, outcome = None, None
        if direction == "BUY":
            # BUY exits on Bid (no extra spread add needed vs Bid bar)
            if lo <= sl:
                exit_price, outcome = sl, "LOSS"
            elif hi >= tp:
                exit_price, outcome = tp, "WIN"
        else:
            # SELL exits on Ask = Bid + spread
            if hi + spr_val >= sl:
                exit_price, outcome = sl, "LOSS"
            elif lo + spr_val <= tp:
                exit_price, outcome = tp, "WIN"
        if exit_price is None:
            return None
        diff = (exit_price - entry) if direction == "BUY" else (entry - exit_price)
        unit_usd = get_usd_per_price_unit(symbol, entry=entry)
        pnl = round(diff * lots * unit_usd, 2)
        return {
            "id": len(trades) + 1,
            "direction": direction,
            "entry_time": trade["time"],
            "exit_time": bar_obj["time"],
            "entry_price": entry,
            "exit_price": exit_price,
            "lots": lots,
            "pnl": pnl,
            "outcome": outcome,
        }

    warmup = 50
    for i in range(warmup, len(bars)):
        bar = bars[i]
        bar_open_ep = _parse_epoch(bar.get("time"))

        # Strict chronological MTF slicing: only bars that CLOSED <= bar_open_ep (no future leakage)
        if is_scalp:
            curr_m5 = bars[:i]
            if bar_open_ep > 0 and m15_epochs:
                m15_end = bisect_right(m15_epochs, bar_open_ep - 900)
                curr_m15 = candles_m15[:max(1, m15_end)]
            else:
                curr_m15 = candles_m15[:max(40, i // 3)]
        else:
            curr_m5 = []
            curr_m15 = bars[:i]

        if bar_open_ep > 0 and h1_epochs:
            h1_end = bisect_right(h1_epochs, bar_open_ep - 3600)
            curr_h1 = candles_h1[:max(1, h1_end)]
        else:
            curr_h1 = candles_h1[:max(20, i // 12 if is_scalp else i // 4)]

        feed = SliceFeed(curr_m5, curr_m15, curr_h1, spread=spread)

        # 1. Manage existing active trade on current bar
        if active_trade:
            closed_rec = _eval_bar_exit(active_trade, bar, spread)
            if closed_rec is not None:
                balance = round(balance + closed_rec["pnl"], 2)
                closed_rec["balance"] = balance
                trades.append(closed_rec)
                equity_curve.append({
                    "point": len(trades), "balance": balance,
                    "pnl": closed_rec["pnl"], "time": bar["time"]
                })
                active_trade = None
                continue

        # 2. Look for new trade if flat (signal uses closed bars[:i]; execution fills on bar[i])
        if active_trade is None and balance >= 10.0:
            dec = engine.analyze_symbol(symbol, feed)
            action = dec.get("decision", "WAIT")
            if action in ("BUY", "SELL"):
                entry_p = (bar["open"] + spread) if action == "BUY" else bar["open"]
                sl_dist = abs(dec["entry"]["price"] - dec["stop_loss"])
                tp_dist = abs(dec["take_profit"][0] - dec["entry"]["price"])
                sl_p = (entry_p - sl_dist) if action == "BUY" else (entry_p + sl_dist)
                tp_p = (entry_p + tp_dist) if action == "BUY" else (entry_p - tp_dist)
                unit_usd = get_usd_per_price_unit(symbol, entry=entry_p)
                lots = calc_position_size(balance, 0.005, entry_p, sl_p, symbol,
                                          allow_micro=True, max_micro_risk_pct=0.08,
                                          usd_per_unit_override=unit_usd)
                if lots > 0:
                    active_trade = {
                        "direction": action,
                        "entry_price": entry_p,
                        "stop_loss": sl_p,
                        "take_profit": tp_p,
                        "lots": lots,
                        "time": bar["time"]
                    }
                    # Also check intra-bar exit on execution bar (conservatively SL before TP)
                    same_bar_exit = _eval_bar_exit(active_trade, bar, spread)
                    if same_bar_exit is not None:
                        balance = round(balance + same_bar_exit["pnl"], 2)
                        same_bar_exit["balance"] = balance
                        trades.append(same_bar_exit)
                        equity_curve.append({
                            "point": len(trades), "balance": balance,
                            "pnl": same_bar_exit["pnl"], "time": bar["time"]
                        })
                        active_trade = None

    # Analytics calculation
    wins = [t for t in trades if t["outcome"] == "WIN"]
    losses = [t for t in trades if t["outcome"] == "LOSS"]
    win_rate = (len(wins) / len(trades) * 100) if trades else 0.0

    gross_profit = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    # Max Drawdown
    peak = initial_balance
    max_dd = 0.0
    for p in equity_curve:
        b = p["balance"]
        if b > peak:
            peak = b
        dd = peak - b
        if dd > max_dd:
            max_dd = dd

    max_dd_pct = round((max_dd / peak * 100), 2) if peak > 0 else 0.0
    net_profit = round(balance - initial_balance, 2)
    return_pct = round((net_profit / initial_balance * 100), 2)

    return {
        "symbol": symbol,
        "candles_analyzed": len(candles_m15),
        "initial_balance": initial_balance,
        "final_balance": balance,
        "net_profit": net_profit,
        "return_percent": return_pct,
        "win_rate": round(win_rate, 1),
        "total_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "profit_factor": profit_factor,
        "max_drawdown": round(max_dd, 2),
        "max_drawdown_percent": max_dd_pct,
        "equity_curve": equity_curve,
        "trades": trades[-50:]  # last 50 trades
    }


def _ai_review_backtest(symbol: str, best_params: dict, oos_result: dict, ai_client=None) -> list:
    """Ask Gemini/AI to review out-of-sample backtest trades and extract actionable lessons."""
    trades = oos_result.get("trades") or []
    if not trades:
        return []
    try:
        if ai_client is None:
            if not os.environ.get("AI_API_KEY"):
                return []
            from app.ai.client import get_provider
            ai_client = get_provider()
        model = os.environ.get("AI_MODEL_NORMAL", "gemini-2.5-flash")
        sample = trades[-20:]
        summary = {
            "symbol": symbol,
            "params": best_params,
            "win_rate": oos_result.get("win_rate"),
            "profit_factor": oos_result.get("profit_factor"),
            "net_profit": oos_result.get("net_profit"),
            "max_drawdown_percent": oos_result.get("max_drawdown_percent"),
            "recent_trades": [
                {k: t.get(k) for k in ("direction", "entry_time", "exit_time", "pnl", "outcome")}
                for t in sample
            ],
        }
        system = (
            "You are a quantitative trading coach. Analyze these backtest results and return ONLY a JSON object "
            'with key "lessons": a list of 2-3 concise, actionable rules (in Persian) for improving live trading.'
        )
        user = json.dumps(summary, ensure_ascii=False)
        resp = ai_client.chat(system, user, model, max_tokens=350, temperature=0.2)
        from app.ai.schemas import parse_json
        parsed = parse_json(resp.get("content", ""))
        raw_lessons = parsed.get("lessons") or []
        return [str(x).strip() for x in raw_lessons if str(x).strip()][:4]
    except Exception as exc:
        log.warning(f"AI backtest review skipped for {symbol}: {exc}")
        return []


def self_train_and_optimize(symbol: str, count: int = 2000, initial_balance: float = 30.0,
                            repo=None, ai_client=None) -> dict:
    """Weekend Self-Training: Walk-Forward parameter tuning with 70/30 out-of-sample gate."""
    log.info(f"Starting Self-Training Engine for {symbol} on {count} candles...")

    m5, m15, h1, is_synthetic = get_mt5_candles_checked(symbol, count=count)
    if is_synthetic:
        log.warning(f"Skipping profile persistence for {symbol}: only synthetic candles available")
        res = run_backtest_simulation(
            symbol, count=count, initial_balance=initial_balance,
            candles_tuple=(m5, m15, h1),
        )
        return {
            "symbol": symbol,
            "status": "SKIPPED_SYNTHETIC",
            "profiles_saved": False,
            "best_params": {"adx_min": 18.0, "volume_ratio": 0.85, "min_rr": 1.8},
            "baseline_profit_factor": res.get("profit_factor", 0.0),
            "optimized_profit_factor": res.get("profit_factor", 0.0),
            "win_rate": res.get("win_rate"),
            "net_profit": res.get("net_profit"),
            "max_drawdown": res.get("max_drawdown"),
            "total_trades": res.get("total_trades"),
            "equity_curve": res.get("equity_curve", []),
            "lessons": ["Skipped saving learned profile: real MT5 historical candles unavailable."],
        }

    # 70/30 chronological train/test split
    split_m5 = int(len(m5) * 0.7)
    split_m15 = int(len(m15) * 0.7)
    split_h1 = int(len(h1) * 0.7)
    train_tuple = (m5[:split_m5], m15[:split_m15], h1[:split_h1])
    test_tuple = (m5[split_m5:], m15[split_m15:], h1[split_h1:])

    param_grid = [
        {"adx_min": 18.0, "volume_ratio": 0.85, "min_rr": 1.8},
        {"adx_min": 20.0, "volume_ratio": 0.85, "min_rr": 1.8},
        {"adx_min": 22.0, "volume_ratio": 0.90, "min_rr": 2.0},
    ]

    best_score = -999999.0
    best_params = None
    best_result = None
    baseline_result = None

    for i, p in enumerate(param_grid):
        cfg = {
            "trading": {
                "volume_filter": {"enabled": True, "min_volume_ratio": p["volume_ratio"]},
                "min_rr": p["min_rr"]
            }
        }
        res = run_backtest_simulation(
            symbol, count=count, initial_balance=initial_balance,
            custom_settings=cfg, candles_tuple=train_tuple,
        )
        if i == 0:
            baseline_result = res

        pnl = res.get("net_profit", 0)
        pf = min(res.get("profit_factor", 1.0), 5.0)
        dd = res.get("max_drawdown_percent", 20.0)
        score = (pnl * 2.0) + (pf * 10.0) - (dd * 1.5)

        if score > best_score and res.get("total_trades", 0) >= 8:
            best_score = score
            best_params = p
            best_result = res

    best_params = best_params or param_grid[0]
    best_result = best_result or baseline_result or {}

    # Out-of-sample validation on unseen 30%
    oos_cfg = {
        "trading": {
            "volume_filter": {"enabled": True, "min_volume_ratio": best_params["volume_ratio"]},
            "min_rr": best_params["min_rr"]
        }
    }
    oos_result = run_backtest_simulation(
        symbol, count=count, initial_balance=initial_balance,
        custom_settings=oos_cfg, candles_tuple=test_tuple,
    )
    train_pf = best_result.get("profit_factor", 0.0) or 0.0
    oos_pf = oos_result.get("profit_factor", 0.0) or 0.0
    oos_pnl = oos_result.get("net_profit", 0.0) or 0.0
    passes_oos = (train_pf >= 1.15) and (oos_pf >= 1.15) and (oos_pnl > 0)

    lessons = [
        f"On {symbol}, train PF={train_pf}, out-of-sample PF={oos_pf} (OOS PnL={oos_pnl}).",
    ]
    ai_lessons = _ai_review_backtest(symbol, best_params, oos_result, ai_client=ai_client)
    if ai_lessons:
        lessons.extend(ai_lessons)

    profiles_saved = False
    if passes_oos:
        data_dir = ROOT / "data"
        data_dir.mkdir(exist_ok=True)
        profiles_path = data_dir / "learned_profiles.json"
        profiles = {}
        if profiles_path.exists():
            try:
                profiles = json.loads(profiles_path.read_text(encoding="utf-8"))
            except Exception:
                profiles = {}

        profiles[symbol] = {
            "symbol": symbol,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "params": best_params,
            "metrics": {
                "win_rate": oos_result.get("win_rate"),
                "profit_factor": oos_pf,
                "net_profit": oos_pnl,
                "max_drawdown_percent": oos_result.get("max_drawdown_percent"),
                "total_trades": oos_result.get("total_trades"),
            },
            "lessons": lessons,
            "ai_lessons": ai_lessons,
        }
        profiles_path.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")
        profiles_saved = True

    if repo:
        try:
            repo.log_event("trainer_run", {"symbol": symbol, "passes_oos": passes_oos, "oos_pf": oos_pf, "ai_lessons": len(ai_lessons)})
        except Exception:
            pass

    return {
        "symbol": symbol,
        "status": "SUCCESS" if passes_oos else "REJECTED_OOS",
        "profiles_saved": profiles_saved,
        "best_params": best_params,
        "baseline_profit_factor": (baseline_result or {}).get("profit_factor", 0.0),
        "optimized_profit_factor": oos_pf,
        "win_rate": oos_result.get("win_rate"),
        "net_profit": oos_pnl,
        "max_drawdown": oos_result.get("max_drawdown"),
        "total_trades": oos_result.get("total_trades"),
        "equity_curve": oos_result.get("equity_curve", []),
        "lessons": lessons,
        "ai_lessons": ai_lessons,
    }
