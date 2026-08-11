import threading
import time
import random
import math
from collections import deque
import requests
import os
import sys
import datetime
import json
import re
import csv
from flask import Flask, jsonify, request, render_template_string, session, redirect

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from polymarket_bot.live_trading import LIVE_ORDERS_PATH, PolymarketLiveTrader

app = Flask(__name__)
app.secret_key = "polymarket_sniper_super_secret_session_key"

CHAINLINK_BTC_USD_STREAM_URL = "https://data.chain.link/streams/btc-usd"
CHAINLINK_BTC_USD_FEED_URL = "https://data.chain.link/feeds/ethereum/mainnet/btc-usd"
CHAINLINK_BTC_USD_FEED_ADDRESS = os.getenv("CHAINLINK_BTC_USD_FEED_ADDRESS", "0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c")
CHAINLINK_ETH_RPC_URLS = [
    url.strip()
    for url in os.getenv(
        "CHAINLINK_ETH_RPC_URLS",
        "https://ethereum-rpc.publicnode.com,https://eth.llamarpc.com,https://cloudflare-eth.com"
    ).split(",")
    if url.strip()
]
CHAINLINK_PRICE_API_BASE = os.getenv("CHAINLINK_PRICE_API_BASE", "https://priceapi.dataengine.chain.link")
CHAINLINK_PRICE_SYMBOL = os.getenv("CHAINLINK_PRICE_SYMBOL", "BTCUSD")
CHAINLINK_PRICE_CREDENTIAL_PATH = os.path.join("data", "chainlink_price_api.json")
COINBASE_BTC_USD_SPOT_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
BINANCE_US_BTC_USDT_TICKER_URL = "https://api.binance.us/api/v3/ticker/price?symbol=BTCUSDT"
PAPER_TAKER_FEE_RATE = 0.0005
PAPER_MAX_SLIPPAGE = 0.01
PAPER_ORDERBOOK_MAX_AGE_SECONDS = 12.0
PAPER_MIN_ENTRY_ASK = 0.10
PAPER_MIN_MODEL_PROBABILITY = 0.55
PRICE_HISTORY_SAMPLE_SECONDS = 3.0
PREDICTION_MAX_DRIFT_SECONDS = 120
DEFAULT_VOLATILITY_GUARD_ENABLED = False
DEFAULT_VOLATILITY_LOOKBACK_SECONDS = 30.0
DEFAULT_VOLATILITY_MAX_RANGE_PCT = 0.0018
DEFAULT_VOLATILITY_MAX_TICK_PCT = 0.0008
DEFAULT_VOLATILITY_COOLDOWN_SECONDS = 45.0
TICK_LOG_FIELDS = [
    "timestamp", "market", "slug", "round_id", "second", "remaining", "strike_price", "btc_price",
    "up_model", "down_model", "up_theo", "down_theo", "market_up", "trend_label",
    "trend_change_usd", "projected_drift_usd", "prediction_side", "confidence",
    "up_bid", "up_ask", "down_bid", "down_ask", "edge_up", "edge_down"
]
OPTIMIZER_MAX_ROWS = 6000
_chainlink_token_cache = {"token": None, "expires_at": 0.0}
UI_TIMEZONE = datetime.timezone(datetime.timedelta(hours=8))


def format_ui_time(value, fmt="%H:%M:%S"):
    if isinstance(value, datetime.datetime):
        dt = value
    elif isinstance(value, (int, float)):
        dt = datetime.datetime.fromtimestamp(value, tz=datetime.timezone.utc)
    else:
        dt = datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(UI_TIMEZONE).strftime(fmt)

# ==============================================================================
#                      SENSORY / PRICING HELPERS
# ==============================================================================
def read_chainlink_credentials():
    """Reads optional Chainlink Data Streams price API credentials."""
    login = os.getenv("CHAINLINK_PRICE_API_LOGIN") or os.getenv("CHAINLINK_DATASTREAMS_LOGIN")
    password = os.getenv("CHAINLINK_PRICE_API_PASSWORD") or os.getenv("CHAINLINK_DATASTREAMS_PASSWORD")
    if login and password:
        return login, password

    try:
        if os.path.exists(CHAINLINK_PRICE_CREDENTIAL_PATH):
            with open(CHAINLINK_PRICE_CREDENTIAL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            login = data.get("login") or data.get("username")
            password = data.get("password") or data.get("api_key") or data.get("key")
            if login and password:
                return login, password
    except Exception:
        pass

    return None, None

def chainlink_quote_status(ok=False, price=None, error="", timestamp=None, endpoint=""):
    return {
        "ok": ok,
        "price": price,
        "error": error,
        "timestamp": timestamp,
        "source_name": "Chainlink BTC/USD",
        "source_url": CHAINLINK_BTC_USD_STREAM_URL,
        "api_base": CHAINLINK_PRICE_API_BASE,
        "endpoint": endpoint
    }

def normalize_chainlink_price(raw_value):
    price = safe_float(raw_value, None)
    if price is None:
        return None
    # Chainlink Price API values are commonly 1e18-scaled.
    if abs(price) > 1_000_000_000:
        price = price / 1_000_000_000_000_000_000
    return price if price > 1000 else None

def get_chainlink_cex_reference_quote():
    """
    Credential-free live fallback kept from the working backup behavior.
    Coinbase spot is a CEX constituent/reference for Chainlink-style BTC/USD streams,
    so this keeps the dashboard moving second-by-second when Data Streams credentials
    are not configured.
    """
    errors = []
    try:
        r = requests.get(
            COINBASE_BTC_USD_SPOT_URL,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=1.5
        )
        if r.status_code == 200:
            price = normalize_chainlink_price(r.json().get("data", {}).get("amount"))
            if price:
                return {
                    "ok": True,
                    "price": price,
                    "error": "",
                    "timestamp": int(time.time()),
                    "source_name": "Coinbase BTC/USD spot (Chainlink CEX reference)",
                    "source_url": COINBASE_BTC_USD_SPOT_URL,
                    "api_base": "https://api.coinbase.com",
                    "endpoint": COINBASE_BTC_USD_SPOT_URL
                }
        errors.append(f"Coinbase HTTP {r.status_code}")
    except Exception as exc:
        errors.append(f"Coinbase: {exc}")

    try:
        r = requests.get(
            BINANCE_US_BTC_USDT_TICKER_URL,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=1.5
        )
        if r.status_code == 200:
            price = normalize_chainlink_price(r.json().get("price"))
            if price:
                return {
                    "ok": True,
                    "price": price,
                    "error": "",
                    "timestamp": int(time.time()),
                    "source_name": "Binance.US BTC/USDT spot fallback",
                    "source_url": BINANCE_US_BTC_USDT_TICKER_URL,
                    "api_base": "https://api.binance.us",
                    "endpoint": BINANCE_US_BTC_USDT_TICKER_URL
                }
        errors.append(f"Binance.US HTTP {r.status_code}")
    except Exception as exc:
        errors.append(f"Binance.US: {exc}")

    return chainlink_quote_status(error="CEX reference fallback failed: " + " | ".join(errors))

def get_chainlink_access_token():
    if _chainlink_token_cache["token"] and _chainlink_token_cache["expires_at"] > time.time() + 60:
        return _chainlink_token_cache["token"], ""

    login, password = read_chainlink_credentials()
    if not login or not password:
        return None, f"Missing Chainlink credentials. Set CHAINLINK_PRICE_API_LOGIN/CHAINLINK_PRICE_API_PASSWORD or create {CHAINLINK_PRICE_CREDENTIAL_PATH}."

    url = f"{CHAINLINK_PRICE_API_BASE.rstrip('/')}/api/v1/authorize"
    try:
        r = requests.post(
            url,
            data={"login": login, "password": password},
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Mozilla/5.0"},
            timeout=4.0
        )
        if r.status_code != 200:
            return None, f"Chainlink authorize failed: HTTP {r.status_code}"
        data = r.json()
        payload = data.get("d") if isinstance(data.get("d"), dict) else data
        token = payload.get("access_token") or payload.get("token")
        if not token:
            return None, "Chainlink authorize response did not include an access token."
        expiration = safe_float(payload.get("expiration"), 0.0)
        expires_in = safe_float(payload.get("expires_in"), 3600.0)
        if expiration > time.time():
            expires_at = expiration
        else:
            expires_at = time.time() + max(60.0, expires_in)
        _chainlink_token_cache["token"] = token
        _chainlink_token_cache["expires_at"] = expires_at
        return token, ""
    except Exception as exc:
        return None, f"Chainlink authorize error: {exc}"

def decode_uint256(hex_word):
    return int(hex_word, 16)

def decode_int256(hex_word):
    value = int(hex_word, 16)
    if value >= 2 ** 255:
        value -= 2 ** 256
    return value

def eth_call(rpc_url, to_address, data):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [{"to": to_address, "data": data}, "latest"]
    }
    r = requests.post(rpc_url, json=payload, headers={"User-Agent": "Mozilla/5.0"}, timeout=4.0)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    body = r.json()
    if body.get("error"):
        raise RuntimeError(body["error"].get("message", "eth_call error"))
    result = body.get("result")
    if not result or result == "0x":
        raise RuntimeError("empty eth_call result")
    return result[2:]

def get_chainlink_data_feed_quote():
    """
    Public, credential-free fallback using Chainlink BTC/USD Data Feed on Ethereum Mainnet.
    Reads decimals() and latestRoundData() from the official BTC/USD proxy contract.
    """
    errors = []
    for rpc_url in CHAINLINK_ETH_RPC_URLS:
        try:
            decimals_result = eth_call(rpc_url, CHAINLINK_BTC_USD_FEED_ADDRESS, "0x313ce567")
            decimals = decode_uint256(decimals_result[-64:])

            latest_result = eth_call(rpc_url, CHAINLINK_BTC_USD_FEED_ADDRESS, "0xfeaf968c")
            words = [latest_result[i:i + 64] for i in range(0, len(latest_result), 64)]
            if len(words) < 4:
                raise RuntimeError("latestRoundData returned too few words")
            answer = decode_int256(words[1])
            updated_at = decode_uint256(words[3])
            price = answer / (10 ** decimals)
            if price <= 1000:
                raise RuntimeError(f"invalid BTC/USD answer {price}")
            return {
                "ok": True,
                "price": price,
                "error": "",
                "timestamp": updated_at,
                "source_name": "Chainlink BTC/USD Data Feed",
                "source_url": CHAINLINK_BTC_USD_FEED_URL,
                "api_base": rpc_url,
                "endpoint": f"{rpc_url} eth_call latestRoundData {CHAINLINK_BTC_USD_FEED_ADDRESS}"
            }
        except Exception as exc:
            errors.append(f"{rpc_url}: {exc}")
    return chainlink_quote_status(
        error="Chainlink Data Streams credentials missing and Data Feed fallback failed: " + " | ".join(errors),
        endpoint="; ".join(CHAINLINK_ETH_RPC_URLS)
    )

def get_chainlink_streaming_quote(token):
    """
    Reads one live price tick from Chainlink Data Streams Price API streaming endpoint.
    This is the only Chainlink path here that is expected to move second-by-second.
    """
    endpoint = f"{CHAINLINK_PRICE_API_BASE.rstrip('/')}/api/v1/streaming"
    try:
        with requests.get(
            endpoint,
            params={"symbol": CHAINLINK_PRICE_SYMBOL},
            headers={
                "Authorization": f"Bearer {token}",
                "Connection": "keep-alive",
                "User-Agent": "Mozilla/5.0"
            },
            stream=True,
            timeout=(4.0, 8.0)
        ) as r:
            if r.status_code != 200:
                return chainlink_quote_status(error=f"Chainlink streaming failed: HTTP {r.status_code}", endpoint=endpoint)
            for line in r.iter_lines(decode_unicode=True):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue
                if "heartbeat" in data:
                    continue
                raw_price = data.get("p") or data.get("price")
                price = normalize_chainlink_price(raw_price)
                if price is None:
                    continue
                return {
                    "ok": True,
                    "price": price,
                    "error": "",
                    "timestamp": data.get("t"),
                    "source_name": "Chainlink BTC/USD Data Streams Streaming",
                    "source_url": CHAINLINK_BTC_USD_STREAM_URL,
                    "api_base": CHAINLINK_PRICE_API_BASE,
                    "endpoint": f"{endpoint}?symbol={CHAINLINK_PRICE_SYMBOL}"
                }
        return chainlink_quote_status(error="Chainlink streaming returned no BTC/USD price before timeout.", endpoint=endpoint)
    except Exception as exc:
        return chainlink_quote_status(error=f"Chainlink streaming error: {exc}", endpoint=endpoint)

def get_chainlink_btc_quote(target_timestamp=None):
    """
    Fetches BTC/USD from Chainlink Data Streams Price API.
    Requires Chainlink price API credentials; the public data.chain.link page is exposed in the UI as the source URL.
    """
    token, err = get_chainlink_access_token()
    if not token:
        if target_timestamp is None:
            cex_fallback = get_chainlink_cex_reference_quote()
            if cex_fallback.get("ok"):
                return cex_fallback

            fallback = get_chainlink_data_feed_quote()
            if fallback.get("ok"):
                return fallback
            fallback["error"] = f"{err} Fallback also failed: {fallback.get('error', 'unknown error')}"
            return fallback

        fallback = get_chainlink_data_feed_quote()
        if fallback.get("ok"):
            fallback["error"] = "Using current Chainlink Data Feed snapshot because historical Data Streams credentials are missing."
            return fallback

        cex_fallback = get_chainlink_cex_reference_quote()
        if cex_fallback.get("ok"):
            cex_fallback["error"] = "Using current CEX reference spot because historical Chainlink Data Streams credentials are missing."
            return cex_fallback

        fallback["error"] = f"{err} Fallback also failed: {fallback.get('error', 'unknown error')}"
        return fallback

    if target_timestamp is None:
        streaming_quote = get_chainlink_streaming_quote(token)
        if streaming_quote.get("ok"):
            return streaming_quote

    now_ts = int(time.time())
    to_ts = now_ts if target_timestamp is None else int(target_timestamp) + 90
    from_ts = max(0, to_ts - 600 if target_timestamp is None else int(target_timestamp) - 300)
    endpoint = f"{CHAINLINK_PRICE_API_BASE.rstrip('/')}/api/v1/history"
    params = {
        "symbol": CHAINLINK_PRICE_SYMBOL,
        "resolution": "1m",
        "from": from_ts,
        "to": to_ts
    }
    try:
        r = requests.get(
            endpoint,
            params=params,
            headers={"Authorization": f"Bearer {token}", "User-Agent": "Mozilla/5.0"},
            timeout=4.0
        )
        if r.status_code != 200:
            return chainlink_quote_status(error=f"Chainlink history failed: HTTP {r.status_code}", endpoint=endpoint)
        data = r.json()
        closes = data.get("c", [])
        times = data.get("t", [])
        candidates = []
        for idx, close_value in enumerate(closes):
            price = normalize_chainlink_price(close_value)
            if price is None:
                continue
            ts = times[idx] if idx < len(times) else None
            if target_timestamp is not None and ts is not None:
                candidates.append((abs(int(ts) - int(target_timestamp)), ts, price))
            else:
                sort_key = -int(ts) if ts is not None else idx
                candidates.append((sort_key, ts, price))
        if not candidates:
            return chainlink_quote_status(error="Chainlink history returned no usable BTC/USD price.", endpoint=endpoint)
        candidates.sort(key=lambda item: item[0])
        _, ts, price = candidates[0]
        return {
            "ok": True,
            "price": price,
            "error": "",
            "timestamp": ts,
            "source_name": "Chainlink BTC/USD Data Streams",
            "source_url": CHAINLINK_BTC_USD_STREAM_URL,
            "api_base": CHAINLINK_PRICE_API_BASE,
            "endpoint": endpoint
        }
    except Exception as exc:
        return chainlink_quote_status(error=f"Chainlink history error: {exc}", endpoint=endpoint)

def safe_float(val, default=0.0):
    if val is None:
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default

def clamp(value, low, high):
    return max(low, min(high, value))

def parse_orderbook_levels(raw_levels, reverse=False):
    levels = []
    for row in raw_levels or []:
        price = safe_float(row.get("price"), None)
        size = safe_float(row.get("size"), None)
        if price is None or size is None:
            continue
        if price <= 0.0 or price >= 1.0 or size <= 0.0:
            continue
        levels.append({"price": price, "size": size})
    return sorted(levels, key=lambda item: item["price"], reverse=reverse)

def fetch_clob_orderbook(token_id):
    try:
        r = requests.get(f"https://clob.polymarket.com/book?token_id={token_id}", headers={"User-Agent": "Mozilla/5.0"}, timeout=1.5)
        if r.status_code == 200:
            data = r.json()
            bids = parse_orderbook_levels(data.get("bids", []), reverse=True)
            asks = parse_orderbook_levels(data.get("asks", []), reverse=False)
            return {
                "best_bid": bids[0]["price"] if bids else None,
                "best_ask": asks[0]["price"] if asks else None,
                "bids": bids,
                "asks": asks,
            }
    except Exception:
        pass
    return None

def parse_clob_token_ids(raw_tokens):
    if not raw_tokens:
        return []
    if isinstance(raw_tokens, list):
        return [str(t) for t in raw_tokens]
    if isinstance(raw_tokens, str):
        try:
            parsed = json.loads(raw_tokens)
            if isinstance(parsed, list):
                return [str(t) for t in parsed]
        except Exception:
            return []
    return []

def parse_json_list(raw_value):
    if isinstance(raw_value, list):
        return raw_value
    if isinstance(raw_value, str):
        try:
            parsed = json.loads(raw_value)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []

def fetch_polymarket_official_winner(slug):
    if not slug:
        return None, "missing slug", {}
    try:
        r = requests.get(
            f"https://gamma-api.polymarket.com/events?slug={slug}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=2.5
        )
        if r.status_code != 200:
            return None, f"Gamma HTTP {r.status_code}", {}
        events = r.json()
        if not events:
            return None, "Gamma event not found", {}
        event = events[0]
        markets = event.get("markets") or []
        if not markets:
            return None, "Gamma event has no market", {"event": event}
        market = markets[0]
        is_closed = bool(event.get("closed") or market.get("closed"))
        if not is_closed:
            return None, "official outcome not ready (market not closed)", {"event": event, "market": market}

        outcome_prices = [safe_float(v, None) for v in parse_json_list(market.get("outcomePrices"))]
        outcomes = [str(v).lower() for v in parse_json_list(market.get("outcomes"))]
        if len(outcome_prices) >= 2 and max(outcome_prices) >= 0.99 and min(outcome_prices) <= 0.01:
            winner_idx = outcome_prices.index(max(outcome_prices))
            if winner_idx < len(outcomes):
                outcome_name = outcomes[winner_idx]
                if "up" in outcome_name:
                    return "up", "Polymarket Gamma outcomePrices", {"event": event, "market": market}
                if "down" in outcome_name:
                    return "down", "Polymarket Gamma outcomePrices", {"event": event, "market": market}
        return None, f"closed but unresolved outcomePrices={market.get('outcomePrices')}", {"event": event, "market": market}
    except Exception as exc:
        return None, f"Gamma winner lookup failed: {exc}", {}

def update_engine_polymarket_links(eng, slug, clob_tokens=None):
    eng.active_event_slug = slug
    eng.active_event_url = f"https://polymarket.com/event/{slug}"
    eng.gamma_api_url = f"https://gamma-api.polymarket.com/events?slug={slug}"
    if clob_tokens is not None:
        if eng.clob_token_ids != clob_tokens:
            clear_engine_orderbook_levels(eng)
        eng.clob_token_ids = clob_tokens
        eng.up_token_id = clob_tokens[0] if len(clob_tokens) >= 1 else ""
        eng.down_token_id = clob_tokens[1] if len(clob_tokens) >= 2 else ""

def apply_engine_market_metadata(eng, event, market):
    eng.condition_id = market.get("conditionId") or market.get("condition_id") or eng.condition_id
    eng.minimum_tick_size = str(
        market.get("orderPriceMinTickSize")
        or market.get("minimumTickSize")
        or market.get("minimum_tick_size")
        or eng.minimum_tick_size
        or "0.01"
    )
    eng.minimum_order_size = safe_float(
        market.get("orderMinSize")
        or market.get("minimumOrderSize")
        or market.get("minimum_order_size"),
        eng.minimum_order_size,
    )
    raw_neg_risk = (
        market.get("negRisk")
        if market.get("negRisk") is not None
        else event.get("negRisk")
    )
    if isinstance(raw_neg_risk, str):
        eng.neg_risk = raw_neg_risk.strip().lower() in {"1", "true", "yes"}
    elif raw_neg_risk is not None:
        eng.neg_risk = bool(raw_neg_risk)

def clear_engine_orderbook_levels(eng):
    eng.up_bid_levels = []
    eng.up_ask_levels = []
    eng.down_bid_levels = []
    eng.down_ask_levels = []
    eng.last_orderbook_ts = 0.0

def apply_clob_book_to_engine(eng, contract_type, book):
    if not book:
        if contract_type == "up":
            eng.up_bid_levels = []
            eng.up_ask_levels = []
        else:
            eng.down_bid_levels = []
            eng.down_ask_levels = []
        return
    bid = book.get("best_bid")
    ask = book.get("best_ask")
    if contract_type == "up":
        if bid is not None:
            eng.up_bid = bid
        if ask is not None:
            eng.up_ask = ask
        eng.up_bid_levels = book.get("bids", [])
        eng.up_ask_levels = book.get("asks", [])
    else:
        if bid is not None:
            eng.down_bid = bid
        if ask is not None:
            eng.down_ask = ask
        eng.down_bid_levels = book.get("bids", [])
        eng.down_ask_levels = book.get("asks", [])
    eng.last_orderbook_ts = time.time()

def refresh_engine_orderbooks_from_market(eng, mkt, clob_tokens):
    if clob_tokens and len(clob_tokens) >= 2:
        apply_clob_book_to_engine(eng, "up", fetch_clob_orderbook(clob_tokens[0]))
        apply_clob_book_to_engine(eng, "down", fetch_clob_orderbook(clob_tokens[1]))
        return

    clear_engine_orderbook_levels(eng)
    best_bid = safe_float(mkt.get('bestBid'), None)
    best_ask = safe_float(mkt.get('bestAsk'), None)
    if best_bid is not None:
        eng.up_bid = best_bid
    if best_ask is not None:
        eng.up_ask = best_ask
    eng.down_ask = min(0.99, max(0.01, 1.0 - eng.up_bid))
    eng.down_bid = min(0.99, max(0.01, 1.0 - eng.up_ask))

def record_polymarket_orderbook_snapshot(eng):
    eng.orderbook_history.append({
        "ts": time.time(),
        "up_bid": eng.up_bid,
        "up_ask": eng.up_ask,
        "down_bid": eng.down_bid,
        "down_ask": eng.down_ask,
        "up_bid_depth": sum(level["size"] for level in eng.up_bid_levels[:5]),
        "up_ask_depth": sum(level["size"] for level in eng.up_ask_levels[:5]),
        "down_bid_depth": sum(level["size"] for level in eng.down_bid_levels[:5]),
        "down_ask_depth": sum(level["size"] for level in eng.down_ask_levels[:5]),
    })
    if len(eng.orderbook_history) > 60:
        eng.orderbook_history.pop(0)

def apply_chainlink_quote_to_engine(eng, quote):
    eng.price_source_name = quote.get("source_name", "Chainlink BTC/USD Data Streams")
    eng.price_source_url = quote.get("source_url", CHAINLINK_BTC_USD_STREAM_URL)
    eng.price_source_api_base = quote.get("api_base", CHAINLINK_PRICE_API_BASE)
    eng.price_source_endpoint = quote.get("endpoint", "")
    eng.price_timestamp = quote.get("timestamp")
    if quote.get("ok") and quote.get("price"):
        eng.current_btc_price = quote["price"]
        eng.price_status = "ok"
        eng.price_error = ""
        eng.btc_price_history.append(eng.current_btc_price)
        if len(eng.btc_price_history) > 60:
            eng.btc_price_history.pop(0)
    else:
        eng.price_status = "unavailable"
        eng.price_error = quote.get("error", "Chainlink BTC/USD price unavailable.")

def engine_price_ready(eng):
    return eng.price_status == "ok" and eng.current_btc_price > 1000 and eng.start_btc_price > 1000

def get_recent_btc_volatility(eng):
    prices = [
        safe_float(p, 0.0)
        for p in getattr(eng, "btc_price_history", [])
        if safe_float(p, 0.0) > 1000
    ]
    lookback_seconds = clamp(
        safe_float(
            getattr(eng, "volatility_lookback_seconds", DEFAULT_VOLATILITY_LOOKBACK_SECONDS),
            DEFAULT_VOLATILITY_LOOKBACK_SECONDS,
        ),
        PRICE_HISTORY_SAMPLE_SECONDS * 2.0,
        PRICE_HISTORY_SAMPLE_SECONDS * 60.0,
    )
    needed_samples = max(3, int(math.ceil(lookback_seconds / PRICE_HISTORY_SAMPLE_SECONDS)) + 1)
    if len(prices) < needed_samples:
        return {
            "ready": False,
            "samples": len(prices),
            "needed_samples": needed_samples,
            "lookback_seconds": lookback_seconds,
            "range_pct": 0.0,
            "last_tick_pct": 0.0,
            "realized_vol_per_min": 0.0,
        }

    window = prices[-needed_samples:]
    current_price = window[-1]
    base_price = max(1.0, sum(window) / len(window))
    range_pct = (max(window) - min(window)) / base_price
    last_tick_pct = abs((window[-1] / window[-2]) - 1.0) if window[-2] > 0 else 0.0
    returns = [
        math.log(window[i] / window[i - 1])
        for i in range(1, len(window))
        if window[i] > 0 and window[i - 1] > 0
    ]
    realized_vol_per_min = 0.0
    if len(returns) >= 2:
        mean_return = sum(returns) / len(returns)
        variance = sum((r - mean_return) ** 2 for r in returns) / (len(returns) - 1)
        realized_vol_per_min = math.sqrt(max(0.0, variance)) * math.sqrt(60.0 / PRICE_HISTORY_SAMPLE_SECONDS)

    return {
        "ready": True,
        "samples": len(window),
        "needed_samples": needed_samples,
        "lookback_seconds": lookback_seconds,
        "range_pct": range_pct,
        "last_tick_pct": last_tick_pct,
        "realized_vol_per_min": realized_vol_per_min,
        "current_price": current_price,
        "window_low": min(window),
        "window_high": max(window),
    }

def assess_volatility_guard(eng, update_pause=False, now=None):
    now = time.time() if now is None else now
    enabled = False
    pause_until = safe_float(getattr(eng, "volatility_pause_until", 0.0), 0.0)
    metrics = get_recent_btc_volatility(eng)
    max_range_pct = safe_float(
        getattr(eng, "max_volatility_move_pct", DEFAULT_VOLATILITY_MAX_RANGE_PCT),
        DEFAULT_VOLATILITY_MAX_RANGE_PCT,
    )
    max_tick_pct = safe_float(
        getattr(eng, "max_volatility_tick_pct", DEFAULT_VOLATILITY_MAX_TICK_PCT),
        DEFAULT_VOLATILITY_MAX_TICK_PCT,
    )
    cooldown_seconds = safe_float(
        getattr(eng, "volatility_cooldown_seconds", DEFAULT_VOLATILITY_COOLDOWN_SECONDS),
        DEFAULT_VOLATILITY_COOLDOWN_SECONDS,
    )

    breach_reason = ""
    if enabled and metrics.get("ready"):
        if metrics["range_pct"] >= max_range_pct:
            breach_reason = f"BTC range {metrics['range_pct']:.2%} >= guard {max_range_pct:.2%}"
        elif metrics["last_tick_pct"] >= max_tick_pct:
            breach_reason = f"BTC tick {metrics['last_tick_pct']:.2%} >= guard {max_tick_pct:.2%}"
        if breach_reason and update_pause:
            pause_until = max(pause_until, now + max(0.0, cooldown_seconds))
            eng.volatility_pause_until = pause_until

    active = enabled and pause_until > now
    blocked = active or bool(breach_reason)
    if not enabled:
        reason = "volatility guard disabled"
    elif not metrics.get("ready"):
        reason = f"warming up BTC volatility guard ({metrics['samples']}/{metrics['needed_samples']} samples)"
    elif breach_reason:
        reason = breach_reason
    elif active:
        reason = f"volatility cooldown active ({pause_until - now:.0f}s left)"
    else:
        reason = f"BTC range {metrics['range_pct']:.2%}, tick {metrics['last_tick_pct']:.2%}"

    return {
        "enabled": enabled,
        "blocked": blocked,
        "active": active,
        "breached": bool(breach_reason),
        "reason": reason,
        "pause_remaining_seconds": max(0.0, pause_until - now) if enabled else 0.0,
        "pause_until": pause_until,
        "max_range_pct": max_range_pct,
        "max_tick_pct": max_tick_pct,
        "cooldown_seconds": cooldown_seconds,
        **metrics,
    }

