import sys
import os
import random
import math

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Ensure local package import works
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from simulator import BTCSimulator, MockWallet
from strategy import OptionPricingStrategy
from run_realistic_backtest import RealisticPolymarketCLOB

def run_single_round_visualization():
    print("=" * 80)
    print("        POLYMARKET 5M ROUND STEP-BY-STEP SIMULATION (0.1s Resolution)")
    print("        Strategy: Option Pricing Latency Arbitrage | Capital: $100.00")
    print("=" * 80)
    print("Simulation parameters:")
    print("  - BTC Price Volatility: 3.0% daily")
    print("  - Polymarket Price Lag: 0.5s (Market updates slowly)")
    print("  - Execution Delay     : 2.0s (Polygon blockchain block delay)")
    print("  - Slippage limit      : Best Ask size capped at $10.00")
    print("  - Entry Threshold     : Edge >= 5.0% required")
    print("-" * 80)

    # Initialize
    btc_sim = BTCSimulator(start_price=95000.0, daily_volatility=0.03)
    clob = RealisticPolymarketCLOB(
        btc_sim=btc_sim,
        round_duration=300,
        lag_seconds=0.5,
        spread=0.01,
        noise_std=0.001,
        best_ask_depth=10.0
    )
    wallet = MockWallet(initial_balance=100.0, transaction_fee_rate=0.0005)
    strategy = OptionPricingStrategy(
        entry_threshold=0.05, # 5% Edge
        kelly_fraction=0.1,
        max_position_pct=0.10,
        min_time_seconds=15,
        max_time_seconds=285
    )

    # Seed the random number generator for reproducible and interesting price action
    random.seed(42)

    # We want to show a round where BTC fluctuates and triggers some signals
    start_btc = 95000.0
    btc_sim.reset(start_btc)
    
    pending_orders = [] # (fill_time, side, contract_type, target_price, size, queue_time)
    
    print(f"Round Started! Start BTC Price (S0) = ${start_btc:,.2f}\n")
    print(f"{'Time (s)':<10} | {'BTC Price':<11} | {'Up Theo%':<10} | {'Up Mkt Ask':<11} | {'Down Mkt Ask':<13} | {'Action / Log':<30}")
    print("-" * 110)

    # We will print periodically, and ALWAYS print when a signal is triggered or an order is executed
    last_printed_sec = -1
    
    for step in range(3000):
        current_time = step * 0.1
        current_sec = int(current_time)
        
        # Advance BTC price every 1 second
        if step % 10 == 0:
            btc_sim.step()
            
        # Get orderbook state
        book = clob.get_orderbook_at_time(current_time)
        best_ask_up = float(book["up"]["asks"][0]["price"])
        best_ask_down = float(book["down"]["asks"][0]["price"])
        
        # Calculate strategy theoretical probability
        remaining = 300 - current_sec
        p_up_theo = strategy.calculate_theoretical_probability(
            start_price=start_btc,
            current_price=btc_sim.current_price,
            remaining_seconds=remaining,
            vol_second=btc_sim.vol_second
        )
        
        log_msg = ""
        should_print = False

        # 1. Check Execution Queue
        active_orders = [o for o in pending_orders if o[0] <= current_time]
        pending_orders = [o for o in pending_orders if o[0] > current_time]
        
        for exec_time, side, contract, target_p, size, q_time in active_orders:
            should_print = True
            # Get latest price at fill time
            exec_book = clob.get_orderbook_at_time(current_time)
            current_ask = float(exec_book[contract]["asks"][0]["price"])
            
            # Check if market moved too much against us (stale price check)
            if current_ask > target_p + 0.01:
                log_msg += f"❌ Order EXPIRED (Mkt moved to ${current_ask:.2f} > target ${target_p + 0.01:.2f}) | "
            else:
                success = wallet.execute_trade(
                    side="buy",
                    contract_type=contract,
                    price=current_ask,
                    usdc_amount=size,
                    second=current_sec
                )
                if success:
                    log_msg += f"✅ Filled BUY_{contract.upper()} @ ${current_ask:.2f} (size: ${size:.2f}U) | "

        # 2. Strategy evaluation (every 1 second)
        if step % 10 == 0 and remaining > 15 and remaining < 285:
            action, contract, price, amount = strategy.get_trading_decision(
                start_price=start_btc,
                current_btc_price=btc_sim.current_price,
                current_second=current_sec,
                round_duration=300,
                orderbook=book,
                wallet_balance=wallet.balance,
                vol_second=btc_sim.vol_second
            )
            
            if action == "BUY":
                # Check if identical contract type is already in queue
                already_pending = any(o[2] == contract for o in pending_orders)
                if not already_pending:
                    fill_time = current_time + 2.0 # 2.0s delay
                    order_size = min(amount, 10.0) # Limit depth
                    pending_orders.append((fill_time, "buy", contract, price, order_size, current_time))
                    should_print = True
                    log_msg += f"🔔 SIGNAL: Buy {contract.upper()} (Edge: {abs(p_up_theo if contract == 'up' else 1-p_up_theo) - price:+.1%}) -> Queued (2s delay)"

        # Periodic log (every 30 seconds) to show price movement
        if step % 300 == 0:
            should_print = True

        if should_print:
            # Format output
            print(f"{current_time:7.1f}s | ${btc_sim.current_price:10,.2f} | {p_up_theo:8.1%} | ${best_ask_up:10.2f} | ${best_ask_down:11.2f} | {log_msg}")

    # Final Round Settlement
    final_btc = btc_sim.current_price
    payout, winner = wallet.settle_round(final_btc, start_btc)
    
    print("-" * 110)
    print(f"Round Ended at 300.0s!")
    print(f"  - Starting BTC (S0)   : ${start_btc:,.2f}")
    print(f"  - Final BTC Price     : ${final_btc:,.2f}")
    print(f"  - Outcome             : {'UP (YES)' if final_btc >= start_btc else 'DOWN (NO)'}")
    print(f"  - Winning Contract    : {winner.upper()}")
    print(f"  - Final USDC Balance  : ${wallet.balance:.2f}")
    print("=" * 80)

if __name__ == "__main__":
    run_single_round_visualization()
