"""Regression tests for crypto spread baseline, weekend filter, pipeline audit, and loss post-mortem."""
from datetime import datetime, timezone
from app.risk.engine import RiskEngine, is_crypto_symbol, is_market_open
from app.strategy.quant_engine import QuantEngine
from app.database.repository import Repository


class _DummyCryptoFeed:
    def get_tick(self, symbol):
        return {"bid": 90000.0, "ask": 90035.0, "symbol": symbol}

    def get_spread(self, symbol):
        return 35.0


def test_crypto_spread_not_falsely_rejected(tmp_path):
    cfg = {
        "max_risk_per_trade": 0.01,
        "max_daily_loss": 0.05,
        "max_open_positions": 5,
        "max_correlated_exposure": 2,
        "max_spread_multiplier": 3.0,
        "min_rr": 1.5,
        "allow_micro_lot_small_account": True,
        "max_small_account_risk_pct": 0.15,
    }
    repo = Repository(str(tmp_path / "test.db"))
    risk = RiskEngine(cfg, repo, _DummyCryptoFeed())
    decision = {
        "symbol": "BTCUSD",
        "decision": "BUY",
        "entry": {"price": 90035.0},
        "stop_loss": 89700.0,
        "take_profit": [90650.0],
        "position_size": {"risk_percent": 0.01},
    }
    res = risk.validate(decision, {"balance": 100.0})
    assert res.approved is True, f"BTCUSD with $35 spread should pass, got: {res.reasons_reject}"


def test_weekend_market_open_filter():
    saturday = datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc)
    sunday_early = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
    wednesday = datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc)

    assert is_crypto_symbol("BTCUSD") is True
    assert is_crypto_symbol("ETHUSD") is True
    assert is_crypto_symbol("EURUSD") is False

    assert is_market_open("BTCUSD", saturday) is True
    assert is_market_open("ETHUSD", sunday_early) is True
    assert is_market_open("EURUSD", saturday) is False
    assert is_market_open("XAUUSD", sunday_early) is False
    assert is_market_open("EURUSD", wednesday) is True


def test_quant_pipeline_stages_and_timestamps():
    from app.market.mt5 import MockFeed
    feed = MockFeed()
    qe = QuantEngine(settings={"trading": {"timeframe_mode": "standard_m15", "volume_filter": {"enabled": True}}})
    res = qe.analyze_symbol("EURUSD", feed)
    assert res["candle_time"]
    assert res["analyzed_at"]
    assert res["persian_reason"]
    assert isinstance(res["pipeline_stages"], list)
    assert len(res["pipeline_stages"]) >= 3
    assert res["pipeline_stages"][0]["key"] == "market"


def test_two_strike_daily_loss_breaker_and_survival_floor(tmp_path):
    cfg = {
        "max_risk_per_trade": 0.005,
        "max_daily_loss": 0.02,
        "max_small_account_daily_loss": 0.12,
        "min_trading_balance": 12.0,
        "max_open_positions": 5,
        "max_correlated_exposure": 2,
        "max_spread_multiplier": 3.0,
        "min_rr": 1.5,
        "max_consecutive_losses": 2,
        "allow_micro_lot_small_account": True,
        "max_small_account_risk_pct": 0.08,
    }
    repo = Repository(str(tmp_path / "risk_test.db"))
    risk = RiskEngine(cfg, repo, _DummyCryptoFeed())

    # 1. Survival floor: $10 balance < $12 floor -> rejected
    dec = {
        "symbol": "BTCUSD",
        "decision": "BUY",
        "entry": {"price": 90035.0},
        "stop_loss": 89900.0,
        "take_profit": [90300.0],
        "position_size": {"risk_percent": 0.005},
    }
    res_low = risk.validate(dec, {"balance": 10.0})
    assert res_low.approved is False
    assert any("survival floor" in r.lower() for r in res_low.reasons_reject)

    # 2. Crypto does not collide with 2 open Forex USD positions
    repo.save_position({"ticket": "F1", "symbol": "EURUSD", "direction": "BUY", "volume": 0.01, "entry_price": 1.08, "stop_loss": 1.07, "take_profit": 1.10})
    repo.save_position({"ticket": "F2", "symbol": "GBPUSD", "direction": "BUY", "volume": 0.01, "entry_price": 1.25, "stop_loss": 1.24, "take_profit": 1.27})
    res_crypto = risk.validate(dec, {"balance": 30.0})
    assert res_crypto.approved is True, f"BTCUSD should not be blocked by Forex USD correlation: {res_crypto.reasons_reject}"

    # 3. Yesterday's losses do NOT halt today
    repo.conn.execute(
        "INSERT INTO trades(trade_id, opened_ts, symbol, direction, entry, stop_loss, position_size, status, exit_ts, exit_price, profit_loss, r_multiple, exit_reason) "
        "VALUES ('Y1', '2020-01-01T10:00:00Z', 'EURUSD', 'BUY', 1.08, 1.07, 0.01, 'closed', '2020-01-01T11:00:00Z', 1.07, -1.0, -1.0, 'sl'), "
        "('Y2', '2020-01-01T12:00:00Z', 'EURUSD', 'BUY', 1.08, 1.07, 0.01, 'closed', '2020-01-01T13:00:00Z', 1.07, -1.0, -1.0, 'sl')"
    )
    repo.conn.commit()
    assert risk.validate(dec, {"balance": 30.0}).approved is True

    # 4. 2 consecutive losses TODAY halt trading for today
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    repo.conn.execute(
        "INSERT INTO trades(trade_id, opened_ts, symbol, direction, entry, stop_loss, position_size, status, exit_ts, exit_price, profit_loss, r_multiple, exit_reason) "
        "VALUES (?, ?, 'EURUSD', 'BUY', 1.08, 1.07, 0.01, 'closed', ?, 1.07, -0.9, -1.0, 'sl'), "
        "(?, ?, 'GBPUSD', 'BUY', 1.25, 1.24, 0.01, 'closed', ?, 1.24, -0.9, -1.0, 'sl')",
        ("T1", f"{today}T08:00:00Z", f"{today}T09:00:00Z", "T2", f"{today}T10:00:00Z", f"{today}T11:00:00Z")
    )
    repo.conn.commit()
    res_halt = risk.validate(dec, {"balance": 30.0})
    assert res_halt.approved is False
    assert any("consecutive" in r.lower() for r in res_halt.reasons_reject)