def paper_entry_guard(eng, side, model_prob, ask_price):
    min_entry_ask = safe_float(getattr(eng, "min_entry_ask", PAPER_MIN_ENTRY_ASK), PAPER_MIN_ENTRY_ASK)
    min_model_probability = safe_float(getattr(eng, "min_model_probability", PAPER_MIN_MODEL_PROBABILITY), PAPER_MIN_MODEL_PROBABILITY)
    if ask_price < min_entry_ask:
        return False
    if model_prob < min_model_probability:
        return False
    if side == "up":
        return eng.current_btc_price >= eng.start_btc_price
    if side == "down":
        return eng.current_btc_price <= eng.start_btc_price
    return False

def validate_pending_buy_signal(eng, contract_type, daily_volatility):
    contract_type = str(contract_type).lower()
    if contract_type not in ("up", "down"):
        return {"ok": False, "reason": f"unknown contract {contract_type}"}
    if eng.position_type is not None:
        return {"ok": False, "reason": "position already open"}
    if not engine_price_ready(eng):
        return {"ok": False, "reason": "Chainlink/strike price unavailable"}
    if not orderbook_is_fresh(eng):
        return {"ok": False, "reason": "orderbook stale"}
    prediction = build_algorithmic_prediction(eng, daily_volatility)
    if not prediction.get("ready"):
        return {"ok": False, "reason": prediction.get("reason", "model not ready")}

    market_key = getattr(eng, "key", "5m")
    close_buffer = 60 if market_key == "5m" else 300
    trigger_window = 75 if market_key == "5m" else 225
    trading_remaining = safe_float(getattr(eng, "remaining_seconds", 0), 0.0) - close_buffer
    if not (trading_remaining <= trigger_window and trading_remaining > 5):
        return {"ok": False, "reason": f"outside execution window ({trading_remaining:.1f}s trading time left)"}

    ask_price = safe_float(eng.up_ask if contract_type == "up" else eng.down_ask, 0.0)
    model_prob = safe_float(
        prediction.get("up_probability" if contract_type == "up" else "down_probability"),
        0.0,
    )
    edge = model_prob - ask_price
    min_entry_ask = safe_float(getattr(eng, "min_entry_ask", PAPER_MIN_ENTRY_ASK), PAPER_MIN_ENTRY_ASK)
    min_model_probability = safe_float(getattr(eng, "min_model_probability", PAPER_MIN_MODEL_PROBABILITY), PAPER_MIN_MODEL_PROBABILITY)
    ask_cap = safe_float(getattr(eng, "sniper_ask_cap", 0.95), 0.95)
    min_edge = safe_float(getattr(eng, "sniper_prob_threshold", 0.015), 0.015)

    if ask_price < min_entry_ask:
        return {"ok": False, "reason": f"ask ${ask_price:.2f} below min entry ${min_entry_ask:.2f}"}
    if ask_price > ask_cap:
        return {"ok": False, "reason": f"ask ${ask_price:.2f} above cap ${ask_cap:.2f}"}
    if model_prob < min_model_probability:
        return {"ok": False, "reason": f"model {model_prob:.1%} below min {min_model_probability:.1%}"}
    if contract_type == "up" and eng.current_btc_price < eng.start_btc_price:
        return {"ok": False, "reason": "BTC flipped below strike for UP"}
    if contract_type == "down" and eng.current_btc_price > eng.start_btc_price:
        return {"ok": False, "reason": "BTC flipped above strike for DOWN"}
    if edge < min_edge:
        return {"ok": False, "reason": f"edge {edge:.1%} below min {min_edge:.1%}"}

    return {
        "ok": True,
        "ask_price": ask_price,
        "model_prob": model_prob,
        "edge": edge,
        "prediction": prediction,
    }

def orderbook_is_fresh(eng):
    return eng.last_orderbook_ts > 0 and (time.time() - eng.last_orderbook_ts) <= PAPER_ORDERBOOK_MAX_AGE_SECONDS

def get_clob_levels_for_side(eng, contract_type, book_side):
    return getattr(eng, f"{contract_type}_{book_side}_levels", [])

def simulate_clob_buy_fill(eng, contract_type, limit_price, requested_cash):
    if not orderbook_is_fresh(eng):
        return {"ok": False, "reason": "orderbook stale"}
    levels = get_clob_levels_for_side(eng, contract_type, "ask")
    if not levels:
        return {"ok": False, "reason": "no CLOB ask depth"}

    max_price = min(0.99, limit_price + PAPER_MAX_SLIPPAGE)
    cash_budget = min(requested_cash, eng.wallet_balance / (1.0 + PAPER_TAKER_FEE_RATE))
    remaining_cash = cash_budget
    contracts = 0.0
    notional = 0.0
    levels_used = 0

    for level in levels:
        price = level["price"]
        if price > max_price or remaining_cash <= 0:
            break
        level_contracts = min(level["size"], remaining_cash / price)
        if level_contracts <= 0:
            continue
        level_notional = level_contracts * price
        contracts += level_contracts
        notional += level_notional
        remaining_cash -= level_notional
        levels_used += 1

    if contracts <= 0 or notional <= 0:
        return {"ok": False, "reason": f"no asks at or below ${max_price:.2f}"}

    fee = notional * PAPER_TAKER_FEE_RATE
    return {
        "ok": True,
        "contracts": contracts,
        "notional": notional,
        "avg_price": notional / contracts,
        "fee": fee,
        "levels_used": levels_used,
        "fill_pct": min(1.0, notional / requested_cash) if requested_cash > 0 else 0.0,
        "limit_price": max_price,
    }

def simulate_clob_sell_fill(eng, contract_type, contracts_to_sell):
    if not orderbook_is_fresh(eng):
        return {"ok": False, "reason": "orderbook stale"}
    levels = get_clob_levels_for_side(eng, contract_type, "bid")
    if not levels:
        return {"ok": False, "reason": "no CLOB bid depth"}

    remaining_contracts = contracts_to_sell
    sold_contracts = 0.0
    notional = 0.0
    levels_used = 0

    for level in levels:
        if remaining_contracts <= 0:
            break
        price = level["price"]
        level_contracts = min(level["size"], remaining_contracts)
        if level_contracts <= 0:
            continue
        sold_contracts += level_contracts
        notional += level_contracts * price
        remaining_contracts -= level_contracts
        levels_used += 1

    if sold_contracts <= 0 or notional <= 0:
        return {"ok": False, "reason": "no executable bids"}

    fee = notional * PAPER_TAKER_FEE_RATE
    return {
        "ok": True,
        "contracts": sold_contracts,
        "notional": notional,
        "avg_price": notional / sold_contracts,
        "fee": fee,
        "levels_used": levels_used,
        "fill_pct": min(1.0, sold_contracts / contracts_to_sell) if contracts_to_sell > 0 else 0.0,
    }

def is_open_trade_status(status):
    return status in {"FILLED", "PARTIAL_FILLED", "TAKE_PROFIT_PARTIAL", "STOP_LOSS_PARTIAL"}

def is_unsettled_trade_status(status):
    return is_open_trade_status(status) or status == "PENDING_SETTLEMENT"

def reset_engine_position(eng):
    eng.holdings = {"up": 0.0, "down": 0.0}
    eng.position_type = None
    eng.buy_price = 0.0
    eng.pending_orders.clear()

def is_legacy_local_estimate_trade(trade):
    source = str(trade.get("settlement_source") or "")
    return source.startswith("LOCAL_ESTIMATE")

def repair_legacy_local_estimate_trades(state):
    """Moves old local-estimate settlements back to official Polymarket settlement."""
    repaired = 0
    wallet_adjustments = {"5-Minute": 0.0, "15-Minute": 0.0}
    for trade in state.trade_history:
        if not is_legacy_local_estimate_trade(trade):
            continue
        if trade.get("status") not in {"WON", "LOST"}:
            continue
        slug = trade.get("slug")
        if not slug:
            continue

        if trade.get("status") == "WON":
            remaining_cost_basis = safe_float(trade.get("original_size") or trade.get("requested_size") or trade.get("size"), 0.0)
            payout = max(0.0, safe_float(trade.get("pnl"), 0.0) + remaining_cost_basis)
            if payout <= 0.0:
                payout = safe_float(trade.get("original_contracts"), 0.0)
            wallet_adjustments[trade.get("market")] = wallet_adjustments.get(trade.get("market"), 0.0) - payout

        if not trade.get("exit_price"):
            trade["contracts"] = safe_float(trade.get("original_contracts"), 0.0)
            trade["size"] = safe_float(trade.get("original_size") or trade.get("requested_size"), 0.0)
            trade["pnl"] = 0.0

        trade["status"] = "PENDING_SETTLEMENT"
        trade["settlement_source"] = "legacy local estimate reset; waiting for official Polymarket outcome"
        trade["settlement_slug"] = slug
        trade["legacy_local_estimate_repaired"] = True
        repaired += 1

    label_to_engine = {eng.label: eng for eng in state.engines.values()}
    for label, delta in wallet_adjustments.items():
        if not delta:
            continue
        eng = label_to_engine.get(label)
        if not eng:
            continue
        eng.wallet_balance = max(0.0, eng.wallet_balance + delta)
        if eng.capital_history:
            eng.capital_history[-1] = eng.wallet_balance
        else:
            eng.capital_history = [eng.wallet_balance]

    if repaired:
        for eng in state.engines.values():
            reset_engine_position(eng)
        state.add_log(f"Repaired {repaired} legacy LOCAL_ESTIMATE paper settlement(s); waiting for official Polymarket outcomes.")
    return repaired

def clear_non_polymarket_page_strikes(state):
    cleared = 0
    for eng in state.engines.values():
        if engine_has_polymarket_page_strike(eng):
            continue
        if eng.start_btc_price > 1000 or eng.start_price_status == "ok":
            eng.start_btc_price = 0.0
            eng.start_price_source_timestamp = None
            eng.start_price_source_name = "Polymarket page JSON openPrice"
            eng.start_price_source_url = eng.active_event_url or ""
            eng.start_price_status = "unavailable"
            eng.start_price_error = "Waiting for Polymarket page JSON openPrice."
            cleared += 1
    return cleared

def parse_polymarket_datetime(value):
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None

def get_polymarket_event_start_timestamp(mkt, fallback_timestamp):
    for field in ("eventStartTime", "startDate"):
        dt = parse_polymarket_datetime(mkt.get(field))
        if dt is not None:
            return int(dt.timestamp()), mkt.get(field), field
    return int(fallback_timestamp), datetime.datetime.fromtimestamp(int(fallback_timestamp), tz=datetime.timezone.utc).isoformat(), "slug timestamp"

def format_polymarket_query_time(value):
    dt = parse_polymarket_datetime(value)
    if dt is not None:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value or "")

def extract_polymarket_page_open_price(page_text, start_time_text="", end_time_text=""):
    start_key = format_polymarket_query_time(start_time_text)
    end_key = format_polymarket_query_time(end_time_text)
    patterns = [
        re.compile(
            r'\\"state\\":\{\\"data\\":\{\\"openPrice\\":([0-9.]+)(?:,\\"closePrice\\":([0-9.]+|null))?.{0,3000}?'
            r'\\"queryKey\\":\[\\"crypto-prices\\",\\"price\\",\\"BTC\\",\\"([^\\"]+)\\",\\"([^\\"]+)\\",\\"([^\\"]+)\\"',
            re.S,
        ),
        re.compile(
            r'"state":\{"data":\{"openPrice":([0-9.]+)(?:,"closePrice":([0-9.]+|null))?.{0,3000}?'
            r'"queryKey":\["crypto-prices","price","BTC","([^"]+)","([^"]+)","([^"]+)"',
            re.S,
        ),
    ]

    candidates = []
    for pattern in patterns:
        for match in pattern.finditer(page_text):
            open_price = safe_float(match.group(1), None)
            if open_price is None:
                continue
            query_start = format_polymarket_query_time(match.group(3))
            query_interval = match.group(4)
            query_end = format_polymarket_query_time(match.group(5))
            candidates.append({
                "open_price": open_price,
                "query_start": query_start,
                "query_interval": query_interval,
                "query_end": query_end,
            })

    for item in candidates:
        if start_key and item["query_start"] != start_key:
            continue
        if end_key and item["query_end"] != end_key:
            continue
        return item["open_price"], item

    if len(candidates) == 1:
        item = candidates[0]
        return item["open_price"], item

    return None, {"candidates": candidates, "start_key": start_key, "end_key": end_key}

