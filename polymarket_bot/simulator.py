import random
import math
from typing import Dict, List, Tuple

class BTCSimulator:
    """
    Simulates the price of Bitcoin using Geometric Brownian Motion (GBM).
    """
    def __init__(self, start_price: float = 95000.0, daily_volatility: float = 0.03):
        self.start_price = start_price
        self.daily_volatility = daily_volatility
        # Volatility per second
        self.vol_second = daily_volatility / math.sqrt(86400)
        self.current_price = start_price
        self.price_history = [start_price]

    def reset(self, start_price: float = None):
        if start_price is not None:
            self.start_price = start_price
        self.current_price = self.start_price
        self.price_history = [self.start_price]

    def step(self) -> float:
        """
        Advances the BTC price by 1 second.
        """
        # Generate standard normal random variable using Box-Muller transform
        z = random.normalvariate(0, 1)
        # GBM step formula
        drift = -0.5 * (self.vol_second ** 2)
        diffusion = self.vol_second * z
        self.current_price *= math.exp(drift + diffusion)
        self.price_history.append(self.current_price)
        return self.current_price

    def get_price_at_second(self, sec: int) -> float:
        if sec < len(self.price_history):
            return self.price_history[sec]
        return self.current_price


class PolymarketCLOBSimulator:
    """
    Simulates the Polymarket Central Limit Order Book (CLOB) for BTC 5m binary markets.
    Implements market lag (latency of market makers), bid-ask spread, and random order book noise.
    """
    def __init__(self, 
                 btc_sim: BTCSimulator, 
                 round_duration: int = 300, 
                 lag_seconds: int = 5, 
                 spread: float = 0.01,
                 noise_std: float = 0.01):
        self.btc_sim = btc_sim
        self.round_duration = round_duration
        self.lag_seconds = lag_seconds
        self.spread = spread
        self.noise_std = noise_std
        # Volatility per second for theoretical option pricing
        self.vol_second = btc_sim.vol_second

    def get_theoretical_probability(self, start_price: float, current_price: float, remaining_seconds: int) -> float:
        """
        Calculates the theoretical probability of "Up" using a Black-Scholes-like 
        binary option model (cumulative normal distribution of log-returns).
        """
        if remaining_seconds <= 0:
            return 1.0 if current_price >= start_price else 0.0
            
        # Standard deviation of log-return over the remaining time
        sigma_std = self.vol_second * math.sqrt(remaining_seconds)
        
        # d1 term (drift is assumed to be 0 for short 5m horizon)
        d1 = math.log(current_price / start_price) / sigma_std
        
        # Standard normal CDF
        prob_up = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
        return prob_up

    def get_orderbook(self, current_second: int) -> Dict[str, List[Dict[str, str]]]:
        """
        Generates the current order book for 'Up' (YES) and 'Down' (NO) contracts.
        Applies a time-lag to the Polymarket price based on the spot BTC price lag_seconds ago.
        """
        start_price = self.btc_sim.start_price
        
        # Polymarket market makers calculate prices with a delay (lag_seconds)
        lagged_second = max(0, current_second - self.lag_seconds)
        lagged_btc_price = self.btc_sim.get_price_at_second(lagged_second)
        
        remaining_seconds = self.round_duration - current_second
        
        # Get lagged theoretical probability
        lagged_prob_up = self.get_theoretical_probability(start_price, lagged_btc_price, remaining_seconds)
        
        # Add some noise to simulate market friction
        noise = random.normalvariate(0, self.noise_std)
        fair_price_up = max(0.01, min(0.99, lagged_prob_up + noise))
        fair_price_down = 1.0 - fair_price_up
        
        # Calculate Bids and Asks with spread
        best_bid_up = max(0.01, fair_price_up - self.spread / 2)
        best_ask_up = min(0.99, fair_price_up + self.spread / 2)
        
        best_bid_down = max(0.01, fair_price_down - self.spread / 2)
        best_ask_down = min(0.99, fair_price_down + self.spread / 2)
        
        # Build Order Book
        # Returns order books formatted similarly to Polymarket CLOB API
        return {
            "up": {
                "bids": [{"price": f"{best_bid_up:.2f}", "size": "1000.0"}],
                "asks": [{"price": f"{best_ask_up:.2f}", "size": "1000.0"}]
            },
            "down": {
                "bids": [{"price": f"{best_bid_down:.2f}", "size": "1000.0"}],
                "asks": [{"price": f"{best_ask_down:.2f}", "size": "1000.0"}]
            }
        }


class MockWallet:
    """
    Manages user USDC balance, holdings, trades and settlement.
    """
    def __init__(self, initial_balance: float = 100.0, transaction_fee_rate: float = 0.0005):
        self.initial_balance = initial_balance
        self.balance = initial_balance
        self.transaction_fee_rate = transaction_fee_rate
        self.holdings = {
            "up": 0.0,   # Number of Up contracts
            "down": 0.0  # Number of Down contracts
        }
        self.trade_history = []

    def reset(self):
        self.balance = self.initial_balance
        self.holdings = {"up": 0.0, "down": 0.0}
        self.trade_history = []

    def execute_trade(self, side: str, contract_type: str, price: float, usdc_amount: float, second: int) -> bool:
        """
        Executes a mock trade.
        side: "buy"
        contract_type: "up" or "down"
        price: buy price (the best ask on the book)
        usdc_amount: capital allocated to this trade
        """
        if usdc_amount <= 0:
            return False
            
        fee = usdc_amount * self.transaction_fee_rate
        total_cost = usdc_amount + fee
        
        if total_cost > self.balance:
            # Scale down amount to fit available balance
            total_cost = self.balance
            usdc_amount = total_cost / (1.0 + self.transaction_fee_rate)
            fee = total_cost - usdc_amount
            
        if usdc_amount < 0.1: # Tiny amounts ignored
            return False

        contracts_bought = usdc_amount / price
        self.balance -= total_cost
        self.holdings[contract_type] += contracts_bought
        
        self.trade_history.append({
            "second": second,
            "action": f"BUY_{contract_type.upper()}",
            "price": price,
            "usdc_amount": usdc_amount,
            "fee": fee,
            "contracts": contracts_bought
        })
        return True

    def settle_round(self, final_btc_price: float, start_btc_price: float) -> Tuple[float, str]:
        """
        Settles the current round based on BTC outcome.
        Returns a tuple of (payout, winning_outcome)
        """
        winning_outcome = "up" if final_btc_price >= start_btc_price else "down"
        winning_contracts = self.holdings[winning_outcome]
        
        # Winning contracts settle to 1.0 USDC, losing contracts settle to 0.0 USDC
        payout = winning_contracts * 1.0
        self.balance += payout
        
        # Clear holdings for the next round
        old_holdings = self.holdings.copy()
        self.holdings = {"up": 0.0, "down": 0.0}
        
        return payout, winning_outcome
