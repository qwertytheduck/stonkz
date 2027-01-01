from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import MarketOrderRequest

ET = ZoneInfo("America/New_York")


def intraday_midpoint_sell(
    trading_client: TradingClient,
    data_client: StockHistoricalDataClient,
    symbol: str = "AAPL",
    buffer: float = 0.50,  # dollar buffer above/below today's midpoint
) -> dict:
    # 1. Check how many shares you actually hold (prevents accidental shorting)
    try:
        pos = trading_client.get_open_position(symbol)
        held_qty = float(pos.qty)
    except Exception:
        held_qty = 0.0

    # 2. Get today's intraday 1-minute bars (since 9:30 AM ET)
    now_et = datetime.now(ET)
    market_open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    if now_et < market_open_et:
        return {"symbol": symbol, "status": "market_not_open_yet", "held_qty": held_qty}

    bars_resp = data_client.get_stock_bars(
        StockBarsRequest(
            symbol_or_symbols=[symbol],
            timeframe=TimeFrame.Minute,
            start=market_open_et.astimezone(timezone.utc),
            end=now_et.astimezone(timezone.utc),
        )
    )
    bars = bars_resp.get(symbol, [])
    if not bars:
        return {"symbol": symbol, "status": "no_intraday_bars_yet", "held_qty": held_qty}

    # 3. Calculate today's lowest point, highest point, and midpoint
    day_low = min(float(b.low) for b in bars)
    day_high = max(float(b.high) for b in bars)
    midpoint = (day_low + day_high) / 2.0

    upper_sell = midpoint + buffer
    lower_sell = midpoint - buffer

    # 4. Get current live price
    latest_trade = data_client.get_stock_latest_trade(
        StockLatestTradeRequest(symbol_or_symbols=[symbol])
    )[symbol]
    price = float(latest_trade.price)

    # 5. Sell if above upper line OR below lower line (only if holding shares)
    reason = None
    if price >= upper_sell:
        reason = f"above_midpoint_band ({price:.2f} >= {upper_sell:.2f})"
    elif price <= lower_sell:
        reason = f"below_midpoint_band ({price:.2f} <= {lower_sell:.2f})"

    order = None
    if reason and held_qty > 0:
        # Cancel any resting open orders for this symbol first
        open_orders = trading_client.get_orders(
            filter={"status": "open", "symbols": [symbol]}
        )
        for o in open_orders:
            trading_client.cancel_order_by_id(o.id)

        order = trading_client.submit_order(
            MarketOrderRequest(
                symbol=symbol,
                qty=held_qty,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
            )
        )

    return {
        "symbol": symbol,
        "day_low": day_low,
        "day_high": day_high,
        "midpoint": midpoint,
        "upper_sell": upper_sell,
        "lower_sell": lower_sell,
        "price": price,
        "held_qty": held_qty,
        "triggered": reason,
        "order_id": getattr(order, "id", None),
    }