def fetch_polymarket_page_open_price(slug, start_time_text="", end_time_text=""):
    if not slug:
        return {"ok": False, "error": "missing Polymarket slug"}
    url = f"https://polymarket.com/event/{slug}"
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6.0)
        if r.status_code != 200:
            return {"ok": False, "error": f"Polymarket page HTTP {r.status_code}", "url": url}
        open_price, meta = extract_polymarket_page_open_price(r.text, start_time_text, end_time_text)
        if open_price is None:
            return {"ok": False, "error": "Polymarket page JSON did not include matching BTC openPrice.", "url": url, "meta": meta}
        return {
            "ok": True,
            "price": open_price,
            "timestamp": parse_polymarket_datetime(start_time_text).timestamp() if parse_polymarket_datetime(start_time_text) else None,
            "source_name": "Polymarket page JSON openPrice",
            "source_url": url,
            "meta": meta,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Polymarket page openPrice lookup failed: {exc}", "url": url}

def engine_has_polymarket_page_strike(eng):
    return (
        eng.start_price_status == "ok"
        and eng.start_btc_price > 1000
        and str(eng.start_price_source_name or "").startswith("Polymarket page JSON openPrice")
    )

def set_engine_polymarket_start_price(eng, mkt, fallback_timestamp):
    start_timestamp, start_time_text, start_field = get_polymarket_event_start_timestamp(mkt, fallback_timestamp)
    end_time_text = mkt.get("endDate") or mkt.get("endDateIso")
    eng.polymarket_event_start_time = start_time_text
    eng.start_price_source_url = mkt.get("resolutionSource") or CHAINLINK_BTC_USD_STREAM_URL

    page_quote = fetch_polymarket_page_open_price(mkt.get("slug") or eng.active_event_slug, start_time_text, end_time_text)
    if page_quote.get("ok") and page_quote.get("price"):
        eng.start_btc_price = page_quote["price"]
        eng.start_price_source_timestamp = page_quote.get("timestamp")
        eng.start_price_source_name = f"Polymarket page JSON openPrice ({start_field})"
        eng.start_price_source_url = page_quote.get("source_url") or eng.start_price_source_url
        eng.start_price_status = "ok"
        eng.start_price_error = ""
        return

    eng.start_btc_price = 0.0
    eng.start_price_source_timestamp = start_timestamp
    eng.start_price_source_name = f"Polymarket page JSON openPrice ({start_field})"
    eng.start_price_source_url = page_quote.get("url") or f"https://polymarket.com/event/{mkt.get('slug') or eng.active_event_slug}"
    eng.start_price_status = "unavailable"
    eng.start_price_error = page_quote.get("error", "Waiting for Polymarket page JSON openPrice.")

# ==============================================================================
#                  SUB-CLASS REPRESENTING AN ACTIVE MARKET
# ==============================================================================
class MarketEngineState:
    def __init__(self, key, label, duration_seconds):
        self.key = key                           # "5m" or "15m"
        self.label = label                       # "5-Minute" or "15-Minute"
        self.duration_seconds = duration_seconds  # 3600 or 900
        
        # Real-time state synced from Polymarket API
        self.active_event_resolved = False
        self.active_event_slug = ""
        self.active_event_title = "Loading..."
        self.active_event_url = ""
        self.gamma_api_url = ""
        self.clob_token_ids = []
        self.up_token_id = ""
        self.down_token_id = ""
        self.condition_id = ""
        self.minimum_tick_size = "0.01"
        self.minimum_order_size = 1.0
        self.neg_risk = False
        self.start_btc_price = 0.0               # Strike price
        self.start_price_source_timestamp = None
        self.start_price_source_name = "Polymarket eventStartTime + Chainlink BTC/USD Data Streams"
        self.start_price_source_url = CHAINLINK_BTC_USD_STREAM_URL
        self.start_price_status = "starting"
        self.start_price_error = ""
        self.polymarket_event_start_time = ""
        self.remaining_seconds = duration_seconds
        self.up_bid = 0.50
        self.up_ask = 0.51
        self.down_bid = 0.49
        self.down_ask = 0.50
        self.orderbook_history = []
        self.up_bid_levels = []
        self.up_ask_levels = []
        self.down_bid_levels = []
        self.down_ask_levels = []
        self.last_orderbook_ts = 0.0
        
        # Spot Price metrics specific to this engine
        self.current_btc_price = 0.0
        self.btc_price_history = []
        self.price_source_name = "Chainlink BTC/USD Data Streams"
        self.price_source_url = CHAINLINK_BTC_USD_STREAM_URL
        self.price_source_api_base = CHAINLINK_PRICE_API_BASE
        self.price_source_endpoint = ""
        self.price_status = "starting"
        self.price_error = ""
        self.price_timestamp = None
        
        # Paper Trading financial parameters
        self.wallet_balance = 100.0
        self.initial_capital = 100.0
        self.capital_history = [100.0]
        
        # Positions
        self.holdings = {"up": 0.0, "down": 0.0}
        self.buy_price = 0.0
        self.position_type = None                # None, "up", "down"
        self.pending_orders = []                 # [(execution_second, side, contract_type, target_price, size)]
        self.round_id = 1
        
        # Sniper Strategy parameters for this specific engine: Edge Arbitrage Strategy
        # sniper_prob_threshold represents Minimum Edge (e.g. 0.015 = 1.5% edge)
        # sniper_ask_cap represents Maximum Price Cap (e.g. 0.95 = up to $0.95)
        self.sniper_prob_threshold = 0.015
        self.sniper_ask_cap = 0.95
        self.min_entry_ask = PAPER_MIN_ENTRY_ASK
        self.min_model_probability = PAPER_MIN_MODEL_PROBABILITY
        
        # Take Profit and Stop Loss controls
        # Preferred: absolute contract price thresholds (0.0 means disabled/off)
        self.tp_price = 0.0
        self.sl_price = 0.0
        # Legacy compatibility: ratio-based TP/SL
        self.tp_pct = 0.0
        self.sl_pct = 0.0
        
        # Sizing controls: "dynamic" (use 20% of balance) or "fixed" (use fixed_size)
        self.position_mode = "dynamic"
        self.fixed_size = 20.0

        # Volatility circuit breaker: when BTC moves too violently, pause new entries.
        self.volatility_guard_enabled = DEFAULT_VOLATILITY_GUARD_ENABLED
        self.volatility_lookback_seconds = DEFAULT_VOLATILITY_LOOKBACK_SECONDS
        self.max_volatility_move_pct = DEFAULT_VOLATILITY_MAX_RANGE_PCT
        self.max_volatility_tick_pct = DEFAULT_VOLATILITY_MAX_TICK_PCT
        self.volatility_cooldown_seconds = DEFAULT_VOLATILITY_COOLDOWN_SECONDS
        self.volatility_pause_until = 0.0
        self.last_volatility_guard_log_ts = 0.0

# ==============================================================================
#                      GLOBAL LIVE SIMULATION STATE
# ==============================================================================
class LiveSimulationState:
    def __init__(self):
        # Global Config
        self.config = {
            "market_maker_lag": 1.0,
            "execution_delay": 2.0,              # Polygon network packaging delay
            "daily_volatility": 0.012,           # Volatility used for probability CDF (default changed to realistic 1.2%)
            "optimization_interval_seconds": 3600.0,  # Auto-optimizer schedule interval
        }
        
        # Parallel Multi-Market Engines (Fully Decoupled)
        self.engines = {
            "5m": MarketEngineState("5m", "5-Minute", 300),
            "15m": MarketEngineState("15m", "15-Minute", 900)
        }
        
        # Independent log buckets for 5M and 15M
        self.live_logs_5m = []
        self.live_logs_15m = []
        
        # Shared trade history (individual entries are labeled by market/engine)
        self.trade_history = []
        
        # Independent Optimization reports
        self.optimization_reports = {
            "5m": {
                "last_optimized_time": "Never",
                "best_prob_threshold": 0.015,
                "best_ask_cap": 0.95,
                "best_min_entry_ask": PAPER_MIN_ENTRY_ASK,
                "best_min_model_probability": PAPER_MIN_MODEL_PROBABILITY,
                "best_tp_price": 0.0,
                "best_sl_price": 0.0,
                "best_score": 0.0,
                "backtest_roi": 0.0,
                "backtest_win_rate": 0.0,
                "backtest_trades": 0,
                "status": "Ready to Optimize"
            },
            "15m": {
                "last_optimized_time": "Never",
                "best_prob_threshold": 0.015,
                "best_ask_cap": 0.95,
                "best_min_entry_ask": PAPER_MIN_ENTRY_ASK,
                "best_min_model_probability": PAPER_MIN_MODEL_PROBABILITY,
                "best_tp_price": 0.0,
                "best_sl_price": 0.0,
                "best_score": 0.0,
                "backtest_roi": 0.0,
                "backtest_win_rate": 0.0,
                "backtest_trades": 0,
                "status": "Ready to Optimize"
            }
        }
        
    def add_log(self, msg: str, mkt: str = None):
        timestamp = format_ui_time(datetime.datetime.now(datetime.timezone.utc))
        formatted = f"[{timestamp}] {msg}"
        if mkt == "5m" or mkt == "5-Minute":
            self.live_logs_5m.append(formatted)
            if len(self.live_logs_5m) > 60:
                self.live_logs_5m.pop(0)
        elif mkt == "15m" or mkt == "15-Minute":
            self.live_logs_15m.append(formatted)
            if len(self.live_logs_15m) > 60:
                self.live_logs_15m.pop(0)
        else:
            # Broad system logs go to both
            self.live_logs_5m.append(formatted)
            self.live_logs_15m.append(formatted)
            if len(self.live_logs_5m) > 60:
                self.live_logs_5m.pop(0)
            if len(self.live_logs_15m) > 60:
                self.live_logs_15m.pop(0)

    def reset_state(self):
        for key, eng in self.engines.items():
            eng.wallet_balance = 100.0
            eng.initial_capital = 100.0
            eng.capital_history = [100.0]
            eng.holdings = {"up": 0.0, "down": 0.0}
            eng.buy_price = 0.0
            eng.position_type = None
            eng.pending_orders.clear()
            eng.round_id = 1
            eng.btc_price_history.clear()
            eng.orderbook_history.clear()
            eng.volatility_pause_until = 0.0
            eng.last_volatility_guard_log_ts = 0.0
            clear_engine_orderbook_levels(eng)
        self.trade_history.clear()
        self.live_logs_5m.clear()
        self.live_logs_15m.clear()
        self.add_log("🔄 All Parallel Market balances reset successfully to $100.00.")
        self.save_to_disk()

    def save_to_disk(self):
        try:
            os.makedirs("data", exist_ok=True)
            data = {
                "config": self.config,
                "trade_history": self.trade_history,
                "engines": {}
            }
            for k, eng in self.engines.items():
                data["engines"][k] = {
                    "wallet_balance": eng.wallet_balance,
                    "capital_history": eng.capital_history,
                    "round_id": eng.round_id,
                    "position_mode": eng.position_mode,
                    "fixed_size": eng.fixed_size,
                    "sniper_prob_threshold": eng.sniper_prob_threshold,
                    "sniper_ask_cap": eng.sniper_ask_cap,
                    "min_entry_ask": eng.min_entry_ask,
                    "min_model_probability": eng.min_model_probability,
                    "tp_price": eng.tp_price,
                    "sl_price": eng.sl_price,
                    "tp_pct": eng.tp_pct,
                    "sl_pct": eng.sl_pct,
                    "volatility_guard_enabled": eng.volatility_guard_enabled,
                    "volatility_lookback_seconds": eng.volatility_lookback_seconds,
                    "max_volatility_move_pct": eng.max_volatility_move_pct,
                    "max_volatility_tick_pct": eng.max_volatility_tick_pct,
                    "volatility_cooldown_seconds": eng.volatility_cooldown_seconds,
                    "volatility_pause_until": eng.volatility_pause_until,
                    "holdings": eng.holdings,
                    "buy_price": eng.buy_price,
                    "position_type": eng.position_type,
                    "pending_orders": eng.pending_orders
                }
            with open("data/sim_state_persistent.json", "w") as f:
                json.dump(data, f, indent=4)
        except Exception:
            pass

    def load_from_disk(self):
        try:
            path = "data/sim_state_persistent.json"
            if not os.path.exists(path):
                return
            with open(path, "r") as f:
                data = json.load(f)
            if "config" in data:
                self.config.update(data["config"])
            if "trade_history" in data:
                self.trade_history = data["trade_history"]
            if "engines" in data:
                for k, eng_data in data["engines"].items():
                    if k in self.engines:
                        eng = self.engines[k]
                        eng.wallet_balance = eng_data.get("wallet_balance", eng.wallet_balance)
                        eng.capital_history = eng_data.get("capital_history", eng.capital_history)
                        eng.round_id = eng_data.get("round_id", eng.round_id)
                        eng.position_mode = eng_data.get("position_mode", eng.position_mode)
                        eng.fixed_size = eng_data.get("fixed_size", eng.fixed_size)
                        eng.sniper_prob_threshold = eng_data.get("sniper_prob_threshold", eng.sniper_prob_threshold)
                        eng.sniper_ask_cap = eng_data.get("sniper_ask_cap", eng.sniper_ask_cap)
                        eng.min_entry_ask = eng_data.get("min_entry_ask", eng.min_entry_ask)
                        eng.min_model_probability = eng_data.get("min_model_probability", eng.min_model_probability)
                        eng.tp_price = eng_data.get("tp_price", eng.tp_price)
                        eng.sl_price = eng_data.get("sl_price", eng.sl_price)
                        eng.tp_pct = eng_data.get("tp_pct", eng.tp_pct)
                        eng.sl_pct = eng_data.get("sl_pct", eng.sl_pct)
                        eng.volatility_guard_enabled = eng_data.get("volatility_guard_enabled", eng.volatility_guard_enabled)
                        eng.volatility_lookback_seconds = eng_data.get("volatility_lookback_seconds", eng.volatility_lookback_seconds)
                        eng.max_volatility_move_pct = eng_data.get("max_volatility_move_pct", eng.max_volatility_move_pct)
                        eng.max_volatility_tick_pct = eng_data.get("max_volatility_tick_pct", eng.max_volatility_tick_pct)
                        eng.volatility_cooldown_seconds = eng_data.get("volatility_cooldown_seconds", eng.volatility_cooldown_seconds)
                        eng.volatility_pause_until = eng_data.get("volatility_pause_until", 0.0)
                        eng.holdings = eng_data.get("holdings", eng.holdings)
                        eng.buy_price = eng_data.get("buy_price", eng.buy_price)
                        eng.position_type = eng_data.get("position_type", eng.position_type)
                        eng.pending_orders = eng_data.get("pending_orders", eng.pending_orders)
            if repair_legacy_local_estimate_trades(self):
                self.save_to_disk()
            if clear_non_polymarket_page_strikes(self):
                self.save_to_disk()
        except Exception:
            pass


def trim_csv_file(csv_path, max_lines=35000, keep_lines=30000):
    """
    Trims the CSV log file to keep only the last keep_lines to prevent 
    unbounded disk growth and keep backtest grid optimization extremely fast.
    """
    try:
        if not os.path.exists(csv_path):
            return
        with open(csv_path, "r") as f:
            lines = f.readlines()
        if len(lines) > max_lines:
            header = lines[0]
            tail = lines[-keep_lines:]
            with open(csv_path, "w") as f:
                f.write(header)
                f.writelines(tail)
    except Exception:
        pass

def get_algo_tick_log_path(mkt_key):
    return "data/tick_log_5m_algo.csv" if mkt_key == "5m" else "data/tick_log_15m_algo.csv"

def count_csv_data_rows(csv_path):
    try:
        if not os.path.exists(csv_path):
            return 0
        with open(csv_path, "r", newline="") as f:
            return max(0, sum(1 for _ in f) - 1)
    except Exception:
        return 0

def build_optimizer_tail_csv(csv_path, mkt_key, max_data_rows=OPTIMIZER_MAX_ROWS):
    """
    Builds a lightweight tail-only CSV snapshot for optimizer speed.
    Returns (path_to_use, kept_rows).
    """
    try:
        if max_data_rows <= 0:
            return csv_path, 0
        if not os.path.exists(csv_path):
            return csv_path, 0

        with open(csv_path, "r", newline="", encoding="utf-8") as f:
            header = f.readline()
            if not header:
                return csv_path, 0
            tail_lines = deque(f, maxlen=max_data_rows)

        kept_rows = len(tail_lines)
        if kept_rows <= 0:
            return csv_path, 0

        tail_path = csv_path.replace(".csv", f".opt_tail_{mkt_key}.csv")
        with open(tail_path, "w", newline="", encoding="utf-8") as f:
            f.write(header)
            f.writelines(tail_lines)
        return tail_path, kept_rows
    except Exception:
        return csv_path, 0

def append_tick_log_row(csv_path, row):
    try:
        os.makedirs(os.path.dirname(csv_path) or ".", exist_ok=True)
        needs_header = True
        if os.path.exists(csv_path) and os.path.getsize(csv_path) > 0:
            with open(csv_path, "r", newline="") as f:
                first_line = f.readline().strip()
            expected_header = ",".join(TICK_LOG_FIELDS)
            if first_line == expected_header:
                needs_header = False
            else:
                legacy_path = csv_path.replace(".csv", f".legacy_{int(time.time())}.csv")
                os.replace(csv_path, legacy_path)

        with open(csv_path, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=TICK_LOG_FIELDS, extrasaction="ignore")
            if needs_header:
                writer.writeheader()
            writer.writerow({field: row.get(field, "") for field in TICK_LOG_FIELDS})
    except Exception:
        pass


sim_state = LiveSimulationState()
sim_state.load_from_disk()
live_trader = PolymarketLiveTrader()
optimization_locks = {
    "5m": threading.Lock(),
    "15m": threading.Lock(),
}

def submit_live_order_for_paper_fill(mkt_key, eng, contract_type, fill, validation, paper_trade):
    cfg = live_trader.get_config()
    if not cfg.enabled or mkt_key not in cfg.allowed_markets:
        return

    requested_live_amount = max(
        0.0,
        eng.fixed_size if eng.position_mode == "fixed" else fill.get("notional", 0.0),
    )

    def worker():
        result = live_trader.submit_buy(
            mkt_key=mkt_key,
            eng=eng,
            contract_type=contract_type,
            limit_price=fill.get("limit_price", fill.get("avg_price", 0.0)),
            amount_usdc=requested_live_amount,
            validation=validation,
            paper_trade={
                "round_id": paper_trade.get("round_id"),
                "status": paper_trade.get("status"),
                "price": paper_trade.get("price"),
                "size": paper_trade.get("size"),
                "contracts": paper_trade.get("contracts"),
                "limit_price": paper_trade.get("limit_price"),
                "fill_pct": paper_trade.get("fill_pct"),
                "position_mode": eng.position_mode,
                "fixed_size": eng.fixed_size,
                "requested_live_amount": requested_live_amount,
                "tp_price": eng.tp_price,
                "sl_price": eng.sl_price,
                "tp_pct": eng.tp_pct,
                "sl_pct": eng.sl_pct,
            },
        )
        order = result.get("order") or {}
        if result.get("ok"):
            sim_state.add_log(
                f"[LIVE] [{eng.label}] Real BUY {contract_type.upper()} submitted: "
                f"${order.get('amount_usdc', 0.0):.2f} ({eng.position_mode}) @ <= ${order.get('limit_price', 0.0):.2f}, "
                f"order {str(order.get('order_id') or '-')[:12]}.",
                mkt_key,
            )
        else:
            sim_state.add_log(
                f"[LIVE] [{eng.label}] Real BUY {contract_type.upper()} not placed: "
                f"{result.get('reason') or order.get('error') or order.get('status') or 'unknown error'}.",
                mkt_key,
            )

    threading.Thread(target=worker, daemon=True).start()


def submit_live_exit_for_paper_fill(mkt_key, eng, contract_type, fill, exit_reason, paper_trade):
    cfg = live_trader.get_config()
    if not cfg.enabled or mkt_key not in cfg.allowed_markets:
        return

    def worker():
        result = live_trader.submit_sell(
            mkt_key=mkt_key,
            eng=eng,
            contract_type=contract_type,
            limit_price=fill.get("avg_price", fill.get("limit_price", 0.0)),
            contracts=fill.get("contracts", 0.0),
            exit_reason=exit_reason,
            paper_trade={
                "round_id": paper_trade.get("round_id"),
                "status": paper_trade.get("status"),
                "entry_price": paper_trade.get("price"),
                "entry_contracts": paper_trade.get("original_contracts") or paper_trade.get("contracts"),
                "remaining_contracts": paper_trade.get("contracts"),
                "exit_price": paper_trade.get("exit_price"),
                "exit_fee": paper_trade.get("exit_fee"),
                "fill_pct": paper_trade.get("fill_pct"),
                "tp_price": eng.tp_price,
                "sl_price": eng.sl_price,
                "tp_pct": eng.tp_pct,
                "sl_pct": eng.sl_pct,
            },
        )
        order = result.get("order") or {}
        if result.get("ok"):
            sim_state.add_log(
                f"[LIVE] [{eng.label}] Real {exit_reason} SELL {contract_type.upper()} submitted: "
                f"{order.get('contracts', 0.0):.4f} shares @ >= ${order.get('limit_price', 0.0):.2f}, "
                f"order {str(order.get('order_id') or '-')[:12]}.",
                mkt_key,
            )
        else:
            sim_state.add_log(
                f"[LIVE] [{eng.label}] Real {exit_reason} SELL {contract_type.upper()} not placed: "
                f"{result.get('reason') or order.get('error') or order.get('status') or 'unknown error'}.",
                mkt_key,
            )

    threading.Thread(target=worker, daemon=True).start()

# ==============================================================================
#             REAL-WORLD POLYMARKET CLOB API POLLING (DYNAMIC PARALLEL)
# ==============================================================================
def poll_polymarket_contracts():
    """
    Constructs and polls active Polymarket CLOB Gamma API events in parallel
    for both the 5-Minute and the 15-Minute BTC Up/Down contracts.
    """
    utc_now = datetime.datetime.now(datetime.timezone.utc)
    
    # 1. Resolve 5-Minute Slug by the live contract window; do not pre-switch to the next event.
    minute_rounded_5m = (utc_now.minute // 5) * 5
    start_dt_5m = utc_now.replace(minute=minute_rounded_5m, second=0, microsecond=0)
    timestamp_5m = int(start_dt_5m.timestamp())
    slug_5m = f'btc-updown-5m-{timestamp_5m}'
    
    # 2. Resolve 15-Minute Slug by the live contract window; do not pre-switch to a future event.
    minute_rounded = (utc_now.minute // 15) * 15
    start_dt_15m = utc_now.replace(minute=minute_rounded, second=0, microsecond=0)
    timestamp_15m = int(start_dt_15m.timestamp())
    slug_15m = f'btc-updown-15m-{timestamp_15m}'
    
    # Query 5-Minute Event
    try:
        r5m = requests.get(f'https://gamma-api.polymarket.com/events?slug={slug_5m}', headers={'User-Agent': 'Mozilla/5.0'}, timeout=2.0)
        if r5m.status_code == 200 and r5m.json():
            ev = r5m.json()[0]
            mkt = ev['markets'][0]
            eng = sim_state.engines["5m"]
            previous_slug = eng.active_event_slug
            eng.active_event_resolved = True
            eng.active_event_title = ev.get('title')
            clob_tokens = parse_clob_token_ids(mkt.get('clobTokenIds'))
            update_engine_polymarket_links(eng, slug_5m, clob_tokens)
            apply_engine_market_metadata(eng, ev, mkt)
            if previous_slug != slug_5m or not engine_has_polymarket_page_strike(eng):
                set_engine_polymarket_start_price(eng, mkt, timestamp_5m)

            refresh_engine_orderbooks_from_market(eng, mkt, clob_tokens)
            
            record_polymarket_orderbook_snapshot(eng)

            end_str = ev.get('endDate')
            if end_str:
                end_dt = datetime.datetime.strptime(end_str, '%Y-%m-%dT%H:%M:%S.%fZ') if '.' in end_str else datetime.datetime.strptime(end_str, '%Y-%m-%dT%H:%M:%SZ')
                end_dt = end_dt.replace(tzinfo=datetime.timezone.utc)
                eng.remaining_seconds = max(0, int((end_dt - utc_now).total_seconds()))
    except Exception:
        sim_state.engines["5m"].active_event_resolved = False
        
    # Query 15-Minute Event
    try:
        r15m = requests.get(f'https://gamma-api.polymarket.com/events?slug={slug_15m}', headers={'User-Agent': 'Mozilla/5.0'}, timeout=2.0)
        if r15m.status_code == 200 and r15m.json():
            ev = r15m.json()[0]
            mkt = ev['markets'][0]
            eng = sim_state.engines["15m"]
            previous_slug = eng.active_event_slug
            eng.active_event_resolved = True
            eng.active_event_title = ev.get('title')
            clob_tokens = parse_clob_token_ids(mkt.get('clobTokenIds'))
            update_engine_polymarket_links(eng, slug_15m, clob_tokens)
            apply_engine_market_metadata(eng, ev, mkt)
            if previous_slug != slug_15m or not engine_has_polymarket_page_strike(eng):
                set_engine_polymarket_start_price(eng, mkt, timestamp_15m)

            refresh_engine_orderbooks_from_market(eng, mkt, clob_tokens)
            
            record_polymarket_orderbook_snapshot(eng)

            end_str = ev.get('endDate')
            if end_str:
                end_dt = datetime.datetime.strptime(end_str, '%Y-%m-%dT%H:%M:%S.%fZ') if '.' in end_str else datetime.datetime.strptime(end_str, '%Y-%m-%dT%H:%M:%SZ')
                end_dt = end_dt.replace(tzinfo=datetime.timezone.utc)
                eng.remaining_seconds = max(0, int((end_dt - utc_now).total_seconds()))
    except Exception:
        sim_state.engines["15m"].active_event_resolved = False


# ==============================================================================
#                 LOCAL ASYNC TIMER COUNTDOWN LOOP
# ==============================================================================
def local_countdown_loop():
    """
    Ticks down remaining seconds locally in memory every 1.0 seconds.
    This guarantees countdown timer transitions on the frontend will NEVER freeze
    even if network calls or RPC queries experience high latency or rate-limiting.
    """
    while True:
        for eng in sim_state.engines.values():
            if eng.remaining_seconds > 0:
                eng.remaining_seconds -= 1
        time.sleep(1.0)


def settle_engine_round(eng, mkt_key, slug=None):
    """Settles paper trades only after Polymarket marks the market closed."""
    settlement_slug = slug or eng.active_event_slug
    winner, settlement_source, _ = fetch_polymarket_official_winner(settlement_slug)

    matching_trades = [
        t for t in sim_state.trade_history
        if t.get("market") == eng.label and t.get("slug") == settlement_slug and is_unsettled_trade_status(t.get("status"))
    ]

    if winner is None:
        newly_pending = 0
        for t in matching_trades:
            if is_open_trade_status(t.get("status")):
                t["status"] = "PENDING_SETTLEMENT"
                t["settlement_source"] = settlement_source
                t["settlement_slug"] = settlement_slug
                newly_pending += 1
        if newly_pending:
            sim_state.add_log(
                f"⏳ [{eng.label}] Settlement pending for {settlement_slug}: waiting for Polymarket closed=true ({settlement_source}).",
                mkt_key
            )
            sim_state.save_to_disk()
        return False

    settled_count = 0
    total_payout = 0.0
    total_pnl = 0.0
    for t in matching_trades:
        won = (t.get("type") == winner.upper())
        existing_pnl = safe_float(t.get("pnl"), 0.0)
        remaining_cost = safe_float(t.get("size"), 0.0)
        remaining_contracts = safe_float(t.get("contracts"), 0.0)
        payout = remaining_contracts * 1.0 if won else 0.0
        if won:
            t["status"] = "WON"
            t["pnl"] = existing_pnl + payout - remaining_cost
        else:
            t["status"] = "LOST"
            t["pnl"] = existing_pnl - remaining_cost
        total_payout += payout
        total_pnl += safe_float(t.get("pnl"), 0.0)
        t["settlement_source"] = settlement_source
        t["settlement_slug"] = settlement_slug
        t["contracts"] = 0.0
        t["size"] = 0.0
        settled_count += 1

    if total_payout > 0:
        eng.wallet_balance += total_payout
    if settled_count:
        eng.capital_history.append(eng.wallet_balance)
        sim_state.add_log(
            f"🏁 [{eng.label}] Official Polymarket settlement for {settlement_slug}: {winner.upper()} wins, "
            f"settled {settled_count} trade(s), payout ${total_payout:.2f}U, pnl ${total_pnl:.2f}U.",
            mkt_key
        )
    else:
        sim_state.add_log(f"💤 [{eng.label}] Official settlement available for {settlement_slug}: {winner.upper()} wins, no open paper trade.", mkt_key)

    sim_state.save_to_disk()
    return True


# ==============================================================================
#                       SIMULATOR BACKGROUND THREAD LOOP
# ==============================================================================
def run_live_simulation_loop():
    sim_state.add_log("🚀 Parallel paper-trading background engine started.")
    sim_state.add_log("🔗 5M/15M Chainlink BTC/USD pricing feed configured.")
    
    last_5m_slug = None
    last_15m_slug = None
    
    # Start the local non-blocking countdown ticker thread
    cd_thread = threading.Thread(target=local_countdown_loop, daemon=True)
    cd_thread.start()
    
    # Start the hourly auto-optimizer scheduler thread
    opt_thread = threading.Thread(target=auto_optimize_scheduler_loop, daemon=True)
    opt_thread.start()
    
    last_5m_slug = None
    last_15m_slug = None
    
    while True:
        # 1. Update Market Contract Prices & Expiration Timers (Sensible 3s poll rate to avoid rate limits)
        poll_polymarket_contracts()
        
        # 2. Fetch Chainlink BTC/USD once and share it across 5M and 15M engines.
        chainlink_quote = get_chainlink_btc_quote()
        eng_5m = sim_state.engines["5m"]
        eng_15m = sim_state.engines["15m"]
        apply_chainlink_quote_to_engine(eng_5m, chainlink_quote)
        apply_chainlink_quote_to_engine(eng_15m, chainlink_quote)
            
        # 3. Process Each Engine Separately (Completely Decoupled)
        for mkt_key in ["5m", "15m"]:
            eng = sim_state.engines[mkt_key]
            
            if not eng.active_event_resolved:
                continue
                
            current_sec = max(0, min(eng.duration_seconds, eng.duration_seconds - eng.remaining_seconds))
            
            # Check for round/contract roll-overs
            if mkt_key == "5m" and last_5m_slug != eng.active_event_slug:
                if last_5m_slug is not None:
                    settle_engine_round(eng, mkt_key, last_5m_slug)
                    reset_engine_position(eng)
                    eng.round_id += 1
                
                last_5m_slug = eng.active_event_slug
                sim_state.add_log(f"🏁 [5-Minute] Tracked New Event: {eng.active_event_title}", mkt_key)
                if engine_has_polymarket_page_strike(eng):
                    sim_state.add_log(f"🔑 [5-Minute] Strike Price (S0) = ${eng.start_btc_price:,.2f}", mkt_key)
                else:
                    sim_state.add_log(f"🔑 [5-Minute] Waiting for Polymarket page JSON Strike.", mkt_key)
                
            elif mkt_key == "15m" and last_15m_slug != eng.active_event_slug:
                if last_15m_slug is not None:
                    settle_engine_round(eng, mkt_key, last_15m_slug)
                    reset_engine_position(eng)
                    eng.round_id += 1
                
                last_15m_slug = eng.active_event_slug
                sim_state.add_log(f"🏁 [15-Minute] Tracked New Event: {eng.active_event_title}", mkt_key)
                if engine_has_polymarket_page_strike(eng):
                    sim_state.add_log(f"🔑 [15-Minute] Strike Price (S0) = ${eng.start_btc_price:,.2f}", mkt_key)
                else:
                    sim_state.add_log(f"🔑 [15-Minute] Waiting for Polymarket page JSON Strike.", mkt_key)
                
            if not engine_price_ready(eng) and eng.pending_orders:
                eng.pending_orders.clear()
                sim_state.add_log(f"⚠️ [{eng.label}] Pending orders cleared: Chainlink BTC/USD price unavailable.", mkt_key)

            pending_settlement_slugs = sorted({
                t.get("slug") for t in sim_state.trade_history
                if t.get("market") == eng.label and t.get("status") == "PENDING_SETTLEMENT" and t.get("slug")
            })
            for pending_slug in pending_settlement_slugs:
                settle_engine_round(eng, mkt_key, pending_slug)

            # Process order execution queue (Polygon network delay)
            active_orders = []
            remaining_pending = []
            for o in eng.pending_orders:
                if current_sec >= o[0]:
                    active_orders.append(o)
                else:
                    remaining_pending.append(o)
            eng.pending_orders = remaining_pending
            
            for exec_time, side, contract_type, target_price, size in active_orders:
                validation = validate_pending_buy_signal(
                    eng,
                    contract_type,
                    sim_state.config["daily_volatility"],
                )
                if not validation.get("ok"):
                    sim_state.add_log(
                        f"[{eng.label}] Pending {contract_type.upper()} buy canceled before fill: "
                        f"{validation.get('reason')} (queued limit ${target_price:.2f}).",
                        mkt_key,
                    )
                    sim_state.save_to_disk()
                    continue

                fill = simulate_clob_buy_fill(eng, contract_type, target_price, size)
                if not fill.get("ok"):
                    sim_state.add_log(f"❌ [{eng.label}] CLOB paper order rejected: {fill.get('reason')} (target ${target_price:.2f})", mkt_key)
                    continue

                total_cost = fill["notional"] + fill["fee"]
                if total_cost > eng.wallet_balance + 1e-9:
                    sim_state.add_log(f"⚠️ [{eng.label}] Order FAILED: Insufficient balance for CLOB fill.", mkt_key)
                    continue

                eng.wallet_balance -= total_cost
                eng.holdings[contract_type] += fill["contracts"]
                eng.position_type = contract_type
                eng.buy_price = fill["avg_price"]
                
                trade_status = "FILLED" if fill["fill_pct"] >= 0.995 else "PARTIAL_FILLED"
                trade = {
                    "round_id": eng.round_id,
                    "second": int(current_sec),
                    "type": contract_type.upper(),
                    "market": eng.label,
                    "price": fill["avg_price"],
                    "size": fill["notional"],
                    "original_size": fill["notional"],
                    "requested_size": size,
                    "fee": fill["fee"],
                    "contracts": fill["contracts"],
                    "original_contracts": fill["contracts"],
                    "status": trade_status,
                    "pnl": 0.0,
                    "time_str": format_ui_time(datetime.datetime.now(datetime.timezone.utc)),
                    "slug": eng.active_event_slug,
                    "execution": "POLYMARKET_CLOB_DEPTH",
                    "levels_used": fill["levels_used"],
                    "fill_pct": fill["fill_pct"],
                    "limit_price": fill["limit_price"]
                }
                sim_state.trade_history.append(trade)
                sim_state.save_to_disk()
                sim_state.add_log(
                    f"✅ [{eng.label}] CLOB PAPER {trade_status}: Bought {contract_type.upper()} "
                    f"VWAP ${fill['avg_price']:.3f}, shares {fill['contracts']:.2f}, "
                    f"notional ${fill['notional']:.2f}U, depth levels {fill['levels_used']}, "
                    f"fill {fill['fill_pct']:.0%}",
                    mkt_key
                )
                submit_live_order_for_paper_fill(mkt_key, eng, contract_type, fill, validation, trade)
                        
            # Dynamic Take-Profit / Stop-Loss Exit Checks
            if eng.position_type is not None:
                pos_type = eng.position_type
                current_bid = eng.up_bid if pos_type == "up" else eng.down_bid
                
                # Check for TP
                is_tp = False
                is_sl = False
                exit_reason = ""
                
                if eng.tp_price > 0.0 and current_bid >= eng.tp_price:
                    is_tp = True
                    exit_reason = "TAKE_PROFIT"
                elif eng.sl_price > 0.0 and current_bid <= eng.sl_price:
                    is_sl = True
                    exit_reason = "STOP_LOSS"
                elif eng.tp_pct > 0.0 and current_bid >= eng.buy_price * (1.0 + eng.tp_pct):
                    is_tp = True
                    exit_reason = "TAKE_PROFIT"
                elif eng.sl_pct > 0.0 and current_bid <= eng.buy_price * (1.0 - eng.sl_pct):
                    is_sl = True
                    exit_reason = "STOP_LOSS"
                
                if (is_tp or is_sl) and current_bid > 0:
                    contracts = eng.holdings[pos_type]
                    fill = simulate_clob_sell_fill(eng, pos_type, contracts)
                    if not fill.get("ok"):
                        sim_state.add_log(f"⚠️ [{eng.label}] {exit_reason} skipped: {fill.get('reason')}", mkt_key)
                    else:
                        payout_net = fill["notional"] - fill["fee"]
                        eng.wallet_balance += payout_net
                        eng.capital_history.append(eng.wallet_balance)

                        remaining_contracts = max(0.0, contracts - fill["contracts"])
                        eng.holdings[pos_type] = remaining_contracts
                        if remaining_contracts <= 1e-6:
                            eng.holdings = {"up": 0.0, "down": 0.0}
                            eng.position_type = None

                        sell_left = fill["contracts"]
                        realized_pnl = 0.0
                        for t in sim_state.trade_history:
                            if t["market"] != eng.label or t["round_id"] != eng.round_id:
                                continue
                            if not is_open_trade_status(t.get("status")):
                                continue
                            available = safe_float(t.get("contracts"), 0.0)
                            if available <= 0 or sell_left <= 0:
                                continue
                            sold = min(available, sell_left)
                            fee_part = fill["fee"] * (sold / fill["contracts"])
                            pnl_part = sold * fill["avg_price"] - fee_part - sold * safe_float(t.get("price"), eng.buy_price)
                            realized_pnl += pnl_part
                            t["pnl"] = safe_float(t.get("pnl"), 0.0) + pnl_part
                            t["contracts"] = max(0.0, available - sold)
                            t["size"] = max(0.0, t["contracts"] * safe_float(t.get("price"), eng.buy_price))
                            t["exit_price"] = fill["avg_price"]
                            t["exit_fee"] = safe_float(t.get("exit_fee"), 0.0) + fee_part
                            t["exit_levels_used"] = fill["levels_used"]
                            if t["contracts"] <= 1e-6:
                                t["contracts"] = 0.0
                                t["size"] = 0.0
                                t["status"] = f"{exit_reason}_CLOSED"
                            else:
                                t["status"] = f"{exit_reason}_PARTIAL"
                            sell_left -= sold

                        sim_state.add_log(
                            f"⚡ [{eng.label}] {exit_reason} CLOB exit: Sold {pos_type.upper()} "
                            f"VWAP ${fill['avg_price']:.3f}, shares {fill['contracts']:.2f}/{contracts:.2f}, "
                            f"levels {fill['levels_used']}, Net PnL ${realized_pnl:.2f}U",
                            mkt_key
                        )
                        sim_state.save_to_disk()
                        submit_live_exit_for_paper_fill(
                            mkt_key,
                            eng,
                            pos_type,
                            fill,
                            exit_reason,
                            {
                                "round_id": eng.round_id,
                                "status": f"{exit_reason}_CLOSED" if remaining_contracts <= 1e-6 else f"{exit_reason}_PARTIAL",
                                "price": eng.buy_price,
                                "original_contracts": contracts,
                                "contracts": remaining_contracts,
                                "exit_price": fill["avg_price"],
                                "exit_fee": fill["fee"],
                                "fill_pct": fill.get("fill_pct", 0.0),
                            },
                        )

            # Tail Sniper evaluation rules (Triggers in final 25% of contract duration)
            # Note: 5M closes trading 60s before endDate, 15M closes trading 300s (5m) before endDate.
            trading_remaining = eng.remaining_seconds - 60 if mkt_key == "5m" else eng.remaining_seconds - 300
            trigger_window = 75 if mkt_key == "5m" else 225
            
            if not engine_price_ready(eng):
                if eng.pending_orders:
                    eng.pending_orders.clear()
                    sim_state.add_log(f"⚠️ [{eng.label}] Pending orders cleared: Chainlink BTC/USD price unavailable.", mkt_key)
            elif (
                trading_remaining <= trigger_window
                and trading_remaining > 5
                and eng.position_type is None
                and len(eng.pending_orders) == 0
            ):
                prediction = build_algorithmic_prediction(eng, sim_state.config["daily_volatility"])
                p_up_model = prediction["up_probability"] if prediction.get("ready") else get_theoretical_prob(
                    eng.start_btc_price,
                    eng.current_btc_price,
                    eng.remaining_seconds,
                    sim_state.config["daily_volatility"] / math.sqrt(86400)
                )
                p_down_model = 1.0 - p_up_model
                
                # Expected Value Edge Strategy using Chainlink trend + Polymarket CLOB odds.
                edge_up = p_up_model - eng.up_ask
                edge_down = p_down_model - eng.down_ask
                up_entry_allowed = paper_entry_guard(eng, "up", p_up_model, eng.up_ask)
                down_entry_allowed = paper_entry_guard(eng, "down", p_down_model, eng.down_ask)
                
                # Up Trigger
                if up_entry_allowed and edge_up >= eng.sniper_prob_threshold and eng.up_ask <= eng.sniper_ask_cap:
                    size = eng.fixed_size if eng.position_mode == "fixed" else eng.wallet_balance * 0.20
                    if size >= 1.0:
                        eng.pending_orders.append((
                            current_sec + sim_state.config["execution_delay"],
                            "buy", "up", eng.up_ask, size
                        ))
                        sim_state.add_log(f"🎯 [{eng.label}] ALGO SNIPER: Buy UP (Algo: {p_up_model:.1%}, Price: ${eng.up_ask:.2f}, Edge: {edge_up:.1%}, Signal: {prediction.get('reason', '-')}). Queued.", mkt_key)
                        
                # Down Trigger
                elif down_entry_allowed and edge_down >= eng.sniper_prob_threshold and eng.down_ask <= eng.sniper_ask_cap:
                    size = eng.fixed_size if eng.position_mode == "fixed" else eng.wallet_balance * 0.20
                    if size >= 1.0:
                        eng.pending_orders.append((
                            current_sec + sim_state.config["execution_delay"],
                            "buy", "down", eng.down_ask, size
                        ))
                        sim_state.add_log(f"🎯 [{eng.label}] ALGO SNIPER: Buy DOWN (Algo: {p_down_model:.1%}, Price: ${eng.down_ask:.2f}, Edge: {edge_down:.1%}, Signal: {prediction.get('reason', '-')}). Queued.", mkt_key)

            # Append tick logs to separate CSV files
            try:
                if engine_price_ready(eng):
                    csv_path = get_algo_tick_log_path(mkt_key)
                    prediction = build_algorithmic_prediction(eng, sim_state.config["daily_volatility"])
                    p_up_theo = prediction.get(
                        "theoretical_up_probability",
                        get_theoretical_prob(
                            eng.start_btc_price,
                            eng.current_btc_price,
                            eng.remaining_seconds,
                            sim_state.config["daily_volatility"] / math.sqrt(86400),
                        ),
                    )
                    p_down_theo = 1.0 - p_up_theo
                    append_tick_log_row(csv_path, {
                        "timestamp": time.time(),
                        "market": mkt_key,
                        "slug": eng.active_event_slug,
                        "round_id": eng.round_id,
                        "second": current_sec,
                        "remaining": eng.remaining_seconds,
                        "strike_price": eng.start_btc_price,
                        "btc_price": eng.current_btc_price,
                        "up_model": prediction.get("up_probability", p_up_theo),
                        "down_model": prediction.get("down_probability", p_down_theo),
                        "up_theo": p_up_theo,
                        "down_theo": p_down_theo,
                        "market_up": prediction.get("market_up_probability", ""),
                        "trend_label": prediction.get("trend_label", ""),
                        "trend_change_usd": prediction.get("trend_change_usd", ""),
                        "projected_drift_usd": prediction.get("projected_drift_usd", ""),
                        "prediction_side": prediction.get("predicted_side", ""),
                        "confidence": prediction.get("confidence", ""),
                        "up_bid": eng.up_bid,
                        "up_ask": eng.up_ask,
                        "down_bid": eng.down_bid,
                        "down_ask": eng.down_ask,
                        "edge_up": prediction.get("edge_up", prediction.get("up_probability", p_up_theo) - eng.up_ask),
                        "edge_down": prediction.get("edge_down", prediction.get("down_probability", p_down_theo) - eng.down_ask),
                    })
                    
                    # Trim CSV to prevent unbounded growth (keeps last 30,000 lines, ~25 hours of history)
                    trim_csv_file(csv_path)
            except Exception:
                pass

            # Expiry / Settle checks
            if eng.remaining_seconds <= 0:
                if settle_engine_round(eng, mkt_key, eng.active_event_slug):
                    eng.round_id += 1
                    eng.remaining_seconds = eng.duration_seconds
                reset_engine_position(eng)

        time.sleep(3.0) # Highly resilient 3.0s interval prevents API rate-limiting completely


def auto_optimize_worker(mkt_key):
    """Optimizes a single engine separately using grid search on its own log file."""
    try:
        from polymarket_bot.backtester import PolymarketBacktester
    except Exception as exc:
        sim_state.optimization_reports[mkt_key]["status"] = "Optimizer dependency missing"
        sim_state.optimization_reports[mkt_key]["last_optimized_time"] = format_ui_time(datetime.datetime.now(datetime.timezone.utc))
        sim_state.add_log(
            f"❌ [Auto-Optimizer] {sim_state.engines[mkt_key].label} unavailable: {exc}",
            mkt_key,
        )
        return

    lock = optimization_locks[mkt_key]
    if not lock.acquire(blocking=False):
        sim_state.optimization_reports[mkt_key]["status"] = "Backtesting already running"
        return

    sim_state.optimization_reports[mkt_key]["status"] = "Backtesting..."
    try:
        csv_path = get_algo_tick_log_path(mkt_key)
        min_rows = 120 if mkt_key == "5m" else 180
        row_count = count_csv_data_rows(csv_path)
        if row_count < min_rows:
            sim_state.optimization_reports[mkt_key]["status"] = f"Need more ALGO ticks ({row_count}/{min_rows})"
            sim_state.optimization_reports[mkt_key]["last_optimized_time"] = format_ui_time(datetime.datetime.now(datetime.timezone.utc))
            sim_state.add_log(
                f"⚠️ [Auto-Optimizer] {sim_state.engines[mkt_key].label} skipped: need more ALGO tick log rows ({row_count}/{min_rows}).",
                mkt_key,
            )
            return

        data_path_for_opt, used_rows = build_optimizer_tail_csv(csv_path, mkt_key, max_data_rows=OPTIMIZER_MAX_ROWS)
        if used_rows > 0 and row_count > used_rows:
            sim_state.optimization_reports[mkt_key]["status"] = f"Backtesting... ({used_rows}/{row_count} rows)"

        duration_seconds = 300 if mkt_key == "5m" else 900
        backtester = PolymarketBacktester(data_path=data_path_for_opt, market_key=mkt_key, duration_seconds=duration_seconds)
        eng = sim_state.engines[mkt_key]
        base_config = {
            "execution_delay": sim_state.config.get("execution_delay", 2),
            "tp_price": eng.tp_price,
            "sl_price": eng.sl_price,
            "tp_pct": eng.tp_pct,
            "sl_pct": eng.sl_pct,
            "position_mode": eng.position_mode,
            "fixed_size": eng.fixed_size,
            "volatility_guard_enabled": eng.volatility_guard_enabled,
            "volatility_lookback_seconds": eng.volatility_lookback_seconds,
            "max_volatility_move_pct": eng.max_volatility_move_pct,
            "max_volatility_tick_pct": eng.max_volatility_tick_pct,
            "volatility_cooldown_seconds": eng.volatility_cooldown_seconds,
        }
        best_params, best_metrics = backtester.optimize_strategy(strategy="algo_sniper", base_config=base_config)
        
        sim_state.optimization_reports[mkt_key] = {
            "last_optimized_time": format_ui_time(datetime.datetime.now(datetime.timezone.utc)),
            "best_prob_threshold": best_params.get("sniper_prob_threshold", 0.015),
            "best_ask_cap": best_params.get("sniper_ask_cap", 0.95),
            "best_min_entry_ask": best_params.get("min_entry_ask", PAPER_MIN_ENTRY_ASK),
            "best_min_model_probability": best_params.get("min_model_probability", PAPER_MIN_MODEL_PROBABILITY),
            "best_tp_price": best_params.get("tp_price", 0.0),
            "best_sl_price": best_params.get("sl_price", 0.0),
            "best_score": best_metrics.get("score", 0.0),
            "backtest_roi": best_metrics.get("roi", 0.0),
            "backtest_win_rate": best_metrics.get("win_rate", 0.0),
            "backtest_trades": best_metrics.get("total_trades", 0),
            "status": "ALGO Parameters Found"
        }
        
        # Define the minimum ROI threshold to apply parameters
        MIN_OPT_ROI_THRESHOLD = 5.0
        best_roi = best_metrics.get("roi", 0.0)
        
        # Apply parameters live (Hot-Reload) ONLY if the backtest ROI is good enough
        if best_roi >= MIN_OPT_ROI_THRESHOLD:
            sim_state.engines[mkt_key].sniper_prob_threshold = best_params.get("sniper_prob_threshold", sim_state.engines[mkt_key].sniper_prob_threshold)
            sim_state.engines[mkt_key].sniper_ask_cap = best_params.get("sniper_ask_cap", sim_state.engines[mkt_key].sniper_ask_cap)
            sim_state.engines[mkt_key].min_entry_ask = best_params.get("min_entry_ask", sim_state.engines[mkt_key].min_entry_ask)
            sim_state.engines[mkt_key].min_model_probability = best_params.get("min_model_probability", sim_state.engines[mkt_key].min_model_probability)
            sim_state.engines[mkt_key].tp_price = best_params.get("tp_price", sim_state.engines[mkt_key].tp_price)
            sim_state.engines[mkt_key].sl_price = best_params.get("sl_price", sim_state.engines[mkt_key].sl_price)
            sim_state.save_to_disk()
            
            sim_state.optimization_reports[mkt_key]["status"] = f"Applied (ROI: {best_roi:.1f}%)"
            sim_state.add_log(f"  [Auto-Optimizer] {sim_state.engines[mkt_key].label} ALGO backtest completed; best configs applied live (ROI: {best_roi:.2f}% >= {MIN_OPT_ROI_THRESHOLD}%).", mkt_key)
        else:
            sim_state.optimization_reports[mkt_key]["status"] = f"Skipped (ROI: {best_roi:.1f}% < {MIN_OPT_ROI_THRESHOLD}%)"
            sim_state.add_log(f"  [Auto-Optimizer] {sim_state.engines[mkt_key].label} ALGO backtest completed. Best ROI ({best_roi:.2f}%) below {MIN_OPT_ROI_THRESHOLD}% threshold. Parameters NOT applied.", mkt_key)
    except Exception as e:
        sim_state.optimization_reports[mkt_key]["last_optimized_time"] = format_ui_time(datetime.datetime.now(datetime.timezone.utc))
        sim_state.optimization_reports[mkt_key]["status"] = f"Error: {str(e)}"
    finally:
        if lock.locked():
            lock.release()


def auto_optimize_scheduler_loop():
    """
    Background scheduler that triggers parameter optimization at configurable interval.
    """
    # Wait 30 seconds on startup to let system settle and tick logs populate slightly before first auto-optimization
    time.sleep(30)
    while True:
        interval_sec = clamp(
            safe_float(sim_state.config.get("optimization_interval_seconds", 3600.0), 3600.0),
            60.0,
            86400.0,
        )
        interval_text = f"{int(interval_sec)}s"
        if interval_sec >= 3600 and interval_sec % 3600 == 0:
            interval_text = f"{int(interval_sec / 3600)}h"
        elif interval_sec >= 60 and interval_sec % 60 == 0:
            interval_text = f"{int(interval_sec / 60)}m"

        sim_state.add_log(f"🤖 [Auto-Optimizer] Scheduled optimization triggered (interval {interval_text}).", "5m")
        sim_state.add_log(f"🤖 [Auto-Optimizer] Scheduled optimization triggered (interval {interval_text}).", "15m")
        
        # Run optimization for both
        auto_optimize_worker("5m")
        auto_optimize_worker("15m")
        
        # Sleep by configured interval
        time.sleep(interval_sec)


def get_theoretical_prob(start_p: float, current_p: float, remaining: int, vol_sec: float) -> float:
    if start_p <= 1000 or current_p <= 1000:
        return 0.5
    if remaining <= 0:
        return 1.0 if current_p >= start_p else 0.0
    sigma_std = vol_sec * math.sqrt(remaining)
    # Expiration Volatility Floor (HFT Pinning Risk Protection):
    # Prevents probability from flipping violently between 0% and 100% on a $1 noise tick near expiration.
    # Forces a minimum standard deviation of 8 bps (~$50 BTC move) to stabilize the model.
    sigma_std = max(sigma_std, 0.0008)
    if sigma_std <= 0:
        return 1.0 if current_p >= start_p else 0.0
    d1 = math.log(current_p / start_p) / sigma_std
    return 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))

def get_market_implied_up_probability(eng):
    up_bid = clamp(safe_float(eng.up_bid, 0.0), 0.0, 1.0)
    up_ask = clamp(safe_float(eng.up_ask, 0.0), 0.0, 1.0)
    down_bid = clamp(safe_float(eng.down_bid, 0.0), 0.0, 1.0)
    down_ask = clamp(safe_float(eng.down_ask, 0.0), 0.0, 1.0)

    up_mid = (up_bid + up_ask) / 2.0 if up_bid > 0.0 and up_ask > 0.0 else 0.0
    down_mid = (down_bid + down_ask) / 2.0 if down_bid > 0.0 and down_ask > 0.0 else 0.0
    total_mid = up_mid + down_mid
    if total_mid <= 0.0:
        return {
            "ok": False,
            "up_probability": 0.5,
            "spread": 1.0,
            "confidence": 0.0,
        }

    spread = max(0.0, up_ask - up_bid) + max(0.0, down_ask - down_bid)
    freshness = 1.0 if orderbook_is_fresh(eng) else 0.35
    spread_confidence = clamp(1.0 - (spread / 0.18), 0.20, 1.0)
    return {
        "ok": True,
        "up_probability": clamp(up_mid / total_mid, 0.01, 0.99),
        "spread": spread,
        "confidence": clamp(spread_confidence * freshness, 0.0, 1.0),
    }

def get_chainlink_trend_signal(eng):
    prices = [safe_float(p, 0.0) for p in eng.btc_price_history if safe_float(p, 0.0) > 1000]
    if len(prices) < 3:
        return {
            "ok": False,
            "change_usd": 0.0,
            "short_change_usd": 0.0,
            "long_change_usd": 0.0,
            "velocity_usd_per_sec": 0.0,
            "projected_drift_usd": 0.0,
            "label": "FLAT",
        }

    last_price = prices[-1]
    short_index = max(0, len(prices) - 6)
    long_index = max(0, len(prices) - 20)
    short_change = last_price - prices[short_index]
    long_change = last_price - prices[long_index]
    short_span = max(PRICE_HISTORY_SAMPLE_SECONDS, (len(prices) - 1 - short_index) * PRICE_HISTORY_SAMPLE_SECONDS)
    long_span = max(PRICE_HISTORY_SAMPLE_SECONDS, (len(prices) - 1 - long_index) * PRICE_HISTORY_SAMPLE_SECONDS)
    short_velocity = short_change / short_span
    long_velocity = long_change / long_span
    velocity = (short_velocity * 0.65) + (long_velocity * 0.35)

    drift_seconds = clamp(safe_float(eng.remaining_seconds, 0), 0, PREDICTION_MAX_DRIFT_SECONDS)
    projected_drift = velocity * drift_seconds * 0.40
    noise_floor = max(12.0, last_price * 0.00025)
    strength = clamp(math.tanh(projected_drift / noise_floor), -1.0, 1.0)
    if strength > 0.18:
        label = "UPTREND"
    elif strength < -0.18:
        label = "DOWNTREND"
    else:
        label = "FLAT"

    return {
        "ok": True,
        "change_usd": long_change,
        "short_change_usd": short_change,
        "long_change_usd": long_change,
        "velocity_usd_per_sec": velocity,
        "projected_drift_usd": projected_drift,
        "strength": strength,
        "label": label,
    }

def build_algorithmic_prediction(eng, daily_volatility):
    if not engine_price_ready(eng):
        return {
            "ready": False,
            "reason": "Waiting for Chainlink BTC/USD and Polymarket page JSON Strike.",
            "predicted_side": "WAIT",
            "up_probability": 0.5,
            "down_probability": 0.5,
            "confidence": 0.0,
        }

    remaining = max(0, int(eng.remaining_seconds))
    vol_sec = max(0.0000001, safe_float(daily_volatility, 0.012) / math.sqrt(86400))
    theoretical_up = get_theoretical_prob(eng.start_btc_price, eng.current_btc_price, remaining, vol_sec)

    trend = get_chainlink_trend_signal(eng)
    trend_price = max(1.0, eng.current_btc_price + trend.get("projected_drift_usd", 0.0))
    trend_up = get_theoretical_prob(eng.start_btc_price, trend_price, remaining, vol_sec)

    market = get_market_implied_up_probability(eng)
    market_up = market["up_probability"] if market.get("ok") else 0.5
    market_confidence = market.get("confidence", 0.0)

    time_pressure = 1.0 - clamp(remaining / max(1.0, float(eng.duration_seconds)), 0.0, 1.0)
    theoretical_weight = 0.48 + (0.12 * time_pressure)
    trend_weight = 0.20 * (0.45 + (0.55 * clamp(remaining / 90.0, 0.0, 1.0))) if trend.get("ok") else 0.0
    market_weight = 0.32 * market_confidence
    weight_sum = theoretical_weight + trend_weight + market_weight

    if weight_sum <= 0:
        up_probability = theoretical_up
    else:
        up_probability = (
            theoretical_up * theoretical_weight
            + trend_up * trend_weight
            + market_up * market_weight
        ) / weight_sum
    up_probability = clamp(up_probability, 0.01, 0.99)
    down_probability = 1.0 - up_probability

    price_vs_strike = eng.current_btc_price - eng.start_btc_price
    price_vs_strike_pct = price_vs_strike / eng.start_btc_price if eng.start_btc_price > 0 else 0.0
    distance_score = clamp(abs(price_vs_strike_pct) / 0.0012, 0.0, 0.25)
    probability_score = abs(up_probability - 0.5) * 1.35
    trend_score = abs(trend.get("strength", 0.0)) * 0.12 if trend.get("ok") else 0.0
    confidence = clamp(0.28 + probability_score + distance_score + trend_score + (market_confidence * 0.12), 0.0, 0.99)

    if abs(up_probability - 0.5) < 0.025 or confidence < 0.45:
        predicted_side = "NEUTRAL"
    else:
        predicted_side = "UP" if up_probability > 0.5 else "DOWN"

    edge_up = up_probability - clamp(safe_float(eng.up_ask, 0.0), 0.0, 1.0)
    edge_down = down_probability - clamp(safe_float(eng.down_ask, 0.0), 0.0, 1.0)
    reason = (
        f"theory {theoretical_up:.1%}, market {market_up:.1%}, "
        f"trend {trend.get('label', 'FLAT')} {trend.get('projected_drift_usd', 0.0):+.2f} USD"
    )
    volatility_guard = assess_volatility_guard(eng, update_pause=False)
    if volatility_guard.get("blocked"):
        predicted_side = "PAUSED_HIGH_VOL"
        reason = f"{reason}; volatility guard {volatility_guard.get('reason')}"

    return {
        "ready": True,
        "predicted_side": predicted_side,
        "up_probability": up_probability,
        "down_probability": down_probability,
        "confidence": confidence,
        "theoretical_up_probability": theoretical_up,
        "trend_up_probability": trend_up,
        "market_up_probability": market_up,
        "market_confidence": market_confidence,
        "market_spread": market.get("spread", 0.0),
        "volatility_guard": volatility_guard,
        "trend_label": trend.get("label", "FLAT"),
        "trend_change_usd": trend.get("change_usd", 0.0),
        "trend_short_change_usd": trend.get("short_change_usd", 0.0),
        "projected_drift_usd": trend.get("projected_drift_usd", 0.0),
        "price_vs_strike_usd": price_vs_strike,
        "price_vs_strike_pct": price_vs_strike_pct,
        "edge_up": edge_up,
        "edge_down": edge_down,
        "remaining_seconds": remaining,
        "weights": {
            "theoretical": theoretical_weight / weight_sum if weight_sum > 0 else 1.0,
            "trend": trend_weight / weight_sum if weight_sum > 0 else 0.0,
            "market": market_weight / weight_sum if weight_sum > 0 else 0.0,
        },
        "reason": reason,
    }

# ==============================================================================
#                      SECURITY & LOGIN AUTHORIZATION
# ==============================================================================
LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>小C 赛博智能狙击舱 - 登录授权</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        @keyframes shake {
            0%, 100% { transform: translateX(0); }
            25% { transform: translateX(-5px); }
            75% { transform: translateX(5px); }
        }
        .animate-shake {
            animation: shake 0.2s ease-in-out 0s 2;
        }
    </style>
</head>
<body class="bg-gray-950 text-gray-100 flex items-center justify-center min-h-screen font-sans">
    <div class="bg-gray-900 p-8 rounded-2xl border border-purple-900/60 shadow-2xl w-full max-w-sm space-y-6">
        <div class="text-center space-y-2">
            <div class="text-5xl">🦉</div>
            <h1 class="text-xl font-black bg-clip-text text-transparent bg-gradient-to-r from-purple-400 to-pink-400">小C 赛博智能狙击舱</h1>
            <p class="text-xs text-gray-500 font-mono">Polymarket BTC Quantitative Trading Simulator</p>
        </div>
        
        <form method="POST" class="space-y-4">
            <div>
                <label class="block text-xxs text-gray-400 uppercase font-bold tracking-wider mb-1.5">🔑 安全访问密码</label>
                <input type="password" name="password" required autofocus placeholder="请输入安全密码" 
                       class="w-full bg-gray-950 border border-purple-950/80 rounded-xl p-3 text-center text-gray-100 focus:outline-none focus:border-purple-500 font-mono tracking-widest text-lg">
            </div>
            
            {% if error %}
            <div class="bg-red-950/60 border border-red-800 text-red-400 text-xxs p-3 rounded-lg text-center font-semibold animate-shake">
                ❌ {{ error }}
            </div>
            {% endif %}
            
            <button type="submit" class="w-full bg-gradient-to-r from-purple-600 to-pink-600 hover:from-purple-700 hover:to-pink-700 text-white font-extrabold py-3 rounded-xl transition uppercase tracking-wider text-xs shadow-lg shadow-purple-900/40">
                解锁并进入控制舱
            </button>
        </form>
        
        <div class="text-center text-xxs text-gray-600 border-t border-gray-800/60 pt-4">
            Authorized Senders Only &copy; 2026 Cyber Analyst Owl
        </div>
    </div>
</body>
</html>"""

@app.before_request
def enforce_login():
    """Globally enforces login session security on all API and HTML endpoints."""
    # Whitelist login asset requests and direct login post/get
    if request.path in ["/login", "/logout"] or request.path.startswith("/static"):
        return
    if not session.get("logged_in"):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Unauthorized"}), 401
        return redirect("/login")


@app.route("/login", methods=["GET", "POST"])
def login_route():
    if request.method == "POST":
        password = request.form.get("password")
        # Default secure password: "polysniper"
        if password == "polysniper":
            session["logged_in"] = True
            return redirect("/")
        else:
            return render_template_string(LOGIN_HTML, error="密码错误，请重新输入")
    return render_template_string(LOGIN_HTML, error=None)


@app.route("/logout")
def logout_route():
    session.pop("logged_in", None)
    return redirect("/login")


# ==============================================================================
#                      FLASK WEB API ROUTES
# ==============================================================================
@app.route("/")
@app.route("/5m")
def home_5m():
    return render_template_string(WEB_DASHBOARD_5M_HTML)

@app.route("/15m")
def home_15m():
    return render_template_string(WEB_DASHBOARD_15M_HTML)

@app.route("/live-orders")
def live_orders_page():
    return render_template_string(LIVE_ORDERS_HTML)

@app.route("/api/status/<mkt_key>", methods=["GET"])
def get_market_status(mkt_key):
    if mkt_key not in ["5m", "15m"]:
        return jsonify({"error": "Invalid market key"}), 400
        
    eng = sim_state.engines[mkt_key]
    volatility_guard = assess_volatility_guard(eng, update_pause=False)
    engine_data = {
        "key": eng.key,
        "label": eng.label,
        "active_event_title": eng.active_event_title,
        "active_event_resolved": eng.active_event_resolved,
        "active_event_slug": eng.active_event_slug,
        "active_event_url": eng.active_event_url,
        "gamma_api_url": eng.gamma_api_url,
        "clob_token_ids": eng.clob_token_ids,
        "up_token_id": eng.up_token_id,
        "down_token_id": eng.down_token_id,
        "condition_id": eng.condition_id,
        "minimum_tick_size": eng.minimum_tick_size,
        "minimum_order_size": eng.minimum_order_size,
        "neg_risk": eng.neg_risk,
        "start_btc_price": eng.start_btc_price,
        "start_price_source_timestamp": eng.start_price_source_timestamp,
        "start_price_source_name": eng.start_price_source_name,
        "start_price_source_url": eng.start_price_source_url,
        "start_price_status": eng.start_price_status,
        "start_price_error": eng.start_price_error,
        "polymarket_event_start_time": eng.polymarket_event_start_time,
        "remaining_seconds": eng.remaining_seconds,
        "up_bid": eng.up_bid,
        "up_ask": eng.up_ask,
        "down_bid": eng.down_bid,
        "down_ask": eng.down_ask,
        "up_bid_levels": eng.up_bid_levels[:10],
        "up_ask_levels": eng.up_ask_levels[:10],
        "down_bid_levels": eng.down_bid_levels[:10],
        "down_ask_levels": eng.down_ask_levels[:10],
        "last_orderbook_ts": eng.last_orderbook_ts,
        "wallet_balance": eng.wallet_balance,
        "capital_history": eng.capital_history,
        "holdings": eng.holdings,
        "buy_price": eng.buy_price,
        "position_type": eng.position_type,
        "pending_orders_count": len(eng.pending_orders),
        "pending_orders": [
            {
                "execute_second": o[0],
                "side": o[1],
                "contract_type": o[2],
                "target_price": o[3],
                "size": o[4],
            }
            for o in eng.pending_orders[:5]
        ],
        "round_id": eng.round_id,
        "sniper_prob_threshold": eng.sniper_prob_threshold,
        "sniper_ask_cap": eng.sniper_ask_cap,
        "min_entry_ask": eng.min_entry_ask,
        "min_model_probability": eng.min_model_probability,
        "position_mode": eng.position_mode,
        "fixed_size": eng.fixed_size,
        "tp_price": eng.tp_price,
        "sl_price": eng.sl_price,
        "tp_pct": eng.tp_pct,
        "sl_pct": eng.sl_pct,
        "volatility_guard_enabled": eng.volatility_guard_enabled,
        "volatility_lookback_seconds": eng.volatility_lookback_seconds,
        "max_volatility_move_pct": eng.max_volatility_move_pct,
        "max_volatility_tick_pct": eng.max_volatility_tick_pct,
        "volatility_cooldown_seconds": eng.volatility_cooldown_seconds,
        "volatility_pause_until": eng.volatility_pause_until,
        "volatility_guard": volatility_guard,
        "orderbook_history": eng.orderbook_history,
        "price_source_name": eng.price_source_name,
        "price_source_url": eng.price_source_url,
        "price_source_api_base": eng.price_source_api_base,
        "price_source_endpoint": eng.price_source_endpoint,
        "price_status": eng.price_status,
        "price_error": eng.price_error,
        "price_timestamp": eng.price_timestamp
    }
    
    mkt_label = "5-Minute" if mkt_key == "5m" else "15-Minute"
    trades = list(reversed([t for t in sim_state.trade_history if t["market"] == mkt_label]))
    logs = list(reversed(sim_state.live_logs_5m if mkt_key == "5m" else sim_state.live_logs_15m))
    prediction = build_algorithmic_prediction(eng, sim_state.config["daily_volatility"])
    
    return jsonify({
        "current_btc_price": eng.current_btc_price,
        "btc_price_history": eng.btc_price_history,
        "orderbook_history": eng.orderbook_history,
        "trade_history": trades,
        "live_logs": logs,
        "config": sim_state.config,
        "price_source": {
            "name": eng.price_source_name,
            "url": eng.price_source_url,
            "api_base": eng.price_source_api_base,
            "endpoint": eng.price_source_endpoint,
            "status": eng.price_status,
            "error": eng.price_error,
            "timestamp": eng.price_timestamp
        },
        "engine": engine_data,
        "live_trading": live_trader.status(),
        "prediction": prediction,
        "optimization": sim_state.optimization_reports[mkt_key]
    })

@app.route("/api/config/<mkt_key>", methods=["GET", "POST"])
def manage_market_config(mkt_key):
    if mkt_key not in ["5m", "15m"]:
        return jsonify({"error": "Invalid market key"}), 400
        
    eng = sim_state.engines[mkt_key]
    if request.method == "POST":
        payload = request.json or {}
        # Global configs
        if "execution_delay" in payload:
            sim_state.config["execution_delay"] = clamp(
                safe_float(payload.get("execution_delay"), sim_state.config.get("execution_delay", 2.0)),
                0.0,
                10.0,
            )
        if "daily_volatility" in payload:
            sim_state.config["daily_volatility"] = clamp(
                safe_float(payload.get("daily_volatility"), sim_state.config.get("daily_volatility", 0.012)),
                0.0001,
                1.0,
            )
        if "optimization_interval_seconds" in payload:
            sim_state.config["optimization_interval_seconds"] = clamp(
                safe_float(payload.get("optimization_interval_seconds"), sim_state.config.get("optimization_interval_seconds", 3600.0)),
                60.0,
                86400.0,
            )
                
        # Market-specific controls
        if "prob" in payload:
            eng.sniper_prob_threshold = payload["prob"]
        if "ask" in payload:
            eng.sniper_ask_cap = payload["ask"]
        if "position_mode" in payload:
            eng.position_mode = payload["position_mode"]
        if "fixed_size" in payload:
            eng.fixed_size = payload["fixed_size"]
        if "tp_price" in payload:
            eng.tp_price = clamp(safe_float(payload["tp_price"], eng.tp_price), 0.0, 1.0)
        if "sl_price" in payload:
            eng.sl_price = clamp(safe_float(payload["sl_price"], eng.sl_price), 0.0, 1.0)
        if "tp_pct" in payload:
            eng.tp_pct = payload["tp_pct"]
        if "sl_pct" in payload:
            eng.sl_pct = payload["sl_pct"]
        if "volatility_guard_enabled" in payload:
            eng.volatility_guard_enabled = bool(payload["volatility_guard_enabled"])
        if "volatility_lookback_seconds" in payload:
            eng.volatility_lookback_seconds = clamp(
                safe_float(payload["volatility_lookback_seconds"], eng.volatility_lookback_seconds),
                PRICE_HISTORY_SAMPLE_SECONDS * 2.0,
                PRICE_HISTORY_SAMPLE_SECONDS * 60.0,
            )
        if "max_volatility_move_pct" in payload:
            eng.max_volatility_move_pct = clamp(
                safe_float(payload["max_volatility_move_pct"], eng.max_volatility_move_pct),
                0.0,
                0.05,
            )
        if "max_volatility_tick_pct" in payload:
            eng.max_volatility_tick_pct = clamp(
                safe_float(payload["max_volatility_tick_pct"], eng.max_volatility_tick_pct),
                0.0,
                0.05,
            )
        if "volatility_cooldown_seconds" in payload:
            eng.volatility_cooldown_seconds = clamp(
                safe_float(payload["volatility_cooldown_seconds"], eng.volatility_cooldown_seconds),
                0.0,
                300.0,
            )
            
        sim_state.save_to_disk()
        sim_state.add_log(f"⚙️ {eng.label} parameters hot-applied successfully.", mkt_key)
        return jsonify({
            "status": "success",
            "config": sim_state.config,
            "prob": eng.sniper_prob_threshold,
            "ask": eng.sniper_ask_cap,
            "position_mode": eng.position_mode,
            "fixed_size": eng.fixed_size,
            "tp_price": eng.tp_price,
            "sl_price": eng.sl_price,
            "tp_pct": eng.tp_pct,
            "sl_pct": eng.sl_pct,
            "volatility_guard_enabled": eng.volatility_guard_enabled,
            "volatility_lookback_seconds": eng.volatility_lookback_seconds,
            "max_volatility_move_pct": eng.max_volatility_move_pct,
            "max_volatility_tick_pct": eng.max_volatility_tick_pct,
            "volatility_cooldown_seconds": eng.volatility_cooldown_seconds,
            "volatility_guard": assess_volatility_guard(eng, update_pause=False),
        })
        
    return jsonify({
        "execution_delay": sim_state.config["execution_delay"],
        "daily_volatility": sim_state.config["daily_volatility"],
        "optimization_interval_seconds": sim_state.config.get("optimization_interval_seconds", 3600.0),
        "prob": eng.sniper_prob_threshold,
        "ask": eng.sniper_ask_cap,
        "position_mode": eng.position_mode,
        "fixed_size": eng.fixed_size,
        "tp_price": eng.tp_price,
        "sl_price": eng.sl_price,
        "tp_pct": eng.tp_pct,
        "sl_pct": eng.sl_pct,
        "volatility_guard_enabled": eng.volatility_guard_enabled,
        "volatility_lookback_seconds": eng.volatility_lookback_seconds,
        "max_volatility_move_pct": eng.max_volatility_move_pct,
        "max_volatility_tick_pct": eng.max_volatility_tick_pct,
        "volatility_cooldown_seconds": eng.volatility_cooldown_seconds,
        "volatility_guard": assess_volatility_guard(eng, update_pause=False),
    })

@app.route("/api/live/status", methods=["GET"])
def get_live_trading_status():
    return jsonify(live_trader.status())

@app.route("/api/live/settings", methods=["POST"])
def update_live_trading_settings():
    payload = request.json or {}
    if "enabled" not in payload:
        return jsonify({"error": "Missing enabled boolean"}), 400
    requested_enabled = bool(payload.get("enabled"))
    market_key = payload.get("market_key")
    if market_key is not None and market_key not in ["5m", "15m"]:
        return jsonify({"error": "Invalid market key"}), 400

    if market_key:
        status = live_trader.update_market_enabled(market_key, requested_enabled)
    else:
        status = live_trader.update_enabled(requested_enabled)

    if requested_enabled and not status.get("ready"):
        if market_key:
            live_trader.update_market_enabled(market_key, False)
        status = live_trader.update_enabled(False)
        return jsonify({
            "error": "Live trading account is not ready; switch was kept OFF.",
            "status": status,
        }), 400
    log_market = market_key or "5m"
    log_subject = f"{market_key.upper()} real trading" if market_key else "Real trading"
    sim_state.add_log(
        f"[LIVE] {log_subject} switch {'ON' if requested_enabled else 'OFF'}; "
        f"ready={status.get('ready')}; markets={','.join(status.get('allowed_markets') or []) or '-'}",
        log_market,
    )
    return jsonify(status)

@app.route("/api/live/orders", methods=["GET"])
def get_live_orders():
    limit = int(safe_float(request.args.get("limit"), 200))
    limit = max(1, min(1000, limit))
    include_polymarket = str(request.args.get("include_polymarket", "1")).strip().lower() in {"1", "true", "yes", "on"}
    status = live_trader.status()
    orders = live_trader.recent_orders_with_polymarket(limit=limit, include_polymarket=include_polymarket)
    orders = live_trader.annotate_balance_estimates(
        orders,
        current_wallet_balance=status.get("wallet_balance_usdc"),
        current_wallet_allowance=status.get("wallet_allowance_usdc"),
        wallet_allowance_unlimited=bool(status.get("wallet_allowance_unlimited")),
    )
    return jsonify({
        "orders": orders,
        "status": status,
        "orders_path": LIVE_ORDERS_PATH,
        "include_polymarket": include_polymarket,
    })

@app.route("/api/optimize/<mkt_key>", methods=["GET", "POST"])
def manage_market_optimization(mkt_key):
    if mkt_key not in ["5m", "15m"]:
        return jsonify({"error": "Invalid market key"}), 400
        
    if request.method == "POST":
        # Launch optimization inside background thread
        thr = threading.Thread(target=auto_optimize_worker, args=(mkt_key,))
        thr.start()
        return jsonify({"status": "success", "report": sim_state.optimization_reports[mkt_key]})
        
    return jsonify(sim_state.optimization_reports[mkt_key])

@app.route("/api/reset", methods=["POST"])
def reset_sim():
    sim_state.reset_state()
    try:
        path = "data/sim_state_persistent.json"
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
    return jsonify({"status": "success"})


# ==============================================================================
#                       WEB DASHBOARD HTML FOR LIVE ORDERS
# ==============================================================================
LIVE_ORDERS_HTML = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Polymarket Real Orders</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-gray-950 text-gray-100 font-sans">
    <div class="container mx-auto p-4 max-w-7xl">
        <header class="mb-6 border-b border-gray-800 pb-4">
            <div class="flex flex-col md:flex-row justify-between items-start md:items-center gap-4">
                <div>
                    <h1 class="text-2xl font-bold text-emerald-300">真实交易订单对照</h1>
                    <p class="text-xs text-gray-400 mt-1">只展示真实 Polymarket CLOB 提交记录；模拟订单仍留在 5M/15M 页面。</p>
                </div>
                <nav class="flex flex-wrap gap-2 text-xs">
                    <a href="/5m" class="bg-gray-800 hover:bg-gray-700 border border-gray-700 px-3 py-2 rounded font-bold">5M 控制台</a>
                    <a href="/15m" class="bg-gray-800 hover:bg-gray-700 border border-gray-700 px-3 py-2 rounded font-bold">15M 控制台</a>
                    <a href="/logout" class="bg-red-950 hover:bg-red-900 border border-red-800 px-3 py-2 rounded font-bold text-red-200">退出</a>
                </nav>
            </div>
        </header>

        <section class="bg-gray-900 border border-gray-800 rounded-lg p-4 mb-6">
            <div class="flex flex-col lg:flex-row justify-between gap-4">
                <div class="grid grid-cols-2 md:grid-cols-5 gap-3 text-xs flex-1">
                    <div class="bg-gray-950 border border-gray-800 rounded p-3">
                        <span class="block text-gray-500 mb-1">开关</span>
                        <span id="liveEnabledText" class="font-mono font-bold text-gray-300">-</span>
                    </div>
                    <div class="bg-gray-950 border border-gray-800 rounded p-3">
                        <span class="block text-gray-500 mb-1">账号配置</span>
                        <span id="liveConfiguredText" class="font-mono font-bold text-gray-300">-</span>
                    </div>
                    <div class="bg-gray-950 border border-gray-800 rounded p-3">
                        <span class="block text-gray-500 mb-1">SDK</span>
                        <span id="liveSdkText" class="font-mono font-bold text-gray-300">-</span>
                    </div>
                    <div class="bg-gray-950 border border-gray-800 rounded p-3">
                        <span class="block text-gray-500 mb-1">下单模式</span>
                        <span id="liveOrderTypeText" class="font-mono font-bold text-gray-300">-</span>
                    </div>
                    <div class="bg-gray-950 border border-gray-800 rounded p-3">
                        <span class="block text-gray-500 mb-1">钱包余额</span>
                        <span id="liveWalletText" class="font-mono font-bold text-gray-300">-</span>
                    </div>
                </div>
                <div class="flex items-center gap-3">
                    <label class="inline-flex items-center gap-3 cursor-pointer select-none">
                        <input id="liveToggle" type="checkbox" class="sr-only peer" onchange="toggleLiveTrading(this.checked)">
                        <span class="relative w-12 h-6 rounded-full bg-gray-700 peer-checked:bg-emerald-600 transition">
                            <span class="absolute left-1 top-1 w-4 h-4 bg-white rounded-full transition peer-checked:translate-x-6"></span>
                        </span>
                        <span class="text-sm font-bold text-gray-200">开启真实交易</span>
                    </label>
                </div>
            </div>
            <div id="liveStatusDetail" class="mt-3 text-xs text-gray-400 font-mono break-all">Loading...</div>
        </section>

        <section class="bg-gray-900 border border-gray-800 rounded-lg p-4">
            <div class="flex justify-between items-center border-b border-gray-800 pb-3 mb-3">
                <h2 class="text-sm font-bold text-emerald-300">真实订单列表</h2>
                <button onclick="fetchOrders()" class="bg-emerald-700 hover:bg-emerald-600 text-white px-3 py-1.5 rounded text-xs font-bold">刷新</button>
            </div>
            <div class="overflow-x-auto max-h-[70vh] overflow-y-auto bg-gray-950 rounded border border-gray-800">
                <table class="w-full text-xs text-left text-gray-300 font-mono">
                    <thead class="bg-gray-900 text-gray-400 uppercase sticky top-0 border-b border-gray-800">
                        <tr>
                            <th class="p-2">时间</th>
                            <th class="p-2">市场</th>
                            <th class="p-2">方向</th>
                            <th class="p-2">金额</th>
                            <th class="p-2">下单后余额估算</th>
                            <th class="p-2">下单后 Allowance 估算</th>
                            <th class="p-2">限价</th>
                            <th class="p-2">状态</th>
                            <th class="p-2">真实状态</th>
                            <th class="p-2">Order ID</th>
                            <th class="p-2">模拟对照</th>
                        </tr>
                    </thead>
                    <tbody id="liveOrderRows" class="divide-y divide-gray-800">
                        <tr><td colspan="11" class="p-4 text-center text-gray-500">暂无真实订单记录</td></tr>
                    </tbody>
                </table>
            </div>
        </section>
    </div>

    <script>
        function escapeHtml(value) {
            return String(value ?? '').replace(/[&<>"']/g, ch => ({
                '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;'
            }[ch]));
        }

        function shortValue(value) {
            value = String(value || '');
            return value.length > 20 ? `${value.slice(0, 10)}...${value.slice(-6)}` : (value || '-');
        }

        function money(value) {
            let n = Number(value || 0);
            return `$${n.toFixed(2)}`;
        }

        function formatOrderTime(isoTs) {
            if (!isoTs) return '-';
            const d = new Date(isoTs);
            if (Number.isNaN(d.getTime())) return String(isoTs);
            return d.toLocaleString('zh-CN', {
                hour12: false,
                year: 'numeric',
                month: '2-digit',
                day: '2-digit',
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit',
            });
        }

        function renderStatus(status) {
            let enabled = !!status.enabled;
            let ready = !!status.ready;
            document.getElementById('liveToggle').checked = enabled && ready;
            document.getElementById('liveEnabledText').innerText = enabled ? (ready ? 'ON' : 'OFF') : 'OFF';
            document.getElementById('liveEnabledText').className = ready ? 'font-mono font-bold text-emerald-300' : 'font-mono font-bold text-gray-400';
            document.getElementById('liveConfiguredText').innerText = status.configured ? 'READY' : 'MISSING';
            document.getElementById('liveConfiguredText').className = status.configured ? 'font-mono font-bold text-emerald-300' : 'font-mono font-bold text-yellow-400';
            document.getElementById('liveSdkText').innerText = status.sdk_available ? 'OK' : 'MISSING';
            document.getElementById('liveSdkText').className = status.sdk_available ? 'font-mono font-bold text-emerald-300' : 'font-mono font-bold text-red-400';
            document.getElementById('liveOrderTypeText').innerText = `${status.order_type || 'FOK'} / max ${money(status.max_order_usdc)}`;
            const walletBal = Number(status.wallet_balance_usdc);
            const walletAllowance = Number(status.wallet_allowance_usdc);
            const walletAllowanceUnlimited = !!status.wallet_allowance_unlimited;
            const hasWallet = Number.isFinite(walletBal);
            const allowanceText = walletAllowanceUnlimited
                ? 'allow Unlimited'
                : (Number.isFinite(walletAllowance) ? `allow ${money(walletAllowance)}` : '');
            const walletText = hasWallet ? `${money(walletBal)}${allowanceText ? ` (${allowanceText})` : ''}` : '-';
            document.getElementById('liveWalletText').innerText = walletText;
            document.getElementById('liveWalletText').className = hasWallet ? 'font-mono font-bold text-cyan-300' : 'font-mono font-bold text-gray-500';
            document.getElementById('liveStatusDetail').innerText =
                `config=${status.config_path || '-'} | orders=${status.orders_path || '-'} | api=${status.api_key || '-'} | funder=${status.funder || '-'} | markets=${(status.allowed_markets || []).join(',')} | wallet_err=${status.wallet_error || '-'} | ${status.sdk_error || ''}`;
        }

        async function fetchStatus() {
            const response = await fetch('/api/live/status');
            const status = await response.json();
            renderStatus(status);
        }

        async function toggleLiveTrading(enabled) {
            try {
                const response = await fetch('/api/live/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled })
                });
                const body = await response.json();
                if (!response.ok) {
                    alert(body.error || '真实交易开关更新失败');
                    renderStatus(body.status || {});
                    return;
                }
                renderStatus(body);
            } catch (err) {
                alert(`真实交易开关更新失败: ${err}`);
                fetchStatus();
            }
        }

        async function fetchOrders() {
            const response = await fetch('/api/live/orders?limit=300&include_polymarket=1');
            const data = await response.json();
            const status = data.status || {};
            renderStatus(status);
            const rows = data.orders || [];
            const box = document.getElementById('liveOrderRows');
            if (!rows.length) {
                box.innerHTML = '<tr><td colspan="11" class="p-4 text-center text-gray-500">暂无真实订单记录</td></tr>';
                return;
            }
            box.innerHTML = rows.map(order => {
                const ok = !!order.success;
                const statusClass = ok ? 'text-emerald-300 font-bold' : (order.status === 'disabled_skipped' ? 'text-gray-500' : 'text-yellow-300 font-bold');
                const polyStatus = ok ? (order.polymarket_status || '-') : '-';
                const polyMatched = Number(order.polymarket_matched_size || 0);
                const polyAvg = Number(order.polymarket_avg_price || 0);
                const polyError = ok ? (order.polymarket_error || '') : '';
                const polyClass = polyError ? 'text-red-300 font-bold' : (polyStatus && polyStatus !== '-' ? 'text-cyan-300 font-bold' : 'text-gray-500');
                const paper = order.paper_trade || {};
                const eventUrl = order.event_url || (order.slug ? `https://polymarket.com/event/${order.slug}` : '#');
                const balanceAfter = Number(order.wallet_balance_estimated_after);
                const balanceAfterText = Number.isFinite(balanceAfter) ? money(balanceAfter) : '-';
                const allowanceAfterRaw = order.wallet_allowance_estimated_after;
                const allowanceAfter = Number(allowanceAfterRaw);
                const allowanceAfterText = allowanceAfterRaw === 'UNLIMITED'
                    ? 'Unlimited'
                    : (Number.isFinite(allowanceAfter) ? money(allowanceAfter) : '-');
                return `
                    <tr class="hover:bg-gray-900/80">
                        <td class="p-2 whitespace-nowrap" title="${escapeHtml(order.created_at || '')}">${escapeHtml(formatOrderTime(order.created_at))}</td>
                        <td class="p-2">
                            <a class="text-emerald-300 hover:underline" target="_blank" href="${escapeHtml(eventUrl)}">${escapeHtml(order.market_key || '-')}</a>
                            <div class="text-gray-500">${escapeHtml(shortValue(order.slug))}</div>
                        </td>
                        <td class="p-2 font-bold ${order.outcome === 'UP' ? 'text-blue-300' : 'text-red-300'}">${escapeHtml(order.outcome || '-')}</td>
                        <td class="p-2">${money(order.amount_usdc)}<div class="text-gray-500">${Number(order.contracts || 0).toFixed(2)} shares</div></td>
                        <td class="p-2 whitespace-nowrap text-cyan-300">${escapeHtml(balanceAfterText)}</td>
                        <td class="p-2 whitespace-nowrap text-sky-300">${escapeHtml(allowanceAfterText)}</td>
                        <td class="p-2">$${Number(order.limit_price || 0).toFixed(3)}<div class="text-gray-500">${escapeHtml(order.order_type || '-')}</div></td>
                        <td class="p-2 ${statusClass}">${escapeHtml(order.status || '-')}</td>
                        <td class="p-2 ${polyClass}">${escapeHtml(polyStatus)}<div class="text-gray-500">${polyMatched > 0 ? `${polyMatched.toFixed(2)} @ $${polyAvg.toFixed(3)}` : (polyError ? shortValue(polyError) : '-')}</div></td>
                        <td class="p-2">${escapeHtml(shortValue(order.order_id))}<div class="text-gray-500">${escapeHtml(shortValue(order.token_id))}</div></td>
                        <td class="p-2">#${escapeHtml(order.round_id || '-')} ${escapeHtml(paper.status || '-')}<div class="text-gray-500">${money(paper.size)} @ $${Number(paper.price || 0).toFixed(3)}</div></td>
                    </tr>
                `;
            }).join('');
        }

        window.onload = () => {
            fetchStatus();
            fetchOrders();
            setInterval(fetchStatus, 5000);
            setInterval(fetchOrders, 10000);
        };
    </script>
</body>
</html>
"""

# ==============================================================================
#                       WEB DASHBOARD HTML FOR 1-HOUR
# ==============================================================================
WEB_DASHBOARD_5M_HTML = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>⏱️ 5-Minute - Polymarket 宏观期权狙击终端</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <!-- Use fast, stable Chinese BootCDN mirror for Chart.js to avoid rate limits or DNS blockage in China -->
    <script src="https://cdn.bootcdn.net/ajax/libs/Chart.js/3.9.1/chart.min.js"></script>
    <script src="https://cdn.bootcdn.net/ajax/libs/hammer.js/2.0.8/hammer.min.js"></script>
    <script src="https://cdn.bootcdn.net/ajax/libs/chartjs-plugin-zoom/1.2.1/chartjs-plugin-zoom.min.js"></script>
</head>
<body class="bg-gray-900 text-gray-100 font-sans">
    <div class="container mx-auto p-4 max-w-7xl">
        <!-- Header & Navigation -->
        <header class="mb-6 border-b border-gray-800 pb-4">
            <div class="flex flex-col md:flex-row justify-between items-start md:items-center space-y-4 md:space-y-0">
                <div class="flex items-center space-x-3">
                    <span class="text-3xl">⏱️</span>
                    <div>
                        <h1 class="text-2xl font-bold bg-gradient-to-r from-blue-400 to-indigo-500 bg-clip-text text-transparent">Polymarket 5-Minute 宏观狙击控制台</h1>
                        <p class="text-xs text-gray-400">正在读取：当前 Chainlink BTC/USD 源 — <span class="font-mono text-yellow-500 font-bold" id="btcPriceText">$-.--</span></p>
                    </div>
                </div>
                <div class="flex items-center space-x-3">
                    <button onclick="resetSimulation()" class="bg-red-600 hover:bg-red-700 text-white text-xs px-3 py-1.5 rounded font-bold transition">🔄 重置账户本金</button>
                    <span id="apiStatusIndicator" class="text-xs bg-green-950 text-green-400 px-3 py-1.5 rounded border border-green-800 font-bold">● Polymarket API 已连通</span>
                </div>
            </div>
            
            <!-- Sleek Tab Navigation -->
            <nav class="flex justify-between items-center mt-4">
                <div class="flex space-x-2">
                    <a href="/5m" class="bg-blue-600 text-white text-xs px-4 py-2 rounded-lg font-bold transition border border-blue-500">⏱️ 5-Minute (5M) 宏观狙击舱</a>
                    <a href="/15m" class="bg-gray-800 text-gray-400 hover:text-white hover:bg-gray-700 text-xs px-4 py-2 rounded-lg font-bold transition border border-gray-700">⏱️ 15-Minute (15M) 极速狙击舱</a>
                </div>
                <a href="/logout" class="bg-gray-900 border border-red-950 hover:bg-red-950/60 text-red-400 text-xs px-3 py-1.5 rounded-lg font-bold transition">🔒 安全退出</a>
            </nav>
        </header>

        <!-- Active Event Info Bar -->
        <div class="bg-gray-800 p-4 rounded-xl border border-blue-900/60 flex justify-between items-center text-sm mb-6">
            <div>
                <span class="text-xxs text-blue-400 block font-bold uppercase tracking-wider">⏱️ ACTIVE 1-HOUR CONTRACT</span>
                <span id="title5m" class="font-bold text-gray-200">获取中...</span>
                <div class="mt-2 grid grid-cols-1 md:grid-cols-2 gap-1 text-xxs font-mono">
                    <a id="pmUrl5m" href="#" target="_blank" class="text-blue-300 hover:underline truncate">Polymarket: -</a>
                    <a id="gammaUrl5m" href="#" target="_blank" class="text-purple-300 hover:underline truncate">Gamma API: -</a>
                    <span id="clobTokens5m" class="text-gray-400 truncate">CLOB token: -</span>
                    <a id="priceSource5m" href="https://data.chain.link/streams/btc-usd" target="_blank" class="text-emerald-300 hover:underline truncate">Chainlink: waiting</a>
                </div>
            </div>
            <div class="grid grid-cols-2 gap-4 text-right">
                <div>
                    <span class="text-xxs text-gray-400 block font-semibold">Strike 行权价格:</span>
                    <span id="strike5m" class="font-mono font-bold text-green-400">$0.00</span>
                    <span id="strikeSource5m" class="text-xxs text-gray-500 block max-w-52 truncate">Polymarket: -</span>
                </div>
                <div>
                    <span class="text-xxs text-gray-400 block font-semibold">BTC 最新价格:</span>
                    <span id="btcCompare5m" class="font-mono font-bold text-yellow-400">$0.00</span>
                    <span id="btcCompareSource5m" class="text-xxs text-gray-500 block max-w-52 truncate">Chainlink: -</span>
                </div>
            </div>
        </div>

        <!-- Main Workspace -->
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-6 mb-6">
            <!-- Left Panel: Engine Panel -->
            <div class="bg-gray-800 p-5 rounded-xl border border-blue-900 space-y-4 lg:col-span-2">
                <div class="flex justify-between items-center border-b border-gray-700 pb-2">
                    <h2 class="text-md font-bold text-blue-400 flex items-center space-x-2">
                        <span>📊</span>
                        <span>5分钟期权狙击舱 (5M Engine)</span>
                    </h2>
                    <span id="upEdge" class="text-xs text-gray-500 font-medium">监控中</span>
                    <span id="bal5m" class="bg-blue-950 text-blue-300 font-mono text-xs px-2.5 py-1 rounded border border-blue-800 font-bold">$100.00 USDC</span>
                </div>

                <!-- Live Pricing & Orderbook -->
                <div class="grid grid-cols-2 gap-4">
                    <!-- UP Yes -->
                    <div class="bg-gray-900 p-4 rounded border border-gray-800 text-xs space-y-2">
                        <div class="flex justify-between font-bold border-b border-gray-800 pb-1">
                            <span class="text-blue-400">UP 合约 (YES)</span>
                            <span id="theo5mUp" class="font-mono text-gray-400">-%</span>
                        </div>
                        <div class="grid grid-cols-2 gap-1 text-center font-mono text-xxs">
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Bid (买价)</span>
                                <span id="bid5mUp" class="font-bold text-green-400">-</span>
                            </div>
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Ask (卖价)</span>
                                <span id="ask5mUp" class="font-bold text-red-400">-</span>
                            </div>
                        </div>
                    </div>
                    <!-- DOWN No -->
                    <div class="bg-gray-900 p-4 rounded border border-gray-800 text-xs space-y-2">
                        <div class="flex justify-between font-bold border-b border-gray-800 pb-1">
                            <span class="text-red-400">DOWN 合约 (NO)</span>
                            <span id="theo5mDown" class="font-mono text-gray-400">-%</span>
                        </div>
                        <div class="grid grid-cols-2 gap-1 text-center font-mono text-xxs">
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Bid (买价)</span>
                                <span id="bid5mDown" class="font-bold text-green-400">-</span>
                            </div>
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Ask (卖价)</span>
                                <span id="ask5mDown" class="font-bold text-red-400">-</span>
                            </div>
                        </div>
                    </div>
                </div>

                <div class="bg-gray-900/70 p-4 rounded-lg border border-gray-700/70 text-xs space-y-3">
                    <div class="flex justify-between items-center border-b border-gray-800 pb-2">
                        <span class="font-bold text-cyan-300">Algo Prediction</span>
                        <span id="prediction5mSide" class="font-mono font-black text-gray-400">WAIT</span>
                    </div>
                    <div class="grid grid-cols-2 md:grid-cols-4 gap-2 font-mono">
                        <div>
                            <span class="text-gray-500 block text-xxs">UP Prob</span>
                            <span id="prediction5mProb" class="font-bold text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">Confidence</span>
                            <span id="prediction5mConfidence" class="font-bold text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">BTC Trend</span>
                            <span id="prediction5mTrend" class="font-bold text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">Edge vs Ask</span>
                            <span id="prediction5mEdge" class="font-bold text-gray-200">-</span>
                        </div>
                    </div>
                    <div id="prediction5mReason" class="text-xxs text-gray-500 font-mono truncate">Waiting for Chainlink + Polymarket data...</div>
                </div>

                <div class="grid grid-cols-2 gap-4 text-xs font-mono">
                    <div class="bg-gray-900 p-3 rounded border border-gray-800">
                        <span class="text-gray-500 block text-xxs">本小时到期倒计时 (Target <= 900s)</span>
                        <span id="time5m" class="text-md font-bold text-blue-400">00m 00s</span>
                    </div>
                    <div class="bg-gray-900 p-3 rounded border border-gray-800">
                        <span class="text-gray-500 block text-xxs">当前持仓及成本均价</span>
                        <span id="hold5m" class="text-md font-bold text-gray-200">无持仓</span>
                    </div>
                </div>

                <!-- Parameter Overview -->
                <div class="bg-gray-900/60 p-4 rounded-lg border border-gray-700/60 text-xs space-y-2.5">
                    <h3 class="font-semibold text-gray-400 block border-b border-gray-800 pb-1">⚙️ 5M 狙击参数实时状态</h3>
                    <div class="grid grid-cols-4 gap-2">
                        <div>
                            <span class="text-gray-500 block text-xxs">最低套利差 (Edge)</span>
                            <span id="param5mProb" class="font-bold font-mono text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">最大买入价 (Max Ask)</span>
                            <span id="param5mAsk" class="font-bold font-mono text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">止盈比例</span>
                            <span id="param5mTP" class="font-bold font-mono text-emerald-400">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">止损比例</span>
                            <span id="param5mSL" class="font-bold font-mono text-red-400">-</span>
                        </div>
                    </div>
                </div>
            </div>

            <!-- Right Panel: Config Controls -->
            <div class="bg-gray-800 p-5 rounded-xl border border-gray-700 space-y-4">
                <h3 class="text-sm font-bold text-yellow-500 border-b border-gray-700 pb-2 mb-3">🛠️ 5M 引擎参数修改</h3>
                <form id="configForm" onsubmit="applyConfig(event)" class="space-y-4 text-xs">
                    <div class="grid grid-cols-3 gap-4">
                        <div>
                            <label class="block text-xxs text-gray-400 mb-1 font-semibold">🛑 链上执行延迟 (秒)</label>
                            <input type="number" name="execution_delay" step="0.1" min="0" max="10" class="w-full bg-gray-900 border border-gray-700 rounded p-2 text-gray-100 focus:outline-none">
                        </div>
                        <div>
                            <label class="block text-xxs text-gray-400 mb-1 font-semibold">⚡ 日度波动率 (%)</label>
                            <input type="number" name="daily_volatility" step="0.05" min="0.05" max="25.0" class="w-full bg-gray-900 border border-gray-700 rounded p-2 text-gray-100 focus:outline-none">
                        </div>
                        <div>
                            <label class="block text-xxs text-gray-400 mb-1 font-semibold">🤖 寻优间隔 (秒)</label>
                            <input type="number" name="optimization_interval_seconds" step="60" min="60" max="86400" class="w-full bg-gray-900 border border-gray-700 rounded p-2 text-gray-100 focus:outline-none">
                        </div>
                    </div>
                    
                    <div class="border-t border-gray-800 pt-3">
                        <span class="text-xxs text-blue-400 font-bold uppercase tracking-wider block mb-2">⏱️ 5M 局部规则</span>
                        <div class="grid grid-cols-2 gap-3">
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">最低套利差 (%)</label>
                                <input type="number" name="prob" step="0.1" min="0.1" max="25.0" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                            </div>
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">最大买入价 ($)</label>
                                <input type="number" name="ask" step="0.01" min="0.1" max="0.99" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                            </div>
                        </div>
                    </div>
                    
                    <div class="border-t border-gray-800 pt-3">
                        <span class="text-xxs text-emerald-400 font-bold uppercase tracking-wider block mb-2">🛡️ 动态止盈止损 (按价格，0 = 禁用)</span>
                        <div class="grid grid-cols-2 gap-3">
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">止盈价 ($)</label>
                                <input type="number" name="tp_price" step="0.001" min="0" max="1" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none" placeholder="例如 0.95">
                            </div>
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">止损价 ($)</label>
                                <input type="number" name="sl_price" step="0.001" min="0" max="1" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none" placeholder="例如 0.10">
                            </div>
                        </div>
                    </div>

                    <div class="border-t border-gray-800 pt-3">
                        <span class="text-xxs text-yellow-500 font-bold uppercase tracking-wider block mb-2">💸 头寸控制模式</span>
                        <div class="grid grid-cols-2 gap-3">
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">模式选择</label>
                                <select name="position_mode" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                                    <option value="dynamic">复利比例 (20%)</option>
                                    <option value="fixed">固定下单金额</option>
                                </select>
                            </div>
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">固定下单金额 ($, 模拟/真实共用)</label>
                                <input type="number" name="fixed_size" step="0.01" min="0.1" max="1000" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                            </div>
                        </div>
                    </div>

                    <button type="submit" class="w-full bg-yellow-600 hover:bg-yellow-700 text-gray-950 font-black py-2.5 rounded transition uppercase text-xxs">💾 保存并应用 5M 核心参数</button>
                </form>

                <div class="bg-gray-900 border border-emerald-800/70 rounded-lg p-4 text-xs space-y-3">
                    <div class="flex justify-between items-center border-b border-gray-800 pb-2">
                        <span class="font-bold text-emerald-300">真实交易开关</span>
                        <span id="liveStatus5m" class="font-mono text-gray-400">OFF</span>
                    </div>
                    <label class="flex justify-between items-center cursor-pointer select-none">
                        <span class="text-gray-300">允许 5M 信号提交真实 CLOB 订单</span>
                        <input id="liveToggle5m" type="checkbox" class="h-4 w-4 accent-emerald-500" onchange="toggleLiveTrading(this.checked)">
                    </label>
                    <div id="liveDetail5m" class="text-xxs text-gray-500 font-mono break-all">Loading live account status...</div>
                    <a href="/live-orders" class="block text-center bg-emerald-700 hover:bg-emerald-600 text-white font-bold py-2 rounded transition">查看真实订单列表</a>
                </div>
            </div>
        </div>

        <!-- Charts Grid -->
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
            <div class="bg-gray-800 p-5 rounded-xl border border-gray-700">
                <h4 class="text-xs font-bold text-yellow-500 mb-2">📈 Chainlink BTC/USD 价格走势</h4>
                <div class="h-44">
                    <canvas id="btcChart"></canvas>
                </div>
            </div>
            <div class="bg-gray-800 p-5 rounded-xl border border-gray-700">
                <h4 class="text-xs font-bold text-green-400 mb-2">📊 5M Engine 账户本金对账曲线 (USDC)</h4>
                <div class="flex flex-wrap gap-2 mb-3 text-xxs">
                    <button onclick="setBalanceChartRange(50)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">近50点</button>
                    <button onclick="setBalanceChartRange(100)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">近100点</button>
                    <button onclick="setBalanceChartRange(250)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">近250点</button>
                    <button onclick="setBalanceChartRange(null)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">全部</button>
                    <button onclick="resetBalanceChartZoom()" class="bg-blue-700 hover:bg-blue-600 px-2 py-1 rounded">重置缩放</button>
                </div>
                <div class="h-44">
                    <canvas id="balanceChart"></canvas>
                </div>
            </div>
        </div>

        <!-- Bottom Panel: Ledgers & Optimizer & Logs -->
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
            <!-- Offline Backtester & Auto-Optimizer -->
            <div class="bg-gray-800 p-6 rounded-xl border border-gray-700">
                <h2 class="text-sm font-bold text-yellow-500 border-b border-gray-700 pb-2 mb-3">🤖 离线回测与网格参数寻优</h2>
                <div class="space-y-4 text-xs">
                    <div class="bg-gray-900 p-3 rounded border border-gray-700 space-y-2">
                        <div class="flex justify-between border-b border-gray-800 pb-1 font-bold">
                            <span>寻优状态:</span>
                            <span id="optStatus" class="text-yellow-400 font-semibold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>上次寻优时间:</span>
                            <span id="optTime" class="font-mono text-gray-300">Never</span>
                        </div>
                        <div class="flex justify-between flex-wrap">
                            <span>最优胜率阈值:</span>
                            <span id="optProb" class="font-mono text-green-400 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最优买入限价:</span>
                            <span id="optAskCap" class="font-mono text-green-400 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最低模型概率:</span>
                            <span id="optMinModel" class="font-mono text-cyan-300 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最低买入价:</span>
                            <span id="optMinEntry" class="font-mono text-cyan-300 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最优止盈/止损:</span>
                            <span id="optTPSL" class="font-mono text-emerald-400 font-bold">- / -</span>
                        </div>
                        <div class="flex justify-between text-gray-400">
                            <span>综合评分:</span>
                            <span id="optScore" class="font-mono">-</span>
                        </div>
                        <div class="flex justify-between border-t border-gray-800 pt-1 text-gray-400">
                            <span>回测最佳 ROI:</span>
                            <span id="optROI" class="font-mono">-</span>
                        </div>
                        <div class="flex justify-between text-gray-400">
                            <span>回测交易次数:</span>
                            <span id="optTrades" class="font-mono">-</span>
                        </div>
                    </div>
                    <button onclick="triggerOptimization()" class="w-full bg-blue-600 hover:bg-blue-700 text-white font-bold py-2 rounded transition text-xxs uppercase">⚡ 调入 5M ALGO tick log 进行网格寻优</button>
                </div>
            </div>

            <!-- Trade Ledger 5M -->
            <div class="bg-gray-800 p-6 rounded-xl border border-blue-900 space-y-4 lg:col-span-2">
                <h2 class="text-sm font-bold text-blue-400 border-b border-gray-700 pb-2 flex justify-between items-center">
                    <span>📜 5M 模拟交易期权对账单 (独立回测记录)</span>
                    <span class="text-xxs bg-blue-950 px-2 py-0.5 rounded text-blue-300 font-mono">轮次: #<span id="round5mText">1</span></span>
                </h2>
                <div class="overflow-x-auto bg-gray-900 rounded border border-gray-700 h-44 overflow-y-auto">
                    <table class="w-full text-xs text-left text-gray-300 font-mono">
                        <thead class="bg-gray-800 text-gray-400 uppercase sticky top-0 border-b border-gray-700">
                            <tr>
                                <th class="p-2">轮次</th>
                                <th class="p-2">下单时间</th>
                                <th class="p-2">市场 (Polymarket 链接)</th>
                                <th class="p-2">倒计时时间</th>
                                <th class="p-2">类型</th>
                                <th class="p-2">买价</th>
                                <th class="p-2">实时/退出价</th>
                                <th class="p-2">本金</th>
                                <th class="p-2">份额</th>
                                <th class="p-2">结果</th>
                                <th class="p-2 text-right">净利润</th>
                            </tr>
                        </thead>
                        <tbody id="tradeLedger5M" class="divide-y divide-gray-800">
                            <tr>
                                <td colspan="11" class="p-4 text-center text-gray-500">暂无 5M 交易记录...</td>
                            </tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </div>

        <!-- Logs box -->
        <div class="bg-gray-800 p-6 rounded-xl border border-gray-700 mt-6">
            <h2 class="text-sm font-bold text-gray-300 border-b border-gray-700 pb-2 mb-3">🔔 5-Minute 宏观狙击高频交易日志</h2>
            <div id="logBox" class="h-40 overflow-y-auto font-mono text-xs text-gray-300 space-y-1.5 bg-gray-900 p-4 rounded border border-gray-700">
                <div class="text-gray-500">正在等待事件数据...</div>
            </div>
        </div>
    </div>

    <script>
        let btcChartCtx = document.getElementById('btcChart').getContext('2d');
        let balChartCtx = document.getElementById('balanceChart').getContext('2d');
        let btcChart, balChart;
        let balanceChartWindow = 100;

        function applyBalanceChartRange(chart, labels) {
            if (!chart || !Array.isArray(labels) || labels.length === 0) return;
            const xScale = chart.options.scales.x;
            if (!balanceChartWindow || labels.length <= balanceChartWindow) {
                xScale.min = undefined;
                xScale.max = undefined;
                return;
            }
            xScale.min = Math.max(0, labels.length - balanceChartWindow);
            xScale.max = labels.length - 1;
        }

        function setBalanceChartRange(size) {
            balanceChartWindow = size;
            if (!balChart) return;
            applyBalanceChartRange(balChart, balChart.data.labels || []);
            balChart.update('none');
        }

        function resetBalanceChartZoom() {
            if (!balChart) return;
            if (typeof balChart.resetZoom === 'function') {
                balChart.resetZoom();
            }
            applyBalanceChartRange(balChart, balChart.data.labels || []);
            balChart.update('none');
        }

        function initCharts() {
            try {
                if (typeof Chart === 'undefined') {
                    console.warn("Chart.js not loaded. Charts will be disabled.");
                    return;
                }
                btcChart = new Chart(btcChartCtx, {
                    type: 'line',
                    data: {
                        labels: Array.from({length: 60}, (_, i) => i + "s"),
                        datasets: [
                            {
                                label: 'BTC/USD (Chainlink)',
                                data: [],
                                borderColor: '#eab308',
                                borderWidth: 2,
                                tension: 0.1,
                                pointRadius: 0
                            }
                        ]
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: { legend: { display: false } },
                        scales: {
                            x: { display: false },
                            y: { grid: { color: '#374151' }, ticks: { color: '#9ca3af', font: { size: 10 } } }
                        }
                    }
                });

                balChart = new Chart(balChartCtx, {
                    type: 'line',
                    data: {
                        labels: ['Start'],
                        datasets: [
                            {
                                label: '5M Engine (USDC Balance)',
                                data: [100.0],
                                borderColor: '#3b82f6',
                                borderWidth: 2,
                                tension: 0.2,
                                fill: false,
                                pointRadius: 0,
                                pointHoverRadius: 3
                            }
                        ]
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: {
                            legend: { display: true, labels: { color: '#9ca3af', font: { size: 9 } } },
                            zoom: {
                                limits: { x: { min: 0, minRange: 10 } },
                                pan: { enabled: true, mode: 'x' },
                                zoom: {
                                    wheel: { enabled: true },
                                    pinch: { enabled: true },
                                    drag: { enabled: true, borderColor: '#60a5fa', borderWidth: 1, backgroundColor: 'rgba(96,165,250,0.15)' },
                                    mode: 'x'
                                }
                            }
                        },
                        scales: {
                            x: { grid: { color: '#374151' }, ticks: { color: '#9ca3af', font: { size: 9 }, autoSkip: true, maxTicksLimit: 8 } },
                            y: { grid: { color: '#374151' }, ticks: { color: '#9ca3af', font: { size: 9 } } }
                        }
                    }
                });
                applyBalanceChartRange(balChart, balChart.data.labels || []);
            } catch (err) {
                console.error("Error drawing Chart.js graph:", err);
            }
        }

        function erf(x) {
            let a1 =  0.254829592;
            let a2 = -0.284496736;
            let a3 =  1.421413741;
            let a4 = -1.453152027;
            let a5 =  1.061405429;
            let p  =  0.3275911;
            let sign = 1;
            if (x < 0) { sign = -1; }
            x = Math.abs(x);
            let t = 1.0/(1.0 + p*x);
            let y = 1.0 - (((((a5*t + a4)*t) + a3)*t + a2)*t + a1)*t*Math.exp(-x*x);
            return sign*y;
        }

        function calculateTheoProb(startP, currentP, remaining, dailyVol) {
            if (!startP || !currentP || startP <= 1000 || currentP <= 1000) return 0.5;
            if (remaining <= 0) return currentP >= startP ? 1.0 : 0.0;
            let volSec = dailyVol / Math.sqrt(86400);
            // Expiration Volatility Floor (HFT Pinning Risk Protection)
            let sigmaStd = Math.max(volSec * Math.sqrt(remaining), 0.0008);
            if (sigmaStd <= 0) return currentP >= startP ? 1.0 : 0.0;
            let d1 = Math.log(currentP / startP) / sigmaStd;
            return 0.5 * (1.0 + erf(d1 / Math.sqrt(2.0)));
        }

        function shortToken(token) {
            if (!token) return "-";
            return token.length > 18 ? `${token.slice(0, 10)}...${token.slice(-6)}` : token;
        }

        function formatShanghaiIsoTime(isoTs) {
            if (!isoTs) return "";
            return new Date(isoTs).toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' });
        }

        function formatOracleTimestamp(ts) {
            if (!ts) return "";
            return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' });
        }

        function renderPrediction(prefix, pred, priceReady) {
            const sideEl = document.getElementById(`prediction${prefix}Side`);
            const probEl = document.getElementById(`prediction${prefix}Prob`);
            const confEl = document.getElementById(`prediction${prefix}Confidence`);
            const trendEl = document.getElementById(`prediction${prefix}Trend`);
            const edgeEl = document.getElementById(`prediction${prefix}Edge`);
            const reasonEl = document.getElementById(`prediction${prefix}Reason`);
            if (!sideEl || !pred || !pred.ready || !priceReady) {
                if (sideEl) sideEl.innerText = "WAIT";
                if (probEl) probEl.innerText = "-";
                if (confEl) confEl.innerText = "-";
                if (trendEl) trendEl.innerText = "-";
                if (edgeEl) edgeEl.innerText = "-";
                if (reasonEl) reasonEl.innerText = pred && pred.reason ? pred.reason : "Waiting for Chainlink + Polymarket data...";
                return;
            }
            const side = pred.predicted_side || "NEUTRAL";
            const upProb = pred.up_probability || 0.5;
            const edge = side === "DOWN" ? pred.edge_down : pred.edge_up;
            const trendChange = pred.trend_change_usd || 0;
            sideEl.innerText = side;
            sideEl.className = side === "UP" ? "font-mono font-black text-blue-400" : (side === "DOWN" ? "font-mono font-black text-red-400" : "font-mono font-black text-gray-400");
            probEl.innerText = `${(upProb * 100).toFixed(1)}%`;
            confEl.innerText = `${((pred.confidence || 0) * 100).toFixed(0)}%`;
            trendEl.innerText = `${pred.trend_label || "FLAT"} ${trendChange >= 0 ? "+" : ""}${trendChange.toFixed(2)}`;
            edgeEl.innerText = `${edge >= 0 ? "+" : ""}${(edge * 100).toFixed(1)}%`;
            edgeEl.className = edge >= 0 ? "font-bold text-emerald-400" : "font-bold text-gray-400";
            reasonEl.innerText = pred.reason || "-";
        }

        function renderLiveStatus(status) {
            const badge = document.getElementById('liveStatus5m');
            const toggle = document.getElementById('liveToggle5m');
            const detail = document.getElementById('liveDetail5m');
            if (!badge || !toggle || !detail) return;
            const ready = !!status.ready;
            const markets = status.allowed_markets || [];
            const enabled = !!status.enabled && ready && markets.includes('5m');
            toggle.checked = enabled;
            badge.innerText = enabled ? 'ON' : (status.enabled && !ready ? 'NOT READY' : 'OFF');
            badge.className = enabled ? 'font-mono text-emerald-300 font-bold' : (status.enabled && !ready ? 'font-mono text-yellow-300 font-bold' : 'font-mono text-gray-400');
            detail.innerText = `configured=${status.configured ? 'yes' : 'no'} | sdk=${status.sdk_available ? 'ok' : 'missing'} | api=${status.api_key || '-'} | order=${status.order_type || 'FOK'} | max=${status.max_order_usdc || '-'} USDC | markets=${markets.join(',') || '-'}`;
        }

        async function toggleLiveTrading(enabled) {
            try {
                const response = await fetch('/api/live/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled, market_key: '5m' })
                });
                const body = await response.json();
                if (!response.ok) {
                    alert(body.error || '真实交易开关更新失败');
                    renderLiveStatus(body.status || {});
                    return;
                }
                renderLiveStatus(body);
            } catch (error) {
                alert(`真实交易开关更新失败: ${error}`);
            }
        }

        async function fetchStatus() {
            try {
                const response = await fetch('/api/status/5m');
                const data = await response.json();
                
                let btc_price = data.current_btc_price;
                let vol = data.config.daily_volatility;
                let e5m = data.engine;
                renderLiveStatus(data.live_trading || {});
                let btcReady = e5m.price_status === "ok" && btc_price > 1000;
                let strikeReady = e5m.start_price_status === "ok" && e5m.start_btc_price > 1000;
                let priceReady = btcReady && strikeReady;

                // 1. Update 5M Block
                document.getElementById('title5m').innerText = e5m.active_event_title;
                document.getElementById('strike5m').innerText = e5m.start_btc_price > 1000 ? `$${e5m.start_btc_price.toLocaleString('en-US', {minimumFractionDigits: 2})}` : '等待 Polymarket Strike';
                document.getElementById('strike5m').title = e5m.start_price_status === "ok" ? `${e5m.start_price_source_name || 'Polymarket Strike'} @ ${formatShanghaiIsoTime(e5m.polymarket_event_start_time) || '-'}` : (e5m.start_price_error || 'Polymarket Strike unavailable');
                document.getElementById('strikeSource5m').innerText = e5m.polymarket_event_start_time ? `Polymarket start: ${formatShanghaiIsoTime(e5m.polymarket_event_start_time)}` : 'Polymarket start: -';
                document.getElementById('btcCompare5m').innerText = btcReady ? `$${btc_price.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}` : '等待 BTC';
                document.getElementById('btcCompare5m').title = btcReady ? `${e5m.price_source_name || 'Chainlink BTC/USD'} @ ${formatOracleTimestamp(e5m.price_timestamp) || '-'}` : (e5m.price_error || 'BTC price unavailable');
                document.getElementById('btcCompareSource5m').innerText = btcReady ? `${e5m.price_source_name || 'Chainlink BTC/USD'}` : 'Chainlink: -';
                document.getElementById('bal5m').innerText = `$${e5m.wallet_balance.toFixed(2)} USDC`;
                document.getElementById('pmUrl5m').href = e5m.active_event_url || '#';
                document.getElementById('pmUrl5m').innerText = e5m.active_event_slug ? `Polymarket: ${e5m.active_event_slug}` : 'Polymarket: -';
                document.getElementById('gammaUrl5m').href = e5m.gamma_api_url || '#';
                document.getElementById('gammaUrl5m').innerText = 'Gamma API: events?slug';
                document.getElementById('clobTokens5m').innerText = `CLOB token: UP ${shortToken(e5m.up_token_id)} / DOWN ${shortToken(e5m.down_token_id)}`;
                document.getElementById('priceSource5m').href = e5m.price_source_url || 'https://data.chain.link/streams/btc-usd';
                let priceUpdate5m = e5m.price_timestamp ? ` | update ${formatOracleTimestamp(e5m.price_timestamp)}` : '';
                document.getElementById('priceSource5m').innerText = btcReady ? `${e5m.price_source_name || 'Chainlink BTC/USD'}${priceUpdate5m}` : `Chainlink BTC/USD: ${e5m.price_error || 'unavailable'}`;
                
                let min_5m = Math.floor(e5m.remaining_seconds / 60);
                let sec_5m = e5m.remaining_seconds % 60;
                document.getElementById('time5m').innerText = `${min_5m.toString().padStart(2,'0')}m ${sec_5m.toString().padStart(2,'0')}s`;
                
                let h5m_up = e5m.holdings.up;
                let h5m_down = e5m.holdings.down;
                if (h5m_up > 0) document.getElementById('hold5m').innerHTML = `<span class="text-blue-400">持有 UP: ${h5m_up.toFixed(1)}份</span> (@$${e5m.buy_price.toFixed(2)})`;
                else if (h5m_down > 0) document.getElementById('hold5m').innerHTML = `<span class="text-red-400">持有 DOWN: ${h5m_down.toFixed(1)}份</span> (@$${e5m.buy_price.toFixed(2)})`;
                else document.getElementById('hold5m').innerText = "空仓 (No holdings)";

                // Prob & Orderbook 5M
                let pred5m = data.prediction || {};
                renderPrediction('5m', pred5m, priceReady);
                let p_5m_up = pred5m.ready ? pred5m.up_probability : calculateTheoProb(e5m.start_btc_price, btc_price, e5m.remaining_seconds, vol);
                let p_5m_down = 1.0 - p_5m_up;
                document.getElementById('theo5mUp').innerText = priceReady ? `Algo: ${(p_5m_up * 100).toFixed(1)}%` : '等待 Chainlink';
                document.getElementById('theo5mDown').innerText = priceReady ? `Algo: ${(p_5m_down * 100).toFixed(1)}%` : '等待 Chainlink';
                document.getElementById('bid5mUp').innerText = `$${e5m.up_bid.toFixed(2)}`;
                document.getElementById('ask5mUp').innerText = `$${e5m.up_ask.toFixed(2)}`;
                document.getElementById('bid5mDown').innerText = `$${e5m.down_bid.toFixed(2)}`;
                document.getElementById('ask5mDown').innerText = `$${e5m.down_ask.toFixed(2)}`;
                
                // Indicators 5M (Trigger window: final 15 minutes / 900s)
                let upGuard5m = e5m.up_ask >= e5m.min_entry_ask && p_5m_up >= e5m.min_model_probability && btc_price >= e5m.start_btc_price;
                let downGuard5m = e5m.down_ask >= e5m.min_entry_ask && p_5m_down >= e5m.min_model_probability && btc_price <= e5m.start_btc_price;
                let tradingRemaining5m = e5m.remaining_seconds - 60;
                let executionOpen5m = tradingRemaining5m <= 75 && tradingRemaining5m > 5;
                let trig_5m_up = (priceReady && executionOpen5m && upGuard5m && (p_5m_up - e5m.up_ask >= e5m.sniper_prob_threshold) && e5m.up_ask <= e5m.sniper_ask_cap);
                let trig_5m_down = (priceReady && executionOpen5m && downGuard5m && (p_5m_down - e5m.down_ask >= e5m.sniper_prob_threshold) && e5m.down_ask <= e5m.sniper_ask_cap);
                let indicator_5m = document.getElementById('upEdge');
                if (e5m.pending_orders_count > 0) { indicator_5m.innerText = "订单排队中"; indicator_5m.className = "text-yellow-400 font-bold animate-pulse"; }
                else if (trig_5m_up) { indicator_5m.innerText = "触发 UP 狙击!"; indicator_5m.className = "text-green-400 font-bold animate-pulse"; }
                else if (trig_5m_down) { indicator_5m.innerText = "触发 DOWN 狙击!"; indicator_5m.className = "text-red-400 font-bold animate-pulse"; }
                else if (priceReady && tradingRemaining5m <= 5) { indicator_5m.innerText = "交易关闭保护"; indicator_5m.className = "text-orange-400 font-bold"; }
                else if (priceReady && !executionOpen5m) { indicator_5m.innerText = "等待可下单窗口"; indicator_5m.className = "text-gray-500 font-medium"; }
                else { indicator_5m.innerText = priceReady ? "监控中" : "等待 Chainlink"; indicator_5m.className = "text-gray-500 font-medium"; }

                // Parameters display
                document.getElementById('param5mProb').innerText = `${(e5m.sniper_prob_threshold * 100).toFixed(1)}%`;
                document.getElementById('param5mAsk').innerText = `$${e5m.sniper_ask_cap.toFixed(2)}`;
                document.getElementById('param5mTP').innerText = e5m.tp_price > 0 ? `$${Number(e5m.tp_price).toFixed(3)}` : (e5m.tp_pct > 0 ? `兼容旧比例 ${(e5m.tp_pct * 100).toFixed(0)}%` : '禁用');
                document.getElementById('param5mSL').innerText = e5m.sl_price > 0 ? `$${Number(e5m.sl_price).toFixed(3)}` : (e5m.sl_pct > 0 ? `兼容旧比例 ${(e5m.sl_pct * 100).toFixed(0)}%` : '禁用');

                // General status
                document.getElementById('btcPriceText').innerText = btcReady ? `$${btc_price.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}` : 'Chainlink unavailable';

                // Update charts defensively
                try {
                    if (btcChart) {
                        let btcHistory = data.btc_price_history || [];
                        btcChart.data.labels = btcHistory.map((_, i) => `${i + 1}`);
                        btcChart.data.datasets[0].data = btcHistory;
                        btcChart.update('none');
                    }
                } catch (e) {}

                try {
                    if (balChart) {
                        balChart.data.labels = e5m.capital_history.map((_, i) => "R" + i);
                        balChart.data.datasets[0].data = e5m.capital_history;
                        applyBalanceChartRange(balChart, balChart.data.labels || []);
                        balChart.update('none');
                    }
                } catch (e) {}

                // Render trade history ledger for 5M
                let ledger5m = document.getElementById('tradeLedger5M');
                let trades5m = data.trade_history;
                if (trades5m.length > 0) {
                    ledger5m.innerHTML = trades5m.map(t => {
                        let status = t.status || "";
                        let statusColor = status === "WON" || status.includes("TAKE_PROFIT") ? "text-green-400 font-bold" : (status === "LOST" || status.includes("STOP_LOSS") ? "text-red-500" : "text-yellow-500");
                        let pnlColor = t.pnl > 0 ? "text-green-400 font-bold" : (t.pnl < 0 ? "text-red-500" : "text-gray-300");
                        
                        let min = Math.floor(t.second / 60);
                        let sec = t.second % 60;
                        let formatted_time = `${min.toString().padStart(2,'0')}m ${sec.toString().padStart(2,'0')}s`;
                        
                        // Live / Exit Price calculation
                        let exit_val = "-";
                        if (t.status === "PENDING_SETTLEMENT") {
                            exit_val = "等待官方结算";
                        } else if (t.exit_price) {
                            exit_val = `$${t.exit_price.toFixed(3)} (CLOB)`;
                        } else if (t.status === "WON") {
                            exit_val = "$1.00";
                        } else if (t.status === "LOST") {
                            exit_val = "$0.00";
                        } else {
                            let live_bid = t.type === "UP" ? e5m.up_bid : e5m.down_bid;
                            exit_val = `$${live_bid.toFixed(2)} (实时)`;
                        }
                        
                        let order_time = t.time_str || "-";
                        let polymarket_url = `https://polymarket.com/event/${t.slug}`;
                        let slug_short = t.slug ? t.slug.replace("bitcoin-up-or-down-", "").replace("btc-updown-", "") : "链接";
                        let shownSize = t.original_size || t.requested_size || t.size || 0;
                        let shownContracts = t.original_contracts || t.contracts || 0;
                        
                        return `
                            <tr class="hover:bg-gray-800 transition">
                                <td class="p-2 border-b border-gray-800 font-bold">#${t.round_id}</td>
                                <td class="p-2 border-b border-gray-800 text-gray-400">${order_time}</td>
                                <td class="p-2 border-b border-gray-800">
                                    <a href="${polymarket_url}" target="_blank" class="text-purple-400 hover:underline font-semibold">${slug_short} 🔗</a>
                                </td>
                                <td class="p-2 border-b border-gray-800 text-gray-500">${formatted_time}</td>
                                <td class="p-2 border-b border-gray-800 font-bold ${t.type === "UP" ? "text-blue-400" : "text-red-400"}">${t.type}</td>
                                <td class="p-2 border-b border-gray-800">$${t.price.toFixed(3)}</td>
                                <td class="p-2 border-b border-gray-800 font-semibold text-purple-300">${exit_val}</td>
                                <td class="p-2 border-b border-gray-800">$${shownSize.toFixed(2)}</td>
                                <td class="p-2 border-b border-gray-800">${shownContracts.toFixed(1)}</td>
                                <td class="p-2 border-b border-gray-800 ${statusColor}">${t.status}</td>
                                <td class="p-2 border-b border-gray-800 text-right ${pnlColor}">${t.pnl >= 0 ? "+" : ""}$${t.pnl.toFixed(2)}</td>
                            </tr>
                        `;
                    }).join("");
                } else {
                    ledger5m.innerHTML = `<tr><td colspan="11" class="p-4 text-center text-gray-500">暂无 5M 交易记录...</td></tr>`;
                }

                // Update Round labels
                document.getElementById('round5mText').innerText = e5m.round_id;

                // API connectivity indicator
                let apiIndicator = document.getElementById('apiStatusIndicator');
                if (e5m.active_event_resolved) {
                    apiIndicator.innerText = "● Polymarket API 已连通";
                    apiIndicator.className = "text-xs bg-green-950 text-green-400 px-3 py-1.5 rounded border border-green-800 font-bold";
                } else {
                    apiIndicator.innerText = "○ API 连接中/限频重试...";
                    apiIndicator.className = "text-xs bg-red-950 text-red-400 px-3 py-1.5 rounded border border-red-800 font-bold animate-pulse";
                }

                // Render optimization details
                let rep = data.optimization;
                document.getElementById('optStatus').innerText = rep.status;
                document.getElementById('optTime').innerText = rep.last_optimized_time;
                document.getElementById('optProb').innerText = rep.best_prob_threshold ? `${(rep.best_prob_threshold * 100).toFixed(0)}%` : "-";
                document.getElementById('optAskCap').innerText = rep.best_ask_cap ? `$${rep.best_ask_cap.toFixed(2)}` : "-";
                document.getElementById('optMinModel').innerText = rep.best_min_model_probability ? `${(rep.best_min_model_probability * 100).toFixed(0)}%` : "-";
                document.getElementById('optMinEntry').innerText = rep.best_min_entry_ask ? `$${rep.best_min_entry_ask.toFixed(2)}` : "-";
                document.getElementById('optTPSL').innerText = (rep.best_tp_price ? `$${rep.best_tp_price.toFixed(3)}` : '无') + ' / ' + (rep.best_sl_price ? `$${rep.best_sl_price.toFixed(3)}` : '无');
                document.getElementById('optScore').innerText = rep.best_score !== undefined ? rep.best_score.toFixed(2) : "-";
                document.getElementById('optROI').innerText = rep.backtest_roi ? `${rep.backtest_roi.toFixed(1)}%` : "-";
                document.getElementById('optTrades').innerText = rep.backtest_trades !== undefined ? `${rep.backtest_trades} 次` : "-";

                // Live Logs list
                let logBox = document.getElementById('logBox');
                if (data.live_logs && data.live_logs.length > 0) {
                    logBox.innerHTML = data.live_logs.map(log => {
                        let colorClass = "text-gray-300";
                        if (log.includes("✅")) colorClass = "text-green-400 font-semibold";
                        if (log.includes("❌") || log.includes("😭")) colorClass = "text-red-400";
                        if (log.includes("🎯")) colorClass = "text-yellow-400 font-semibold";
                        if (log.includes("🏁")) colorClass = "text-blue-400 font-bold border-b border-gray-800 pb-1";
                        return `<div class="${colorClass}">${log}</div>`;
                    }).join("");
                    logBox.scrollTop = 0;
                }
            } catch (error) {
                console.error("Error fetching live simulation status:", error);
            }
        }

        async function triggerOptimization() {
            document.getElementById('optStatus').innerText = "Backtesting...";
            try {
                const response = await fetch('/api/optimize/5m', { method: 'POST' });
                const res = await response.json();
                if (res.status === "success") {
                    alert("🚀 5-Minute (5M) 尾部狙击参数网格寻优完成！已自动将最优解应用于当前 5M 引擎。");
                    fetchConfig();
                    fetchStatus();
                }
            } catch (error) {
                console.error("Error in optimization:", error);
            }
        }

        async function fetchConfig() {
            try {
                const response = await fetch('/api/config/5m');
                const config = await response.json();
                
                let form = document.getElementById('configForm');
                form.elements['execution_delay'].value = config.execution_delay;
                form.elements['daily_volatility'].value = config.daily_volatility * 100;
                form.elements['optimization_interval_seconds'].value = config.optimization_interval_seconds || 3600;
                form.elements['prob'].value = config.prob * 100;
                form.elements['ask'].value = config.ask;
                form.elements['position_mode'].value = config.position_mode || 'dynamic';
                form.elements['fixed_size'].value = config.fixed_size || 20.0;
                form.elements['tp_price'].value = config.tp_price || 0;
                form.elements['sl_price'].value = config.sl_price || 0;
            } catch (error) {
                console.error("Error fetching config:", error);
            }
        }

        async function applyConfig(event) {
            event.preventDefault();
            let form = event.target;
            
            let configPayload = {
                execution_delay: parseFloat(form.elements['execution_delay'].value),
                daily_volatility: parseFloat(form.elements['daily_volatility'].value) / 100.0,
                optimization_interval_seconds: parseFloat(form.elements['optimization_interval_seconds'].value || 3600),
                prob: parseFloat(form.elements['prob'].value) / 100.0,
                ask: parseFloat(form.elements['ask'].value),
                position_mode: form.elements['position_mode'].value,
                fixed_size: parseFloat(form.elements['fixed_size'].value),
                tp_price: parseFloat(form.elements['tp_price'].value || 0),
                sl_price: parseFloat(form.elements['sl_price'].value || 0)
            };

            try {
                const response = await fetch('/api/config/5m', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(configPayload)
                });
                const res = await response.json();
                if (res.status === "success") {
                    alert("✅ 5M 狙击参数及全局设置热更成功！");
                    fetchConfig();
                    fetchStatus();
                }
            } catch (error) {
                console.error("Error applying config:", error);
            }
        }

        async function resetSimulation() {
            if (confirm("⚠️ 确定要重置当前 5M 账户本金和全部模拟交易账本吗？")) {
                try {
                    await fetch('/api/reset', { method: 'POST' });
                    alert("🔄 5M 和 15M 独立对账净值及所有历史单据已恢复出厂设置。");
                    fetchStatus();
                } catch (e) {}
            }
        }

        window.onload = async () => {
            initCharts();
            await fetchConfig();
            await fetchStatus();
            setInterval(fetchStatus, 1000);
        };
    </script>
