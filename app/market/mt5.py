"""Market data access — MT5 real adapter (Windows) + Mock (dev/test).

The real adapter requires the MetaTrader5 python package (Windows only).
The mock generates deterministic synthetic OHLC data so the whole pipeline
can run and be tested anywhere.
"""
import math
import random
from datetime import datetime, timedelta, timezone
from typing import Optional

TIMEFRAME_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "H1": 60, "H4": 240, "D1": 1440}

BASE_PRICES = {
    "EURUSD": 1.0850, "GBPUSD": 1.2700, "USDJPY": 151.50,
    "USDCHF": 0.8850, "AUDUSD": 0.6550, "USDCAD": 1.3650,
    "XAUUSD": 2350.0,
}

JPIP = {"USDJPY": 0.01}  # 3-decimal pairs


def decimals_for(symbol: str) -> int:
    return 3 if symbol in JPIP else 5


class Candle:
    __slots__ = ("time", "open", "high", "low", "close", "tick_volume")

    def __init__(self, time, o, h, l, c, v):
        self.time, self.open, self.high, self.low, self.close, self.tick_volume = time, o, h, l, c, v

    def to_dict(self):
        return {"time": self.time.isoformat(), "open": self.open, "high": self.high,
                "low": self.low, "close": self.close, "tick_volume": self.tick_volume}


class MarketDataFeed:
    """Common interface for real MT5 and mock feed."""

    def get_candles(self, symbol: str, timeframe: str, count: int):
        raise NotImplementedError

    def get_tick(self, symbol: str) -> dict:
        raise NotImplementedError

    def get_spread(self, symbol: str) -> float:
        raise NotImplementedError

    def get_account_info(self) -> dict:
        raise NotImplementedError

    def connected(self) -> bool:
        raise NotImplementedError

    def get_market_watch_symbols(self) -> list:
        return []

    def get_order_book(self, symbol: str) -> dict:
        return None


class MockFeed(MarketDataFeed):
    """Deterministic synthetic feed: seed per symbol so tests are reproducible."""

    NORMAL_SPREAD = {"EURUSD": 0.00012, "GBPUSD": 0.00018, "USDJPY": 0.015,
                     "USDCHF": 0.00015, "AUDUSD": 0.00014, "USDCAD": 0.00016}

    def __init__(self, seed: int = 42, stale: bool = False):
        self.seed = seed
        self.stale = stale
        self._cache = {}

    def _series(self, symbol: str, timeframe: str, count: int):
        tf_min = TIMEFRAME_MINUTES.get(timeframe)
        if tf_min is None:
            raise ValueError(f"unknown timeframe {timeframe}")
        key = (symbol, timeframe)
        rnd = random.Random(f"{self.seed}:{symbol}:{timeframe}")
        base = BASE_PRICES.get(symbol, 1.0)
        dec = decimals_for(symbol)
        vol = {"D1": 0.0060, "H4": 0.0030, "H1": 0.0012, "M15": 0.0005, "M5": 0.0003}[timeframe]
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        candles = []
        price = base
        trend = 0.0
        for i in range(count, -1, -1):  # oldest -> newest, +1 live candle
            t = now - timedelta(minutes=tf_min * i)
            trend += rnd.uniform(-1, 1) * vol * 0.15
            trend = max(-vol * 2, min(vol * 2, trend))  # mean-ish drift
            o = price
            c = o + trend * o * rnd.uniform(0.2, 1.4)
            h = max(o, c) + abs(rnd.gauss(0, vol * 0.4)) * o
            l = min(o, c) - abs(rnd.gauss(0, vol * 0.4)) * o
            price = c
            candles.append(Candle(t, round(o, dec), round(h, dec), round(l, dec),
                                  round(c, dec), rnd.randint(50, 5000)))
        self._cache[key] = candles
        return candles

    def get_candles(self, symbol: str, timeframe: str, count: int):
        if self.stale:
            return None
        series = self._series(symbol, timeframe, max(count, 60))
        return [c.to_dict() for c in series[-count:]] if count < len(series) else \
            [c.to_dict() for c in series]

    def get_tick(self, symbol: str) -> dict:
        if self.stale:
            return None
        candles = self._series(symbol, "M5", 2)
        last = candles[-1]
        dec = decimals_for(symbol)
        spread = self.NORMAL_SPREAD.get(symbol, last.close * 0.00002)
        return {"symbol": symbol, "bid": last.close, "ask": round(last.close + spread, dec),
                "time": last.time.isoformat(), "_live_clock": True}

    def get_spread(self, symbol: str) -> float:
        tick = self.get_tick(symbol)
        return round(tick["ask"] - tick["bid"], 8) if tick else None

    def get_account_info(self) -> dict:
        return {"login": 0, "balance": 10000.0, "equity": 10000.0,
                "currency": "USD", "leverage": 100, "margin_free": 10000.0}

    def connected(self) -> bool:
        return not self.stale

    def get_market_watch_symbols(self) -> list:
        return list(self.NORMAL_SPREAD.keys())

    def get_order_book(self, symbol: str) -> dict:
        return {"bid_volume": 60.0, "ask_volume": 40.0, "imbalance": 0.60}


