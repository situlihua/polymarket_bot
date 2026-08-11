import math
from typing import Dict, List, Tuple

class OptionPricingStrategy:
    """
    Implements a real-time option-pricing latency-arbitrage strategy.
    Compares low-latency BTC spot price predictions to Polymarket CLOB books
    and places mispricing trades using a fractional Kelly Criterion.
    """
    def __init__(self, 
                 entry_threshold: float = 0.03,      # Min edge required to trade (e.g. 3%)
                 kelly_fraction: float = 0.1,        # 10% Kelly (fractional Kelly for safety)
                 max_position_pct: float = 0.15,     # Max 15% of capital on a single trade
                 min_time_seconds: int = 15,         # Do not trade if less than 15s remaining
                 max_time_seconds: int = 285):       # Do not trade in the first 15s (let book stabilize)
        self.entry_threshold = entry_threshold
        self.kelly_fraction = kelly_fraction
        self.max_position_pct = max_position_pct
        self.min_time_seconds = min_time_seconds
        self.max_time_seconds = max_time_seconds

    def calculate_theoretical_probability(self, start_price: float, current_price: float, remaining_seconds: int, vol_second: float) -> float:
        """
        Calculates the theoretical probability that BTC ends UP (final >= start).
        Uses standard cumulative normal distribution.
        """
        if remaining_seconds <= 0:
            return 1.0 if current_price >= start_price else 0.0
            
        sigma_std = vol_second * math.sqrt(remaining_seconds)
        d1 = math.log(current_price / start_price) / sigma_std
        
        # Standard normal CDF
        prob_up = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
        return prob_up

    def get_trading_decision(self, 
                             start_price: float, 
                             current_btc_price: float, 
                             current_second: int, 
                             round_duration: int,
                             orderbook: Dict, 
                             wallet_balance: float, 
                             vol_second: float) -> Tuple[str, str, float, float]:
        """
        Determines whether to BUY 'up', BUY 'down', or HOLD.
        Returns a tuple: (action, contract_type, execution_price, usdc_amount)
        - action: "BUY" or "HOLD"
        - contract_type: "up", "down", or ""
        - execution_price: float price
        - usdc_amount: capital to allocate
        """
        remaining_seconds = round_duration - current_second
        
        # Time constraints check
        if remaining_seconds < self.min_time_seconds or remaining_seconds > self.max_time_seconds:
            return "HOLD", "", 0.0, 0.0

        # Calculate live, zero-latency theoretical probability of UP
        p_up_theo = self.calculate_theoretical_probability(start_price, current_btc_price, remaining_seconds, vol_second)
        p_down_theo = 1.0 - p_up_theo

        # Extract best ask prices from Polymarket book
        try:
            best_ask_up = float(orderbook["up"]["asks"][0]["price"])
            best_ask_down = float(orderbook["down"]["asks"][0]["price"])
        except (KeyError, IndexError, ValueError):
            # If orderbook doesn't have valid ask quotes, hold
            return "HOLD", "", 0.0, 0.0

        # 1. Evaluate "UP" contract mispricing
        # Edge is: theoretical probability - current market ask price
        edge_up = p_up_theo - best_ask_up
        
        # 2. Evaluate "DOWN" contract mispricing
        edge_down = p_down_theo - best_ask_down

        # Select the larger edge
        if edge_up > edge_down and edge_up >= self.entry_threshold:
            # We want to BUY UP
            # Standard Kelly fraction: f* = (p - P) / (1 - P)
            # where p = theoretical prob, P = best ask price
            raw_kelly = (p_up_theo - best_ask_up) / (1.0 - best_ask_up) if best_ask_up < 1.0 else 0.0
            allocated_pct = max(0.0, raw_kelly * self.kelly_fraction)
            # Cap at maximum position percentage
            allocated_pct = min(allocated_pct, self.max_position_pct)
            usdc_to_bet = allocated_pct * wallet_balance
            
            if usdc_to_bet >= 1.0: # Minimum order size is 1 USDC
                return "BUY", "up", best_ask_up, usdc_to_bet

        elif edge_down >= self.entry_threshold:
            # We want to BUY DOWN
            raw_kelly = (p_down_theo - best_ask_down) / (1.0 - best_ask_down) if best_ask_down < 1.0 else 0.0
            allocated_pct = max(0.0, raw_kelly * self.kelly_fraction)
            allocated_pct = min(allocated_pct, self.max_position_pct)
            usdc_to_bet = allocated_pct * wallet_balance
            
            if usdc_to_bet >= 1.0:
                return "BUY", "down", best_ask_down, usdc_to_bet

        return "HOLD", "", 0.0, 0.0
