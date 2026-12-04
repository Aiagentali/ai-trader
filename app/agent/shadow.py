"""Shadow / Trained Bot — parallel live paper-trading engine.

Runs alongside the Main Bot on live market prices using learned_profiles.json
and AI backtest lessons, recording all positions/trades ONLY in shadow_positions
and shadow_trades (never sending orders to MetaTrader 5).
"""
import logging
import uuid
from datetime import datetime, timezone

from app.risk.engine import calc_position_size, get_contract_size, is_crypto_symbol, is_market_open
from app.strategy.quant_engine import QuantEngine

log = logging.getLogger("ai-trader.shadow")


class ShadowBot:
    """Parallel paper-trading bot using trained backtest profiles."""

    def __init__(self, feed, repo, risk_cfg: dict, settings: dict):
        self.feed = feed
        self.repo = repo
        self.risk_cfg = risk_cfg.get("risk", risk_cfg)
        self.settings = settings or {}
        self.quant = QuantEngine(settings=self.settings, use_learned_profiles=True)
        self._acted_candles = {}

    def reload(self, settings: dict, risk_cfg: dict):
        self.settings = settings or {}
        self.risk_cfg = (risk_cfg or {}).get("risk", risk_cfg or {})
        self.quant.settings = self.settings
        self.quant.learned_profiles = self.quant._load_learned_profiles()

    def _check_sl_tp(self):
        for pos in self.repo.open_shadow_positions():
            tick = self.feed.get_tick(pos["symbol"])
            if tick is None:
                continue
            bid, ask = tick["bid"], tick["ask"]
            sl = pos.get("stop_loss")
            tp = pos.get("take_profit")
            reason = None
            exit_price = None
            if pos["direction"] == "BUY":
                if sl and bid <= sl:
                    reason, exit_price = "shadow_sl_hit", bid
                elif tp and bid >= tp:
                    reason, exit_price = "shadow_tp_hit", bid
            else:
                if sl and ask >= sl:
                    reason, exit_price = "shadow_sl_hit", ask
                elif tp and ask <= tp:
                    reason, exit_price = "shadow_tp_hit", ask

            if reason and exit_price is not None:
                csize = get_contract_size(pos["symbol"], self.feed)
                entry = float(pos["entry_price"])
                vol = float(pos["volume"])
                side = 1 if pos["direction"] == "BUY" else -1
                pnl = round(side * (exit_price - entry) * vol * csize, 2)
                risk_amt = abs(entry - sl) * vol * csize if sl else 1.0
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

        open_pos = stats["open_positions"]
        max_open = int(self.risk_cfg.get("max_open_positions", 5))
        if len(open_pos) >= max_open:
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

                csize = get_contract_size(sym, self.feed)
                allow_micro = bool(self.risk_cfg.get("allow_micro_lot_small_account", True)) and balance < 500
                max_micro = float(self.risk_cfg.get("max_small_account_risk_pct", 0.08))
                risk_pct = float(self.risk_cfg.get("max_risk_per_trade", 0.005))
                lots = calc_position_size(
                    balance, risk_pct, entry, sl, sym,
                    allow_micro=allow_micro, max_micro_risk_pct=max_micro,
                    contract_size_override=csize,
                )
                if lots <= 0:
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