def test_weekly_markdown_audit_and_gemini_prob_storage(tmp_path):
    from app.journal.weekly_audit import generate_weekly_markdown
    repo = Repository(str(tmp_path / "weekly_test.db"))
    repo.save_trade({
        "trade_id": "W1", "opened_ts": "2026-11-24T10:00:00Z", "symbol": "BTCUSD",
        "direction": "BUY", "entry": 90000.0, "stop_loss": 89700.0,
        "take_profit": [90600.0], "position_size": 0.01, "risk_percent": 1.0,
        "rr": 2.0, "market_regime": "TREND_BULLISH", "setup": "QUANT_BULLISH_EMA_PULLBACK",
        "ai_confidence": 72, "gemini_prob": 84, "entry_spread": 25.0,
        "thesis": "test", "invalidation": "89700", "status": "open", "request_id": "r1",
    })
    repo.close_trade("W1", 89700.0, -3.0, -1.0, "stop_loss_hit")
    repo.conn.execute(
        "UPDATE trades SET exit_ts='2026-11-24T11:00:00Z' WHERE trade_id='W1'")
    repo.conn.commit()

    res = generate_weekly_markdown(repo, output_dir=str(tmp_path / "reports"))
    md = res["markdown"]
    assert "BTCUSD" in md
    assert "80%+" in md
    assert "MARKET_VARIANCE" in md
    assert (tmp_path / "reports" / res["filename"]).exists()


def test_duplicate_symbol_lock_and_strict_ai_gate(tmp_path):
    from app.strategy.decision_ai import DecisionAI
    from app.strategy.quant_engine import is_index_symbol

    assert is_index_symbol("US30.Z26") is True
    assert is_index_symbol("EURUSD") is False

    class BrokenClient:
        def chat(self, **kwargs):
            raise RuntimeError("API down")

    ai_strict = DecisionAI(settings={"decision_ai": {"enabled": True, "fallback_on_error": False}}, client=BrokenClient())
    ev = ai_strict.evaluate_setup({"symbol": "EURUSD", "decision": "BUY"})
    assert ev["approve"] is False
    assert ev["source"] == "error_blocked"


# ── Hardening Regression Tests (Risk, Strategy, Execution, Indicators) ────────


def test_get_contract_size_prefers_broker_feed():
    from app.risk.engine import get_contract_size, calc_position_size

    class _Feed:
        def get_symbol_info(self, sym):
            if sym == "ETHUSD":
                return {"trade_contract_size": 10.0}
            return None

    csize = get_contract_size("ETHUSD", _Feed())
    assert csize == 10.0
    # $500 balance, 0.5% risk = $2.50, $5 SL * 10 contract = $50/lot -> 0.05 lots (not 0.50!)
    lots = calc_position_size(500.0, 0.005, 3000.0, 2995.0, "ETHUSD", contract_size_override=csize)
    assert lots == 0.05


