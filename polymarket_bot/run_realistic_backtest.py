import sys
import os
import math
import random
from typing import List, Dict, Tuple

# Ensure local package import works
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from simulator import BTCSimulator, PolymarketCLOBSimulator, MockWallet
from strategy import OptionPricingStrategy

class RealisticPolymarketCLOB(PolymarketCLOBSimulator):
    """
    An enhanced simulator that implements:
    1. Sub-second resolution (simulation runs at 10hz / 0.1s steps instead of 1s steps).
    2. Execution delay (Polygon block packaging delay of 2.0 seconds).
    3. Order book depth limits (slippage if order size exceeds best ask size).
    """
    def __init__(self, 
                 btc_sim: BTCSimulator, 
                 round_duration: int = 300, 
                 lag_seconds: float = 0.5,       # Real-world HFT lag is sub-second
                 spread: float = 0.01, 
                 noise_std: float = 0.002,
                 best_ask_depth: float = 10.0):  # Real depth at best ask is only $10
        super().__init__(btc_sim, round_duration, int(lag_seconds), spread, noise_std)
        self.lag_seconds_float = lag_seconds
        self.best_ask_depth = best_ask_depth

    def get_orderbook_at_time(self, current_time: float) -> Dict:
        """
        Gets order book at any precise float time (seconds).
        """
        start_price = self.btc_sim.start_price
        
        # Market makers calculate price with lag
        lagged_time = max(0.0, current_time - self.lag_seconds_float)
        
        # Interpolate BTC price at lagged time
        idx_lower = int(math.floor(lagged_time))
        idx_upper = min(len(self.btc_sim.price_history) - 1, int(math.ceil(lagged_time)))
        
        if idx_lower == idx_upper:
            lagged_btc = self.btc_sim.price_history[idx_lower]
        else:
            weight = lagged_time - idx_lower
            lagged_btc = (1 - weight) * self.btc_sim.price_history[idx_lower] + weight * self.btc_sim.price_history[idx_upper]
            
        remaining_seconds = max(0.0, float(self.round_duration) - current_time)
        
        # Calculate lagged probability
        lagged_prob_up = self.get_theoretical_probability(start_price, lagged_btc, int(remaining_seconds))
        
        # Add market noise
        noise = random.normalvariate(0, self.noise_std)
        fair_price_up = max(0.01, min(0.99, lagged_prob_up + noise))
        fair_price_down = 1.0 - fair_price_up
        
        best_bid_up = max(0.01, fair_price_up - self.spread / 2)
        best_ask_up = min(0.99, fair_price_up + self.spread / 2)
        
        best_bid_down = max(0.01, fair_price_down - self.spread / 2)
        best_ask_down = min(0.99, fair_price_down + self.spread / 2)
        
        return {
            "up": {
                "asks": [{"price": f"{best_ask_up:.2f}", "size": f"{self.best_ask_depth:.2f}"}],
                "bids": [{"price": f"{best_bid_up:.2f}", "size": f"{self.best_ask_depth:.2f}"}]
            },
            "down": {
                "asks": [{"price": f"{best_ask_down:.2f}", "size": f"{self.best_ask_depth:.2f}"}],
                "bids": [{"price": f"{best_bid_down:.2f}", "size": f"{self.best_ask_depth:.2f}"}]
            }
        }


