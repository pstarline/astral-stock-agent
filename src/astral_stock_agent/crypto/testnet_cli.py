"""Operator commands for the Binance spot TESTNET (virtual funds only).

    python -m astral_stock_agent.crypto.testnet_cli init
    python -m astral_stock_agent.crypto.testnet_cli check
    python -m astral_stock_agent.crypto.testnet_cli smoke --symbol BTCUSDT --quote 20 --confirm-testnet
    python -m astral_stock_agent.crypto.testnet_cli limit-smoke --confirm-testnet
    python -m astral_stock_agent.crypto.testnet_cli reconcile

Env: BINANCE_TEST_ENV=testnet|demo (default testnet), BINANCE_TESTNET_API_KEY,
BINANCE_TESTNET_API_SECRET (keys of that virtual-funds environment only),
CRYPTO_TESTNET_ROOT (default /var/lib/astral-crypto-testnet, mode 0700).
Output never contains keys, signatures or raw responses.
"""
import argparse
from decimal import Decimal
import json
import os
import sys
import time

from .binance_data import PublicClient, plain
from .binance_signed import TEST_ENVIRONMENTS, OrderAPIError, SignedClient
from .testnet_orders import Blocked, OrderLedger, TestnetExecutor, balance_detail, balances

DEFAULT_ROOT = "/var/lib/astral-crypto-testnet"
MAX_SMOKE_QUOTE = Decimal(100)


def _clock():
    return int(time.time() * 1000)


def _environment(environ):
    name = environ.get("BINANCE_TEST_ENV", "testnet")
    if name not in TEST_ENVIRONMENTS:
        raise ValueError("BINANCE_TEST_ENV must be testnet or demo")
    return name


def _client(environ, opener=None, clock=_clock):
    return SignedClient(TEST_ENVIRONMENTS[_environment(environ)], environ.get("BINANCE_TESTNET_API_KEY", ""),
                        environ.get("BINANCE_TESTNET_API_SECRET", ""), opener=opener,
                        clock_ms=clock)


def _ledger(environ, create=False):
    root = environ.get("CRYPTO_TESTNET_ROOT", DEFAULT_ROOT)
    ledger = OrderLedger(os.path.join(root, "testnet_orders.sqlite"), create=create)
    return ledger.bind_environment(_environment(environ))


def _summary(row):
    fills = json.loads(row["fills"])
    fees = {}
    for f in fills:
        fees[f["commission_asset"]] = fees.get(f["commission_asset"], Decimal(0)) + Decimal(f["commission"])
    executed = Decimal(row["executed_qty"])
    return {"client_id": row["client_id"], "side": row["side"], "state": row["state"],
            "exchange_status": row["exchange_status"], "requested_qty": row["qty"],
            "executed_qty": str(executed), "quote": row["cum_quote"],
            "avg_price": str(Decimal(row["cum_quote"]) / executed) if executed else None,
            "fees": {k: str(v) for k, v in fees.items()}, "error": row["error"]}


def check(environ, *, opener=None, public=None):
    client = _client(environ, opener)
    account = client.account()
    held = balances(account)
    market = public or PublicClient(TEST_ENVIRONMENTS[_environment(environ)])
    skew = market.server_time() - _clock()
    return {"environment": _environment(environ), "can_trade": account.get("canTrade"), "account_type": account.get("accountType"),
            "clock_skew_ms": skew, "usdt": str(held.get("USDT", 0)),
            "btc": str(held.get("BTC", 0)), "eth": str(held.get("ETH", 0)),
            "unresolved_orders": len(_ledger(environ).unresolved())}