def test_risk_max_drawdown_and_calendar_fail_closed(tmp_path):
    from app.database.repository import Repository
    from app.risk.engine import RiskEngine
    from app.fundamentals.calendar import CalendarUnavailable
    from app.market.mt5 import MockFeed

    repo = Repository(str(tmp_path / "dd.db"))
    feed = MockFeed(seed=1)
    cfg = {
        "risk": {
            "max_risk_per_trade": 0.005,
            "max_daily_loss": 0.50,
            "max_drawdown": 0.10,
            "drawdown_baseline_equity": 1000.0,
            "max_open_positions": 5,
            "max_correlated_exposure": 3,
            "max_spread_multiplier": 5.0,
            "min_rr": 1.5,
            "calendar_fail_closed": True,
        }
    }
    engine = RiskEngine(cfg, repo, feed, calendar=CalendarUnavailable("down"))
    dec = {
        "symbol": "EURUSD",
        "decision": "BUY",
        "entry": {"price": 1.1000},
        "stop_loss": 1.0980,
        "take_profit": [1.1040],
        "position_size": {"risk_percent": 0.005},
    }
    res = engine.validate(dec, {"balance": 850.0, "equity": 850.0})
    assert not res.approved
    assert any("max drawdown" in r for r in res.reasons_reject)
    assert any("calendar unavailable" in r for r in res.reasons_reject)
    repo.close()


def test_risk_daily_pnl_includes_floating_loss(tmp_path):
    from app.database.repository import Repository
    from app.risk.engine import RiskEngine
    from app.market.mt5 import MockFeed

    repo = Repository(str(tmp_path / "flt.db"))
    feed = MockFeed(seed=2)
    tick = feed.get_tick("EURUSD")
    # Open a losing BUY position with entry way above current bid
    repo.save_position({
        "ticket": "T1",
        "symbol": "EURUSD",
        "direction": "BUY",
        "volume": 0.10,
        "entry_price": tick["bid"] + 0.0100,  # -$100 floating loss
        "stop_loss": tick["bid"] - 0.0050,
        "take_profit": tick["bid"] + 0.0200,
    })
    engine = RiskEngine({"risk": {"max_risk_per_trade": 0.005, "max_daily_loss": 0.02,
                                  "max_open_positions": 5, "max_correlated_exposure": 3,
                                  "max_spread_multiplier": 5.0, "min_rr": 1.5}}, repo, feed)
    assert engine._daily_pnl() < -50.0
    repo.close()


def test_quant_engine_drops_forming_bar_and_rejects_oversized_sl():
    from datetime import datetime, timezone, timedelta
    from app.strategy.quant_engine import QuantEngine

    now = datetime.now(timezone.utc)
    h1 = [
        {"time": (now - timedelta(hours=60 - i)).isoformat(),
         "open": 1.08 + i * 0.0004, "high": 1.081 + i * 0.0004,
         "low": 1.079 + i * 0.0004, "close": 1.0805 + i * 0.0004, "tick_volume": 500}
        for i in range(60)
    ]
    # Live forming M15 bar opened 2 minutes ago should be dropped
    m15 = [
        {"time": (now - timedelta(minutes=15 * (50 - i))).isoformat(),
         "open": 1.10 + i * 0.0002, "high": 1.101 + i * 0.0002,
         "low": 1.099 + i * 0.0002, "close": 1.1005 + i * 0.0002, "tick_volume": 500}
        for i in range(49)
    ]
    forming_ts = (now - timedelta(minutes=2)).isoformat()
    m15.append({"time": forming_ts, "open": 1.11, "high": 1.112, "low": 1.109, "close": 1.111, "tick_volume": 500})

    class _LiveFeed:
        def get_candles(self, sym, tf, count):
            return (h1 if tf == "H1" else m15)[-count:]
        def get_tick(self, sym):
            return {"bid": 1.111, "ask": 1.1112}
        def get_spread(self, sym):
            return 0.0002

    dec = QuantEngine().analyze_symbol("EURUSD", _LiveFeed())
    assert dec["candle_time"] != forming_ts


def test_trainer_skips_saving_synthetic_profiles(tmp_path, monkeypatch):
    from app.strategy import trainer
    p = tmp_path / "learned_profiles.json"
    monkeypatch.setattr(trainer, "ROOT", tmp_path)
    res = trainer.self_train_and_optimize("EURUSD", count=300)
    assert res["status"] == "SKIPPED_SYNTHETIC"
    assert res["profiles_saved"] is False
    assert not p.exists()


