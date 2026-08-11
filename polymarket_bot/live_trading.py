import datetime
import json
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass


LIVE_CONFIG_PATH = os.path.join("data", "polymarket_live_config.json")
LIVE_ORDERS_PATH = os.path.join("data", "live_orders.jsonl")


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _safe_float(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _mask(value, prefix=6, suffix=4):
    if not value:
        return ""
    value = str(value)
    if len(value) <= prefix + suffix:
        return "*" * len(value)
    return f"{value[:prefix]}...{value[-suffix:]}"


def _bool_env(name, default=False):
    raw = os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _load_json_file(path):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}
    return {}


def _write_json_file(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


def _response_to_dict(response):
    if isinstance(response, dict):
        return response
    if hasattr(response, "model_dump"):
        return response.model_dump()
    if hasattr(response, "dict"):
        return response.dict()
    if hasattr(response, "__dict__"):
        return {
            k: v
            for k, v in response.__dict__.items()
            if not k.startswith("_")
        }
    return {"raw": str(response)}


def _find_first_numeric_value(data, keys):
    key_set = {str(k).lower() for k in keys}

    def _walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() in key_set:
                    value = _safe_float(v, None)
                    if value is not None:
                        return value
            for v in node.values():
                found = _walk(v)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _walk(item)
                if found is not None:
                    return found
        return None

    return _walk(data)


def _normalize_usdc_from_base_units(value):
    amount = _safe_float(value, None)
    if amount is None:
        return None
    return amount / 1_000_000.0


def _to_epoch_seconds(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0:
            return None
        if v > 1e15:
            return v / 1_000_000.0
        if v > 1e12:
            return v / 1000.0
        return v
    s = str(value).strip()
    if not s:
        return None
    try:
        return _to_epoch_seconds(float(s))
    except Exception:
        pass
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _epoch_to_iso_utc(epoch_seconds):
    ts = _to_epoch_seconds(epoch_seconds)
    if ts is None:
        return ""
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat()


def _first_str(data, keys, default=""):
    if not isinstance(data, dict):
        return default
    for key in keys:
        value = data.get(key)
        if value is not None and str(value).strip() != "":
            return str(value)
    return default


def _first_float(data, keys, default=0.0):
    if not isinstance(data, dict):
        return default
    for key in keys:
        value = data.get(key)
        parsed = _safe_float(value, None)
        if parsed is not None:
            return parsed
    return default


def _round_price_down(price, tick_size):
    tick = _safe_float(tick_size, 0.01)
    if tick <= 0:
        tick = 0.01
    price = max(tick, min(0.99, _safe_float(price, 0.0)))
    rounded = math.floor((price / tick) + 1e-9) * tick
    decimals = max(0, min(6, len(str(tick).split(".")[-1]) if "." in str(tick) else 0))
    return round(max(tick, min(0.99, rounded)), decimals)


def _round_size_up(size, step=0.01):
    step = _safe_float(step, 0.01)
    if step <= 0:
        step = 0.01
    size = max(0.0, _safe_float(size, 0.0))
    rounded = math.ceil((size / step) - 1e-9) * step
    decimals = max(0, min(6, len(str(step).split(".")[-1]) if "." in str(step) else 0))
    return round(max(step, rounded), decimals)


def _round_size_down(size, step=0.01):
    step = _safe_float(step, 0.01)
    if step <= 0:
        step = 0.01
    size = max(0.0, _safe_float(size, 0.0))
    rounded = math.floor((size / step) + 1e-9) * step
    decimals = max(0, min(6, len(str(step).split(".")[-1]) if "." in str(step) else 0))
    return round(max(0.0, rounded), decimals)


def _decimal_places_from_step(step, fallback=2, max_places=8):
    s = str(step or "")
    if "." not in s:
        return fallback
    frac = s.split(".", 1)[-1].rstrip("0")
    if not frac:
        return fallback
    return max(0, min(max_places, len(frac)))


def _format_fixed(value, places):
    return f"{_safe_float(value, 0.0):.{max(0, int(places))}f}"


def _exception_details(exc):
    details = {
        "type": exc.__class__.__name__,
        "message": str(exc),
    }
    status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        details["status_code"] = status_code
    error_message = getattr(exc, "error_message", None)
    if error_message is not None:
        details["error_message"] = error_message
    body = getattr(exc, "body", None)
    if body is not None:
        details["body"] = body
    return details


@dataclass
class LiveTradingConfig:
    enabled: bool = False
    host: str = "https://clob.polymarket.com"
    chain_id: int = 137
    private_key: str = ""
    api_key: str = ""
    api_secret: str = ""
    api_passphrase: str = ""
    signature_type: int = 3
    funder: str = ""
    order_type: str = "FOK"
    tick_size: str = "0.01"
    neg_risk: bool = False
    max_order_usdc: float = 20.0
    min_order_usdc: float = 1.0
    size_step: float = 0.01
    precision_auto_adjust: bool = True
    precision_auto_adjust_max_deviation_pct: float = 0.15
    allowed_markets: tuple = ("5m",)

    @classmethod
    def load(cls, path=LIVE_CONFIG_PATH):
        data = _load_json_file(path)
        env = os.environ
        allowed_markets = data.get("allowed_markets", ["5m"])
        if isinstance(allowed_markets, str):
            allowed_markets = [m.strip() for m in allowed_markets.split(",") if m.strip()]
        allowed_markets = [m for m in allowed_markets if m in {"5m", "15m"}]
        cfg = cls(
            enabled=_bool_env("POLYMARKET_LIVE_ENABLED", bool(data.get("enabled", False))),
            host=env.get("POLYMARKET_CLOB_HOST", data.get("host", cls.host)),
            chain_id=int(env.get("POLYMARKET_CHAIN_ID", data.get("chain_id", cls.chain_id))),
            private_key=env.get("POLYMARKET_PRIVATE_KEY", data.get("private_key", "")),
            api_key=env.get("POLYMARKET_API_KEY", data.get("api_key", "")),
            api_secret=env.get("POLYMARKET_API_SECRET", data.get("api_secret", "")),
            api_passphrase=env.get("POLYMARKET_API_PASSPHRASE", data.get("api_passphrase", "")),
            signature_type=int(env.get("POLYMARKET_SIGNATURE_TYPE", data.get("signature_type", cls.signature_type))),
            funder=env.get("POLYMARKET_FUNDER", env.get("DEPOSIT_WALLET_ADDRESS", data.get("funder", ""))),
            order_type=str(env.get("POLYMARKET_LIVE_ORDER_TYPE", data.get("order_type", cls.order_type))).upper(),
            tick_size=str(env.get("POLYMARKET_TICK_SIZE", data.get("tick_size", cls.tick_size))),
            neg_risk=_bool_env("POLYMARKET_NEG_RISK", bool(data.get("neg_risk", cls.neg_risk))),
            max_order_usdc=_safe_float(env.get("POLYMARKET_LIVE_MAX_ORDER_USDC", data.get("max_order_usdc", cls.max_order_usdc)), cls.max_order_usdc),
            min_order_usdc=_safe_float(env.get("POLYMARKET_LIVE_MIN_ORDER_USDC", data.get("min_order_usdc", cls.min_order_usdc)), cls.min_order_usdc),
            size_step=_safe_float(env.get("POLYMARKET_LIVE_SIZE_STEP", data.get("size_step", cls.size_step)), cls.size_step),
            precision_auto_adjust=_bool_env("POLYMARKET_LIVE_PRECISION_AUTO_ADJUST", bool(data.get("precision_auto_adjust", cls.precision_auto_adjust))),
            precision_auto_adjust_max_deviation_pct=_safe_float(
                env.get(
                    "POLYMARKET_LIVE_PRECISION_AUTO_ADJUST_MAX_DEVIATION_PCT",
                    data.get("precision_auto_adjust_max_deviation_pct", cls.precision_auto_adjust_max_deviation_pct),
                ),
                cls.precision_auto_adjust_max_deviation_pct,
            ),
            allowed_markets=tuple(allowed_markets or ["5m"]),
        )
        if cfg.order_type not in {"FOK", "FAK"}:
            cfg.order_type = "FOK"
        cfg.precision_auto_adjust_max_deviation_pct = max(0.0, min(1.0, cfg.precision_auto_adjust_max_deviation_pct))
        return cfg

    def credentials_ready(self):
        return all([self.private_key, self.api_key, self.api_secret, self.api_passphrase])

    def public_status(self, sdk_available=True, sdk_error=""):
        return {
            "enabled": self.enabled,
            "ready": self.enabled and self.credentials_ready() and sdk_available,
            "configured": self.credentials_ready(),
            "sdk_available": sdk_available,
            "sdk_error": sdk_error,
            "host": self.host,
            "chain_id": self.chain_id,
            "signature_type": self.signature_type,
            "funder": _mask(self.funder),
            "private_key_configured": bool(self.private_key),
            "api_key": _mask(self.api_key),
            "order_type": self.order_type,
            "tick_size": self.tick_size,
            "neg_risk": self.neg_risk,
            "max_order_usdc": self.max_order_usdc,
            "min_order_usdc": self.min_order_usdc,
            "size_step": self.size_step,
            "precision_auto_adjust": self.precision_auto_adjust,
            "precision_auto_adjust_max_deviation_pct": self.precision_auto_adjust_max_deviation_pct,
            "allowed_markets": list(self.allowed_markets),
            "config_path": LIVE_CONFIG_PATH,
            "orders_path": LIVE_ORDERS_PATH,
        }


class PolymarketLiveTrader:
    def __init__(self, config_path=LIVE_CONFIG_PATH, orders_path=LIVE_ORDERS_PATH):
        self.config_path = config_path
        self.orders_path = orders_path
        self.lock = threading.Lock()
        self._sdk_cache = None
        self._sdk_error = ""
        self._submitted_keys = set()

    def _load_sdk(self):
        if self._sdk_cache is not None:
            return self._sdk_cache
        try:
            from py_clob_client_v2 import ApiCreds, ClobClient, OrderArgs, OrderType, PartialCreateOrderOptions, Side
            from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams, OpenOrderParams, TradeParams

            self._sdk_cache = {
                "ApiCreds": ApiCreds,
                "ClobClient": ClobClient,
                "OrderArgs": OrderArgs,
                "OrderType": OrderType,
                "PartialCreateOrderOptions": PartialCreateOrderOptions,
                "Side": Side,
                "AssetType": AssetType,
                "BalanceAllowanceParams": BalanceAllowanceParams,
                "OpenOrderParams": OpenOrderParams,
                "TradeParams": TradeParams,
            }
            self._sdk_error = ""
            return self._sdk_cache
        except Exception as exc:
            self._sdk_error = str(exc)
            raise RuntimeError(
                "py-clob-client-v2 is not installed or could not be imported. "
                "Install it with: pip install py-clob-client-v2"
            ) from exc

    def get_config(self):
        return LiveTradingConfig.load(self.config_path)

    def update_enabled(self, enabled):
        data = _load_json_file(self.config_path)
        data["enabled"] = bool(enabled)
        self._ensure_config_defaults(data)
        _write_json_file(self.config_path, data)
        return self.status()

    def update_market_enabled(self, market_key, enabled):
        if market_key not in {"5m", "15m"}:
            raise ValueError(f"unsupported live trading market: {market_key}")

        data = _load_json_file(self.config_path)
        self._ensure_config_defaults(data)
        allowed_markets = data.get("allowed_markets", ["5m"])
        if isinstance(allowed_markets, str):
            allowed_markets = [m.strip() for m in allowed_markets.split(",") if m.strip()]
        allowed = [m for m in allowed_markets if m in {"5m", "15m"}]

        if enabled:
            data["enabled"] = True
            if market_key not in allowed:
                allowed.append(market_key)
        else:
            allowed = [m for m in allowed if m != market_key]
            if not allowed:
                data["enabled"] = False

        data["allowed_markets"] = allowed
        _write_json_file(self.config_path, data)
        return self.status()

    def _ensure_config_defaults(self, data):
        if "host" not in data:
            data["host"] = "https://clob.polymarket.com"
        if "chain_id" not in data:
            data["chain_id"] = 137
        if "signature_type" not in data:
            data["signature_type"] = 3
        if "order_type" not in data:
            data["order_type"] = "FOK"
        if "size_step" not in data:
            data["size_step"] = 0.01
        if "allowed_markets" not in data:
            data["allowed_markets"] = ["5m"]

    def status(self):
        cfg = self.get_config()
        sdk_available = True
        sdk_error = ""
        try:
            self._load_sdk()
        except Exception as exc:
            sdk_available = False
            sdk_error = str(exc)
        status = cfg.public_status(sdk_available=sdk_available, sdk_error=sdk_error)
        status.update(self.get_wallet_balance_summary(cfg=cfg, sdk_available=sdk_available))
        return status

    def get_wallet_balance_summary(self, cfg=None, sdk_available=True):
        cfg = cfg or self.get_config()
        summary = {
            "wallet_balance_usdc": None,
            "wallet_allowance_usdc": None,
            "wallet_allowance_unlimited": False,
            "wallet_currency": "USDC",
            "wallet_updated_at": _now_iso(),
            "wallet_error": "",
        }
        if not sdk_available:
            summary["wallet_error"] = "sdk unavailable"
            return summary
        if not cfg.credentials_ready():
            summary["wallet_error"] = "credentials not configured"
            return summary

        try:
            sdk = self._load_sdk()
            client = self._build_client(cfg)
            params = sdk["BalanceAllowanceParams"](asset_type=sdk["AssetType"].COLLATERAL)
            response = client.get_balance_allowance(params=params)
            data = _response_to_dict(response)

            balance_raw = data.get("balance")
            balance = _normalize_usdc_from_base_units(balance_raw)

            allowances = data.get("allowances") or {}
            allowance_values = []
            if isinstance(allowances, dict):
                for raw_value in allowances.values():
                    parsed = _safe_float(raw_value, None)
                    if parsed is not None:
                        allowance_values.append(parsed)
            allowance_raw = max(allowance_values) if allowance_values else None
            allowance_is_unlimited = allowance_raw is not None and allowance_raw >= 1e24
            allowance = None if allowance_is_unlimited else _normalize_usdc_from_base_units(allowance_raw)

            if balance is None:
                balance = _find_first_numeric_value(
                    data,
                    ["available", "available_balance", "usdc_balance", "amount"],
                )
            if allowance is None and not allowance_is_unlimited:
                allowance = _find_first_numeric_value(
                    data,
                    ["allowance", "available_allowance", "max_amount", "approved", "allowance_amount"],
                )

            if balance is not None:
                summary["wallet_balance_usdc"] = balance
            if allowance is not None:
                summary["wallet_allowance_usdc"] = allowance
            summary["wallet_allowance_unlimited"] = allowance_is_unlimited
            summary["wallet_raw"] = data
            if summary["wallet_balance_usdc"] is None:
                summary["wallet_error"] = "balance field not found in response"
        except Exception as exc:
            summary["wallet_error"] = str(exc)
        return summary

    def _build_client(self, cfg):
        sdk = self._load_sdk()
        creds = sdk["ApiCreds"](
            api_key=cfg.api_key,
            api_secret=cfg.api_secret,
            api_passphrase=cfg.api_passphrase,
        )
        kwargs = {
            "host": cfg.host,
            "chain_id": cfg.chain_id,
            "key": cfg.private_key,
            "creds": creds,
        }
        if cfg.signature_type is not None:
            kwargs["signature_type"] = cfg.signature_type
        if cfg.funder:
            kwargs["funder"] = cfg.funder
        return sdk["ClobClient"](**kwargs)

    def _extract_remote_timestamp(self, data):
        return (
            _to_epoch_seconds(
                _first_str(
                    data,
                    [
                        "created_at",
                        "createdAt",
                        "timestamp",
                        "time",
                        "match_time",
                        "matched_at",
                        "updated_at",
                        "last_update",
                    ],
                    default="",
                )
            )
            or _to_epoch_seconds(data.get("created_at") if isinstance(data, dict) else None)
            or _to_epoch_seconds(data.get("timestamp") if isinstance(data, dict) else None)
            or time.time()
        )

    def _build_local_order_indexes(self, limit=3000):
        local_orders = self.recent_orders(limit=limit)
        by_order_id = {}
        by_token = {}
        for row in local_orders:
            oid = str(row.get("order_id") or "").strip()
            if oid and oid not in by_order_id:
                by_order_id[oid] = row
            token_id = str(row.get("token_id") or "").strip()
            if token_id and bool(row.get("success")):
                by_token.setdefault(token_id, []).append(row)
        return local_orders, by_order_id, by_token

    def _build_signal_key(self, mkt_key, eng, contract_type):
        return f"{mkt_key}:{getattr(eng, 'active_event_slug', '')}:{getattr(eng, 'round_id', '')}:{contract_type}"

    def open_contracts_for_signal(self, signal_key, token_id="", limit=5000):
        rows = self.recent_orders(limit=limit)
        total_buys = 0.0
        total_sells = 0.0
        token_id = str(token_id or "")
        for row in reversed(rows):
            if str(row.get("signal_key") or "") != str(signal_key or ""):
                continue
            if token_id and str(row.get("token_id") or "") != token_id:
                continue
            if not bool(row.get("success")):
                continue
            contracts = _safe_float(row.get("contracts"), 0.0)
            if contracts <= 0:
                continue
            side = str(row.get("side") or "").upper()
            if side == "BUY":
                total_buys += contracts
            elif side == "SELL":
                total_sells += contracts
        return max(0.0, round(total_buys - total_sells, 4))

    def _correlate_local_order(self, order_id, token_id, local_by_id, local_by_token):
        if order_id and order_id in local_by_id:
            return local_by_id[order_id]
        if token_id and token_id in local_by_token and local_by_token[token_id]:
            return local_by_token[token_id][0]
        return {}

    def _merge_order_rows(self, current, incoming):
        if not current:
            return dict(incoming)

        merged = dict(current)
        for key, value in incoming.items():
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            if isinstance(value, dict) and not value:
                continue
            if isinstance(value, list) and not value:
                continue
            merged[key] = value

        current_ts = _to_epoch_seconds(current.get("created_at")) or _safe_float(current.get("_sort_ts"), 0.0)
        incoming_ts = _to_epoch_seconds(incoming.get("created_at")) or _safe_float(incoming.get("_sort_ts"), 0.0)
        if current_ts > 0 or incoming_ts > 0:
            merged["_sort_ts"] = max(current_ts, incoming_ts)
            if incoming_ts >= current_ts and incoming.get("created_at"):
                merged["created_at"] = incoming.get("created_at")

        merged["source"] = "merged" if current.get("source") != incoming.get("source") else incoming.get("source", current.get("source", ""))
        if current.get("response") and incoming.get("polymarket_order") and not merged.get("polymarket_order"):
            merged["polymarket_order"] = incoming.get("polymarket_order")
        if incoming.get("response") and current.get("source") == "local_submit":
            merged["response"] = current.get("response")
        return merged

    def _order_merge_key(self, row):
        order_id = str(row.get("order_id") or "").strip()
        if order_id:
            return f"order:{order_id}"
        local_id = str(row.get("local_id") or "").strip()
        if local_id:
            return f"local:{local_id}"
        signal_key = str(row.get("signal_key") or "").strip()
        side = str(row.get("side") or "").strip()
        token_id = str(row.get("token_id") or "").strip()
        created_at = str(row.get("created_at") or "").strip()
        return f"fallback:{signal_key}:{side}:{token_id}:{created_at}"

    def _normalized_order_status(self, row):
        return str(row.get("polymarket_status") or row.get("status") or "").strip().lower()

    def _balance_effect_snapshot(self, row):
        if not bool(row.get("success")):
            return {"balance": 0.0, "allowance": 0.0}

        amount = _safe_float(
            row.get("effective_amount_usdc", row.get("amount_usdc", 0.0)),
            0.0,
        )
        if amount <= 0:
            return {"balance": 0.0, "allowance": 0.0}

        side = str(row.get("side") or "").upper()
        status = self._normalized_order_status(row)
        is_active_buy = status in {"matched", "filled", "live", "open", "submitted", "partially_filled", "partially_matched"}
        is_filled_sell = status in {"matched", "filled", "live", "partially_filled", "partially_matched"}

        if side == "BUY":
            if is_active_buy:
                return {"balance": -amount, "allowance": -amount}
            return {"balance": 0.0, "allowance": 0.0}

        if side == "SELL":
            if is_filled_sell:
                return {"balance": amount, "allowance": 0.0}
            return {"balance": 0.0, "allowance": 0.0}

        return {"balance": 0.0, "allowance": 0.0}

    def annotate_balance_estimates(self, rows, current_wallet_balance=None, current_wallet_allowance=None, wallet_allowance_unlimited=False):
        if not isinstance(rows, list):
            return rows

        running_balance = _safe_float(current_wallet_balance, None)
        running_allowance = None if wallet_allowance_unlimited else _safe_float(current_wallet_allowance, None)
        if running_balance is None:
            for row in rows:
                row["wallet_balance_estimated_after"] = None
                row["wallet_allowance_estimated_after"] = None if not wallet_allowance_unlimited else "UNLIMITED"
            return rows

        for row in rows:
            row["wallet_balance_estimated_after"] = round(running_balance, 4)
            if wallet_allowance_unlimited:
                row["wallet_allowance_estimated_after"] = "UNLIMITED"
            else:
                row["wallet_allowance_estimated_after"] = round(running_allowance, 4) if running_allowance is not None else None

            effect = self._balance_effect_snapshot(row)
            running_balance -= effect["balance"]
            if not wallet_allowance_unlimited and running_allowance is not None:
                running_allowance -= effect["allowance"]

        return rows

    def _normalize_remote_open_order(self, remote, local_match):
        order_id = _first_str(remote, ["id", "order_id", "orderID"])
        token_id = _first_str(remote, ["asset_id", "assetId", "token_id", "tokenId"])
        price = _first_float(remote, ["price", "avg_price", "averagePrice"], 0.0)
        size = _first_float(remote, ["original_size", "size", "amount", "remaining_size"], 0.0)
        matched = _first_float(remote, ["size_matched", "matched_size", "filled_size", "filledSize"], 0.0)
        created_epoch = self._extract_remote_timestamp(remote)
        created_at = _epoch_to_iso_utc(created_epoch)
        local_amount = _safe_float(local_match.get("amount_usdc"), 0.0) if local_match else 0.0
        amount_usdc = local_amount if local_amount > 0 else max(0.0, price * size)
        outcome = str(local_match.get("outcome") or "").upper() if local_match else ""

        return {
            "local_id": local_match.get("local_id", "") if local_match else "",
            "created_at": created_at,
            "signal_key": local_match.get("signal_key", "") if local_match else "",
            "market_key": local_match.get("market_key", ""),
            "market": local_match.get("market", ""),
            "round_id": local_match.get("round_id") if local_match else None,
            "slug": local_match.get("slug", "") if local_match else "",
            "event_url": local_match.get("event_url", "") if local_match else "",
            "outcome": outcome,
            "token_id": token_id,
            "side": _first_str(remote, ["side", "type"], "BUY"),
            "amount_usdc": amount_usdc,
            "effective_amount_usdc": amount_usdc,
            "limit_price": price,
            "contracts": size,
            "order_type": local_match.get("order_type") if local_match else "",
            "tick_size": local_match.get("tick_size") if local_match else "",
            "neg_risk": bool(local_match.get("neg_risk", False)) if local_match else False,
            "paper_trade": local_match.get("paper_trade", {}) if local_match else {},
            "status": _first_str(remote, ["status", "orderStatus"], "open"),
            "success": True,
            "error": "",
            "order_id": order_id,
            "response": remote,
            "polymarket_order": remote,
            "polymarket_status": _first_str(remote, ["status", "orderStatus"], "open"),
            "polymarket_matched_size": matched,
            "polymarket_avg_price": _first_float(remote, ["avg_price", "averagePrice", "price"], 0.0),
            "source": "polymarket_open_order",
            "_sort_ts": created_epoch,
            "_dedupe": f"open:{order_id or token_id}:{created_at}",
        }

    def _extract_trade_order_id(self, trade):
        oid = _first_str(trade, ["order_id", "orderID", "id", "maker_order_id", "taker_order_id"])
        if oid:
            return oid
        maker_orders = trade.get("maker_orders") if isinstance(trade, dict) else None
        if isinstance(maker_orders, list):
            for item in maker_orders:
                if isinstance(item, dict):
                    for k in ["order_id", "orderID", "id"]:
                        v = item.get(k)
                        if v:
                            return str(v)
        return ""

    def _normalize_remote_trade(self, trade, local_match):
        order_id = self._extract_trade_order_id(trade)
        token_id = _first_str(trade, ["asset_id", "assetId", "token_id", "tokenId"])
        price = _first_float(trade, ["price", "avg_price", "averagePrice", "match_price"], 0.0)
        size = _first_float(trade, ["size", "matched_size", "filled_size", "amount", "taker_amount"], 0.0)
        created_epoch = self._extract_remote_timestamp(trade)
        created_at = _epoch_to_iso_utc(created_epoch)
        local_amount = _safe_float(local_match.get("amount_usdc"), 0.0) if local_match else 0.0
        amount_usdc = local_amount if local_amount > 0 else max(0.0, price * size)
        outcome = str(local_match.get("outcome") or "").upper() if local_match else ""

        return {
            "local_id": local_match.get("local_id", "") if local_match else "",
            "created_at": created_at,
            "signal_key": local_match.get("signal_key", "") if local_match else "",
            "market_key": local_match.get("market_key", ""),
            "market": local_match.get("market", ""),
            "round_id": local_match.get("round_id") if local_match else None,
            "slug": local_match.get("slug", "") if local_match else "",
            "event_url": local_match.get("event_url", "") if local_match else "",
            "outcome": outcome,
            "token_id": token_id,
            "side": _first_str(trade, ["side", "taker_side", "type"], "BUY"),
            "amount_usdc": amount_usdc,
            "effective_amount_usdc": amount_usdc,
            "limit_price": price,
            "contracts": size,
            "order_type": local_match.get("order_type") if local_match else "",
            "tick_size": local_match.get("tick_size") if local_match else "",
            "neg_risk": bool(local_match.get("neg_risk", False)) if local_match else False,
            "paper_trade": local_match.get("paper_trade", {}) if local_match else {},
            "status": "filled",
            "success": True,
            "error": "",
            "order_id": order_id,
            "response": trade,
            "polymarket_order": trade,
            "polymarket_status": "filled",
            "polymarket_matched_size": size,
            "polymarket_avg_price": price,
            "source": "polymarket_trade_fill",
            "_sort_ts": created_epoch,
            "_dedupe": f"trade:{_first_str(trade, ['id', 'trade_id'], order_id or token_id)}:{created_at}",
        }

    def _append_order(self, order):
        os.makedirs(os.path.dirname(self.orders_path), exist_ok=True)
        with open(self.orders_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(order, ensure_ascii=False) + "\n")

    def recent_orders(self, limit=200):
        if not os.path.exists(self.orders_path):
            return []
        rows = []
        try:
            with open(self.orders_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        continue
        except Exception:
            return []
        return list(reversed(rows[-max(1, int(limit)):]))

    def recent_orders_with_polymarket(self, limit=200, include_polymarket=False):
        local_orders = self.recent_orders(limit=limit)
        if not include_polymarket:
            return local_orders

        cfg = self.get_config()
        if not cfg.enabled or not cfg.credentials_ready():
            return local_orders

        try:
            sdk = self._load_sdk()
            client = self._build_client(cfg)
        except Exception:
            return local_orders

        _, local_by_id, local_by_token = self._build_local_order_indexes(limit=max(500, limit * 8))

        rows = []
        errors = []

        for local in local_orders:
            row = dict(local)
            created_ts = _to_epoch_seconds(row.get("created_at")) or time.time()
            row.setdefault("source", "local_submit")
            row["_sort_ts"] = created_ts
            row["_dedupe"] = f"local:{row.get('local_id') or row.get('signal_key') or row.get('created_at')}:{row.get('status', '')}"
            rows.append(row)

        try:
            open_orders = client.get_open_orders(params=sdk["OpenOrderParams"](), only_first_page=False)
            for remote in (open_orders or []):
                remote_data = _response_to_dict(remote)
                order_id = _first_str(remote_data, ["id", "order_id", "orderID"])
                token_id = _first_str(remote_data, ["asset_id", "assetId", "token_id", "tokenId"])
                local_match = self._correlate_local_order(order_id, token_id, local_by_id, local_by_token)
                rows.append(self._normalize_remote_open_order(remote_data, local_match))
        except Exception as exc:
            errors.append(f"open_orders: {exc}")

        try:
            trade_params = sdk["TradeParams"](maker_address=cfg.funder or None)
            cursor = None
            max_trade_pages = 8
            max_trade_rows = max(200, limit * 6)
            for _ in range(max_trade_pages):
                page = client.get_trades_paginated(params=trade_params, next_cursor=cursor)
                page_trades = page.get("trades") or []
                for trade in page_trades:
                    trade_data = _response_to_dict(trade)
                    order_id = self._extract_trade_order_id(trade_data)
                    token_id = _first_str(trade_data, ["asset_id", "assetId", "token_id", "tokenId"])
                    local_match = self._correlate_local_order(order_id, token_id, local_by_id, local_by_token)
                    rows.append(self._normalize_remote_trade(trade_data, local_match))
                cursor = page.get("next_cursor")
                if not cursor or str(cursor) == "LTE=" or len(rows) >= max_trade_rows:
                    break
        except Exception as exc:
            errors.append(f"trades: {exc}")

        merged_rows = {}
        merge_order = []
        for row in sorted(rows, key=lambda r: _safe_float(r.get("_sort_ts"), 0.0), reverse=True):
            key = self._order_merge_key(row)
            if key in merged_rows:
                merged_rows[key] = self._merge_order_rows(merged_rows[key], row)
            else:
                merged_rows[key] = dict(row)
                merge_order.append(key)

        deduped = []
        for key in sorted(merge_order, key=lambda item: _safe_float(merged_rows[item].get("_sort_ts"), 0.0), reverse=True):
            row = merged_rows[key]
            row.pop("_sort_ts", None)
            row.pop("_dedupe", None)
            if errors:
                row["polymarket_error"] = " | ".join(errors)
            deduped.append(row)
            if len(deduped) >= max(1, int(limit)):
                break

        return deduped if deduped else local_orders

    def submit_buy(self, *, mkt_key, eng, contract_type, limit_price, amount_usdc, validation, paper_trade=None):
        cfg = self.get_config()
        signal_key = self._build_signal_key(mkt_key, eng, contract_type)
        if mkt_key not in cfg.allowed_markets:
            return {"ok": False, "reason": f"live trading not allowed for {mkt_key}"}

        token_id = getattr(eng, f"{contract_type}_token_id", "")
        rounded_limit = _round_price_down(limit_price, getattr(eng, "minimum_tick_size", cfg.tick_size) or cfg.tick_size)
        requested_amount_usdc = min(_safe_float(amount_usdc, 0.0), cfg.max_order_usdc)
        hard_min_order_usdc = max(1.0, cfg.min_order_usdc)
        precision_adjusted = False
        precision_adjustment = {}

        # Polymarket marketable BUY precision rule:
        # - maker amount (USDC) max 2 decimals
        # - taker amount (shares) max 4 decimals
        # Build size in integer 1e-4 share units and enforce maker amount lands on cents.
        price_cents = int(round(rounded_limit * 100))
        raw_contracts = (requested_amount_usdc / rounded_limit) if rounded_limit > 0 else 0.0
        if price_cents <= 0 or rounded_limit <= 0:
            contracts = _round_size_up(raw_contracts, cfg.size_step)
            contracts_units = max(1, int(round(contracts * 10_000)))
            effective_amount_usdc = round(contracts * rounded_limit, 2)
        else:
            size_units_scale = 10_000  # taker max 4 decimals
            cfg_step_units = max(1, int(round(max(0.0001, _safe_float(cfg.size_step, 0.01)) * size_units_scale)))
            precision_step_units = size_units_scale // math.gcd(price_cents, size_units_scale)
            step_units = (cfg_step_units * precision_step_units) // math.gcd(cfg_step_units, precision_step_units)

            target_units = max(1, int(math.ceil(raw_contracts * size_units_scale - 1e-9)))
            up_units = max(step_units, int(math.ceil(target_units / step_units) * step_units))
            down_units = int(math.floor(target_units / step_units) * step_units)
            if down_units < step_units:
                down_units = step_units

            candidates = []
            for units in {up_units, down_units}:
                amount = (price_cents * units) / 1_000_000.0
                candidates.append((units, amount))

            valid = [
                (units, amount)
                for units, amount in candidates
                if (amount >= hard_min_order_usdc - 1e-9) and (amount <= cfg.max_order_usdc + 1e-9)
            ]
            if valid:
                chosen_units, chosen_amount = min(valid, key=lambda x: abs(x[1] - requested_amount_usdc))
                contracts_units = chosen_units
                contracts = round(contracts_units / size_units_scale, 4)
                effective_amount_usdc = round(chosen_amount, 2)
            else:
                feasible = [
                    (units, amount)
                    for units, amount in candidates
                    if amount >= hard_min_order_usdc - 1e-9
                ]
                nearest_pool = feasible if feasible else candidates
                nearest_units, nearest_amount = min(nearest_pool, key=lambda x: abs(x[1] - requested_amount_usdc))
                deviation_pct = abs(nearest_amount - requested_amount_usdc) / max(1e-9, requested_amount_usdc)
                if cfg.precision_auto_adjust and deviation_pct <= cfg.precision_auto_adjust_max_deviation_pct:
                    chosen_units, chosen_amount = nearest_units, nearest_amount
                    precision_adjusted = True
                    precision_adjustment = {
                        "requested_amount_usdc": round(requested_amount_usdc, 6),
                        "adjusted_amount_usdc": round(chosen_amount, 6),
                        "deviation_pct": round(deviation_pct, 6),
                        "max_deviation_pct": cfg.precision_auto_adjust_max_deviation_pct,
                    }
                else:
                    # Keep a deterministic fallback for logging, then fail with actionable message below.
                    chosen_units, chosen_amount = up_units, (price_cents * up_units) / 1_000_000.0
                contracts_units = chosen_units
                contracts = round(contracts_units / size_units_scale, 4)
                effective_amount_usdc = round(chosen_amount, 2)

        contracts_units = max(1, int(round(contracts * 10_000)))
        contracts = round(contracts_units / 10_000.0, 4)
        tick_decimals = _decimal_places_from_step(getattr(eng, "minimum_tick_size", cfg.tick_size) or cfg.tick_size, fallback=2, max_places=6)
        submit_price = _format_fixed(rounded_limit, tick_decimals)
        submit_size = _format_fixed(contracts, 4)
        submit_price_value = _safe_float(submit_price, rounded_limit)
        submit_size_value = _safe_float(submit_size, contracts)

        order = {
            "local_id": str(uuid.uuid4()),
            "created_at": _now_iso(),
            "signal_key": signal_key,
            "market_key": mkt_key,
            "market": getattr(eng, "label", mkt_key),
            "round_id": getattr(eng, "round_id", None),
            "slug": getattr(eng, "active_event_slug", ""),
            "event_url": getattr(eng, "active_event_url", ""),
            "outcome": str(contract_type).upper(),
            "token_id": token_id,
            "side": "BUY",
            "amount_usdc": requested_amount_usdc,
            "requested_amount_usdc": requested_amount_usdc,
            "effective_amount_usdc": effective_amount_usdc,
            "candidate_executable_amount_usdc": effective_amount_usdc,
            "limit_price": rounded_limit,
            "contracts": contracts,
            "order_type": cfg.order_type,
            "tick_size": getattr(eng, "minimum_tick_size", cfg.tick_size) or cfg.tick_size,
            "submit_price": submit_price,
            "submit_size": submit_size,
            "submit_price_value": submit_price_value,
            "submit_size_value": submit_size_value,
            "neg_risk": bool(getattr(eng, "neg_risk", cfg.neg_risk)),
            "model_prob": _safe_float(validation.get("model_prob"), 0.0) if validation else 0.0,
            "edge": _safe_float(validation.get("edge"), 0.0) if validation else 0.0,
            "paper_trade": paper_trade or {},
            "precision_adjusted": precision_adjusted,
            "precision_adjustment": precision_adjustment,
            "status": "created",
            "success": False,
            "error": "",
        }

        with self.lock:
            if signal_key in self._submitted_keys:
                order["status"] = "duplicate_skipped"
                order["error"] = "same live signal was already submitted in this process"
                self._append_order(order)
                return {"ok": False, "reason": order["error"], "order": order}
            self._submitted_keys.add(signal_key)

            try:
                if not cfg.enabled:
                    order["status"] = "disabled_skipped"
                    order["error"] = "live trading switch is off"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if not cfg.credentials_ready():
                    order["status"] = "not_configured"
                    order["error"] = "missing private key or CLOB API credentials"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if not token_id:
                    order["status"] = "missing_token"
                    order["error"] = "missing CLOB token id"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if requested_amount_usdc < cfg.min_order_usdc:
                    order["status"] = "too_small"
                    order["error"] = f"amount ${requested_amount_usdc:.2f} below minimum ${cfg.min_order_usdc:.2f}"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if price_cents > 0 and rounded_limit > 0:
                    raw_units = max(1, int(math.ceil(raw_contracts * 10_000 - 1e-9)))
                    cfg_step_units = max(1, int(round(max(0.0001, _safe_float(cfg.size_step, 0.01)) * 10_000)))
                    precision_step_units = 10_000 // math.gcd(price_cents, 10_000)
                    step_units = (cfg_step_units * precision_step_units) // math.gcd(cfg_step_units, precision_step_units)
                    up_units = max(step_units, int(math.ceil(raw_units / step_units) * step_units))
                    down_units = int(math.floor(raw_units / step_units) * step_units)
                    if down_units < step_units:
                        down_units = step_units
                    min_possible = min((price_cents * down_units) / 1_000_000.0, (price_cents * up_units) / 1_000_000.0)
                    max_possible = max((price_cents * down_units) / 1_000_000.0, (price_cents * up_units) / 1_000_000.0)
                    feasible_amounts = [amt for amt in {min_possible, max_possible} if amt >= hard_min_order_usdc - 1e-9]
                    next_feasible = min(feasible_amounts) if feasible_amounts else max_possible
                    if (not precision_adjusted) and (not ((effective_amount_usdc >= cfg.min_order_usdc - 1e-9) and (effective_amount_usdc <= cfg.max_order_usdc + 1e-9))):
                        order["effective_amount_usdc"] = requested_amount_usdc
                        order["candidate_executable_amount_usdc"] = effective_amount_usdc
                        fixed_size_hint = ""
                        position_mode = str((order.get("paper_trade") or {}).get("position_mode") or "").lower()
                        if position_mode == "fixed":
                            requested_live_amount = _safe_float((order.get("paper_trade") or {}).get("requested_live_amount"), requested_amount_usdc)
                            fixed_size_hint = (
                                f" fixed target=${requested_live_amount:.2f}, current max=${cfg.max_order_usdc:.2f}, "
                                f"min executable >=${next_feasible:.2f}."
                            )
                        order["status"] = "precision_window_conflict"
                        order["error"] = (
                            f"cannot satisfy maker(2dp)/taker(4dp) precision under current amount window: "
                            f"nearest executable amount range is ${min_possible:.4f} ~ ${max_possible:.4f}; "
                            f"adjust min/max_order_usdc or amount_usdc.{fixed_size_hint}"
                        )
                        self._append_order(order)
                        return {"ok": False, "reason": order["error"], "order": order}
                if (not precision_adjusted) and effective_amount_usdc < hard_min_order_usdc:
                    order["effective_amount_usdc"] = requested_amount_usdc
                    order["candidate_executable_amount_usdc"] = effective_amount_usdc
                    order["status"] = "too_small_after_rounding"
                    order["error"] = (
                        f"effective amount ${effective_amount_usdc:.4f} below minimum ${hard_min_order_usdc:.2f} "
                        f"after size rounding; increase amount_usdc or reduce size_step"
                    )
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if (not precision_adjusted) and effective_amount_usdc > cfg.max_order_usdc:
                    order["effective_amount_usdc"] = requested_amount_usdc
                    order["candidate_executable_amount_usdc"] = effective_amount_usdc
                    order["status"] = "too_large_after_rounding"
                    order["error"] = (
                        f"effective amount ${effective_amount_usdc:.4f} exceeds max ${cfg.max_order_usdc:.2f} "
                        f"after size rounding"
                    )
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}

                sdk = self._load_sdk()
                client = self._build_client(cfg)
                side_value = getattr(sdk["Side"], "BUY", "BUY")
                order_type_value = getattr(sdk["OrderType"], cfg.order_type, cfg.order_type)

                making_units = price_cents * contracts_units
                if price_cents > 0 and (making_units % 10_000) != 0:
                    order["status"] = "precision_guard_blocked"
                    order["error"] = (
                        "maker amount cannot be represented with <=2 decimals under current price/size; "
                        "increase amount_usdc or adjust size_step"
                    )
                    order["precision"] = {
                        "price_cents": price_cents,
                        "size_units": contracts_units,
                        "making_units": making_units,
                    }
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}

                options = sdk["PartialCreateOrderOptions"](
                    tick_size=str(order["tick_size"]),
                    neg_risk=order["neg_risk"],
                )
                order_args = sdk["OrderArgs"](
                    token_id=token_id,
                    price=order["submit_price_value"],
                    size=order["submit_size_value"],
                    side=side_value,
                )
                response = client.create_and_post_order(
                    order_args=order_args,
                    options=options,
                    order_type=order_type_value,
                )
                response_data = _response_to_dict(response)
                order["response"] = response_data
                order["success"] = bool(response_data.get("success", False))
                order["order_id"] = response_data.get("orderID") or response_data.get("order_id") or response_data.get("id", "")
                order["status"] = response_data.get("status") or ("submitted" if order["success"] else "rejected")
                order["error"] = response_data.get("errorMsg") or response_data.get("error") or ""
                self._append_order(order)
                return {"ok": order["success"], "order": order}
            except Exception as exc:
                order["status"] = "error"
                order["error"] = str(exc)
                order["exception"] = _exception_details(exc)
                self._append_order(order)
                return {"ok": False, "reason": str(exc), "order": order}

    def submit_sell(self, *, mkt_key, eng, contract_type, limit_price, contracts, exit_reason="", paper_trade=None):
        cfg = self.get_config()
        signal_key = self._build_signal_key(mkt_key, eng, contract_type)
        if mkt_key not in cfg.allowed_markets:
            return {"ok": False, "reason": f"live trading not allowed for {mkt_key}"}

        token_id = getattr(eng, f"{contract_type}_token_id", "")
        rounded_limit = _round_price_down(limit_price, getattr(eng, "minimum_tick_size", cfg.tick_size) or cfg.tick_size)
        requested_contracts = _safe_float(contracts, 0.0)
        open_contracts = self.open_contracts_for_signal(signal_key, token_id=token_id)
        executable_contracts = min(requested_contracts, open_contracts)
        size_step = max(0.0001, _safe_float(cfg.size_step, 0.01))
        rounded_contracts = _round_size_down(executable_contracts, size_step)
        rounded_contracts = _round_size_down(rounded_contracts, 0.0001)
        tick_decimals = _decimal_places_from_step(getattr(eng, "minimum_tick_size", cfg.tick_size) or cfg.tick_size, fallback=2, max_places=6)
        submit_price = _format_fixed(rounded_limit, tick_decimals)
        submit_size = _format_fixed(rounded_contracts, 4)
        submit_price_value = _safe_float(submit_price, rounded_limit)
        submit_size_value = _safe_float(submit_size, rounded_contracts)
        estimated_notional = round(submit_price_value * submit_size_value, 4)

        order = {
            "local_id": str(uuid.uuid4()),
            "created_at": _now_iso(),
            "signal_key": signal_key,
            "market_key": mkt_key,
            "market": getattr(eng, "label", mkt_key),
            "round_id": getattr(eng, "round_id", None),
            "slug": getattr(eng, "active_event_slug", ""),
            "event_url": getattr(eng, "active_event_url", ""),
            "outcome": str(contract_type).upper(),
            "token_id": token_id,
            "side": "SELL",
            "amount_usdc": estimated_notional,
            "effective_amount_usdc": estimated_notional,
            "limit_price": rounded_limit,
            "contracts": rounded_contracts,
            "order_type": cfg.order_type,
            "tick_size": getattr(eng, "minimum_tick_size", cfg.tick_size) or cfg.tick_size,
            "submit_price": submit_price,
            "submit_size": submit_size,
            "submit_price_value": submit_price_value,
            "submit_size_value": submit_size_value,
            "neg_risk": bool(getattr(eng, "neg_risk", cfg.neg_risk)),
            "exit_reason": str(exit_reason or ""),
            "open_contracts_before": open_contracts,
            "paper_trade": paper_trade or {},
            "status": "created",
            "success": False,
            "error": "",
        }

        with self.lock:
            try:
                if not cfg.enabled:
                    order["status"] = "disabled_skipped"
                    order["error"] = "live trading switch is off"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if not cfg.credentials_ready():
                    order["status"] = "not_configured"
                    order["error"] = "missing private key or CLOB API credentials"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if not token_id:
                    order["status"] = "missing_token"
                    order["error"] = "missing CLOB token id"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if open_contracts <= 0:
                    order["status"] = "no_open_position"
                    order["error"] = "no successful live BUY position is currently open for this signal"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if requested_contracts <= 0:
                    order["status"] = "invalid_contracts"
                    order["error"] = "sell contracts must be greater than zero"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}
                if rounded_contracts <= 0:
                    order["status"] = "too_small_after_rounding"
                    order["error"] = "sell contracts rounded down to zero; increase size or reduce size_step"
                    self._append_order(order)
                    return {"ok": False, "reason": order["error"], "order": order}

                sdk = self._load_sdk()
                client = self._build_client(cfg)
                side_value = getattr(sdk["Side"], "SELL", "SELL")
                order_type_value = getattr(sdk["OrderType"], cfg.order_type, cfg.order_type)
                options = sdk["PartialCreateOrderOptions"](
                    tick_size=str(order["tick_size"]),
                    neg_risk=order["neg_risk"],
                )
                order_args = sdk["OrderArgs"](
                    token_id=token_id,
                    price=order["submit_price_value"],
                    size=order["submit_size_value"],
                    side=side_value,
                )
                response = client.create_and_post_order(
                    order_args=order_args,
                    options=options,
                    order_type=order_type_value,
                )
                response_data = _response_to_dict(response)
                order["response"] = response_data
                order["success"] = bool(response_data.get("success", False))
                order["order_id"] = response_data.get("orderID") or response_data.get("order_id") or response_data.get("id", "")
                order["status"] = response_data.get("status") or ("submitted" if order["success"] else "rejected")
                order["error"] = response_data.get("errorMsg") or response_data.get("error") or ""
                self._append_order(order)
                return {"ok": order["success"], "order": order}
            except Exception as exc:
                order["status"] = "error"
                order["error"] = str(exc)
                order["exception"] = _exception_details(exc)
                self._append_order(order)
                return {"ok": False, "reason": str(exc), "order": order}
