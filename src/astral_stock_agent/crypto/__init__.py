"""Binance spot crypto path, kept separate from the US-stock Paper stores.

Only the PAPER mode is implemented: real Binance public market data, simulated
funds. TESTNET and LIVE are declared so they can be refused explicitly; no code
in this package holds API keys or sends signed requests.
"""

MODES = ("paper", "testnet", "live")
IMPLEMENTED_MODES = ("paper",)