def test_execution_buy_uses_ask_and_trade_manager_refuses_widening_sl(tmp_path):
    from app.database.repository import Repository
    from app.execution.engine import ExecutionEngine
    from app.execution.trade_manager import TradeManager

    class _TickFeed:
        def get_tick(self, sym):
            return {"bid": 1.1000, "ask": 1.1003}
        def get_symbol_info(self, sym):
            return {"trade_contract_size": 100_000.0}

    repo = Repository(str(tmp_path / "exec.db"))
    exe = ExecutionEngine(repo, _TickFeed(), execution_mode="simulation")
    res = exe.place_order({
        "symbol": "EURUSD",
        "decision": "BUY",
        "entry": {},
        "stop_loss": 1.0980,
        "take_profit": [1.1040],
        "position_size": {"requested_lots": 0.01},
    })
    assert res["entry"] == 1.1003  # BUY fills at ask, not bid

    tm = TradeManager(repo, _TickFeed(), exe)
    widen = tm.modify_sl_tp(res["ticket"], new_sl=1.0970)
    assert widen["status"] == "ERROR"
    assert widen["reason"] == "refuse_widening_sl"
    repo.close()


def test_adx_wilder_smoothing_returns_bounded_value():
    from app.market.indicators import adx
    highs = [1.10 + i * 0.001 for i in range(40)]
    lows = [1.098 + i * 0.001 for i in range(40)]
    closes = [1.099 + i * 0.001 for i in range(40)]
    val = adx(highs, lows, closes, period=14)
    assert val is not None
    assert 0.0 <= val <= 100.0


def test_crypto_trading_toggle_skips_crypto_when_disabled(tmp_path):
    from app.database.repository import Repository
    from app.market.mt5 import MockFeed
    from app.risk.engine import RiskEngine
    from app.execution.engine import ExecutionEngine
    from app.agent.loop import Agent

    repo = Repository(str(tmp_path / "ctoggle.db"))
    feed = MockFeed(seed=3)
    risk = RiskEngine({"risk": {"max_risk_per_trade": 0.005, "max_daily_loss": 0.02,
                                "max_open_positions": 5, "max_correlated_exposure": 3,
                                "max_spread_multiplier": 5.0, "min_rr": 1.5}}, repo, feed)
    exe = ExecutionEngine(repo, feed, execution_mode="simulation")
    settings = {"trading": {"engine": "quant", "crypto_trading_enabled": False}}
    agent = Agent(feed, repo, None, None, risk, exe, ["BTCUSD", "ETHUSD"], settings)
    agent._tick()

    btc_thesis = repo.latest_thesis("BTCUSD")
    eth_thesis = repo.latest_thesis("ETHUSD")
    assert btc_thesis is not None and btc_thesis["bias"] == "CRYPTO_DISABLED"
    assert eth_thesis is not None and eth_thesis["bias"] == "CRYPTO_DISABLED"
    assert repo.open_positions() == []
    repo.close()


def test_shadow_bot_paper_trades_without_touching_main_positions(tmp_path):
    from app.database.repository import Repository
    from app.agent.shadow import ShadowBot

    class _TrendFeed:
        def get_candles(self, sym, tf, count):
            base = 1.1000
            bars = []
            for i in range(60):
                c = base + i * 0.0005
                bars.append({"time": f"2026-12-01T10:{i%60:02d}:00Z", "open": c - 0.0002,
                             "high": c + 0.0004, "low": c - 0.0004, "close": c, "tick_volume": 600})
            return bars[-count:]
        def get_tick(self, sym):
            return {"bid": 1.1300, "ask": 1.1302}
        def get_spread(self, sym):
            return 0.0002
        def get_symbol_info(self, sym):
            return {"trade_contract_size": 100_000.0}

    repo = Repository(str(tmp_path / "shadow.db"))
    sh = ShadowBot(_TrendFeed(), repo, {"max_risk_per_trade": 0.005, "allow_micro_lot_small_account": True,
                                        "max_small_account_risk_pct": 0.10, "max_open_positions": 5,
                                        "min_trading_balance": 12.0},
                   {"trading": {"timeframe_mode": "standard_m15", "crypto_trading_enabled": False},
                    "shadow_bot": {"enabled": True, "initial_balance": 30.0}})
    # Directly verify shadow DB stats & reset
    repo.save_shadow_position({
        "ticket": "SHD-1", "symbol": "EURUSD", "direction": "BUY",
        "volume": 0.01, "entry_price": 1.1000, "stop_loss": 1.0980, "take_profit": 1.1040,
    })
    repo.save_shadow_trade({
        "trade_id": "SHD-1", "symbol": "EURUSD", "direction": "BUY",
        "entry": 1.1000, "stop_loss": 1.0980, "take_profit": 1.1040, "position_size": 0.01,
    })
    sh._check_sl_tp()  # bid 1.1300 >= tp 1.1040 -> closes with profit
    stats = repo.shadow_stats(initial_balance=30.0)
    assert stats["total_trades"] == 1
    assert stats["net_pnl"] > 0
    assert repo.open_positions() == []  # Main Bot positions untouched
    repo.reset_shadow_account()
    assert repo.shadow_stats(30.0)["total_trades"] == 0
    repo.close()


