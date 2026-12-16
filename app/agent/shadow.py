"""Shadow / Trained Bot — parallel live paper-trading engine.

Runs alongside the Main Bot on live market prices using learned_profiles.json
and AI backtest lessons, recording all positions/trades ONLY in shadow_positions
and shadow_trades (never sending orders to MetaTrader 5).
"""
import logging
import math
import uuid
from datetime import datetime, timezone

from app.risk.engine import (
    _correlated_count,
    _get_news_currencies,
    calc_position_size,
    estimate_trade_risk_usd,
    get_contract_size,
    get_usd_per_price_unit,
    is_crypto_symbol,
    is_market_open,
    pip_size,
)
from app.strategy.quant_engine import QuantEngine

log = logging.getLogger("ai-trader.shadow")


class ShadowBot:
    """Parallel paper-trading bot using trained backtest profiles."""

    def __init__(self, feed, repo, risk_cfg: dict, settings: dict, calendar=None):
        self.feed = feed
        self.repo = repo
        self.risk_cfg = risk_cfg.get("risk", risk_cfg)
        self.settings = settings or {}
        self.calendar = calendar
        self.quant = QuantEngine(settings=self.settings, use_learned_profiles=True)
        self._acted_candles = {}

    def reload(self, settings: dict, risk_cfg: dict, calendar=None):
        self.settings = settings or {}
        self.risk_cfg = (risk_cfg or {}).get("risk", risk_cfg or {})
        if calendar is not None:
            self.calendar = calendar
        self.quant.settings = self.settings
        self.quant.learned_profiles = self.quant._load_learned_profiles()

    def _normal_spread(self, symbol: str) -> float:
        s = (symbol or "").upper()
        if is_crypto_symbol(s):
            tick = self.feed.get_tick(symbol) if hasattr(self.feed, "get_tick") else None
            price = (tick or {}).get("bid") or 0.0
            if price > 0:
                return max(pip_size(symbol) * 2.0, price * 0.0008)
            return 60.0 if "BTC" in s else (2.5 if "ETH" in s else pip_size(symbol) * 15.0)
        if "XAU" in s or "GOLD" in s:
            return max(pip_size(symbol) * 2.5, 0.35)
        if "BRENT" in s or "OIL" in s or "WTI" in s:
            return max(pip_size(symbol) * 2.5, 0.05)
        if "US30" in s or "WS30" in s or s.startswith("DJ") or "DOW" in s:
            return max(pip_size(symbol) * 3.0, 3.0)
        return pip_size(symbol) * 1.8

    def _shadow_daily_pnl(self, open_pos: list) -> float:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rows = self.repo.conn.execute(
            "SELECT profit_loss FROM shadow_trades WHERE status='closed' AND substr(exit_ts,1,10)=?",
            (today,),
        ).fetchall()
        realized = sum(float(r["profit_loss"] or 0.0) for r in rows)
        floating = 0.0
        for p in open_pos:
            lots = float(p.get("volume") or 0.0)
            entry_p = float(p.get("entry_price") or 0.0)
            if lots <= 0 or entry_p <= 0:
                continue
            unit_usd = get_usd_per_price_unit(p["symbol"], self.feed, entry_p)
            tick = self.feed.get_tick(p["symbol"]) if hasattr(self.feed, "get_tick") else None
            if tick is not None:
                cur = tick.get("bid") if p["direction"] == "BUY" else tick.get("ask")
                if cur is not None:
                    side_p = 1 if p["direction"] == "BUY" else -1
                    floating += side_p * (cur - entry_p) * lots * unit_usd
                    continue
        return realized + floating

    def _shadow_consecutive_losses(self) -> int:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rows = self.repo.conn.execute(
            "SELECT profit_loss FROM shadow_trades WHERE status='closed' AND substr(exit_ts,1,10)=? "
            "ORDER BY exit_ts DESC LIMIT 20",
            (today,),
        ).fetchall()
        n = 0
        for r in rows:
            if float(r["profit_loss"] or 0.0) < 0:
                n += 1
            else:
                break
        return n

    def _check_sl_tp(self):
        for pos in self.repo.open_shadow_positions():
            tick = self.feed.get_tick(pos["symbol"])
            if tick is None:
                continue
            bid, ask = tick["bid"], tick["ask"]
            spread = max(0.0, float(ask) - float(bid))
            sl = pos.get("stop_loss")
            tp = pos.get("take_profit")

            # Also inspect M5 candles since opened_ts so an offline gap doesn't miss earlier SL/TP hits
            lo_bound, hi_bound = bid, bid
            ask_lo, ask_hi = ask, ask
            try:
                candles = self.feed.get_candles(pos["symbol"], "M5", 100) or []
                opened_str = str(pos.get("opened_ts") or "")
                since = [c for c in candles if not opened_str or str(c.get("time", "")) >= opened_str[:16]]
                if since:
                    lo_bound = min([bid] + [float(c["low"]) for c in since])
                    hi_bound = max([bid] + [float(c["high"]) for c in since])
                    ask_lo = lo_bound + spread
                    ask_hi = hi_bound + spread
            except Exception:
                pass

            reason = None
            exit_price = None
            if pos["direction"] == "BUY":
                if sl and lo_bound <= sl:
                    # Simulate server-side resting SL stop fill (avoids huge fake offline restart gaps)
                    reason, exit_price = "shadow_sl_hit", float(sl)
                elif tp and hi_bound >= tp:
                    reason, exit_price = "shadow_tp_hit", float(tp)
            else:
                if sl and ask_hi >= sl:
                    reason, exit_price = "shadow_sl_hit", float(sl)
                elif tp and ask_lo <= tp:
                    reason, exit_price = "shadow_tp_hit", float(tp)

            if reason and exit_price is not None:
                entry = float(pos["entry_price"])
                vol = float(pos["volume"])
                unit_usd = get_usd_per_price_unit(pos["symbol"], self.feed, entry)
                side = 1 if pos["direction"] == "BUY" else -1
                pnl = round(side * (exit_price - entry) * vol * unit_usd, 2)
                risk_amt = abs(entry - sl) * vol * unit_usd if sl else 1.0
                r_mult = round(pnl / risk_amt, 2) if risk_amt > 0 else 0.0
                self.repo.close_shadow_position(pos["ticket"])
                self.repo.close_shadow_trade(pos["ticket"], exit_price, pnl, r_mult, reason)
                log.info(f"[SHADOW] CLOSED {pos['symbol']} {pos['direction']} @ {exit_price} PnL={pnl:.2f}")

    def tick(self, symbols: list):
        sh_cfg = self.settings.get("shadow_bot", {})
        if not sh_cfg.get("enabled", True):
            return
        self._check_sl_tp()

        init_bal = float(sh_cfg.get("initial_balance", 30.0))
        stats = self.repo.shadow_stats(initial_balance=init_bal)
        balance = stats["current_balance"]
        min_bal = float(self.risk_cfg.get("min_trading_balance", 12.0))
        if balance < min_bal:
            return

        # Max drawdown guard for shadow account
        max_dd = float(self.risk_cfg.get("max_drawdown") or 0.0)
        if max_dd > 0 and init_bal > 0:
            peak = init_bal
            eq = init_bal
            closed_rows = self.repo.conn.execute(
                "SELECT profit_loss FROM shadow_trades WHERE status='closed' ORDER BY exit_ts ASC"
            ).fetchall()
            for r in closed_rows:
                eq += float(r["profit_loss"] or 0.0)
                peak = max(peak, eq)
            if peak > 0 and (peak - balance) / peak >= max_dd:
                return

        open_pos = stats["open_positions"]
        max_open = int(self.risk_cfg.get("max_open_positions", 5))
        if len(open_pos) >= max_open:
            return

        # Daily loss & consecutive losses guard
        allow_micro = bool(self.risk_cfg.get("allow_micro_lot_small_account", True)) and balance < 500
        eff_daily = float(self.risk_cfg.get("max_daily_loss", 0.02))
        if allow_micro and balance < 200:
            eff_daily = max(eff_daily, float(self.risk_cfg.get("max_small_account_daily_loss", 0.12)))
        if self._shadow_daily_pnl(open_pos) <= -eff_daily * balance:
            return
        max_cons = int(self.risk_cfg.get("max_consecutive_losses", 3))
        if self._shadow_consecutive_losses() >= max_cons:
            return

        open_syms = {p["symbol"] for p in open_pos}
        crypto_enabled = self.settings.get("trading", {}).get("crypto_trading_enabled", True)

        for sym in symbols:
            try:
                if sym in open_syms:
                    continue
                if not crypto_enabled and is_crypto_symbol(sym):
                    continue
                if not is_market_open(sym):
                    continue

                # Correlation & spread & calendar news gates
                max_corr = int(self.risk_cfg.get("max_correlated_exposure", 3))
                if _correlated_count(sym, list(open_syms)) >= max_corr:
                    continue

                spread = self.feed.get_spread(sym) if hasattr(self.feed, "get_spread") else None
                normal = self._normal_spread(sym)
                max_sp_mult = float(self.risk_cfg.get("max_spread_multiplier", 3.0))
                if spread is None or (normal and spread > normal * max_sp_mult):
                    continue

                if isinstance(self.calendar, Exception) and self.risk_cfg.get("calendar_fail_closed", True):
                    continue
                if self.calendar is not None and not isinstance(self.calendar, Exception):
                    events = self.calendar.upcoming_events(currencies=_get_news_currencies(sym), within_hours=1)
                    high = [e for e in events if e.get("importance") == "HIGH"]
                    if high and min(e["hours_away"] for e in high) < 0.5:
                        continue

                dec = self.quant.analyze_symbol(sym, self.feed)
                if not dec or dec.get("decision") not in ("BUY", "SELL"):
                    continue

                ctime = dec.get("candle_time")
                if ctime and self._acted_candles.get(sym) == ctime:
                    continue

                entry = (dec.get("entry") or {}).get("price")
                sl = dec.get("stop_loss")
                tps = dec.get("take_profit") or []
                if entry is None or sl is None or not tps:
                    continue

                sym_info = self.feed.get_symbol_info(sym) if hasattr(self.feed, "get_symbol_info") else None
                vmin = float((sym_info or {}).get("volume_min") or 0.01)
                vstep = float((sym_info or {}).get("volume_step") or 0.01)
                stops_lvl = float((sym_info or {}).get("trade_stops_level") or 0)
                pt = float((sym_info or {}).get("point") or 0.0)
                if stops_lvl > 0 and pt > 0:
                    min_stop = stops_lvl * pt
                    if abs(entry - sl) < min_stop - 1e-12 or abs(tps[0] - entry) < min_stop - 1e-12:
                        continue

                csize = get_contract_size(sym, self.feed)
                unit_usd = get_usd_per_price_unit(sym, self.feed, entry)
                max_micro = float(self.risk_cfg.get("max_small_account_risk_pct", 0.08))
                risk_pct = float(self.risk_cfg.get("max_risk_per_trade", 0.005))
                lots = calc_position_size(
                    balance, risk_pct, entry, sl, sym,
                    allow_micro=allow_micro, max_micro_risk_pct=max_micro,
                    contract_size_override=csize, volume_min=vmin, volume_step=vstep,
                    usd_per_unit_override=unit_usd,
                )
                if lots <= 0:
                    continue

                budget_pct = max_micro if allow_micro else risk_pct
                est_usd = estimate_trade_risk_usd(sym, dec["decision"], lots, entry, sl, self.feed)
                if balance > 0 and est_usd > balance * budget_pct * 1.005:
                    continue

                if ctime:
                    self._acted_candles[sym] = ctime
                ticket = f"SHD-{uuid.uuid4().hex[:10]}"
                profile = (self.quant.learned_profiles or {}).get(sym, {})
                lessons = profile.get("ai_lessons") or profile.get("lessons") or []
                adx_val = (dec.get("market_context") or {}).get("adx")

                self.repo.save_shadow_position({
                    "ticket": ticket,
                    "symbol": sym,
                    "direction": dec["decision"],
                    "volume": lots,
                    "entry_price": entry,
                    "stop_loss": sl,
                    "take_profit": tps[0],
                    "opened_ts": datetime.now(timezone.utc).isoformat(),
                    "status": "open",
                })
                self.repo.save_shadow_trade({
                    "trade_id": ticket,
                    "opened_ts": datetime.now(timezone.utc).isoformat(),
                    "symbol": sym,
                    "direction": dec["decision"],
                    "entry": entry,
                    "stop_loss": sl,
                    "take_profit": tps[0],
                    "position_size": lots,
                    "setup": dec.get("setup"),
                    "adx": adx_val,
                    "ai_lessons": lessons,
                    "status": "open",
                })
                open_syms.add(sym)
                if len(open_syms) >= max_open:
                    break
                log.info(f"[SHADOW] OPEN {dec['decision']} {sym} {lots} @ {entry} SL={sl} TP={tps[0]}")
            except Exception as exc:
                log.warning(f"[SHADOW] {sym} skipped: {exc}")
