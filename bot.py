from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import time
import requests

API_KEY = os.environ["API_KEY"]
SECRET_KEY = os.environ["SECRET_KEY"]

BASE_URL = os.environ.get("APCA_API_BASE_URL", "https://paper-api.alpaca.markets").rstrip("/")
DATA_URL = os.environ.get("APCA_DATA_BASE_URL", "https://data.alpaca.markets").rstrip("/")
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"
ALLOW_LIVE = os.environ.get("ALLOW_LIVE_TRADING", "false").lower() == "true"
FLATTEN_AT_CLOSE = os.environ.get("FLATTEN_AT_CLOSE", "true").lower() == "true"
FLATTEN_MINUTES_BEFORE_CLOSE = int(os.environ.get("FLATTEN_MINUTES_BEFORE_CLOSE", "10"))
LOG_PATH = os.environ.get("BOT_LOG_PATH", "stonkz_runs.jsonl")

SYMBOL = os.environ.get("SYMBOL", "AAPL").upper()
QTY = int(os.environ.get("QTY", "1"))
MAX_ORDER_USD = float(os.environ.get("MAX_ORDER_USD", "400.00"))
MAX_BOT_SHARES = int(os.environ.get("MAX_BOT_SHARES", "1"))
BUY_BELOW = float(os.environ.get("BUY_BELOW", "340.00"))

TAKE_PROFIT_PCT = float(os.environ.get("TAKE_PROFIT_PCT", "0.025"))  # +2.5%
STOP_LOSS_PCT = float(os.environ.get("STOP_LOSS_PCT", "0.015"))      # -1.5%
TIME_IN_FORCE = os.environ.get("TIME_IN_FORCE", "day").lower()        # "day" or "gtc"

HEADERS = {
    "APCA-API-KEY-ID": API_KEY,
    "APCA-API-SECRET-KEY": SECRET_KEY,
}


def log_event(event_type, **fields):
    record = {
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "event": event_type,
        **fields,
    }
    line = json.dumps(record)
    print(line)
    if LOG_PATH:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def request_json(method, url, *, params=None, payload=None, retries=3):
    for attempt in range(1, retries + 1):
        try:
            resp = requests.request(
                method, url, headers=HEADERS, params=params, json=payload, timeout=10
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 ** attempt)
                continue
            resp.raise_for_status()
            return resp.status_code, resp.json() if resp.text else {}
        except requests.RequestException as exc:
            if attempt == retries:
                raise RuntimeError(f"{method} {url} failed after {retries} attempts: {exc}") from exc
            time.sleep(2 ** attempt)


def get_position_qty(symbol):
    url = f"{BASE_URL}/v2/positions/{symbol}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
    except requests.RequestException as exc:
        raise RuntimeError(f"Failed to read position for {symbol}: {exc}") from exc

    if resp.status_code == 404:
        return 0.0
    resp.raise_for_status()
    return float(resp.json()["qty"])


