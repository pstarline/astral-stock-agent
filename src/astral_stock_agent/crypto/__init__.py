"""Binance spot crypto path, kept separate from the US-stock Paper stores.

PAPER: real public market data, simulated funds. TESTNET: same decisions sent
as real orders to Binance's virtual-funds Spot Testnet/Demo. LIVE is declared
only so it can be refused; no code here can sign requests for a live host.
"""

MODES = ("paper", "testnet", "live")
IMPLEMENTED_MODES = ("paper", "testnet")  # live: refused until approved