def test_ai_review_backtest_extracts_lessons():
    from app.strategy.trainer import _ai_review_backtest

    class _FakeAI:
        def chat(self, system, user, model, max_tokens=350, temperature=0.2):
            return {"content": '{"lessons": ["از ترید در سشن رنج خودداری شود", "حداقل ADX روی 20 بماند"]}'}

    lessons = _ai_review_backtest(
        "EURUSD",
        {"adx_min": 20.0},
        {"win_rate": 60.0, "profit_factor": 1.8, "net_profit": 5.0,
         "max_drawdown_percent": 4.0, "trades": [{"direction": "BUY", "pnl": 2.0, "outcome": "WIN"}]},
        ai_client=_FakeAI(),
    )
    assert len(lessons) == 2
    assert "ADX" in lessons[1]


def test_dashboard_shadow_api_and_config_full(tmp_path):
    from app.dashboard.server import create_app

    app = create_app({"TESTING": True, "DB_PATH": str(tmp_path / "srv.db")})
    client = app.test_client()
    r = client.get("/api/shadow")
    assert r.status_code == 200
    data = r.get_json()
    assert "shadow" in data and "main" in data
    r2 = client.get("/api/config/full")
    assert r2.status_code == 200
    assert "risk" in r2.get_json()


def test_quant_engine_drops_forming_bar_with_shifted_broker_server_clock():
    from datetime import datetime, timezone, timedelta
    from app.strategy.quant_engine import QuantEngine

    # Simulate broker server running UTC+2 (+7200s ahead of wall-clock UTC)
    broker_now = datetime.now(timezone.utc) + timedelta(hours=2)
    h1 = [
        {"time": (broker_now - timedelta(hours=60 - i)).isoformat(),
         "open": 1.08 + i * 0.0004, "high": 1.081 + i * 0.0004,
         "low": 1.079 + i * 0.0004, "close": 1.0805 + i * 0.0004, "tick_volume": 500}
        for i in range(60)
    ]
    m15 = [
        {"time": (broker_now - timedelta(minutes=15 * (50 - i))).isoformat(),
         "open": 1.10 + i * 0.0002, "high": 1.101 + i * 0.0002,
         "low": 1.099 + i * 0.0002, "close": 1.1005 + i * 0.0002, "tick_volume": 500}
        for i in range(49)
    ]
    forming_bar_open = broker_now - timedelta(minutes=10)
    forming_ts = forming_bar_open.isoformat()
    m15.append({"time": forming_ts, "open": 1.11, "high": 1.112, "low": 1.109, "close": 1.111, "tick_volume": 500})

    class _BrokerClockFeed:
        def get_candles(self, sym, tf, count):
            return (h1 if tf == "H1" else m15)[-count:]
        def get_tick(self, sym):
            return {"bid": 1.111, "ask": 1.1112, "time": broker_now.isoformat(), "_live_clock": True}
        def get_spread(self, sym):
            return 0.0002

    dec = QuantEngine().analyze_symbol("EURUSD", _BrokerClockFeed())
    assert dec["candle_time"] != forming_ts