def order_client_id_exists(client_order_id):
    try:
        resp = requests.get(
            f"{BASE_URL}/v2/orders:by_client_order_id",
            headers=HEADERS,
            params={"client_order_id": client_order_id},
            timeout=10,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Failed client_order_id check for {client_order_id}: {exc}") from exc

    if resp.status_code == 404:
        return False
    resp.raise_for_status()
    return True


def parse_iso(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def make_client_order_id(symbol, bucket_iso, price):
    raw = f"stonkz:{symbol}:{bucket_iso}:{price:.2f}"
    return "stk_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def warn_24h_cashflow(symbol):
    after_time = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    _, orders = request_json(
        "GET",
        f"{BASE_URL}/v2/orders",
        params={"status": "closed", "symbols": symbol, "after": after_time, "limit": 500},
    )
    buys = sells = 0.0
    count = 0
    for o in orders:
        fq = float(o.get("filled_qty") or 0)
        ap = o.get("filled_avg_price")
        if fq <= 0 or ap is None:
            continue
        count += 1
        val = fq * float(ap)
        if o.get("side") == "buy":
            buys += val
        elif o.get("side") == "sell":
            sells += val
    net = round(sells - buys, 2)
    if count > 0 and sells < buys:
        log_event("WARNING_24H_CASHFLOW", symbol=symbol, buys=round(buys, 2), sells=round(sells, 2), net=net)
    else:
        log_event("CHECK_24H_CASHFLOW", symbol=symbol, fills=count, net=net)


def flatten_symbol(symbol, owned_qty):
    _, open_orders = request_json(
        "GET", f"{BASE_URL}/v2/orders", params={"status": "open", "symbols": symbol}
    )
    for o in open_orders:
        oid = o.get("id")
        if not oid:
            continue
        if DRY_RUN:
            log_event("DRY_RUN_CANCEL", symbol=symbol, order_id=oid)
        else:
            request_json("DELETE", f"{BASE_URL}/v2/orders/{oid}", retries=2)
            log_event("EOD_CANCEL", symbol=symbol, order_id=oid)

    if owned_qty <= 0:
        log_event("EOD_FLAT", symbol=symbol, status="already_flat")
        return

    if DRY_RUN:
        log_event("DRY_RUN_CLOSE", symbol=symbol, qty=owned_qty)
        return

    status, resp = request_json(
        "DELETE", f"{BASE_URL}/v2/positions/{symbol}", params={"cancel_orders": "true"}, retries=2
    )
    log_event("EOD_CLOSE", symbol=symbol, status=status, order_id=resp.get("id"))


def main():
    is_live = "paper-api" not in BASE_URL
    if is_live and not ALLOW_LIVE and not DRY_RUN:
        raise RuntimeError("Refusing live order: set ALLOW_LIVE_TRADING=true to enable real money.")

    if TIME_IN_FORCE not in ("day", "gtc"):
        raise ValueError("Bracket orders require TIME_IN_FORCE to be 'day' or 'gtc'.")

    _, clock = request_json("GET", f"{BASE_URL}/v2/clock")
    if not clock.get("is_open"):
        log_event("SKIP", reason="market_closed", next_open=clock.get("next_open"))
        return

    _, account = request_json("GET", f"{BASE_URL}/v2/account")
    if account.get("trading_blocked") or account.get("account_blocked"):
        log_event("SKIP", reason="account_blocked")
        return

    owned_qty = get_position_qty(SYMBOL)

    if FLATTEN_AT_CLOSE and clock.get("timestamp") and clock.get("next_close"):
        mins_left = (parse_iso(clock["next_close"]) - parse_iso(clock["timestamp"])).total_seconds() / 60.0
        if mins_left <= FLATTEN_MINUTES_BEFORE_CLOSE:
            log_event("EOD_WINDOW", symbol=SYMBOL, minutes_left=round(mins_left, 1))
            flatten_symbol(SYMBOL, owned_qty)
            return

    warn_24h_cashflow(SYMBOL)

    _, trade_data = request_json("GET", f"{DATA_URL}/v2/stocks/{SYMBOL}/trades/latest")
    trade = trade_data.get("trade") or {}
    if "p" not in trade:
        raise RuntimeError(f"Missing trade price for {SYMBOL}: {trade_data}")
    price = round(float(trade["p"]), 2)

    _, open_orders = request_json(
        "GET", f"{BASE_URL}/v2/orders", params={"status": "open", "symbols": SYMBOL}
    )
    buying_power = float(account["buying_power"])

    log_event(
        "STATUS",
        mode="LIVE" if is_live else "PAPER",
        dry_run=DRY_RUN,
        symbol=SYMBOL,
        price=price,
        owned_qty=owned_qty,
        open_orders=len(open_orders),
        buying_power=round(buying_power, 2),
    )

    if owned_qty > 0:
        log_event("SKIP", reason="already_holding", qty=owned_qty)
        return
    if open_orders:
        log_event("SKIP", reason="open_order_exists", count=len(open_orders))
        return
    if price > BUY_BELOW:
        log_event("SKIP", reason="above_buy_below", price=price, buy_below=BUY_BELOW)
        return
    if QTY < 1 or QTY > MAX_BOT_SHARES:
        log_event("SKIP", reason="qty_out_of_bounds", qty=QTY, max_bot_shares=MAX_BOT_SHARES)
        return

    est_cost = round(price * QTY, 2)
    if est_cost > MAX_ORDER_USD:
        log_event("SKIP", reason="exceeds_max_order_usd", est_cost=est_cost, cap=MAX_ORDER_USD)
        return
    if buying_power < est_cost:
        log_event("SKIP", reason="insufficient_buying_power", est_cost=est_cost, bp=buying_power)
        return

    take_profit = round(price * (1 + TAKE_PROFIT_PCT), 2)
    stop_price = round(price * (1 - STOP_LOSS_PCT), 2)
    if not (stop_price < price < take_profit):
        raise ValueError(f"Invalid bracket prices: stop={stop_price}, entry={price}, tp={take_profit}")

    bucket = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    client_order_id = make_client_order_id(SYMBOL, bucket, price)

    if order_client_id_exists(client_order_id):
        log_event("SKIP", reason="duplicate_client_order_id", client_order_id=client_order_id)
        return

    payload = {
        "symbol": SYMBOL,
        "qty": str(QTY),
        "side": "buy",
        "type": "limit",
        "limit_price": f"{price:.2f}",
        "time_in_force": TIME_IN_FORCE,
        "client_order_id": client_order_id,
        "order_class": "bracket",
        "take_profit": {"limit_price": f"{take_profit:.2f}"},
        "stop_loss": {"stop_price": f"{stop_price:.2f}"},
    }

    if DRY_RUN:
        log_event("DRY_RUN_ORDER", payload=payload)
        return

    status, order = request_json("POST", f"{BASE_URL}/v2/orders", payload=payload, retries=1)
    order_id = order.get("id")
    log_event("ORDER_SENT", status=status, order_id=order_id, client_order_id=client_order_id)

    if order_id:
        _, check = request_json("GET", f"{BASE_URL}/v2/orders/{order_id}", retries=2)
        log_event(
            "ORDER_CHECK",
            order_id=order_id,
            status=check.get("status"),
            filled_qty=check.get("filled_qty"),
            filled_avg_price=check.get("filled_avg_price"),
        )


if __name__ == "__main__":
    main()