class MT5Feed(MarketDataFeed):
    """Real MetaTrader5 adapter (Windows). Import is deferred so this file is
    importable on Linux for tests."""

    def __init__(self):
        try:
            import MetaTrader5 as mt5  # noqa: F401
            self.mt5 = mt5
        except ImportError:
            raise RuntimeError(
                "MetaTrader5 package not available. Run on Windows: pip install MetaTrader5")
        if not mt5.initialize():
            raise RuntimeError(f"MT5 initialize() failed: {mt5.last_error()}")

    def get_candles(self, symbol: str, timeframe: str, count: int):
        tf = getattr(self.mt5, f"TIMEFRAME_{timeframe}", None)
        if tf is None:
            raise ValueError(f"unknown timeframe {timeframe}")
        rates = self.mt5.copy_rates_from_pos(symbol, tf, 0, count)
        if rates is None or len(rates) == 0:
            return None
        return [{"time": datetime.fromtimestamp(int(r["time"]), tz=timezone.utc).isoformat(),
                 "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
                 "close": float(r["close"]), "tick_volume": int(r["tick_volume"])} for r in rates]

    def get_tick(self, symbol: str) -> dict:
        t = self.mt5.symbol_info_tick(symbol)
        if t is None:
            return None
        return {"symbol": symbol, "bid": float(t.bid), "ask": float(t.ask),
                "time": datetime.fromtimestamp(int(t.time), tz=timezone.utc).isoformat(),
                "_live_clock": True}

    def get_spread(self, symbol: str) -> float:
        info = self.mt5.symbol_info(symbol)
        if info is None:
            return None
        tick = self.mt5.symbol_info_tick(symbol)
        if tick is None:
            return None
        return tick.ask - tick.bid

    def get_symbol_info(self, symbol: str) -> dict:
        info = self.mt5.symbol_info(symbol)
        if info is None:
            return None
        return {
            "symbol": symbol,
            "trade_contract_size": float(getattr(info, "trade_contract_size", 0.0) or 0.0),
            "trade_tick_value": float(getattr(info, "trade_tick_value", 0.0) or 0.0),
            "trade_tick_size": float(getattr(info, "trade_tick_size", 0.0) or 0.0),
            "trade_stops_level": int(getattr(info, "trade_stops_level", 0) or 0),
            "volume_min": float(getattr(info, "volume_min", 0.01) or 0.01),
            "volume_step": float(getattr(info, "volume_step", 0.01) or 0.01),
            "volume_max": float(getattr(info, "volume_max", 100.0) or 100.0),
            "digits": int(getattr(info, "digits", 5) or 5),
            "point": float(getattr(info, "point", 0.00001) or 0.00001),
        }

    def estimate_sl_loss(self, symbol: str, direction: str, volume: float,
                         entry: float, stop_loss: float):
        """Calculate exact SL loss in account currency using MT5 order_calc_profit."""
        calc_fn = getattr(self.mt5, "order_calc_profit", None)
        if not callable(calc_fn):
            return None
        try:
            order_type = self.mt5.ORDER_TYPE_BUY if direction == "BUY" else self.mt5.ORDER_TYPE_SELL
            profit = calc_fn(order_type, symbol, float(volume), float(entry), float(stop_loss))
            if profit is None:
                return None
            return abs(float(profit))
        except Exception:
            return None

    def get_account_info(self) -> dict:
        acc = self.mt5.account_info()
        if acc is None:
            return None
        return {"login": acc.login, "balance": acc.balance, "equity": acc.equity,
                "currency": acc.currency, "leverage": acc.leverage,
                "margin_free": acc.margin_free}

    def connected(self) -> bool:
        return self.mt5.terminal_info() is not None

    def get_market_watch_symbols(self) -> list:
        if not self.connected():
            return []
        try:
            symbols = self.mt5.symbols_get()
            if not symbols:
                return []
            trade_disabled = getattr(self.mt5, "SYMBOL_TRADE_MODE_DISABLED", 0)
            return [
                s.name for s in symbols
                if getattr(s, "visible", False) and getattr(s, "trade_mode", 4) != trade_disabled
            ]
        except Exception:
            return []

    def get_order_book(self, symbol: str) -> dict:
        """Returns depth of market imbalance: {'bid_volume': float, 'ask_volume': float, 'imbalance': float}
        imbalance > 0.5 means buyers outweigh sellers. If broker doesn't support DOM, returns None.
        """
        if not self.connected():
            return None
        try:
            self.mt5.market_book_add(symbol)
            book = self.mt5.market_book_get(symbol)
            self.mt5.market_book_release(symbol)
            if not book:
                return None
            buy_type = getattr(self.mt5, "BOOK_TYPE_BUY", 1)
            sell_type = getattr(self.mt5, "BOOK_TYPE_SELL", 2)
            bid_vol = sum(b.volume for b in book if getattr(b, "type", 0) == buy_type)
            ask_vol = sum(b.volume for b in book if getattr(b, "type", 0) == sell_type)
            total = bid_vol + ask_vol
            imbalance = round(bid_vol / total, 3) if total > 0 else 0.5
            return {"bid_volume": bid_vol, "ask_volume": ask_vol, "imbalance": imbalance}
        except Exception:
            return None


def create_feed(kind: str = "mock", **kw) -> MarketDataFeed:
    if kind == "mock":
        return MockFeed(**kw)
    if kind == "mt5":
        return MT5Feed()
    raise ValueError(f"unknown feed kind {kind}")