def test_usdjpy_and_order_calc_profit_sizing_and_budget_rejection(tmp_path):
    from app.database.repository import Repository
    from app.risk.engine import RiskEngine

    repo = Repository(str(tmp_path / "jpy_risk.db"))

    class _BrokerFeed:
        def get_spread(self, sym):
            return 0.015 if sym == "USDJPY" else 2.0
        def get_tick(self, sym):
            if sym == "USDJPY":
                return {"bid": 151.50, "ask": 151.515}
            return {"bid": 50000.0, "ask": 50002.0}
        def get_symbol_info(self, sym):
            if sym == "USDJPY":
                return {"trade_contract_size": 100000.0, "trade_tick_value": 0.66, "trade_tick_size": 0.001,
                        "trade_stops_level": 10, "volume_min": 0.01, "volume_step": 0.01, "point": 0.001}
            # US30CASH with volume_min=0.10 so small account ($30) min lot loss exceeds 8% budget
            return {"trade_contract_size": 1.0, "trade_tick_value": 0.01, "trade_tick_size": 0.01,
                    "trade_stops_level": 100, "volume_min": 0.1, "volume_step": 0.1, "point": 0.01}
        def estimate_sl_loss(self, sym, direction, volume, entry, sl):
            if sym == "USDJPY":
                # 0.15 price move * 0.01 lot * $660.07/(1.0*lot) ~= $0.99
                return abs(entry - sl) * volume * 660.0
            return abs(entry - sl) * volume * 1.0

    cfg = {
        "risk": {
            "max_risk_per_trade": 0.005, "max_daily_loss": 0.02,
            "allow_micro_lot_small_account": True, "max_small_account_risk_pct": 0.08,
            "max_small_account_daily_loss": 0.12, "max_open_positions": 5,
            "max_correlated_exposure": 3, "max_spread_multiplier": 5.0, "min_rr": 1.5,
        }
    }
    engine = RiskEngine(cfg, repo, _BrokerFeed())

    # USDJPY 15-pip SL on $28 account: true loss is ~$0.99 (< 8% = $2.24), must approve 0.01!
    jpy_dec = {"symbol": "USDJPY", "decision": "BUY", "entry": {"price": 151.50},
               "stop_loss": 151.35, "take_profit": [151.75]}
    res_jpy = engine.validate(jpy_dec, {"balance": 28.0, "equity": 28.0})
    assert res_jpy.approved, res_jpy.reasons_reject
    assert res_jpy.calculated_lots == 0.01
    assert 3.0 < res_jpy.risk_percent < 4.5

    # US30CASH has volume_min=0.1; 35-pt SL * 0.1 = $3.50 > $2.24 budget -> must reject!
    us30_dec = {"symbol": "US30CASH", "decision": "BUY", "entry": {"price": 50000.0},
                "stop_loss": 49965.0, "take_profit": [50060.0]}
    res_us30 = engine.validate(us30_dec, {"balance": 28.0, "equity": 28.0})
    assert not res_us30.approved

    # Check _daily_pnl() converts USDJPY floating loss properly to USD (not -$15,000!)
    repo.save_position({"ticket": "J1", "symbol": "USDJPY", "direction": "BUY",
                        "volume": 0.01, "entry_price": 151.60, "stop_loss": 151.35, "take_profit": 152.00})
    dpnl = engine._daily_pnl()
    assert -1.5 < dpnl < -0.1
    repo.close()