</body>
</html>
"""

# ==============================================================================
#                       WEB DASHBOARD HTML FOR 15-MINUTE
# ==============================================================================
WEB_DASHBOARD_15M_HTML = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>⏱️ 15-Minute - Polymarket 极速期权狙击终端</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <!-- Use fast, stable Chinese BootCDN mirror for Chart.js to avoid rate limits or DNS blockage in China -->
    <script src="https://cdn.bootcdn.net/ajax/libs/Chart.js/3.9.1/chart.min.js"></script>
    <script src="https://cdn.bootcdn.net/ajax/libs/hammer.js/2.0.8/hammer.min.js"></script>
    <script src="https://cdn.bootcdn.net/ajax/libs/chartjs-plugin-zoom/1.2.1/chartjs-plugin-zoom.min.js"></script>
</head>
<body class="bg-gray-900 text-gray-100 font-sans">
    <div class="container mx-auto p-4 max-w-7xl">
        <!-- Header & Navigation -->
        <header class="mb-6 border-b border-gray-800 pb-4">
            <div class="flex flex-col md:flex-row justify-between items-start md:items-center space-y-4 md:space-y-0">
                <div class="flex items-center space-x-3">
                    <span class="text-3xl">⏱️</span>
                    <div>
                        <h1 class="text-2xl font-bold bg-gradient-to-r from-purple-400 to-indigo-500 bg-clip-text text-transparent">Polymarket 15-Minute 极速狙击控制台</h1>
                        <p class="text-xs text-gray-400">正在读取：当前 Chainlink BTC/USD 源 — <span class="font-mono text-yellow-500 font-bold" id="btcPriceText">$-.--</span></p>
                    </div>
                </div>
                <div class="flex items-center space-x-3">
                    <button onclick="resetSimulation()" class="bg-red-600 hover:bg-red-700 text-white text-xs px-3 py-1.5 rounded font-bold transition">🔄 重置账户本金</button>
                    <span id="apiStatusIndicator" class="text-xs bg-green-950 text-green-400 px-3 py-1.5 rounded border border-green-800 font-bold">● Polymarket API 已连通</span>
                </div>
            </div>
            
            <!-- Sleek Tab Navigation -->
            <nav class="flex justify-between items-center mt-4">
                <div class="flex space-x-2">
                    <a href="/5m" class="bg-gray-800 text-gray-400 hover:text-white hover:bg-gray-700 text-xs px-4 py-2 rounded-lg font-bold transition border border-gray-700">⏱️ 5-Minute (5M) 宏观狙击舱</a>
                    <a href="/15m" class="bg-purple-600 text-white text-xs px-4 py-2 rounded-lg font-bold transition border border-purple-500">⏱️ 15-Minute (15M) 极速狙击舱</a>
                </div>
                <a href="/logout" class="bg-gray-900 border border-red-950 hover:bg-red-950/60 text-red-400 text-xs px-3 py-1.5 rounded-lg font-bold transition">🔒 安全退出</a>
            </nav>
        </header>

        <!-- Active Event Info Bar -->
        <div class="bg-gray-800 p-4 rounded-xl border border-purple-900/60 flex justify-between items-center text-sm mb-6">
            <div>
                <span class="text-xxs text-purple-400 block font-bold uppercase tracking-wider">⏱️ ACTIVE 15-MINUTE CONTRACT</span>
                <span id="title15m" class="font-bold text-gray-200">获取中...</span>
                <div class="mt-2 grid grid-cols-1 md:grid-cols-2 gap-1 text-xxs font-mono">
                    <a id="pmUrl15m" href="#" target="_blank" class="text-purple-300 hover:underline truncate">Polymarket: -</a>
                    <a id="gammaUrl15m" href="#" target="_blank" class="text-blue-300 hover:underline truncate">Gamma API: -</a>
                    <span id="clobTokens15m" class="text-gray-400 truncate">CLOB token: -</span>
                    <a id="priceSource15m" href="https://data.chain.link/streams/btc-usd" target="_blank" class="text-emerald-300 hover:underline truncate">Chainlink: waiting</a>
                </div>
            </div>
            <div class="grid grid-cols-2 gap-4 text-right">
                <div>
                    <span class="text-xxs text-gray-400 block font-semibold">Strike 行权价格:</span>
                    <span id="strike15m" class="font-mono font-bold text-green-400">$0.00</span>
                    <span id="strikeSource15m" class="text-xxs text-gray-500 block max-w-52 truncate">Polymarket: -</span>
                </div>
                <div>
                    <span class="text-xxs text-gray-400 block font-semibold">BTC 最新价格:</span>
                    <span id="btcCompare15m" class="font-mono font-bold text-yellow-400">$0.00</span>
                    <span id="btcCompareSource15m" class="text-xxs text-gray-500 block max-w-52 truncate">Chainlink: -</span>
                </div>
            </div>
        </div>

        <!-- Main Workspace -->
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-6 mb-6">
            <!-- Left Panel: Engine Panel -->
            <div class="bg-gray-800 p-5 rounded-xl border border-purple-900 space-y-4 lg:col-span-2">
                <div class="flex justify-between items-center border-b border-gray-700 pb-2">
                    <h2 class="text-md font-bold text-purple-400 flex items-center space-x-2">
                        <span>📊</span>
                        <span>15分钟期权狙击舱 (15M Engine)</span>
                    </h2>
                    <span id="downEdge" class="text-xs text-gray-500 font-medium">监控中</span>
                    <span id="bal15m" class="bg-purple-950 text-purple-300 font-mono text-xs px-2.5 py-1 rounded border border-purple-800 font-bold">$100.00 USDC</span>
                </div>

                <!-- Live Pricing & Orderbook -->
                <div class="grid grid-cols-2 gap-4">
                    <!-- UP Yes -->
                    <div class="bg-gray-900 p-4 rounded border border-gray-800 text-xs space-y-2">
                        <div class="flex justify-between font-bold border-b border-gray-800 pb-1">
                            <span class="text-blue-400">UP 合约 (YES)</span>
                            <span id="theo15mUp" class="font-mono text-gray-400">-%</span>
                        </div>
                        <div class="grid grid-cols-2 gap-1 text-center font-mono text-xxs">
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Bid (买价)</span>
                                <span id="bid15mUp" class="font-bold text-green-400">-</span>
                            </div>
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Ask (卖价)</span>
                                <span id="ask15mUp" class="font-bold text-red-400">-</span>
                            </div>
                        </div>
                    </div>
                    <!-- DOWN No -->
                    <div class="bg-gray-900 p-4 rounded border border-gray-800 text-xs space-y-2">
                        <div class="flex justify-between font-bold border-b border-gray-800 pb-1">
                            <span class="text-red-400">DOWN 合约 (NO)</span>
                            <span id="theo15mDown" class="font-mono text-gray-400">-%</span>
                        </div>
                        <div class="grid grid-cols-2 gap-1 text-center font-mono text-xxs">
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Bid (买价)</span>
                                <span id="bid15mDown" class="font-bold text-green-400">-</span>
                            </div>
                            <div class="bg-gray-800 p-1.5 rounded">
                                <span class="text-gray-500 block">Ask (卖价)</span>
                                <span id="ask15mDown" class="font-bold text-red-400">-</span>
                            </div>
                        </div>
                    </div>
                </div>

                <div class="grid grid-cols-2 gap-4 text-xs font-mono">
                    <div class="bg-gray-900 p-3 rounded border border-gray-800">
                        <span class="text-gray-500 block text-xxs">本轮15m到期倒计时 (Target <= 225s)</span>
                        <span id="time15m" class="text-md font-bold text-purple-400">00m 00s</span>
                    </div>
                    <div class="bg-gray-900 p-3 rounded border border-gray-800">
                        <span class="text-gray-500 block text-xxs">当前持仓及成本均价</span>
                        <span id="hold15m" class="text-md font-bold text-gray-200">无持仓</span>
                    </div>
                </div>

                <div class="bg-gray-900/70 p-4 rounded-lg border border-gray-700/70 text-xs space-y-3">
                    <div class="flex justify-between items-center border-b border-gray-800 pb-2">
                        <span class="font-bold text-cyan-300">Algo Prediction</span>
                        <span id="prediction15mSide" class="font-mono font-black text-gray-400">WAIT</span>
                    </div>
                    <div class="grid grid-cols-2 md:grid-cols-4 gap-2 font-mono">
                        <div>
                            <span class="text-gray-500 block text-xxs">UP Prob</span>
                            <span id="prediction15mProb" class="font-bold text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">Confidence</span>
                            <span id="prediction15mConfidence" class="font-bold text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">BTC Trend</span>
                            <span id="prediction15mTrend" class="font-bold text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">Edge vs Ask</span>
                            <span id="prediction15mEdge" class="font-bold text-gray-200">-</span>
                        </div>
                    </div>
                    <div id="prediction15mReason" class="text-xxs text-gray-500 font-mono truncate">Waiting for Chainlink + Polymarket data...</div>
                </div>

                <!-- Parameter Overview -->
                <div class="bg-gray-900/60 p-4 rounded-lg border border-gray-700/60 text-xs space-y-2.5">
                    <h3 class="font-semibold text-gray-400 block border-b border-gray-800 pb-1">⚙️ 15M 狙击参数实时状态</h3>
                    <div class="grid grid-cols-4 gap-2">
                        <div>
                            <span class="text-gray-500 block text-xxs">最低套利差 (Edge)</span>
                            <span id="param15mProb" class="font-bold font-mono text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">最大买入价 (Max Ask)</span>
                            <span id="param15mAsk" class="font-bold font-mono text-gray-200">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">止盈比例</span>
                            <span id="param15mTP" class="font-bold font-mono text-emerald-400">-</span>
                        </div>
                        <div>
                            <span class="text-gray-500 block text-xxs">止损比例</span>
                            <span id="param15mSL" class="font-bold font-mono text-red-400">-</span>
                        </div>
                    </div>
                </div>
            </div>

            <!-- Right Panel: Config Controls -->
            <div class="bg-gray-800 p-5 rounded-xl border border-gray-700 space-y-4">
                <h3 class="text-sm font-bold text-yellow-500 border-b border-gray-700 pb-2 mb-3">🛠️ 15M 引擎参数修改</h3>
                <form id="configForm" onsubmit="applyConfig(event)" class="space-y-4 text-xs">
                    <div class="grid grid-cols-3 gap-4">
                        <div>
                            <label class="block text-xxs text-gray-400 mb-1 font-semibold">🛑 链上执行延迟 (秒)</label>
                            <input type="number" name="execution_delay" step="0.1" min="0" max="10" class="w-full bg-gray-900 border border-gray-700 rounded p-2 text-gray-100 focus:outline-none">
                        </div>
                        <div>
                            <label class="block text-xxs text-gray-400 mb-1 font-semibold">⚡ 日度波动率 (%)</label>
                            <input type="number" name="daily_volatility" step="0.05" min="0.05" max="25.0" class="w-full bg-gray-900 border border-gray-700 rounded p-2 text-gray-100 focus:outline-none">
                        </div>
                        <div>
                            <label class="block text-xxs text-gray-400 mb-1 font-semibold">🤖 寻优间隔 (秒)</label>
                            <input type="number" name="optimization_interval_seconds" step="60" min="60" max="86400" class="w-full bg-gray-900 border border-gray-700 rounded p-2 text-gray-100 focus:outline-none">
                        </div>
                    </div>
                    
                    <div class="border-t border-gray-800 pt-3">
                        <span class="text-xxs text-purple-400 font-bold uppercase tracking-wider block mb-2">⏱️ 15M 局部规则</span>
                        <div class="grid grid-cols-2 gap-3">
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">最低套利差 (%)</label>
                                <input type="number" name="prob" step="0.1" min="0.1" max="25.0" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                            </div>
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">最大买入价 ($)</label>
                                <input type="number" name="ask" step="0.01" min="0.1" max="0.99" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                            </div>
                        </div>
                    </div>
                    
                    <div class="border-t border-gray-800 pt-3">
                        <span class="text-xxs text-emerald-400 font-bold uppercase tracking-wider block mb-2">🛡️ 动态止盈止损 (按价格，0 = 禁用)</span>
                        <div class="grid grid-cols-2 gap-3">
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">止盈价 ($)</label>
                                <input type="number" name="tp_price" step="0.001" min="0" max="1" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none" placeholder="例如 0.95">
                            </div>
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">止损价 ($)</label>
                                <input type="number" name="sl_price" step="0.001" min="0" max="1" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none" placeholder="例如 0.10">
                            </div>
                        </div>
                    </div>

                    <div class="border-t border-gray-800 pt-3">
                        <span class="text-xxs text-yellow-500 font-bold uppercase tracking-wider block mb-2">💸 头寸控制模式</span>
                        <div class="grid grid-cols-2 gap-3">
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">模式选择</label>
                                <select name="position_mode" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                                    <option value="dynamic">复利比例 (20%)</option>
                                    <option value="fixed">固定下单金额</option>
                                </select>
                            </div>
                            <div>
                                <label class="block text-xxs text-gray-500 mb-1">固定下单金额 ($, 模拟/真实共用)</label>
                                <input type="number" name="fixed_size" step="0.01" min="0.1" max="1000" class="w-full bg-gray-900 border border-gray-700 rounded p-1.5 text-gray-100 focus:outline-none">
                            </div>
                        </div>
                    </div>

                    <button type="submit" class="w-full bg-yellow-600 hover:bg-yellow-700 text-gray-950 font-black py-2.5 rounded transition uppercase text-xxs">💾 保存并应用 15M 核心参数</button>
                </form>

                <div class="bg-gray-900 border border-emerald-800/70 rounded-lg p-4 text-xs space-y-3">
                    <div class="flex justify-between items-center border-b border-gray-800 pb-2">
                        <span class="font-bold text-emerald-300">Real Trading Switch</span>
                        <span id="liveStatus15m" class="font-mono text-gray-400">OFF</span>
                    </div>
                    <label class="flex justify-between items-center cursor-pointer select-none gap-3">
                        <span class="text-gray-300">Allow 15M signals to submit real CLOB orders</span>
                        <input id="liveToggle15m" type="checkbox" class="h-4 w-4 accent-emerald-500" onchange="toggleLiveTrading(this.checked)">
                    </label>
                    <div id="liveDetail15m" class="text-xxs text-gray-500 font-mono break-all">Loading live account status...</div>
                    <a href="/live-orders" class="block text-center bg-emerald-700 hover:bg-emerald-600 text-white font-bold py-2 rounded transition">View Real Orders</a>
                </div>
            </div>
        </div>

        <!-- Charts Grid -->
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
            <div class="bg-gray-800 p-5 rounded-xl border border-gray-700">
                <h4 class="text-xs font-bold text-yellow-500 mb-2">📈 Chainlink BTC/USD Feed 走势 (秒级实时)</h4>
                <div class="h-44">
                    <canvas id="btcChart"></canvas>
                </div>
            </div>
            <div class="bg-gray-800 p-5 rounded-xl border border-gray-700">
                <h4 class="text-xs font-bold text-green-400 mb-2">📊 15M Engine 账户本金对账曲线 (USDC)</h4>
                <div class="flex flex-wrap gap-2 mb-3 text-xxs">
                    <button onclick="setBalanceChartRange(50)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">近50点</button>
                    <button onclick="setBalanceChartRange(100)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">近100点</button>
                    <button onclick="setBalanceChartRange(250)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">近250点</button>
                    <button onclick="setBalanceChartRange(null)" class="bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded">全部</button>
                    <button onclick="resetBalanceChartZoom()" class="bg-purple-700 hover:bg-purple-600 px-2 py-1 rounded">重置缩放</button>
                </div>
                <div class="h-44">
                    <canvas id="balanceChart"></canvas>
                </div>
            </div>
        </div>

        <!-- Bottom Panel: Ledgers & Optimizer & Logs -->
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
            <!-- Offline Backtester & Auto-Optimizer -->
            <div class="bg-gray-800 p-6 rounded-xl border border-gray-700">
                <h2 class="text-sm font-bold text-yellow-500 border-b border-gray-700 pb-2 mb-3">🤖 离线回测与网格参数寻优</h2>
                <div class="space-y-4 text-xs">
                    <div class="bg-gray-900 p-3 rounded border border-gray-700 space-y-2">
                        <div class="flex justify-between border-b border-gray-800 pb-1 font-bold">
                            <span>寻优状态:</span>
                            <span id="optStatus" class="text-yellow-400 font-semibold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>上次寻优时间:</span>
                            <span id="optTime" class="font-mono text-gray-300">Never</span>
                        </div>
                        <div class="flex justify-between flex-wrap">
                            <span>最优胜率阈值:</span>
                            <span id="optProb" class="font-mono text-green-400 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最优买入限价:</span>
                            <span id="optAskCap" class="font-mono text-green-400 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最低模型概率:</span>
                            <span id="optMinModel" class="font-mono text-cyan-300 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最低买入价:</span>
                            <span id="optMinEntry" class="font-mono text-cyan-300 font-bold">-</span>
                        </div>
                        <div class="flex justify-between">
                            <span>最优止盈/止损:</span>
                            <span id="optTPSL" class="font-mono text-emerald-400 font-bold">- / -</span>
                        </div>
                        <div class="flex justify-between text-gray-400">
                            <span>综合评分:</span>
                            <span id="optScore" class="font-mono">-</span>
                        </div>
                        <div class="flex justify-between border-t border-gray-800 pt-1 text-gray-400">
                            <span>回测最佳 ROI:</span>
                            <span id="optROI" class="font-mono">-</span>
                        </div>
                        <div class="flex justify-between text-gray-400">
                            <span>回测交易次数:</span>
                            <span id="optTrades" class="font-mono">-</span>
                        </div>
                    </div>
                    <button onclick="triggerOptimization()" class="w-full bg-purple-600 hover:bg-purple-700 text-white font-bold py-2 rounded transition text-xxs uppercase">⚡ 调入 15M ALGO tick log 进行网格寻优</button>
                </div>
            </div>

            <!-- Trade Ledger 15M -->
            <div class="bg-gray-800 p-6 rounded-xl border border-purple-900 space-y-4 lg:col-span-2">
                <h2 class="text-sm font-bold text-purple-400 border-b border-gray-700 pb-2 flex justify-between items-center">
                    <span>📜 15M 模拟交易期权对账单 (独立回测记录)</span>
                    <span class="text-xxs bg-purple-950 px-2 py-0.5 rounded text-purple-300 font-mono">轮次: #<span id="round15mText">1</span></span>
                </h2>
                <div class="overflow-x-auto bg-gray-900 rounded border border-gray-700 h-44 overflow-y-auto">
                    <table class="w-full text-xs text-left text-gray-300 font-mono">
                        <thead class="bg-gray-800 text-gray-400 uppercase sticky top-0 border-b border-gray-700">
                            <tr>
                                <th class="p-2">轮次</th>
                                <th class="p-2">下单时间</th>
                                <th class="p-2">市场 (Polymarket 链接)</th>
                                <th class="p-2">倒计时时间</th>
                                <th class="p-2">类型</th>
                                <th class="p-2">买价</th>
                                <th class="p-2">实时/退出价</th>
                                <th class="p-2">本金</th>
                                <th class="p-2">份额</th>
                                <th class="p-2">结果</th>
                                <th class="p-2 text-right">净利润</th>
                            </tr>
                        </thead>
                        <tbody id="tradeLedger15M" class="divide-y divide-gray-800">
                            <tr>
                                <td colspan="11" class="p-4 text-center text-gray-500">暂无 15M 交易记录...</td>
                            </tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </div>

        <!-- Logs box -->
        <div class="bg-gray-800 p-6 rounded-xl border border-gray-700 mt-6">
            <h2 class="text-sm font-bold text-gray-300 border-b border-gray-700 pb-2 mb-3">🔔 15-Minute 极速狙击高频交易日志</h2>
            <div id="logBox" class="h-40 overflow-y-auto font-mono text-xs text-gray-300 space-y-1.5 bg-gray-900 p-4 rounded border border-gray-700">
                <div class="text-gray-500">正在等待事件数据...</div>
            </div>
        </div>
    </div>

    <script>
        let btcChartCtx = document.getElementById('btcChart').getContext('2d');
        let balChartCtx = document.getElementById('balanceChart').getContext('2d');
        let btcChart, balChart;
        let balanceChartWindow = 100;

        function applyBalanceChartRange(chart, labels) {
            if (!chart || !Array.isArray(labels) || labels.length === 0) return;
            const xScale = chart.options.scales.x;
            if (!balanceChartWindow || labels.length <= balanceChartWindow) {
                xScale.min = undefined;
                xScale.max = undefined;
                return;
            }
            xScale.min = Math.max(0, labels.length - balanceChartWindow);
            xScale.max = labels.length - 1;
        }

        function setBalanceChartRange(size) {
            balanceChartWindow = size;
            if (!balChart) return;
            applyBalanceChartRange(balChart, balChart.data.labels || []);
            balChart.update('none');
        }

        function resetBalanceChartZoom() {
            if (!balChart) return;
            if (typeof balChart.resetZoom === 'function') {
                balChart.resetZoom();
            }
            applyBalanceChartRange(balChart, balChart.data.labels || []);
            balChart.update('none');
        }

        function initCharts() {
            try {
                if (typeof Chart === 'undefined') {
                    console.warn("Chart.js not loaded. Charts will be disabled.");
                    return;
                }
                btcChart = new Chart(btcChartCtx, {
                    type: 'line',
                    data: {
                        labels: Array.from({length: 60}, (_, i) => i + "s"),
                        datasets: [
                            {
                                label: 'BTC/USD (Chainlink)',
                                data: [],
                                borderColor: '#a855f7',
                                borderWidth: 2,
                                tension: 0.1,
                                pointRadius: 0
                            }
                        ]
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: { legend: { display: false } },
                        scales: {
                            x: { display: false },
                            y: { grid: { color: '#374151' }, ticks: { color: '#9ca3af', font: { size: 10 } } }
                        }
                    }
                });

                balChart = new Chart(balChartCtx, {
                    type: 'line',
                    data: {
                        labels: ['Start'],
                        datasets: [
                            {
                                label: '15M Engine (USDC Balance)',
                                data: [100.0],
                                borderColor: '#a855f7',
                                borderWidth: 2,
                                tension: 0.2,
                                fill: false,
                                pointRadius: 0,
                                pointHoverRadius: 3
                            }
                        ]
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        plugins: {
                            legend: { display: true, labels: { color: '#9ca3af', font: { size: 9 } } },
                            zoom: {
                                limits: { x: { min: 0, minRange: 10 } },
                                pan: { enabled: true, mode: 'x' },
                                zoom: {
                                    wheel: { enabled: true },
                                    pinch: { enabled: true },
                                    drag: { enabled: true, borderColor: '#c084fc', borderWidth: 1, backgroundColor: 'rgba(192,132,252,0.15)' },
                                    mode: 'x'
                                }
                            }
                        },
                        scales: {
                            x: { grid: { color: '#374151' }, ticks: { color: '#9ca3af', font: { size: 9 }, autoSkip: true, maxTicksLimit: 8 } },
                            y: { grid: { color: '#374151' }, ticks: { color: '#9ca3af', font: { size: 9 } } }
                        }
                    }
                });
                applyBalanceChartRange(balChart, balChart.data.labels || []);
            } catch (err) {
                console.error("Error drawing Chart.js graph:", err);
            }
        }

        function erf(x) {
            let a1 =  0.254829592;
            let a2 = -0.284496736;
            let a3 =  1.421413741;
            let a4 = -1.453152027;
            let a5 =  1.061405429;
            let p  =  0.3275911;
            let sign = 1;
            if (x < 0) { sign = -1; }
            x = Math.abs(x);
            let t = 1.0/(1.0 + p*x);
            let y = 1.0 - (((((a5*t + a4)*t) + a3)*t + a2)*t + a1)*t*Math.exp(-x*x);
            return sign*y;
        }

        function calculateTheoProb(startP, currentP, remaining, dailyVol) {
            if (!startP || !currentP || startP <= 1000 || currentP <= 1000) return 0.5;
            if (remaining <= 0) return currentP >= startP ? 1.0 : 0.0;
            let volSec = dailyVol / Math.sqrt(86400);
            // Expiration Volatility Floor (HFT Pinning Risk Protection)
            let sigmaStd = Math.max(volSec * Math.sqrt(remaining), 0.0008);
            if (sigmaStd <= 0) return currentP >= startP ? 1.0 : 0.0;
            let d1 = Math.log(currentP / startP) / sigmaStd;
            return 0.5 * (1.0 + erf(d1 / Math.sqrt(2.0)));
        }

        function shortToken(token) {
            if (!token) return "-";
            return token.length > 18 ? `${token.slice(0, 10)}...${token.slice(-6)}` : token;
        }

        function formatShanghaiIsoTime(isoTs) {
            if (!isoTs) return "";
            return new Date(isoTs).toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' });
        }

        function formatOracleTimestamp(ts) {
            if (!ts) return "";
            return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' });
        }

        function renderPrediction(prefix, pred, priceReady) {
            const sideEl = document.getElementById(`prediction${prefix}Side`);
            const probEl = document.getElementById(`prediction${prefix}Prob`);
            const confEl = document.getElementById(`prediction${prefix}Confidence`);
            const trendEl = document.getElementById(`prediction${prefix}Trend`);
            const edgeEl = document.getElementById(`prediction${prefix}Edge`);
            const reasonEl = document.getElementById(`prediction${prefix}Reason`);
            if (!sideEl || !pred || !pred.ready || !priceReady) {
                if (sideEl) sideEl.innerText = "WAIT";
                if (probEl) probEl.innerText = "-";
                if (confEl) confEl.innerText = "-";
                if (trendEl) trendEl.innerText = "-";
                if (edgeEl) edgeEl.innerText = "-";
                if (reasonEl) reasonEl.innerText = pred && pred.reason ? pred.reason : "Waiting for Chainlink + Polymarket data...";
                return;
            }
            const side = pred.predicted_side || "NEUTRAL";
            const upProb = pred.up_probability || 0.5;
            const edge = side === "DOWN" ? pred.edge_down : pred.edge_up;
            const trendChange = pred.trend_change_usd || 0;
            sideEl.innerText = side;
            sideEl.className = side === "UP" ? "font-mono font-black text-blue-400" : (side === "DOWN" ? "font-mono font-black text-red-400" : "font-mono font-black text-gray-400");
            probEl.innerText = `${(upProb * 100).toFixed(1)}%`;
            confEl.innerText = `${((pred.confidence || 0) * 100).toFixed(0)}%`;
            trendEl.innerText = `${pred.trend_label || "FLAT"} ${trendChange >= 0 ? "+" : ""}${trendChange.toFixed(2)}`;
            edgeEl.innerText = `${edge >= 0 ? "+" : ""}${(edge * 100).toFixed(1)}%`;
            edgeEl.className = edge >= 0 ? "font-bold text-emerald-400" : "font-bold text-gray-400";
            reasonEl.innerText = pred.reason || "-";
        }

        function renderLiveStatus(status) {
            const badge = document.getElementById('liveStatus15m');
            const toggle = document.getElementById('liveToggle15m');
            const detail = document.getElementById('liveDetail15m');
            if (!badge || !toggle || !detail) return;
            const ready = !!status.ready;
            const markets = status.allowed_markets || [];
            const enabled = !!status.enabled && ready && markets.includes('15m');
            toggle.checked = enabled;
            badge.innerText = enabled ? 'ON' : (status.enabled && !ready ? 'NOT READY' : 'OFF');
            badge.className = enabled ? 'font-mono text-emerald-300 font-bold' : (status.enabled && !ready ? 'font-mono text-yellow-300 font-bold' : 'font-mono text-gray-400');
            detail.innerText = `configured=${status.configured ? 'yes' : 'no'} | sdk=${status.sdk_available ? 'ok' : 'missing'} | api=${status.api_key || '-'} | order=${status.order_type || 'FOK'} | max=${status.max_order_usdc || '-'} USDC | markets=${markets.join(',') || '-'}`;
        }

        async function toggleLiveTrading(enabled) {
            try {
                const response = await fetch('/api/live/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled, market_key: '15m' })
                });
                const body = await response.json();
                if (!response.ok) {
                    alert(body.error || 'Live trading switch update failed');
                    renderLiveStatus(body.status || {});
                    return;
                }
                renderLiveStatus(body);
            } catch (error) {
                alert(`Live trading switch update failed: ${error}`);
            }
        }

        async function fetchStatus() {
            try {
                const response = await fetch('/api/status/15m');
                const data = await response.json();
                
                let btc_price = data.current_btc_price;
                let vol = data.config.daily_volatility;
                let e15m = data.engine;
                renderLiveStatus(data.live_trading || {});
                let btcReady = e15m.price_status === "ok" && btc_price > 1000;
                let strikeReady = e15m.start_price_status === "ok" && e15m.start_btc_price > 1000;
                let priceReady = btcReady && strikeReady;

                // Update 15M Block
                document.getElementById('title15m').innerText = e15m.active_event_title;
                document.getElementById('strike15m').innerText = e15m.start_btc_price > 1000 ? `$${e15m.start_btc_price.toLocaleString('en-US', {minimumFractionDigits: 2})}` : '等待 Polymarket Strike';
                document.getElementById('strike15m').title = e15m.start_price_status === "ok" ? `${e15m.start_price_source_name || 'Polymarket Strike'} @ ${formatShanghaiIsoTime(e15m.polymarket_event_start_time) || '-'}` : (e15m.start_price_error || 'Polymarket Strike unavailable');
                document.getElementById('strikeSource15m').innerText = e15m.polymarket_event_start_time ? `Polymarket start: ${formatShanghaiIsoTime(e15m.polymarket_event_start_time)}` : 'Polymarket start: -';
                document.getElementById('btcCompare15m').innerText = btcReady ? `$${btc_price.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}` : '等待 BTC';
                document.getElementById('btcCompare15m').title = btcReady ? `${e15m.price_source_name || 'Chainlink BTC/USD'} @ ${formatOracleTimestamp(e15m.price_timestamp) || '-'}` : (e15m.price_error || 'BTC price unavailable');
                document.getElementById('btcCompareSource15m').innerText = btcReady ? `${e15m.price_source_name || 'Chainlink BTC/USD'}` : 'Chainlink: -';
                document.getElementById('bal15m').innerText = `$${e15m.wallet_balance.toFixed(2)} USDC`;
                document.getElementById('pmUrl15m').href = e15m.active_event_url || '#';
                document.getElementById('pmUrl15m').innerText = e15m.active_event_slug ? `Polymarket: ${e15m.active_event_slug}` : 'Polymarket: -';
                document.getElementById('gammaUrl15m').href = e15m.gamma_api_url || '#';
                document.getElementById('gammaUrl15m').innerText = 'Gamma API: events?slug';
                document.getElementById('clobTokens15m').innerText = `CLOB token: UP ${shortToken(e15m.up_token_id)} / DOWN ${shortToken(e15m.down_token_id)}`;
                document.getElementById('priceSource15m').href = e15m.price_source_url || 'https://data.chain.link/streams/btc-usd';
                let priceUpdate15m = e15m.price_timestamp ? ` | update ${formatOracleTimestamp(e15m.price_timestamp)}` : '';
                document.getElementById('priceSource15m').innerText = btcReady ? `${e15m.price_source_name || 'Chainlink BTC/USD'}${priceUpdate15m}` : `Chainlink BTC/USD: ${e15m.price_error || 'unavailable'}`;
                
                let min_15m = Math.floor(e15m.remaining_seconds / 60);
                let sec_15m = e15m.remaining_seconds % 60;
                document.getElementById('time15m').innerText = `${min_15m.toString().padStart(2,'0')}m ${sec_15m.toString().padStart(2,'0')}s`;
                
                let h15m_up = e15m.holdings.up;
                let h15m_down = e15m.holdings.down;
                if (h15m_up > 0) document.getElementById('hold15m').innerHTML = `<span class="text-blue-400">持有 UP: ${h15m_up.toFixed(1)}份</span> (@$${e15m.buy_price.toFixed(2)})`;
                else if (h15m_down > 0) document.getElementById('hold15m').innerHTML = `<span class="text-red-400">持有 DOWN: ${h15m_down.toFixed(1)}份</span> (@$${e15m.buy_price.toFixed(2)})`;
                else document.getElementById('hold15m').innerText = "空仓 (No holdings)";

                // Prob & Orderbook 15M
                let pred15m = data.prediction || {};
                renderPrediction('15m', pred15m, priceReady);
                let p_15m_up = pred15m.ready ? pred15m.up_probability : calculateTheoProb(e15m.start_btc_price, btc_price, e15m.remaining_seconds, vol);
                let p_15m_down = 1.0 - p_15m_up;
                document.getElementById('theo15mUp').innerText = priceReady ? `Algo: ${(p_15m_up * 100).toFixed(1)}%` : '等待 Chainlink';
                document.getElementById('theo15mDown').innerText = priceReady ? `Algo: ${(p_15m_down * 100).toFixed(1)}%` : '等待 Chainlink';
                document.getElementById('bid15mUp').innerText = `$${e15m.up_bid.toFixed(2)}`;
                document.getElementById('ask15mUp').innerText = `$${e15m.up_ask.toFixed(2)}`;
                document.getElementById('bid15mDown').innerText = `$${e15m.down_bid.toFixed(2)}`;
                document.getElementById('ask15mDown').innerText = `$${e15m.down_ask.toFixed(2)}`;
                
                // Indicators 15M (Trigger window: final 3.75 minutes / 225s)
                let upGuard15m = e15m.up_ask >= e15m.min_entry_ask && p_15m_up >= e15m.min_model_probability && btc_price >= e15m.start_btc_price;
                let downGuard15m = e15m.down_ask >= e15m.min_entry_ask && p_15m_down >= e15m.min_model_probability && btc_price <= e15m.start_btc_price;
                let tradingRemaining15m = e15m.remaining_seconds - 300;
                let executionOpen15m = tradingRemaining15m <= 225 && tradingRemaining15m > 5;
                let trig_15m_up = (priceReady && executionOpen15m && upGuard15m && (p_15m_up - e15m.up_ask >= e15m.sniper_prob_threshold) && e15m.up_ask <= e15m.sniper_ask_cap);
                let trig_15m_down = (priceReady && executionOpen15m && downGuard15m && (p_15m_down - e15m.down_ask >= e15m.sniper_prob_threshold) && e15m.down_ask <= e15m.sniper_ask_cap);
                let indicator_15m = document.getElementById('downEdge');
                if (e15m.pending_orders_count > 0) { indicator_15m.innerText = "订单排队中"; indicator_15m.className = "text-yellow-400 font-bold animate-pulse"; }
                else if (trig_15m_up) { indicator_15m.innerText = "触发 UP 狙击!"; indicator_15m.className = "text-green-400 font-bold animate-pulse"; }
                else if (trig_15m_down) { indicator_15m.innerText = "触发 DOWN 狙击!"; indicator_15m.className = "text-red-400 font-bold animate-pulse"; }
                else if (priceReady && tradingRemaining15m <= 5) { indicator_15m.innerText = "交易关闭保护"; indicator_15m.className = "text-orange-400 font-bold"; }
                else if (priceReady && !executionOpen15m) { indicator_15m.innerText = "等待可下单窗口"; indicator_15m.className = "text-gray-500 font-medium"; }
                else { indicator_15m.innerText = priceReady ? "监控中" : "等待 Chainlink"; indicator_15m.className = "text-gray-500 font-medium"; }

                // Parameters display
                document.getElementById('param15mProb').innerText = `${(e15m.sniper_prob_threshold * 100).toFixed(1)}%`;
                document.getElementById('param15mAsk').innerText = `$${e15m.sniper_ask_cap.toFixed(2)}`;
                document.getElementById('param15mTP').innerText = e15m.tp_price > 0 ? `$${Number(e15m.tp_price).toFixed(3)}` : (e15m.tp_pct > 0 ? `兼容旧比例 ${(e15m.tp_pct * 100).toFixed(0)}%` : '禁用');
                document.getElementById('param15mSL').innerText = e15m.sl_price > 0 ? `$${Number(e15m.sl_price).toFixed(3)}` : (e15m.sl_pct > 0 ? `兼容旧比例 ${(e15m.sl_pct * 100).toFixed(0)}%` : '禁用');

                // General status
                document.getElementById('btcPriceText').innerText = btcReady ? `$${btc_price.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}` : 'Chainlink unavailable';

                // Update charts defensively
                try {
                    if (btcChart) {
                        let btcHistory = data.btc_price_history || [];
                        btcChart.data.labels = btcHistory.map((_, i) => `${i + 1}`);
                        btcChart.data.datasets[0].data = btcHistory;
                        btcChart.update('none');
                    }
                } catch (e) {}

                try {
                    if (balChart) {
                        balChart.data.labels = e15m.capital_history.map((_, i) => "R" + i);
                        balChart.data.datasets[0].data = e15m.capital_history;
                        applyBalanceChartRange(balChart, balChart.data.labels || []);
                        balChart.update('none');
                    }
                } catch (e) {}

                // Render trade history ledger for 15M
                let ledger15m = document.getElementById('tradeLedger15M');
                let trades15m = data.trade_history;
                if (trades15m.length > 0) {
                    ledger15m.innerHTML = trades15m.map(t => {
                        let status = t.status || "";
                        let statusColor = status === "WON" || status.includes("TAKE_PROFIT") ? "text-green-400 font-bold" : (status === "LOST" || status.includes("STOP_LOSS") ? "text-red-500" : "text-yellow-500");
                        let pnlColor = t.pnl > 0 ? "text-green-400 font-bold" : (t.pnl < 0 ? "text-red-500" : "text-gray-300");
                        
                        let min = Math.floor(t.second / 60);
                        let sec = t.second % 60;
                        let formatted_time = `${min.toString().padStart(2,'0')}m ${sec.toString().padStart(2,'0')}s`;
                        
                        // Live / Exit Price calculation
                        let exit_val = "-";
                        if (t.status === "PENDING_SETTLEMENT") {
                            exit_val = "等待官方结算";
                        } else if (t.exit_price) {
                            exit_val = `$${t.exit_price.toFixed(3)} (CLOB)`;
                        } else if (t.status === "WON") {
                            exit_val = "$1.00";
                        } else if (t.status === "LOST") {
                            exit_val = "$0.00";
                        } else {
                            let live_bid = t.type === "UP" ? e15m.up_bid : e15m.down_bid;
                            exit_val = `$${live_bid.toFixed(2)} (实时)`;
                        }
                        
                        let order_time = t.time_str || "-";
                        let polymarket_url = `https://polymarket.com/event/${t.slug}`;
                        let slug_short = t.slug ? t.slug.replace("bitcoin-up-or-down-", "").replace("btc-updown-", "") : "链接";
                        let shownSize = t.original_size || t.requested_size || t.size || 0;
                        let shownContracts = t.original_contracts || t.contracts || 0;
                        
                        return `
                            <tr class="hover:bg-gray-800 transition">
                                <td class="p-2 border-b border-gray-800 font-bold">#${t.round_id}</td>
                                <td class="p-2 border-b border-gray-800 text-gray-400">${order_time}</td>
                                <td class="p-2 border-b border-gray-800">
                                    <a href="${polymarket_url}" target="_blank" class="text-purple-400 hover:underline font-semibold">${slug_short} 🔗</a>
                                </td>
                                <td class="p-2 border-b border-gray-800 text-gray-500">${formatted_time}</td>
                                <td class="p-2 border-b border-gray-800 font-bold ${t.type === "UP" ? "text-blue-400" : "text-red-400"}">${t.type}</td>
                                <td class="p-2 border-b border-gray-800">$${t.price.toFixed(3)}</td>
                                <td class="p-2 border-b border-gray-800 font-semibold text-purple-300">${exit_val}</td>
                                <td class="p-2 border-b border-gray-800">$${shownSize.toFixed(2)}</td>
                                <td class="p-2 border-b border-gray-800">${shownContracts.toFixed(1)}</td>
                                <td class="p-2 border-b border-gray-800 ${statusColor}">${t.status}</td>
                                <td class="p-2 border-b border-gray-800 text-right ${pnlColor}">${t.pnl >= 0 ? "+" : ""}$${t.pnl.toFixed(2)}</td>
                            </tr>
                        `;
                    }).join("");
                } else {
                    ledger15m.innerHTML = `<tr><td colspan="11" class="p-4 text-center text-gray-500">暂无 15M 交易记录...</td></tr>`;
                }

                // Update Round labels
                document.getElementById('round15mText').innerText = e15m.round_id;

                // API connectivity indicator
                let apiIndicator = document.getElementById('apiStatusIndicator');
                if (e15m.active_event_resolved) {
                    apiIndicator.innerText = "● Polymarket API 已连通";
                    apiIndicator.className = "text-xs bg-green-950 text-green-400 px-3 py-1.5 rounded border border-green-800 font-bold";
                } else {
                    apiIndicator.innerText = "○ API 连接中/限频重试...";
                    apiIndicator.className = "text-xs bg-red-950 text-red-400 px-3 py-1.5 rounded border border-red-800 font-bold animate-pulse";
                }

                // Render optimization details
                let rep = data.optimization;
                document.getElementById('optStatus').innerText = rep.status;
                document.getElementById('optTime').innerText = rep.last_optimized_time;
                document.getElementById('optProb').innerText = rep.best_prob_threshold ? `${(rep.best_prob_threshold * 100).toFixed(0)}%` : "-";
                document.getElementById('optAskCap').innerText = rep.best_ask_cap ? `$${rep.best_ask_cap.toFixed(2)}` : "-";
                document.getElementById('optMinModel').innerText = rep.best_min_model_probability ? `${(rep.best_min_model_probability * 100).toFixed(0)}%` : "-";
                document.getElementById('optMinEntry').innerText = rep.best_min_entry_ask ? `$${rep.best_min_entry_ask.toFixed(2)}` : "-";
                document.getElementById('optTPSL').innerText = (rep.best_tp_price ? `$${rep.best_tp_price.toFixed(3)}` : '无') + ' / ' + (rep.best_sl_price ? `$${rep.best_sl_price.toFixed(3)}` : '无');
                document.getElementById('optScore').innerText = rep.best_score !== undefined ? rep.best_score.toFixed(2) : "-";
                document.getElementById('optROI').innerText = rep.backtest_roi ? `${rep.backtest_roi.toFixed(1)}%` : "-";
                document.getElementById('optTrades').innerText = rep.backtest_trades !== undefined ? `${rep.backtest_trades} 次` : "-";

                // Live Logs list
                let logBox = document.getElementById('logBox');
                if (data.live_logs && data.live_logs.length > 0) {
                    logBox.innerHTML = data.live_logs.map(log => {
                        let colorClass = "text-gray-300";
                        if (log.includes("✅")) colorClass = "text-green-400 font-semibold";
                        if (log.includes("❌") || log.includes("😭")) colorClass = "text-red-400";
                        if (log.includes("🎯")) colorClass = "text-yellow-400 font-semibold";
                        if (log.includes("🏁")) colorClass = "text-blue-400 font-bold border-b border-gray-800 pb-1";
                        return `<div class="${colorClass}">${log}</div>`;
                    }).join("");
                    logBox.scrollTop = 0;
                }
            } catch (error) {
                console.error("Error fetching live simulation status:", error);
            }
        }

        async function triggerOptimization() {
            document.getElementById('optStatus').innerText = "Backtesting...";
            try {
                const response = await fetch('/api/optimize/15m', { method: 'POST' });
                const res = await response.json();
                if (res.status === "success") {
                    alert("🚀 15-Minute (15M) 尾部狙击参数网格寻优完成！已自动将最优解应用于当前 15M 引擎。");
                    fetchConfig();
                    fetchStatus();
                }
            } catch (error) {
                console.error("Error in optimization:", error);
            }
        }

        async function fetchConfig() {
            try {
                const response = await fetch('/api/config/15m');
                const config = await response.json();
                
                let form = document.getElementById('configForm');
                form.elements['execution_delay'].value = config.execution_delay;
                form.elements['daily_volatility'].value = config.daily_volatility * 100;
                form.elements['optimization_interval_seconds'].value = config.optimization_interval_seconds || 3600;
                form.elements['prob'].value = config.prob * 100;
                form.elements['ask'].value = config.ask;
                form.elements['position_mode'].value = config.position_mode || 'dynamic';
                form.elements['fixed_size'].value = config.fixed_size || 20.0;
                form.elements['tp_price'].value = config.tp_price || 0;
                form.elements['sl_price'].value = config.sl_price || 0;
            } catch (error) {
                console.error("Error fetching config:", error);
            }
        }

        async function applyConfig(event) {
            event.preventDefault();
            let form = event.target;
            
            let configPayload = {
                execution_delay: parseFloat(form.elements['execution_delay'].value),
                daily_volatility: parseFloat(form.elements['daily_volatility'].value) / 100.0,
                optimization_interval_seconds: parseFloat(form.elements['optimization_interval_seconds'].value || 3600),
                prob: parseFloat(form.elements['prob'].value) / 100.0,
                ask: parseFloat(form.elements['ask'].value),
                position_mode: form.elements['position_mode'].value,
                fixed_size: parseFloat(form.elements['fixed_size'].value),
                tp_price: parseFloat(form.elements['tp_price'].value || 0),
                sl_price: parseFloat(form.elements['sl_price'].value || 0)
            };

            try {
                const response = await fetch('/api/config/15m', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(configPayload)
                });
                const res = await response.json();
                if (res.status === "success") {
                    alert("✅ 15M 狙击参数及全局设置热更成功！");
                    fetchConfig();
                    fetchStatus();
                }
            } catch (error) {
                console.error("Error applying config:", error);
            }
        }

        async function resetSimulation() {
            if (confirm("⚠️ 确定要重置当前 15M 账户本金和全部模拟交易账本吗？")) {
                try {
                    await fetch('/api/reset', { method: 'POST' });
                    alert("🔄 5M 和 15M 独立对账净值及所有历史单据已恢复出厂设置。");
                    fetchStatus();
                } catch (e) {}
            }
        }

        window.onload = async () => {
            initCharts();
            await fetchConfig();
            await fetchStatus();
            setInterval(fetchStatus, 1000);
        };
    </script>
</body>
</html>
"""

_bg_thread_lock = threading.Lock()
_bg_thread = None


def ensure_background_loop_running():
    global _bg_thread
    with _bg_thread_lock:
        if _bg_thread and _bg_thread.is_alive():
            return
        _bg_thread = threading.Thread(target=run_live_simulation_loop, daemon=True, name="polymarket-live-sim-loop")
        _bg_thread.start()


# Ensure background simulation loop also starts under WSGI servers (gunicorn/uwsgi),
# not only when executed via `python -m polymarket_bot.web_app`.
ensure_background_loop_running()

# ==============================================================================
#                                  ENTRY POINT
# ==============================================================================
if __name__ == "__main__":
    # Start the simulation background thread
    ensure_background_loop_running()
    
    # Start Flask Web Server
    bind_host = os.getenv("POLYMARKET_WEB_HOST", "127.0.0.1")
    bind_port = int(os.getenv("POLYMARKET_WEB_PORT", "5000"))
    app.run(host=bind_host, port=bind_port, debug=False)
