"""Thin wrapper around Alpaca's PAPER trading and market-data APIs."""
import math
import time
from datetime import date, timedelta
from functools import lru_cache

from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockSnapshotRequest
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (ClosePositionRequest, GetCalendarRequest, GetOrdersRequest,
                                     LimitOrderRequest, MarketOrderRequest, StopLossRequest,
                                     StopOrderRequest, TakeProfitRequest)

from . import config, db


@lru_cache(maxsize=1)
def trading():
    # paper=True is hard-coded: this system can never touch a live account.
    return TradingClient(config.ALPACA_API_KEY, config.ALPACA_SECRET_KEY, paper=True)


@lru_cache(maxsize=1)
def data():
    return StockHistoricalDataClient(config.ALPACA_API_KEY, config.ALPACA_SECRET_KEY)


def ensure_safe_account():
    """Turn off margin and short selling at the broker, so the account cannot spend money it does not have."""
    try:
        res = trading().patch("/account/configurations", {"no_shorting": True, "max_margin_multiplier": "1"})
        db.log("safety", f"Account set to cash-only, long-only: {res}")
    except Exception as e:
        db.log("safety", f"Could not update account configuration (sizing code still uses cash only): {e}", "warn")


def account():
    a = trading().get_account()
    return {"cash": float(a.cash), "equity": float(a.equity), "last_equity": float(a.last_equity),
            "buying_power": float(a.buying_power), "portfolio_value": float(a.portfolio_value)}


def positions():
    out = {}
    for p in trading().get_all_positions():
        out[p.symbol] = {"qty": float(p.qty), "avg_entry": float(p.avg_entry_price),
                         "price": float(p.current_price or 0), "market_value": float(p.market_value or 0),
                         "unrealized_pl": float(p.unrealized_pl or 0),
                         "unrealized_plpc": float(p.unrealized_plpc or 0),
                         "qty_available": float(getattr(p, "qty_available", p.qty) or 0)}
    return out


def clock():
    c = trading().get_clock()
    return {"is_open": bool(c.is_open), "next_open": c.next_open, "next_close": c.next_close}


def trading_days(start: date, end: date):
    cal = trading().get_calendar(GetCalendarRequest(start=start, end=end))
    return [d.date for d in cal]


def is_trading_day(d: date):
    return d in trading_days(d, d)


def trading_days_held(entry_day: date, today: date):
    """Entry day counts as day 1."""
    return len(trading_days(entry_day, today))


def nth_trading_day(entry_day: date, n: int):
    days = trading_days(entry_day, entry_day + timedelta(days=14))
    return days[n - 1] if len(days) >= n else None


def snapshots(symbols):
    """Latest price, previous close and today's open for each symbol (free IEX feed)."""
    symbols = [s for s in set(symbols) if s]
    out = {}
    for i in range(0, len(symbols), 50):
        chunk = symbols[i:i + 50]
        try:
            res = data().get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=chunk, feed=DataFeed.IEX))
        except Exception as e:
            db.log("data", f"snapshot failed for {chunk}: {e}", "warn")
            continue
        for sym, s in res.items():
            try:
                price = (s.latest_trade.price if s.latest_trade else None) or (s.daily_bar.close if s.daily_bar else None)
                prev = s.previous_daily_bar.close if s.previous_daily_bar else None
                opn = s.daily_bar.open if s.daily_bar else None
                out[sym] = {"price": float(price) if price else None, "prev_close": float(prev) if prev else None,
                            "open": float(opn) if opn else None}
            except Exception:
                pass
    return out


def price(symbol):
    return (snapshots([symbol]).get(symbol) or {}).get("price")


_asset_cache = {}


def asset_ok(symbol):
    """Tradable, active, on a major exchange. 'Fractionable' is used as a rough liquidity filter."""
    if symbol in _asset_cache:
        return _asset_cache[symbol]
    try:
        a = trading().get_asset(symbol)
        status = str(getattr(a.status, "value", a.status)).lower()
        exch = str(getattr(a.exchange, "value", a.exchange)).upper()
        ok = (bool(a.tradable) and status == "active"
              and exch in ("NYSE", "NASDAQ", "ARCA", "NYSEARCA", "AMEX", "BATS")
              and bool(a.fractionable))
        reason = "" if ok else f"not suitable (tradable={a.tradable}, exchange={a.exchange}, fractionable={a.fractionable})"
    except Exception as e:
        ok, reason = False, f"asset lookup failed: {e}"
    _asset_cache[symbol] = (ok, reason)
    return ok, reason


def buy_bracket(symbol, qty, take_profit, stop_loss, client_order_id):
    """Market buy with an attached take-profit and stop-loss that stay live until filled (GTC)."""
    req = MarketOrderRequest(
        symbol=symbol, qty=qty, side=OrderSide.BUY, time_in_force=TimeInForce.GTC,
        order_class=OrderClass.BRACKET, client_order_id=client_order_id,
        take_profit=TakeProfitRequest(limit_price=round(take_profit, 2)),
        stop_loss=StopLossRequest(stop_price=round(stop_loss, 2)))
    return trading().submit_order(req)


def order_by_client_id(cid):
    try:
        return trading().get_order_by_client_id(cid)
    except Exception:
        return None


def cancel_open_orders(symbol):
    n = 0
    for o in trading().get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol], nested=False)):
        try:
            trading().cancel_order_by_id(o.id)
            n += 1
        except Exception as e:
            db.log("broker", f"cancel {o.id} failed: {e}", "warn")
    if n:
        time.sleep(1.5)  # give the broker a moment to release the held shares
    return n


def close_symbol(symbol, qty=None):
    """Cancel the protective orders for this stock, then sell (all, or `qty` shares)."""
    cancel_open_orders(symbol)
    opts = ClosePositionRequest(qty=str(qty)) if qty else None
    return trading().close_position(symbol, opts)


def protect(symbol, qty, take_profit, stop_loss):
    """Re-attach take-profit + stop-loss (OCO) to shares we keep after a partial sale."""
    try:
        req = LimitOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
                                order_class=OrderClass.OCO, limit_price=round(take_profit, 2),
                                take_profit=TakeProfitRequest(limit_price=round(take_profit, 2)),
                                stop_loss=StopLossRequest(stop_price=round(stop_loss, 2)))
        return trading().submit_order(req)
    except Exception as e:
        db.log("broker", f"OCO failed for {symbol} ({e}); placing a plain stop-loss instead", "warn")
        return trading().submit_order(StopOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL,
                                                       time_in_force=TimeInForce.GTC,
                                                       stop_price=round(stop_loss, 2)))


def sell_fills_since(symbol, after_dt):
    """Average price and time of filled sell orders for a symbol since `after_dt`."""
    orders = trading().get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[symbol],
                                                   after=after_dt, side=OrderSide.SELL, nested=False, limit=100))
    filled = [o for o in orders if o.filled_qty and float(o.filled_qty) > 0 and o.filled_avg_price]
    if not filled:
        return None
    qty = sum(float(o.filled_qty) for o in filled)
    avg = sum(float(o.filled_qty) * float(o.filled_avg_price) for o in filled) / qty
    last = max(filled, key=lambda o: o.filled_at)
    kind = str(last.order_type or last.type).lower()
    how = "take-profit hit" if "limit" in kind else "stop-loss hit" if "stop" in kind else "sold at market"
    return {"qty": qty, "avg_price": avg, "filled_at": last.filled_at, "how": how}


def floor_qty(value, px):
    return int(math.floor(value / px)) if px and px > 0 else 0
