import math
import os

import numpy as np
import pandas as pd


TAKER_FEE_RATE = 0.0005
MAX_SLIPPAGE = 0.01
DEFAULT_DAILY_VOLATILITY = 0.012


def clamp(value, low, high):
    return max(low, min(high, value))


def safe_float(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


class PolymarketBacktester:
    def __init__(self, data_path="data/tick_log_5m_algo.csv", market_key="5m", duration_seconds=300):
        self.data_path = data_path
        self.market_key = market_key
        self.duration_seconds = duration_seconds

    def load_data(self):
        """Loads logged Polymarket CLOB, Strike, Chainlink BTC, and model ticks."""
        if not os.path.exists(self.data_path) or os.path.getsize(self.data_path) < 100:
            return self.generate_synthetic_ticks()
        try:
            df = pd.read_csv(self.data_path)
            if "market" in df.columns:
                df = df[df["market"] == self.market_key]
            return self.normalize_tick_data(df)
        except Exception:
            return self.generate_synthetic_ticks()

    def normalize_tick_data(self, df):
        if df is None or df.empty:
            return self.generate_synthetic_ticks()

        df = df.copy()
        if "round_id" not in df.columns:
            df["round_id"] = 1
        if "second" not in df.columns:
            df["second"] = np.arange(len(df))
        if "remaining" not in df.columns:
            df["remaining"] = self.duration_seconds - df["second"]

        numeric_cols = [
            "round_id", "second", "remaining", "strike_price", "btc_price",
            "up_model", "down_model", "up_theo", "down_theo", "market_up",
            "up_bid", "up_ask", "down_bid", "down_ask", "confidence",
            "edge_up", "edge_down",
        ]
        for col in numeric_cols:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["btc_price", "up_bid", "up_ask", "down_bid", "down_ask"])
        if df.empty:
            return self.generate_synthetic_ticks()

        source_round_id = df["round_id"].copy()
        if "slug" in df.columns:
            slug = df["slug"].fillna("").astype(str).str.strip()
        else:
            slug = pd.Series([""] * len(df), index=df.index)
        source_group_key = slug.where(slug != "", source_round_id.astype(str))

        if "strike_price" not in df.columns or df["strike_price"].isna().all():
            df["strike_price"] = df.groupby(source_group_key)["btc_price"].transform("first")
        else:
            df["strike_price"] = df.groupby(source_group_key)["strike_price"].transform(
                lambda s: s.ffill().bfill()
            )
            df["strike_price"] = df["strike_price"].fillna(
                df.groupby(source_group_key)["btc_price"].transform("first")
            )

        fallback_key = (
            source_round_id.astype(str)
            + "|"
            + df["strike_price"].round(2).astype(str)
        )
        round_key = slug.where(slug != "", fallback_key)
        df["round_id"] = pd.factorize(round_key, sort=False)[0] + 1

        if "up_theo" not in df.columns or df["up_theo"].isna().all():
            df["up_theo"] = df.apply(
                lambda row: self._get_theo_prob(
                    row["strike_price"],
                    row["btc_price"],
                    int(max(0, row["remaining"])),
                    DEFAULT_DAILY_VOLATILITY,
                ),
                axis=1,
            )
        df["up_theo"] = df["up_theo"].fillna(0.5).clip(0.01, 0.99)
        df["down_theo"] = df.get("down_theo", 1.0 - df["up_theo"]).fillna(1.0 - df["up_theo"]).clip(0.01, 0.99)

        if "market_up" not in df.columns or df["market_up"].isna().all():
            up_mid = (df["up_bid"] + df["up_ask"]) / 2.0
            down_mid = (df["down_bid"] + df["down_ask"]) / 2.0
            total_mid = (up_mid + down_mid).replace(0, np.nan)
            df["market_up"] = (up_mid / total_mid).fillna(0.5).clip(0.01, 0.99)

        if "up_model" not in df.columns or df["up_model"].isna().all():
            df["up_model"] = (
                df["up_theo"] * 0.65
                + df["market_up"] * 0.35
            ).clip(0.01, 0.99)
        else:
            df["up_model"] = df["up_model"].fillna(df["up_theo"]).clip(0.01, 0.99)
        df["down_model"] = df.get("down_model", 1.0 - df["up_model"]).fillna(1.0 - df["up_model"]).clip(0.01, 0.99)
        df["edge_up"] = df.get("edge_up", df["up_model"] - df["up_ask"]).fillna(df["up_model"] - df["up_ask"])
        df["edge_down"] = df.get("edge_down", df["down_model"] - df["down_ask"]).fillna(df["down_model"] - df["down_ask"])

        return df.sort_values(["round_id", "second"]).reset_index(drop=True)

    def generate_synthetic_ticks(self, num_rounds=10, ticks_per_round=60, start_price=64000.0):
        """Generates cold-start ALGO tick data when no live log exists yet."""
        rows = []
        vol_step = 0.012 / math.sqrt(86400.0) * math.sqrt(max(1, self.duration_seconds / ticks_per_round))

        for r in range(1, num_rounds + 1):
            strike = start_price + np.random.uniform(-150, 150)
            current_p = strike
            for sec_step in range(ticks_per_round + 1):
                second = int((sec_step / ticks_per_round) * self.duration_seconds)
                remaining = self.duration_seconds - second
                current_p *= math.exp(np.random.normal(0, vol_step))

                p_up_theo = self._get_theo_prob(strike, current_p, remaining, DEFAULT_DAILY_VOLATILITY)
                market_up = clamp(p_up_theo + np.random.normal(0, 0.035), 0.02, 0.98)
                p_up_model = clamp((p_up_theo * 0.65) + (market_up * 0.35), 0.01, 0.99)

                ask_up = clamp(market_up + 0.01, 0.01, 0.99)
                bid_up = clamp(market_up - 0.01, 0.01, 0.99)
                ask_down = clamp((1.0 - market_up) + 0.01, 0.01, 0.99)
                bid_down = clamp((1.0 - market_up) - 0.01, 0.01, 0.99)

                rows.append({
                    "timestamp": 1783930000 + r * 100 + sec_step,
                    "market": self.market_key,
                    "round_id": r,
                    "second": second,
                    "remaining": remaining,
                    "strike_price": strike,
                    "btc_price": current_p,
                    "up_model": p_up_model,
                    "down_model": 1.0 - p_up_model,
                    "up_theo": p_up_theo,
                    "down_theo": 1.0 - p_up_theo,
                    "market_up": market_up,
                    "trend_label": "FLAT",
                    "trend_change_usd": 0.0,
                    "projected_drift_usd": 0.0,
                    "prediction_side": "UP" if p_up_model > 0.5 else "DOWN",
                    "confidence": abs(p_up_model - 0.5) * 2.0,
                    "up_bid": bid_up,
                    "up_ask": ask_up,
                    "down_bid": bid_down,
                    "down_ask": ask_down,
                    "edge_up": p_up_model - ask_up,
                    "edge_down": (1.0 - p_up_model) - ask_down,
                })
        return self.normalize_tick_data(pd.DataFrame(rows))

    def _get_theo_prob(self, start_p, current_p, remaining, daily_volatility=DEFAULT_DAILY_VOLATILITY):
        if start_p <= 1000 or current_p <= 1000:
            return 0.5
        if remaining <= 0:
            return 1.0 if current_p >= start_p else 0.0
        vol_sec = daily_volatility / math.sqrt(86400.0)
        sigma_std = max(vol_sec * math.sqrt(remaining), 0.0008)
        d1 = math.log(current_p / start_p) / sigma_std
        return 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))

    def _entry_signal_ok(
        self,
        row,
        contract_type,
        strike,
        min_entry_ask,
        min_model_probability,
        sniper_prob_threshold,
        sniper_ask_cap,
        max_edge_cap,
    ):
        contract_type = str(contract_type).upper()
        btc_price = float(row["btc_price"])
        if contract_type == "UP":
            ask = float(row["up_ask"])
            model_prob = float(row["up_model"])
            side_ok = btc_price >= strike
        elif contract_type == "DOWN":
            ask = float(row["down_ask"])
            model_prob = float(row["down_model"])
            side_ok = btc_price <= strike
        else:
            return False

        remaining = float(row.get("remaining", self.duration_seconds))
        close_buffer = 60 if self.market_key == "5m" else 300
        trigger_window = 75 if self.market_key == "5m" else 225
        trading_remaining = remaining - close_buffer
        edge = model_prob - ask
        return (
            trading_remaining <= trigger_window
            and trading_remaining > 5
            and ask >= min_entry_ask
            and ask <= sniper_ask_cap
            and model_prob >= min_model_probability
            and side_ok
            and edge >= sniper_prob_threshold
            and edge <= max_edge_cap
        )

    def run_backtest(self, df, config):
        """Replays the live ALGO SNIPER rules on logged Polymarket/Chainlink ticks."""
        df = self.normalize_tick_data(df)
        balance = 100.0
        initial_balance = 100.0
        execution_delay = config.get("execution_delay", 2)
        sniper_prob_threshold = config.get("sniper_prob_threshold", 0.015)
        sniper_ask_cap = config.get("sniper_ask_cap", 0.95)
        min_entry_ask = config.get("min_entry_ask", 0.10)
        min_model_probability = config.get("min_model_probability", 0.55)
        max_edge_cap = config.get("max_edge_cap", 0.35)
        tp_price = safe_float(config.get("tp_price", 0.0), 0.0)
        sl_price = safe_float(config.get("sl_price", 0.0), 0.0)
        tp_pct = config.get("tp_pct", 0.0)
        sl_pct = config.get("sl_pct", 0.0)
        position_mode = config.get("position_mode", "dynamic")
        fixed_size = safe_float(config.get("fixed_size", 20.0), 20.0)
        close_buffer = 60 if self.market_key == "5m" else 300
        trigger_window = 75 if self.market_key == "5m" else 225

        total_trades = 0
        winning_trades = 0
        losing_trades = 0
        capital_history = [balance]

        for _, r_df in df.groupby("round_id"):
            r_df = r_df.sort_values("second").reset_index(drop=True)
            if len(r_df) < 5:
                continue
            last_remaining = float(r_df["remaining"].min())
            last_second = float(r_df["second"].max())
            if last_remaining > 5 and last_second < self.duration_seconds - 5:
                continue

            strike = float(r_df.iloc[0]["strike_price"])
            final_btc = float(r_df.iloc[-1]["btc_price"])
            winner = "UP" if final_btc >= strike else "DOWN"

            position_type = None
            buy_price = 0.0
            size = 0.0
            pending_orders = []

            for _, row in r_df.iterrows():
                sec = float(row["second"])
                remaining = float(row.get("remaining", self.duration_seconds - sec))
                trading_remaining = remaining - close_buffer

                active_orders = [o for o in pending_orders if o[0] <= sec]
                pending_orders = [o for o in pending_orders if o[0] > sec]

                for _, contract_type, target_price, order_size in active_orders:
                    if position_type is not None:
                        break
                    if not self._entry_signal_ok(
                        row,
                        contract_type,
                        strike,
                        min_entry_ask,
                        min_model_probability,
                        sniper_prob_threshold,
                        sniper_ask_cap,
                        max_edge_cap,
                    ):
                        continue
                    mkt_ask = float(row["up_ask"] if contract_type == "UP" else row["down_ask"])
                    if mkt_ask <= target_price + MAX_SLIPPAGE:
                        position_type = contract_type
                        buy_price = mkt_ask
                        size = min(order_size, balance * 0.999)

                if position_type is not None:
                    current_bid = float(row["up_bid"] if position_type == "UP" else row["down_bid"])
                    is_tp = False
                    is_sl = False
                    if tp_price > 0.0:
                        is_tp = current_bid >= tp_price
                    elif tp_pct > 0.0:
                        is_tp = current_bid >= buy_price * (1.0 + tp_pct)

                    if sl_price > 0.0:
                        is_sl = current_bid <= sl_price
                    elif sl_pct > 0.0:
                        is_sl = current_bid <= buy_price * (1.0 - sl_pct)

                    if (is_tp or is_sl) and current_bid > 0:
                        contracts = size / buy_price
                        payout_raw = contracts * current_bid
                        payout_net = payout_raw - payout_raw * TAKER_FEE_RATE
                        balance -= size + size * TAKER_FEE_RATE
                        balance += payout_net

                        total_trades += 1
                        if payout_net - size > 0:
                            winning_trades += 1
                        else:
                            losing_trades += 1

                        position_type = None
                        buy_price = 0.0
                        size = 0.0
                    continue

                if pending_orders:
                    continue
                if not (trading_remaining <= trigger_window and trading_remaining > 5):
                    continue

                btc_price = float(row["btc_price"])
                ask_up = float(row["up_ask"])
                ask_down = float(row["down_ask"])
                p_up_model = float(row["up_model"])
                p_down_model = float(row["down_model"])
                edge_up = p_up_model - ask_up
                edge_down = p_down_model - ask_down

                up_allowed = (
                    ask_up >= min_entry_ask
                    and p_up_model >= min_model_probability
                    and btc_price >= strike
                )
                down_allowed = (
                    ask_down >= min_entry_ask
                    and p_down_model >= min_model_probability
                    and btc_price <= strike
                )

                if position_mode == "fixed":
                    bet_size = min(fixed_size, balance * 0.999)
                else:
                    bet_size = balance * 0.20
                if bet_size < 1.0:
                    continue

                if (
                    up_allowed
                    and edge_up >= sniper_prob_threshold
                    and edge_up <= max_edge_cap
                    and ask_up <= sniper_ask_cap
                ):
                    pending_orders.append((sec + execution_delay, "UP", ask_up, bet_size))
                elif (
                    down_allowed
                    and edge_down >= sniper_prob_threshold
                    and edge_down <= max_edge_cap
                    and ask_down <= sniper_ask_cap
                ):
                    pending_orders.append((sec + execution_delay, "DOWN", ask_down, bet_size))

            if position_type is not None:
                fee = size * TAKER_FEE_RATE
                balance -= size + fee
                contracts = size / buy_price

                total_trades += 1
                if position_type == winner:
                    balance += contracts
                    winning_trades += 1
                else:
                    losing_trades += 1

            capital_history.append(balance)

        roi = (balance - initial_balance) / initial_balance * 100.0
        win_rate = (winning_trades / total_trades * 100.0) if total_trades > 0 else 0.0
        peaks = pd.Series(capital_history).cummax()
        drawdowns = (pd.Series(capital_history) - peaks) / peaks * 100.0
        max_drawdown = float(drawdowns.min()) if len(drawdowns) else 0.0
        score = roi + (win_rate * 0.04) - (abs(max_drawdown) * 0.35) + min(total_trades, 30) * 0.15
        if total_trades < 2:
            score -= 10.0

        return {
            "final_balance": balance,
            "roi": roi,
            "win_rate": win_rate,
            "total_trades": total_trades,
            "max_drawdown": max_drawdown,
            "score": score,
        }

    def optimize_strategy(self, strategy="algo_sniper", base_config=None, n_iter=150):
        """
        Enhanced Optimizer using Randomized Search (Monte Carlo) across an expanded parameter space.
        Includes Stop Loss and Take Profit parameters.
        """
        df = self.load_data()
        base_config = dict(base_config or {})

        import itertools
        import random

        # 1. Define Expanded Parameter Space
        param_distributions = {
            "sniper_prob_threshold": [0.005, 0.010, 0.015, 0.020, 0.030, 0.040, 0.050],
            "sniper_ask_cap": [0.75, 0.85, 0.90, 0.95, 0.97],
            "min_entry_ask": [0.05, 0.10, 0.15, 0.20],
            "min_model_probability": [0.55, 0.60, 0.65, 0.70],
            "tp_price": [0.0, 0.85, 0.90, 0.95], # 0.0 means disabled
            "sl_price": [0.0, 0.05, 0.10, 0.15]
        }

        keys, values = zip(*param_distributions.items())
        all_combinations = [dict(zip(keys, v)) for v in itertools.product(*values)]

        # Monte Carlo Random Sampling to prevent explosion of combinations
        if len(all_combinations) > n_iter:
            sampled_combinations = random.sample(all_combinations, n_iter)
        else:
            sampled_combinations = all_combinations

        best_params = {
            "sniper_prob_threshold": base_config.get("sniper_prob_threshold", 0.015),
            "sniper_ask_cap": base_config.get("sniper_ask_cap", 0.95),
            "min_entry_ask": base_config.get("min_entry_ask", 0.10),
            "min_model_probability": base_config.get("min_model_probability", 0.55),
            "tp_price": base_config.get("tp_price", 0.0),
            "sl_price": base_config.get("sl_price", 0.0),
        }
        best_metrics = self.run_backtest(df, {
            **base_config,
            **best_params,
            "execution_delay": base_config.get("execution_delay", 2),
        })
        best_score = best_metrics.get("score", -999999.0)

        for params in sampled_combinations:
            test_config = {**base_config, **params, "execution_delay": base_config.get("execution_delay", 2)}
            res = self.run_backtest(df, test_config)
            
            if res["total_trades"] <= 0:
                continue
            if res["score"] > best_score:
                best_score = res["score"]
                best_params = params
                best_metrics = res

        return best_params, best_metrics