def run_realistic_simulation(num_rounds: int = 50, 
                             initial_balance: float = 100.0,
                             lag_seconds: float = 0.5,       # Market maker lag (0.5s)
                             execution_delay: float = 2.0,    # Polygon block confirmation delay (2.0s)
                             best_ask_depth: float = 10.0,   # Available liqudiity at best ask ($10)
                             entry_threshold: float = 0.05,  # Require larger edge (5%)
                             daily_volatility: float = 0.03):
    
    print("=" * 60)
    print("      POLYMARKET BTC 5M BRUTALLY REALISTIC BACKTEST")
    print("=" * 60)
    print(f"Rounds: {num_rounds} | Initial Balance: ${initial_balance:.2f}")
    print(f"HFT Market Lag      : {lag_seconds}s")
    print(f"Polygon Block Delay : {execution_delay}s (Toxic Flow Risk!)")
    print(f"Orderbook Ask Depth : ${best_ask_depth:.2f}")
    print(f"Min Edge Required   : {entry_threshold*100:.1f}%")
    print("-" * 60)

    btc_sim = BTCSimulator(start_price=95000.0, daily_volatility=daily_volatility)
    clob = RealisticPolymarketCLOB(
        btc_sim=btc_sim, 
        round_duration=300, 
        lag_seconds=lag_seconds, 
        spread=0.01, 
        noise_std=0.002, 
        best_ask_depth=best_ask_depth
    )
    wallet = MockWallet(initial_balance=initial_balance, transaction_fee_rate=0.0005)
    strategy = OptionPricingStrategy(
        entry_threshold=entry_threshold,
        kelly_fraction=0.1,
        max_position_pct=0.10,
        min_time_seconds=15,
        max_time_seconds=285
    )

    balance_history = [initial_balance]
    rounds_won = 0
    rounds_lost = 0
    rounds_no_trade = 0
    total_trades = 0
    winning_trades = 0
    losing_trades = 0

    # For tracking execution delay queue: (execution_time, side, contract_type, target_price, size)
    pending_orders: List[Tuple[float, str, str, float, float]] = []

    for r in range(1, num_rounds + 1):
        btc_sim.reset(start_price=random.uniform(94000.0, 96000.0))
        round_trades = 0
        round_trade_log = []
        pending_orders.clear()
        
        # Run sub-second steps (0.1s steps, total 3000 steps)
        for step in range(3000):
            current_time = step * 0.1
            
            # Update BTC price once every second
            if step % 10 == 0:
                btc_sim.step()
                
            # 1. Process execution queue (orders that are ready to be packaged in the block)
            active_orders = [o for o in pending_orders if o[0] <= current_time]
            pending_orders = [o for o in pending_orders if o[0] > current_time]
            
            for exec_time, side, contract_type, target_price, size in active_orders:
                # Real orderbook AT THE TIME OF EXECUTION (which has moved!)
                exec_book = clob.get_orderbook_at_time(current_time)
                try:
                    current_ask = float(exec_book[contract_type]["asks"][0]["price"])
                except:
                    continue
                
                # SLIPPAGE MODEL:
                # If the price has moved worse than our target price, or has changed, we might:
                # - Get filled at a worse price (if market order)
                # - Fail to get filled (if limit order)
                # Let's assume we use limit orders. If the current ask is higher than our target price + 0.01,
                # the order fails to fill. Otherwise, we fill at the current market ask!
                if current_ask > target_price + 0.01:
                    # Stale order failed to fill (market moved against us)
                    continue
                
                # Execute the fill at the execution-time market price
                success = wallet.execute_trade(
                    side="buy",
                    contract_type=contract_type,
                    price=current_ask,
                    usdc_amount=size,
                    second=int(current_time)
                )
                if success:
                    round_trades += 1
                    total_trades += 1
                    last_trade = wallet.trade_history[-1]
                    round_trade_log.append(last_trade)

            # 2. Strategy evaluation (only once every second to avoid spamming gas)
            if step % 10 == 0 and wallet.balance > 1.0:
                current_sec = int(current_time)
                # Strategy reads current (instant) BTC price and lagged order book
                instant_book = clob.get_orderbook_at_time(current_time)
                
                action, contract_type, price, amount = strategy.get_trading_decision(
                    start_price=btc_sim.start_price,
                    current_btc_price=btc_sim.current_price,
                    current_second=current_sec,
                    round_duration=300,
                    orderbook=instant_book,
                    wallet_balance=wallet.balance,
                    vol_second=btc_sim.vol_second
                )
                
                if action == "BUY":
                    # Check if we already have an identical order pending to avoid double betting
                    already_pending = any(o[2] == contract_type for o in pending_orders)
                    if not already_pending:
                        # Queue the order with execution_delay (Polygon block delay)
                        fill_time = current_time + execution_delay
                        # Depth constraint: limit order size to available ask depth
                        order_size = min(amount, best_ask_depth)
                        pending_orders.append((fill_time, "buy", contract_type, price, order_size))

        # Settle the round
        final_btc = btc_sim.current_price
        start_btc = btc_sim.start_price
        
        payout, winner = wallet.settle_round(final_btc, start_btc)
        current_balance = wallet.balance
        balance_history.append(current_balance)
        
        net_profit = current_balance - balance_history[-2]
        
        for t in round_trade_log:
            is_win = (t["action"] == f"BUY_{winner.upper()}")
            if is_win:
                winning_trades += 1
            else:
                losing_trades += 1

        if round_trades == 0:
            rounds_no_trade += 1
            round_status = "NO_TRADE"
        elif net_profit > 0:
            rounds_won += 1
            round_status = "WIN"
        else:
            rounds_lost += 1
            round_status = "LOSS"

        if r <= 5 or r % 10 == 0 or r == num_rounds:
            print(f"Round {r:03d} | Start BTC: ${start_btc:,.2f} -> End BTC: ${final_btc:,.2f} ({'UP' if final_btc >= start_btc else 'DOWN'}) "
                  f"| Trades: {round_trades} | Net: ${net_profit:+.2f} | Balance: ${current_balance:.2f} ({round_status})")

    final_balance = wallet.balance
    total_net_profit = final_balance - initial_balance
    roi = (total_net_profit / initial_balance) * 100.0
    trade_win_rate = (winning_trades / total_trades * 100.0) if total_trades > 0 else 0.0
    round_win_rate = (rounds_won / (rounds_won + rounds_lost) * 100.0) if (rounds_won + rounds_lost) > 0 else 0.0

    print("=" * 60)
    print("            REALISTIC BACKTEST SUMMARY")
    print("=" * 60)
    print(f"Initial Capital   : ${initial_balance:.2f}")
    print(f"Final Capital     : ${final_balance:.2f}")
    print(f"Total Net Profit  : ${total_net_profit:+.2f} ({roi:+.2f}% ROI)")
    print("-" * 60)
    print(f"Total Rounds      : {num_rounds}")
    print(f"  - Winning Rounds: {rounds_won}")
    print(f"  - Losing Rounds : {rounds_lost}")
    print(f"  - No TradeRounds: {rounds_no_trade}")
    print(f"Round Win Rate    : {round_win_rate:.1f}%")
    print("-" * 60)
    print(f"Total Trades      : {total_trades}")
    print(f"  - Winning Trades: {winning_trades}")
    print(f"  - Losing Trades : {losing_trades}")
    print(f"Trade Win Rate    : {trade_win_rate:.1f}%")
    print("=" * 60)

if __name__ == "__main__":
    run_realistic_simulation(num_rounds=50, initial_balance=100.0)