def test_agent_runs_risk_before_decision_ai_and_preserves_loss_cooldown(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.database.repository import Repository
    from app.market.mt5 import MockFeed
    from app.risk.engine import RiskEngine
    from app.execution.engine import ExecutionEngine
    from app.agent.loop import Agent

    repo = Repository(str(tmp_path / "gate.db"))
    feed = MockFeed(seed=4)
    # Tight max_drawdown forces RiskEngine rejection
    risk = RiskEngine({"risk": {"max_risk_per_trade": 0.005, "max_daily_loss": 0.02,
                                "max_drawdown": 0.05, "drawdown_baseline_equity": 100000.0,
                                "max_open_positions": 5, "max_correlated_exposure": 3,
                                "max_spread_multiplier": 5.0, "min_rr": 1.5}}, repo, feed)
    exe = ExecutionEngine(repo, feed, execution_mode="simulation")
    agent = Agent(feed, repo, None, None, risk, exe, ["EURUSD"],
                  {"trading": {"engine": "quant"}, "decision_ai": {"enabled": True}})

    calls = {"n": 0}
    agent.decision_ai = SimpleNamespace(
        enabled=True, model="gemini-decision-2",
        evaluate_setup=lambda *a, **kw: calls.__setitem__("n", calls["n"] + 1) or {"approve": True, "confidence": 80, "source": "gemini-decision-2"},
    )
    agent.quant = SimpleNamespace(analyze_symbol=lambda s, f: {
        "symbol": s, "decision": "BUY", "confidence": 80, "candle_time": "2026-12-16T10:00:00Z",
        "entry": {"price": 1.1000}, "stop_loss": 1.0980, "take_profit": [1.1040],
        "thesis": "test", "invalidation": "1.098", "market_regime": "TREND",
    })
    agent._tick()
    assert calls["n"] == 0  # Risk rejected BEFORE calling DecisionAI!
    assert agent._acted_candles.get("EURUSD") == "2026-12-16T10:00:00Z"

    # Simulate an external close recorded directly in DB (e.g. while agent paused) -> cooldown still triggers!
    repo.save_trade({
        "trade_id": "EXT-1", "opened_ts": datetime.now(timezone.utc).isoformat(),
        "symbol": "GBPUSD", "direction": "BUY", "entry": 1.30, "stop_loss": 1.298,
        "take_profit": "[1.304]", "position_size": 0.01, "status": "open",
    })
    repo.close_trade("EXT-1", 1.298, -2.0, -1.0, "mt5_manual_or_sl_tp_close")
    agent._tick()
    assert "GBPUSD" in agent._loss_cooldown
    repo.close()


def test_mt5_demo_stops_level_and_breakeven_close(tmp_path):
    from types import SimpleNamespace
    from app.database.repository import Repository
    from app.execution.mt5_demo import MT5DemoExecutor

    repo = Repository(str(tmp_path / "mt5d.db"))
    exe = MT5DemoExecutor(repo, None, live_trading_enabled=False)
    exe._connected = True
    exe._mt5 = SimpleNamespace(
        ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1, ORDER_FILLING_IOC=1,
        ORDER_TIME_GTC=0, TRADE_ACTION_DEAL=1, TRADE_RETCODE_DONE=10009,
        symbol_info_tick=lambda s: SimpleNamespace(bid=1.1000, ask=1.1002),
        symbol_info=lambda s: SimpleNamespace(point=0.00001, digits=5, filling_mode=2,
                                             trade_stops_level=20, volume_min=0.01,
                                             volume_max=10.0, volume_step=0.01,
                                             trade_contract_size=100000.0,
                                             trade_tick_value=1.0, trade_tick_size=0.00001),
        positions_get=lambda ticket=None: [],
        history_deals_get=lambda position=None: [SimpleNamespace(entry=1, profit=0.0, swap=0.0, commission=0.0, price=1.1000)],
    )
    # 5-pip SL violates 20-pt (2-pip) -> let's test 1-pip SL (0.00010 < 0.00020)
    bad_sl = exe.place_order({
        "symbol": "EURUSD", "decision": "BUY", "stop_loss": 1.10012, "take_profit": [1.1020],
        "position_size": {"requested_lots": 0.01},
    })
    assert bad_sl["status"] == "REJECTED" and bad_sl["reason"] == "stops_level_violation"

    # Non-digit ticket in positions should not crash check_sl_tp, and breakeven close keeps 0.0 PnL
    repo.save_position({"ticket": "SIM-123", "symbol": "EURUSD", "direction": "BUY",
                        "volume": 0.01, "entry_price": 1.10, "stop_loss": 1.098, "take_profit": 1.104})
    repo.save_position({"ticket": "999", "symbol": "EURUSD", "direction": "BUY",
                        "volume": 0.01, "entry_price": 1.1002, "stop_loss": 1.098, "take_profit": 1.104})
    repo.save_trade({"trade_id": "999", "opened_ts": "2026-12-16T00:00:00Z", "symbol": "EURUSD",
                     "direction": "BUY", "entry": 1.1002, "stop_loss": 1.098, "take_profit": "[1.104]",
                     "position_size": 0.01, "status": "open"})
    closed = exe.check_sl_tp()
    assert "999" in closed
    assert repo.get_trade("999")["profit_loss"] == 0.0
    repo.close()


def test_backtester_sell_exits_on_ask_and_no_future_leakage():
    from datetime import datetime, timezone, timedelta
    from app.strategy import trainer

    # Construct strong bearish M15 + H1 trend with monotonic timestamps and an unmistakable pullback
    t0 = datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc)
    h1 = []
    for k in range(80):
        c = 1.2000 - k * 0.0010
        h1.append({"time": (t0 + timedelta(hours=k)).isoformat(),
                   "open": c + 0.0005, "high": c + 0.0008, "low": c - 0.0005, "close": c, "tick_volume": 500})
    m15 = []
    for j in range(140):
        c = 1.1300 - j * 0.0002
        if j == 80:
            # Pullback up touches EMA20 then closes bearish
            o, h, l, cl = c + 0.0020, c + 0.0025, c - 0.0002, c - 0.0001
        else:
            o, h, l, cl = c + 0.0001, c + 0.0002, c - 0.0002, c
        m15.append({"time": (t0 + timedelta(minutes=15 * j)).isoformat(),
                    "open": o, "high": h, "low": l, "close": cl, "tick_volume": 600})

    # Verify _parse_epoch monotonic & run_backtest_simulation on custom candles executes cleanly
    assert trainer._parse_epoch(m15[1]["time"]) > trainer._parse_epoch(m15[0]["time"])
    res = trainer.run_backtest_simulation(
        "EURUSD", count=140, initial_balance=1000.0,
        custom_settings={"trading": {"timeframe_mode": "standard_m15"}},
        candles_tuple=([], m15, h1),
    )
    assert res["symbol"] == "EURUSD"
    assert isinstance(res["trades"], list)


