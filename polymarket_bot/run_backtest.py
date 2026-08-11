import sys
import os
import math
import random
from typing import List, Dict

# Ensure local package import works
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from simulator import BTCSimulator, PolymarketCLOBSimulator, MockWallet
from strategy import OptionPricingStrategy

def run_simulation(num_rounds: int = 100, 
                   initial_balance: float = 100.0,
                   daily_volatility: float = 0.03, # 3% BTC daily volatility
                   lag_seconds: int = 4,           # Polymarket book lags by 4 seconds
                   spread: float = 0.01,           # 0.01 (1 cent) bid-ask spread
                   noise_std: float = 0.005,        # Small random noise in market maker quotes
                   entry_threshold: float = 0.03,  # Min edge to trade (3%)
                   kelly_fraction: float = 0.1,    # Conservative Kelly (10%)
                   fee_rate: float = 0.0005):       # 5 bps transaction fee
    
    print("=" * 60)
    print("         POLYMARKET BTC 5M LATENCY ARBITRAGE BACKTEST")
    print("=" * 60)
    print(f"Rounds: {num_rounds} | Initial Balance: ${initial_balance:.2f}")
    print(f"BTC Daily Volatility: {daily_volatility*100:.1f}%")
    print(f"Market Maker Lag: {lag_seconds}s | Bid-Ask Spread: ${spread:.2f}")
    print(f"Trade Entry Threshold: {entry_threshold*100:.1f}% Edge")
    print(f"Position Sizing: {kelly_fraction*100:.1f}% Fractional Kelly")
    print(f"Transaction Fee: {fee_rate*10000:.1f} bps")
    print("-" * 60)

    # Initialize components
    btc_sim = BTCSimulator(start_price=95000.0, daily_volatility=daily_volatility)
    clob_sim = PolymarketCLOBSimulator(
        btc_sim=btc_sim, 
        round_duration=300, 
        lag_seconds=lag_seconds, 
        spread=spread,
        noise_std=noise_std
    )
    wallet = MockWallet(initial_balance=initial_balance, transaction_fee_rate=fee_rate)
    strategy = OptionPricingStrategy(
        entry_threshold=entry_threshold,
        kelly_fraction=kelly_fraction,
        max_position_pct=0.15,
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
    total_fees_paid = 0.0
    
    peak_balance = initial_balance
    max_drawdown = 0.0

    # Execute simulation rounds
    for r in range(1, num_rounds + 1):
        # Slightly vary the starting BTC price for each round to simulate continuous market
        start_btc = random.uniform(94000.0, 96000.0)
        btc_sim.reset(start_price=start_btc)
        
        # Round states
        round_trades = 0
        round_trade_log = []
        
        # Run second-by-second simulation for 5 minutes (300 seconds)
        for sec in range(1, 301):
            btc_sim.step()
            
            # Retrieve order book (which lags behind real BTC spot price)
            orderbook = clob_sim.get_orderbook(sec)
            
            # Fetch trading decision from our strategy
            action, contract_type, price, amount = strategy.get_trading_decision(
                start_price=btc_sim.start_price,
                current_btc_price=btc_sim.current_price,
                current_second=sec,
                round_duration=300,
                orderbook=orderbook,
                wallet_balance=wallet.balance,
                vol_second=btc_sim.vol_second
            )
            
            # Execute trade if signaled
            if action == "BUY":
                success = wallet.execute_trade(
                    side="buy",
                    contract_type=contract_type,
                    price=price,
                    usdc_amount=amount,
                    second=sec
                )
                if success:
                    round_trades += 1
                    total_trades += 1
                    last_trade = wallet.trade_history[-1]
                    total_fees_paid += last_trade["fee"]
                    round_trade_log.append(last_trade)

        # Settle the round
        final_btc = btc_sim.current_price
        start_btc = btc_sim.start_price
        
        payout, winner = wallet.settle_round(final_btc, start_btc)
        
        # Check round performance
        current_balance = wallet.balance
        balance_history.append(current_balance)
        
        # Drawdown calculation
        if current_balance > peak_balance:
            peak_balance = current_balance
        drawdown = (peak_balance - current_balance) / peak_balance if peak_balance > 0 else 0.0
        if drawdown > max_drawdown:
            max_drawdown = drawdown

        # Categorize round outcome
        net_profit = current_balance - balance_history[-2]
        
        # Assess individual trade wins inside this settled round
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

        # Output progress every 10 rounds or for the first few rounds
        if r <= 5 or r % 10 == 0 or r == num_rounds:
            print(f"Round {r:03d} | Start BTC: ${start_btc:,.2f} -> End BTC: ${final_btc:,.2f} ({'UP' if final_btc >= start_btc else 'DOWN'}) "
                  f"| Trades: {round_trades} | Net: ${net_profit:+.2f} | Balance: ${current_balance:.2f} ({round_status})")

    # End of Simulation Statistics
    final_balance = wallet.balance
    total_net_profit = final_balance - initial_balance
    roi = (total_net_profit / initial_balance) * 100.0
    
    trade_win_rate = (winning_trades / total_trades * 100.0) if total_trades > 0 else 0.0
    round_win_rate = (rounds_won / (rounds_won + rounds_lost) * 100.0) if (rounds_won + rounds_lost) > 0 else 0.0

    print("=" * 60)
    print("                     BACKTEST SUMMARY")
    print("=" * 60)
    print(f"Initial Capital   : ${initial_balance:.2f}")
    print(f"Final Capital     : ${final_balance:.2f}")
    print(f"Total Net Profit  : ${total_net_profit:+.2f} ({roi:+.2f}% ROI)")
    print(f"Max Drawdown      : {max_drawdown * 100:.2f}%")
    print(f"Total Fees Paid   : ${total_fees_paid:.4f}")
    print("-" * 60)
    print(f"Total Rounds      : {num_rounds}")
    print(f"  - Winning Rounds: {rounds_won} (Net positive profit)")
    print(f"  - Losing Rounds : {rounds_lost} (Net negative profit)")
    print(f"  - No TradeRounds: {rounds_no_trade}")
    print(f"Round Win Rate    : {round_win_rate:.1f}% (excluding no-trade rounds)")
    print("-" * 60)
    print(f"Total Trades      : {total_trades}")
    print(f"  - Winning Trades: {winning_trades}")
    print(f"  - Losing Trades : {losing_trades}")
    print(f"Trade Win Rate    : {trade_win_rate:.1f}%")
    print("=" * 60)

if __name__ == "__main__":
    # Run a backtest of 50 rounds (representing about 4 hours of real-time trading)
    run_simulation(num_rounds=50, initial_balance=100.0)
