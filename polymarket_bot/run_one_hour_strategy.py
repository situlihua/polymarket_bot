import sys
import requests
import math
import time
from typing import List, Dict, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

class OneHourTrendQuant:
    """
    An advanced quantitative model that combines Option Pricing (Black-Scholes)
    with Technical Trend Indicators (EMA crossover & RSI) to trade 1-hour BTC Up/Down markets.
    Supports active profit-taking (Take Profit) and loss-cutting (Stop Loss).
    """
    def __init__(self, 
                 initial_capital: float = 100.0,
                 entry_edge_threshold: float = 0.06,  # Require 6% mathematical edge to enter
                 take_profit_target: float = 0.80,    # Sell back to orderbook if contract reaches $0.80 (lock in profit)
                 stop_loss_target: float = 0.15):     # Sell back to orderbook if contract falls to $0.15 (cut losses)
        self.capital = initial_capital
        self.entry_edge_threshold = entry_edge_threshold
        self.take_profit_target = take_profit_target
        self.stop_loss_target = stop_loss_target
        
        # Volatility estimation for BTC (hourly volatility ~0.5%)
        self.hourly_vol = 0.005 
        
    def fetch_historical_coinbase_data(self) -> List[Dict]:
        """
        Fetches the last 350 periods of 15-minute candles from Coinbase Pro.
        """
        url = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=900"
        headers = {'User-Agent': 'Mozilla/5.0'}
        try:
            r = requests.get(url, headers=headers, timeout=5)
            if r.status_code == 200:
                candles = r.json() # List of [time, low, high, open, close, volume]
                # Sort candles chronologically (oldest to newest)
                candles.sort(key=lambda x: x[0])
                formatted = []
                for c in candles:
                    formatted.append({
                        "timestamp": c[0],
                        "low": c[1],
                        "high": c[2],
                        "open": c[3],
                        "close": c[4],
                        "volume": c[5]
                    })
                return formatted
        except Exception as e:
            print(f"Error fetching historical data: {e}")
        return []

    def calculate_ema(self, prices: List[float], period: int) -> List[float]:
        """
        Calculates Exponential Moving Average (EMA).
        """
        ema = []
        k = 2.0 / (period + 1.0)
        current_ema = prices[0]
        ema.append(current_ema)
        for price in prices[1:]:
            current_ema = price * k + current_ema * (1.0 - k)
            ema.append(current_ema)
        return ema

    def calculate_rsi(self, prices: List[float], period: int = 14) -> List[float]:
        """
        Calculates Relative Strength Index (RSI).
        """
        rsi = [50.0] * len(prices)
        if len(prices) <= period:
            return rsi
            
        deltas = [prices[i] - prices[i-1] for i in range(1, len(prices))]
        seed = deltas[:period]
        up = sum([d for d in seed if d >= 0]) / period
        down = -sum([d for d in seed if d < 0]) / period
        
        if down == 0:
            rsi[period] = 100.0
        else:
            rs = up / down
            rsi[period] = 100.0 - 100.0 / (1.0 + rs)
            
        for i in range(period + 1, len(prices)):
            delta = prices[i-1] - prices[i-2]
            u = delta if delta >= 0 else 0.0
            d = -delta if delta < 0 else 0.0
            
            up = (up * (period - 1) + u) / period
            down = (down * (period - 1) + d) / period
            
            if down == 0:
                rsi[i] = 100.0
            else:
                rs = up / down
                rsi[i] = 100.0 - 100.0 / (1.0 + rs)
        return rsi

    def get_trend_probability_adjustment(self, ema_fast: float, ema_slow: float, rsi: float) -> float:
        """
        Calculates a trend adjustment multiplier based on EMA crossover and RSI.
        If EMA is bullish, we add a positive trend drift (expected upward price movement).
        If RSI is oversold, it increases probability of upward rebound.
        """
        drift = 0.0
        
        # EMA Crossover Trend Indicator
        if ema_fast > ema_slow:
            # Bullish trend
            drift += 0.0015 # Positive trend drift of 0.15% per hour
        elif ema_fast < ema_slow:
            # Bearish trend
            drift -= 0.0015 # Negative trend drift of 0.15% per hour
            
        # RSI Overbought/Oversold Indicator
        if rsi < 30.0:
            drift += 0.001 # Oversold, buy pressure likely
        elif rsi > 70.0:
            drift -= 0.001 # Overbought, sell pressure likely
            
        return drift

    def calculate_theoretical_probability_with_trend(self, 
                                                      start_price: float, 
                                                      current_price: float, 
                                                      remaining_seconds: int, 
                                                      trend_drift: float) -> float:
        """
        Modified option-pricing formula that includes trend-drift to predict direction.
        """
        if remaining_seconds <= 0:
            return 1.0 if current_price >= start_price else 0.0
            
        # Standard deviation of price over remaining time (volatility scales with sqrt of time)
        remaining_hours = remaining_seconds / 3600.0
        sigma_std = self.hourly_vol * math.sqrt(remaining_hours)
        
        if sigma_std <= 0:
            return 1.0 if current_price >= start_price else 0.0
            
        # Binary option pricing formula with drift (trend-adjusted)
        # d1 = [ln(S_t / S_0) + drift * remaining_hours] / (sigma * sqrt(remaining_hours))
        d1 = (math.log(current_price / start_price) + trend_drift * remaining_hours) / sigma_std
        
        prob_up = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
        return prob_up

    def run_historical_backtest(self):
        candles = self.fetch_historical_coinbase_data()
        if not candles:
            print("Failed to run backtest due to empty data.")
            return
            
        prices = [c["close"] for c in candles]
        
        # Calculate technical indicators
        ema_fast = self.calculate_ema(prices, 12)  # 3 hours (12 * 15m)
        ema_slow = self.calculate_ema(prices, 36)  # 9 hours (36 * 15m)
        rsi = self.calculate_rsi(prices, 14)
        
        print("=" * 80)
        print("            POLYMARKET 1-HOUR BTC TREND-DIRECTIONAL BACKTEST")
        print("            Data Source: Coinbase Live REST API (Last 350 candles)")
        print("=" * 80)
        print(f"Initial Capital   : ${self.capital:.2f} U")
        print(f"Edge Entry Thresh : {self.entry_edge_threshold*100:.1f}%")
        print(f"Take Profit Target: ${self.take_profit_target:.2f}")
        print(f"Stop Loss Target  : ${self.stop_loss_target:.2f}")
        print("-" * 80)
        
        # Group 15-minute candles into 1-hour rounds (each round is 4 candles of 15 minutes)
        # We start trading from index 36 to ensure indicators are fully calculated
        start_candle_idx = 36
        rounds_data = []
        
        # Assemble 1-hour rounds
        i = start_candle_idx
        while i + 4 < len(candles):
            rounds_data.append(candles[i : i+4])
            i += 4
            
        total_rounds = len(rounds_data)
        trades_count = 0
        winning_trades = 0
        losing_trades = 0
        capital_history = [self.capital]
        
        print(f"Constructed {total_rounds} hourly prediction rounds from historical data.")
        print(f"{'Round':<6} | {'Start Price':<11} | {'Final Price':<11} | {'Result':<6} | {'Trades & early exit details':<40}")
        print("-" * 110)
        
        for r_idx, round_candles in enumerate(rounds_data):
            # A 1-hour round consists of 4 candles:
            # - T=0m: start of the round (open of candle 0)
            # - T=15m: close of candle 0
            # - T=30m: close of candle 1
            # - T=45m: close of candle 2
            # - T=60m: end of round, settlement (close of candle 3)
            
            start_price = round_candles[0]["open"]
            final_price = round_candles[3]["close"]
            actual_outcome = "UP" if final_price >= start_price else "DOWN"
            
            # Simulated positions
            position = None  # "up" or "down"
            buy_price = 0.0
            position_size_contracts = 0.0
            entry_step = -1
            trade_closed_early = False
            exit_reason = ""
            
            # Step through the 1-hour round at 15-minute intervals
            # Step 1 (15m), Step 2 (30m), Step 3 (45m)
            for step in range(1, 4):
                current_candle = round_candles[step - 1]
                current_price = current_candle["close"]
                remaining_seconds = 3600 - (step * 900)
                
                # Fetch indicators at this step
                candle_global_idx = start_candle_idx + r_idx * 4 + step - 1
                step_ema_fast = ema_fast[candle_global_idx]
                step_ema_slow = ema_slow[candle_global_idx]
                step_rsi = rsi[candle_global_idx]
                
                # Calculate trend drift
                trend_drift = self.get_trend_probability_adjustment(step_ema_fast, step_ema_slow, step_rsi)
                
                # Calculate trend-adjusted theoretical probability of UP
                p_up_theo = self.calculate_theoretical_probability_with_trend(
                    start_price, current_price, remaining_seconds, trend_drift
                )
                
                # Simulate Polymarket book prices
                # Market prices represent probability with 1-cent spread
                # Let's assume market makers update prices according to pure probability (without trend drift)
                p_up_mkt = self.calculate_theoretical_probability_with_trend(
                    start_price, current_price, remaining_seconds, 0.0 # No trend drift in standard orderbook
                )
                ask_price_up = min(0.99, max(0.01, p_up_mkt + 0.01))
                ask_price_down = min(0.99, max(0.01, (1.0 - p_up_mkt) + 0.01))
                
                # Evaluate Exit if we already hold a position
                if position is not None:
                    # Current market value of our holding contract
                    current_contract_value = (p_up_mkt) if position == "up" else (1.0 - p_up_mkt)
                    
                    # A. Take Profit Check
                    if current_contract_value >= self.take_profit_target:
                        sell_payout = position_size_contracts * current_contract_value
                        self.capital += sell_payout
                        exit_reason = f"🏆 Take Profit: Sold back at ${current_contract_value:.2f} (Profit: +{(current_contract_value/buy_price - 1.0)*100:.1f}%)"
                        trade_closed_early = True
                        winning_trades += 1
                        position = None
                        break
                        
                    # B. Stop Loss Check
                    if current_contract_value <= self.stop_loss_target:
                        sell_payout = position_size_contracts * current_contract_value
                        self.capital += sell_payout
                        exit_reason = f"🛑 Stop Loss: Sold back at ${current_contract_value:.2f} (Loss: -{(1.0 - current_contract_value/buy_price)*100:.1f}%)"
                        trade_closed_early = True
                        losing_trades += 1
                        position = None
                        break
                        
                # Evaluate Entry if we don't have a position
                elif position is None and self.capital >= 5.0:
                    # Compare our trend-probability with market price
                    edge_up = p_up_theo - ask_price_up
                    edge_down = (1.0 - p_up_theo) - ask_price_down
                    
                    if edge_up > edge_down and edge_up >= self.entry_edge_threshold:
                        # Enter UP position
                        # Bet 15% of our capital
                        allocated = self.capital * 0.15
                        self.capital -= allocated
                        buy_price = ask_price_up
                        position_size_contracts = allocated / buy_price
                        position = "up"
                        entry_step = step * 15
                        
                    elif edge_down >= self.entry_edge_threshold:
                        # Enter DOWN position
                        allocated = self.capital * 0.15
                        self.capital -= allocated
                        buy_price = ask_price_down
                        position_size_contracts = allocated / buy_price
                        position = "down"
                        entry_step = step * 15
                        
            # End of Hour Settlement (if position was not closed early)
            trade_status_str = "No trade"
            if position is not None:
                # Resolve at settlement (1.0 if win, 0.0 if loss)
                won = (position == "up" and actual_outcome == "UP") or (position == "down" and actual_outcome == "DOWN")
                if won:
                    payout = position_size_contracts * 1.0
                    self.capital += payout
                    winning_trades += 1
                    trade_status_str = f"✅ Settlement WIN (Bought {position.upper()} at ${buy_price:.2f})"
                else:
                    # Contract settles to $0.00
                    losing_trades += 1
                    trade_status_str = f"❌ Settlement LOSS (Bought {position.upper()} at ${buy_price:.2f})"
                trades_count += 1
                position = None
            elif trade_closed_early:
                trade_status_str = exit_reason
                trades_count += 1
                
            capital_history.append(self.capital)
            
            # Print round report
            print(f"R{r_idx+1:02d} | ${start_price:<10,.1f} | ${final_price:<10,.1f} | {actual_outcome:<6} | {trade_status_str}")

        # Final Summary
        final_capital = self.capital
        roi = (final_capital - 100.0) / 100.0 * 100.0
        win_rate = (winning_trades / trades_count * 100.0) if trades_count > 0 else 0.0
        
        print("=" * 80)
        print("                     BACKTEST SUMMARY")
        print("=" * 80)
        print(f"Initial Capital : $100.00 U")
        print(f"Final Capital   : ${final_capital:.2f} U")
        print(f"Net Profit/Loss : ${final_capital - 100.0:+.2f} U ({roi:+.2f}% ROI)")
        print(f"Total Trades    : {trades_count}")
        print(f"  - Won Trades  : {winning_trades}")
        print(f"  - Lost Trades : {losing_trades}")
        print(f"Strategy WinRate: {win_rate:.1f}%")
        print("=" * 80)

if __name__ == "__main__":
    quant = OneHourTrendQuant()
    quant.run_historical_backtest()