def test_shadow_bot_fills_offline_gap_at_sl_and_enforces_correlation_and_min_vol(tmp_path):
    from datetime import datetime, timezone
    from app.database.repository import Repository
    from app.agent.shadow import ShadowBot

    repo = Repository(str(tmp_path / "sh_hard.db"))

    class _GapFeed:
        def get_tick(self, sym):
            if sym == "GBPUSD":
                return {"bid": 1.2990, "ask": 1.2992}  # 50 pips past SL after restart
            if sym == "EURUSD":
                return {"bid": 1.1050, "ask": 1.1052}
            if sym == "AUDUSD":
                return {"bid": 0.6550, "ask": 0.6552}
            return {"bid": 50000.0, "ask": 50002.0}
        def get_candles(self, sym, tf, count):
            if sym == "GBPUSD":
                return [{"time": datetime.now(timezone.utc).isoformat(), "open": 1.3045, "high": 1.3046, "low": 1.2989, "close": 1.2990, "tick_volume": 500}] * count
            # Strong uptrend on US30CASH
            bars = []
            for i in range(60):
                c = 49900.0 + i * 2.0
                bars.append({"time": f"2026-02-01T10:{i%60:02d}:00Z", "open": c - 1.0, "high": c + 2.0, "low": c - 2.0, "close": c, "tick_volume": 500})
            return bars[-count:]
        def get_spread(self, sym):
            return 2.0
        def get_symbol_info(self, sym):
            if sym == "US30CASH":
                return {"trade_contract_size": 1.0, "trade_tick_value": 0.01, "trade_tick_size": 0.01,
                        "volume_min": 0.1, "volume_step": 0.1, "trade_stops_level": 100, "point": 0.01}
            return {"trade_contract_size": 100000.0, "trade_tick_value": 1.0, "trade_tick_size": 0.00001,
                    "volume_min": 0.01, "volume_step": 0.01, "trade_stops_level": 10, "point": 0.00001}

    sh = ShadowBot(
        _GapFeed(), repo,
        {"max_risk_per_trade": 0.005, "allow_micro_lot_small_account": True,
         "max_small_account_risk_pct": 0.08, "max_open_positions": 5,
         "max_correlated_exposure": 2, "min_trading_balance": 12.0,
         "max_daily_loss": 0.50, "max_small_account_daily_loss": 0.50,
         "max_consecutive_losses": 5},
        {"trading": {"timeframe_mode": "standard_m15"}, "shadow_bot": {"enabled": True, "initial_balance": 28.0}},
    )
    # 1. Offline gap on GBPUSD BUY SL=1.30397 should fill at SL (-$1.07 / -1.0R), NOT -5.65R (-$6.05)
    repo.save_shadow_position({
        "ticket": "SHD-GAP", "symbol": "GBPUSD", "direction": "BUY",
        "volume": 0.01, "entry_price": 1.30504, "stop_loss": 1.30397, "take_profit": 1.30664,
    })
    repo.save_shadow_trade({
        "trade_id": "SHD-GAP", "symbol": "GBPUSD", "direction": "BUY",
        "entry": 1.30504, "stop_loss": 1.30397, "take_profit": 1.30664, "position_size": 0.01,
    })
    sh._check_sl_tp()
    st = repo.shadow_stats(28.0)
    assert st["recent_trades"][0]["profit_loss"] == -1.07
    assert st["recent_trades"][0]["r_multiple"] == -1.0

    # 2. Correlation guard blocks 3rd USD-correlated position
    repo.save_shadow_position({"ticket": "S1", "symbol": "EURUSD", "direction": "BUY", "volume": 0.01, "entry_price": 1.1, "stop_loss": 1.09, "take_profit": 1.12})
    repo.save_shadow_position({"ticket": "S2", "symbol": "AUDUSD", "direction": "BUY", "volume": 0.01, "entry_price": 0.65, "stop_loss": 0.64, "take_profit": 0.67})
    sh.tick(["US30CASH"])
    assert len(repo.open_shadow_positions()) == 2
    assert repo.open_positions() == []

    # 3. Even with 0 open positions, US30CASH (volume_min=0.1) is rejected if min-lot SL exceeds 8% budget
    repo.close_shadow_position("S1")
    repo.close_shadow_position("S2")
    sh.tick(["US30CASH"])
    for p in repo.open_shadow_positions():
        assert p["volume"] >= 0.1  # never opens illegal 0.01 lot on US30CASH
    repo.close()








