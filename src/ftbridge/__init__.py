"""freqtrade-compatible REST API for bots that run on another engine (NautilusTrader first)."""
from .bridge import Bridge, BridgeConfig
from .ledger import TradeLedger

__all__ = ["Bridge", "BridgeConfig", "TradeLedger"]
__version__ = "0.1.0"