def smoke(environ, symbol, quote, *, opener=None, public=None, clock=_clock):
    quote = Decimal(quote)
    if not 0 < quote <= MAX_SMOKE_QUOTE:
        raise ValueError("smoke quote must be in (0, 100] USDT")
    market = public or PublicClient(TEST_ENVIRONMENTS[_environment(environ)])
    rules = market.symbol_rules(symbol)
    if rules.quote_asset != "USDT":
        raise ValueError("USDT pairs only")
    bid, ask = market.book_ticker(symbol)
    qty = rules.floor_qty(quote / ask)
    problem = rules.check_order(qty, ask)
    if problem:
        raise ValueError("smoke order invalid: " + problem)
    client = _client(environ, opener, clock)
    executor = TestnetExecutor(client, _ledger(environ), clock_ms=clock)
    before = balances(client.account())
    stamp = clock() // 1000
    buy_id = f"smk-{stamp}-B"
    buy_state = executor.submit_market(symbol, "BUY", qty, buy_id)
    result = {"buy": _summary(executor.ledger.get(buy_id))}
    if buy_state == "filled":
        row = executor.ledger.get(buy_id)
        net = Decimal(row["executed_qty"]) - sum(
            (Decimal(f["commission"]) for f in json.loads(row["fills"])
             if f["commission_asset"] == rules.base_asset), Decimal(0))
        sell_qty = rules.floor_qty(net)
        if rules.check_order(sell_qty, bid) is None:
            sell_id = f"smk-{stamp}-S"
            executor.submit_market(symbol, "SELL", sell_qty, sell_id)
            result["sell"] = _summary(executor.ledger.get(sell_id))
    after = balances(client.account())
    for asset in (rules.base_asset, "USDT"):
        result[f"{asset}_change"] = str(after.get(asset, Decimal(0)) - before.get(asset, Decimal(0)))
    result["environment"] = _environment(environ)
    result["unresolved_orders"] = len(executor.ledger.unresolved())
    return result


def limit_smoke(environ, symbol, quote, *, client=None, public=None, clock=_clock):
    """Resting LIMIT BUY 10% below the bid -> verify open -> cancel -> verify.
    Checks the order appears in openOrders, USDT is locked while open and
    released after cancel, and nothing executed."""
    quote = Decimal(quote)
    if not 0 < quote <= MAX_SMOKE_QUOTE:
        raise ValueError("smoke quote must be in (0, 100] USDT")
    market = public or PublicClient(TEST_ENVIRONMENTS[_environment(environ)])
    rules = market.symbol_rules(symbol)
    if rules.quote_asset != "USDT":
        raise ValueError("USDT pairs only")
    bid, _ = market.book_ticker(symbol)
    price = rules.floor_price(bid * Decimal("0.9"))
    qty = rules.floor_qty(quote / price)
    problem = rules.check_order(qty, price)
    if problem:
        raise ValueError("limit smoke order invalid: " + problem)
    client = client or _client(environ, None, clock)
    executor = TestnetExecutor(client, _ledger(environ), clock_ms=clock)
    free0, locked0 = balance_detail(client.account(), "USDT")
    client_id = f"lmt-{clock() // 1000}-B"
    state = executor.submit_limit(symbol, "BUY", qty, price, client_id, "GTC")
    result = {"environment": _environment(environ), "limit_price": plain(price),
              "placed": _summary(executor.ledger.get(client_id))}
    if state == "open":
        listed = [o.get("clientOrderId") for o in client.open_orders(symbol)]
        result["listed_in_open_orders"] = client_id in listed
        _, locked1 = balance_detail(client.account(), "USDT")
        result["usdt_locked_while_open"] = str(locked1 - locked0)
        executor.cancel(symbol, client_id)
        result["after_cancel"] = _summary(executor.ledger.get(client_id))
    free2, locked2 = balance_detail(client.account(), "USDT")
    result["usdt_total_change"] = str((free2 + locked2) - (free0 + locked0))
    result["usdt_locked_change"] = str(locked2 - locked0)
    result["unresolved_orders"] = len(executor.ledger.unresolved())
    return result


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(prog="crypto-testnet")
    p.add_argument("command", choices=("init", "check", "smoke", "limit-smoke", "reconcile"))
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--quote", default="20")
    p.add_argument("--confirm-testnet", action="store_true")
    a = p.parse_args(argv)
    if environ.get("GITHUB_ACTIONS"):
        print("refused in CI", file=sys.stderr)
        return 2
    try:
        if a.command == "init":
            _ledger(environ, create=True)
            out = {"initialized": True}
        elif a.command == "check":
            out = check(environ)
        elif a.command == "reconcile":
            ex = TestnetExecutor(_client(environ), _ledger(environ), clock_ms=_clock)
            out = {"unresolved": ex.reconcile()}
        else:
            if not a.confirm_testnet:
                print("add --confirm-testnet to place virtual testnet orders", file=sys.stderr)
                return 2
            run = limit_smoke if a.command == "limit-smoke" else smoke
            out = run(environ, a.symbol, a.quote)
    except (OrderAPIError, Blocked, ValueError) as error:
        print(json.dumps({"error": type(error).__name__, "detail": str(error)}))
        return 1
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
