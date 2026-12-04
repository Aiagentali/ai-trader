"""Repository layer — all SQL lives here. Components never touch SQL directly."""
import json
from datetime import datetime, timezone

from app.database.models import get_connection, init_db


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


class Repository:
    def __init__(self, db_path: str = None):
        init_db(db_path)
        self.conn = get_connection(db_path)
        self._ensure_shadow_tables()

    def _ensure_shadow_tables(self):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS shadow_positions ("
            "ticket TEXT PRIMARY KEY, symbol TEXT, direction TEXT, volume REAL, "
            "entry_price REAL, stop_loss REAL, take_profit REAL, opened_ts TEXT, status TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS shadow_trades ("
            "trade_id TEXT PRIMARY KEY, opened_ts TEXT, exit_ts TEXT, symbol TEXT, "
            "direction TEXT, entry REAL, stop_loss REAL, take_profit REAL, "
            "position_size REAL, exit_price REAL, profit_loss REAL, r_multiple REAL, "
            "exit_reason TEXT, setup TEXT, adx REAL, ai_lessons TEXT, status TEXT)"
        )
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---- market snapshots / analysis / thesis ----
    def save_snapshot(self, symbol: str, timeframe: str, payload: dict):
        self.conn.execute(
            "INSERT INTO market_snapshots(symbol, ts, timeframe, payload) VALUES (?,?,?,?)",
            (symbol, utcnow(), timeframe, _j(payload)))
        self.conn.commit()

    def save_analysis(self, symbol: str, level: str, summary: str, payload: dict):
        self.conn.execute(
            "INSERT INTO market_analysis(symbol, ts, level, summary, payload) VALUES (?,?,?,?,?)",
            (symbol, utcnow(), level, summary, _j(payload)))
        self.conn.commit()

    def save_thesis(self, symbol: str, bias: str, regime: str, thesis: str,
                    invalidation: str, payload: dict):
        self.conn.execute(
            "INSERT INTO market_thesis(symbol, ts, bias, regime, thesis, invalidation, payload) "
            "VALUES (?,?,?,?,?,?,?)",
            (symbol, utcnow(), bias, regime, thesis, invalidation, _j(payload)))
        self.conn.commit()

    def latest_thesis(self, symbol: str):
        row = self.conn.execute(
            "SELECT * FROM market_thesis WHERE symbol=? ORDER BY id DESC LIMIT 1",
            (symbol,)).fetchone()
        return dict(row) if row else None

    def thesis_history(self, symbol: str, limit: int = 24):
        rows = self.conn.execute(
            "SELECT ts, bias, regime, thesis FROM market_thesis WHERE symbol=? "
            "ORDER BY id DESC LIMIT ?", (symbol, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ---- news / calendar ----
    def save_news(self, item: dict) -> bool:
        """Returns True if inserted (not duplicate)."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO news(source, title, url, published_ts, currencies, importance, "
            "category, summary) VALUES (?,?,?,?,?,?,?,?)",
            (item.get("source"), item.get("title"), item.get("url"),
             item.get("published_ts"), _j(item.get("currencies", [])),
             item.get("importance"), item.get("category"), item.get("summary")))
        self.conn.commit()
        return cur.rowcount > 0

    def recent_news(self, currencies=None, limit: int = 20):
        rows = self.conn.execute(
            "SELECT * FROM news ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["currencies"] = json.loads(d.get("currencies") or "[]")
            out.append(d)
        return out

    def save_event(self, ev: dict) -> bool:
        cur = self.conn.execute(
            "INSERT INTO economic_events(event, currency, scheduled_time, importance, previous, "
            "forecast, actual) VALUES (?,?,?,?,?,?,?)",
            (ev.get("event"), ev.get("currency"), ev.get("scheduled_time"),
             ev.get("importance"), ev.get("previous"), ev.get("forecast"), ev.get("actual")))
        self.conn.commit()
        return cur.rowcount > 0

    def upcoming_events(self, currencies=None, within_hours: int = 48):
        rows = self.conn.execute(
            "SELECT * FROM economic_events ORDER BY scheduled_time ASC").fetchall()
        out = []
        now = datetime.now(timezone.utc)
        for r in rows:
            d = dict(r)
            try:
                st = datetime.fromisoformat(str(d["scheduled_time"]).replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            delta_hours = (st - now).total_seconds() / 3600
            if -1 <= delta_hours <= within_hours:
                if currencies is None or d.get("currency") in currencies:
                    d["hours_away"] = round(delta_hours, 2)
                    out.append(d)
        return out

    # ---- decisions / trades ----
    def save_decision(self, request_id: str, symbol: str, decision: str, approved,
                      reject_reasons, payload: dict, versions: dict):
        self.conn.execute(
            "INSERT OR REPLACE INTO trade_decisions(request_id, symbol, ts, decision, approved, "
            "reject_reasons, payload, agent_version, prompt_version, risk_version) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (request_id, symbol, utcnow(), decision,
             int(bool(approved)) if approved is not None else None,
             _j(reject_reasons or []), _j(payload),
             versions.get("agent_version"), versions.get("prompt_version"),
             versions.get("risk_version")))
        self.conn.commit()

    def save_trade(self, trade: dict):
        cols = ["trade_id", "opened_ts", "symbol", "direction", "entry", "stop_loss",
                "take_profit", "position_size", "risk_percent", "rr", "market_regime",
                "setup", "ai_confidence", "gemini_prob", "entry_spread",
                "thesis", "invalidation", "status", "request_id"]
        vals = []
        for c in cols:
            v = trade.get(c)
            vals.append(_j(v) if c == "take_profit" else v)
        self.conn.execute(
            f"INSERT OR REPLACE INTO trades({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            vals)
        self.conn.commit()

    def open_trades(self):
        rows = self.conn.execute("SELECT * FROM trades WHERE status='open'").fetchall()
        return [dict(r) for r in rows]

    def close_trade(self, trade_id: str, exit_price: float, profit_loss: float,
                    r_multiple: float, exit_reason: str):
        """Close the trade whose trade_id matches EXACTLY.

        Never falls back to another trade: an unknown identifier must not
        close a different (possibly unrelated instrument's) position.
        Returns the closed trade_id, or None when nothing matched.
        """
        ts = utcnow()
        cur = self.conn.execute(
            "UPDATE trades SET status='closed', exit_ts=?, exit_price=?, profit_loss=?, "
            "r_multiple=?, exit_reason=? WHERE trade_id=?",
            (ts, exit_price, profit_loss, r_multiple, exit_reason, trade_id))
        self.conn.commit()
        return trade_id if cur.rowcount else None

    def get_trade(self, trade_id: str):
        row = self.conn.execute("SELECT * FROM trades WHERE trade_id=?", (trade_id,)).fetchone()
        return dict(row) if row else None

    def save_review(self, trade_id: str, classification: str, review: str):
        self.conn.execute(
            "INSERT OR REPLACE INTO trade_reviews(trade_id, ts, classification, review) "
            "VALUES (?,?,?,?)", (trade_id, utcnow(), classification, review))
        self.conn.commit()

    def recent_reviews(self, limit: int = 8) -> list:
        """Compact 'lessons learned' lines from post-trade reviews, newest first.

        Feeds the learning loop: recent reviews are embedded in every new
        analysis prompt so past mistakes actually shape future decisions.
        """
        rows = self.conn.execute(
            "SELECT ts, classification, review FROM trade_reviews "
            "ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            cls, review = r["classification"], (r["review"] or "").strip()
            if len(review) > 220:
                review = review[:217] + "..."
            out.append(f"[{r['ts'][:10]}] {cls}: {review}")
        return out

    # ---- positions (simulation bookkeeping) ----
    def save_position(self, pos: dict):
        self.conn.execute(
            "INSERT OR REPLACE INTO positions(ticket, symbol, direction, volume, entry_price, "
            "stop_loss, take_profit, opened_ts, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (str(pos["ticket"]), pos["symbol"], pos["direction"], pos["volume"],
             pos["entry_price"], pos.get("stop_loss"), pos.get("take_profit"),
             utcnow(), pos.get("status", "open")))
        self.conn.commit()

    def open_positions(self, symbol: str = None):
        if symbol:
            rows = self.conn.execute(
                "SELECT * FROM positions WHERE status='open' AND symbol=?", (symbol,)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM positions WHERE status='open'").fetchall()
        return [dict(r) for r in rows]

    def close_position(self, ticket: str):
        self.conn.execute(
            "UPDATE positions SET status='closed' WHERE ticket=?", (str(ticket),))
        self.conn.commit()

    def update_position(self, ticket: str, stop_loss=None, take_profit=None,
                        volume=None):
        if stop_loss is not None:
            self.conn.execute("UPDATE positions SET stop_loss=? WHERE ticket=?",
                              (stop_loss, str(ticket)))
        if take_profit is not None:
            self.conn.execute("UPDATE positions SET take_profit=? WHERE ticket=?",
                              (take_profit, str(ticket)))
        if volume is not None:
            self.conn.execute("UPDATE positions SET volume=? WHERE ticket=?",
                              (volume, str(ticket)))
        self.conn.commit()

    # ---- ai / tokens ----
    def log_ai_request(self, task: str, model: str, input_tokens: int, output_tokens: int,
                       estimated_cost: float, symbol: str = None, status: str = "ok"):
        self.conn.execute(
            "INSERT INTO ai_requests(ts, task, model, input_tokens, output_tokens, total_tokens, "
            "estimated_cost, symbol, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (utcnow(), task, model, input_tokens, output_tokens,
             input_tokens + output_tokens, estimated_cost, symbol, status))
        self.conn.commit()

    def token_usage_today(self) -> dict:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = self.conn.execute("SELECT * FROM token_usage WHERE day=?", (day,)).fetchone()
        if row:
            return dict(row)
        return {"day": day, "input_tokens": 0, "output_tokens": 0,
                "total_tokens": 0, "request_count": 0}

    def add_token_usage(self, input_tokens: int, output_tokens: int):
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.conn.execute(
            "INSERT INTO token_usage(day, input_tokens, output_tokens, total_tokens, "
            "request_count) VALUES (?,?,?,? ,1) "
            "ON CONFLICT(day) DO UPDATE SET input_tokens=input_tokens+?, "
            "output_tokens=output_tokens+?, total_tokens=total_tokens+?, "
            "request_count=request_count+1",
            (day, input_tokens, output_tokens, input_tokens + output_tokens,
             input_tokens, output_tokens, input_tokens + output_tokens))
        self.conn.commit()

    # ---- system events ----
    def log_event(self, event: str, payload: dict = None):
        self.conn.execute(
            "INSERT INTO system_events(ts, event, payload) VALUES (?,?,?)",
            (utcnow(), event, _j(payload or {})))
        self.conn.commit()

    # ---- shadow (trained paper-trading) bot ----
    def save_shadow_position(self, pos: dict):
        self.conn.execute(
            "INSERT OR REPLACE INTO shadow_positions("
            "ticket, symbol, direction, volume, entry_price, stop_loss, take_profit, opened_ts, status) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (str(pos["ticket"]), pos["symbol"], pos["direction"], pos["volume"],
             pos["entry_price"], pos.get("stop_loss"), pos.get("take_profit"),
             pos.get("opened_ts") or utcnow(), pos.get("status", "open")),
        )
        self.conn.commit()

    def open_shadow_positions(self, symbol: str = None):
        if symbol:
            rows = self.conn.execute(
                "SELECT * FROM shadow_positions WHERE status='open' AND symbol=?", (symbol,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM shadow_positions WHERE status='open'"
            ).fetchall()
        return [dict(r) for r in rows]

    def close_shadow_position(self, ticket: str):
        self.conn.execute(
            "UPDATE shadow_positions SET status='closed' WHERE ticket=?", (str(ticket),)
        )
        self.conn.commit()

    def save_shadow_trade(self, trade: dict):
        self.conn.execute(
            "INSERT OR REPLACE INTO shadow_trades("
            "trade_id, opened_ts, symbol, direction, entry, stop_loss, take_profit, "
            "position_size, setup, adx, ai_lessons, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(trade["trade_id"]), trade.get("opened_ts") or utcnow(),
             trade["symbol"], trade["direction"], trade["entry"],
             trade.get("stop_loss"), trade.get("take_profit"),
             trade["position_size"], trade.get("setup"), trade.get("adx"),
             _j(trade.get("ai_lessons") or []), trade.get("status", "open")),
        )
        self.conn.commit()

    def close_shadow_trade(self, trade_id: str, exit_price: float, profit_loss: float,
                           r_multiple: float, exit_reason: str):
        self.conn.execute(
            "UPDATE shadow_trades SET exit_ts=?, exit_price=?, profit_loss=?, "
            "r_multiple=?, exit_reason=?, status='closed' WHERE trade_id=?",
            (utcnow(), exit_price, profit_loss, r_multiple, exit_reason, str(trade_id)),
        )
        self.conn.commit()

    def shadow_stats(self, initial_balance: float = 30.0) -> dict:
        closed = self.conn.execute(
            "SELECT * FROM shadow_trades WHERE status='closed' ORDER BY exit_ts DESC"
        ).fetchall()
        closed_list = [dict(r) for r in closed]
        open_pos = self.open_shadow_positions()
        net_pnl = round(sum(float(r.get("profit_loss") or 0.0) for r in closed_list), 2)
        wins = [r for r in closed_list if (r.get("profit_loss") or 0.0) > 0]
        losses = [r for r in closed_list if (r.get("profit_loss") or 0.0) < 0]
        gp = sum(float(r.get("profit_loss") or 0.0) for r in wins)
        gl = abs(sum(float(r.get("profit_loss") or 0.0) for r in losses))
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)
        wr = round((len(wins) / len(closed_list)) * 100, 1) if closed_list else 0.0
        cur_bal = round(float(initial_balance) + net_pnl, 2)
        ret_pct = round((net_pnl / initial_balance) * 100, 2) if initial_balance > 0 else 0.0
        return {
            "initial_balance": round(float(initial_balance), 2),
            "current_balance": cur_bal,
            "net_pnl": net_pnl,
            "return_pct": ret_pct,
            "total_trades": len(closed_list),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": wr,
            "profit_factor": pf,
            "open_positions": open_pos,
            "recent_trades": closed_list[:30],
        }

    def reset_shadow_account(self):
        self.conn.execute("DELETE FROM shadow_positions")
        self.conn.execute("DELETE FROM shadow_trades")
        self.conn.commit()
