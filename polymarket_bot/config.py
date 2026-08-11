"""Configuration management for polymarket_bot."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

load_dotenv()


class Config(BaseModel):
    """Bot configuration loaded from environment variables."""

    # Polymarket API
    host: str = Field(
        default="https://clob.polymarket.com",
        description="Polymarket CLOB host URL",
    )
    chain_id: int = Field(
        default=137,
        description="Polygon chain ID (137 = mainnet, 80002 = amoy testnet)",
    )

    # Wallet
    private_key: str = Field(
        description="Ethereum private key of trading wallet",
    )

    # Optional L2 API credentials (derived or provided)
    api_key: Optional[str] = Field(default=None)
    api_secret: Optional[str] = Field(default=None)
    api_passphrase: Optional[str] = Field(default=None)

    # Markets to trade
    market_ids: list[str] = Field(
        default_factory=list,
        description="Condition IDs of markets to trade",
    )

    # Strategy
    strategy: str = Field(
        default="market_maker",
        description="Trading strategy name",
    )
    max_position_size: float = Field(
        default=100.0,
        description="Maximum position size in USDC",
    )
    min_spread: float = Field(
        default=0.02,
        description="Minimum spread (as a fraction) for market making",
    )
    order_size: float = Field(
        default=10.0,
        description="Default order size in USDC",
    )
    poll_interval: int = Field(
        default=30,
        description="Polling interval in seconds",
    )

    # Logging
    log_level: str = Field(default="INFO")
    log_file: Optional[str] = Field(default="polymarket_bot.log")

    @field_validator("private_key")
    @classmethod
    def validate_private_key(cls, v: str) -> str:
        if not v or v == "0xYOUR_PRIVATE_KEY_HERE":
            raise ValueError("PRIVATE_KEY must be set to a valid Ethereum private key")
        if not v.startswith("0x"):
            v = "0x" + v
        return v

    @field_validator("market_ids", mode="before")
    @classmethod
    def parse_market_ids(cls, v):
        if isinstance(v, str):
            return [m.strip() for m in v.split(",") if m.strip()]
        return v or []

    @classmethod
    def from_env(cls) -> "Config":
        """Load configuration from environment variables."""
        return cls(
            host=os.getenv("POLYMARKET_HOST", "https://clob.polymarket.com"),
            chain_id=int(os.getenv("POLYMARKET_CHAIN_ID", "137")),
            private_key=os.getenv("PRIVATE_KEY", ""),
            api_key=os.getenv("POLYMARKET_API_KEY") or None,
            api_secret=os.getenv("POLYMARKET_API_SECRET") or None,
            api_passphrase=os.getenv("POLYMARKET_API_PASSPHRASE") or None,
            market_ids=os.getenv("MARKET_IDS", ""),
            strategy=os.getenv("STRATEGY", "market_maker"),
            max_position_size=float(os.getenv("MAX_POSITION_SIZE", "100")),
            min_spread=float(os.getenv("MIN_SPREAD", "0.02")),
            order_size=float(os.getenv("ORDER_SIZE", "10")),
            poll_interval=int(os.getenv("POLL_INTERVAL", "30")),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            log_file=os.getenv("LOG_FILE", "polymarket_bot.log"),
        )
