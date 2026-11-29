"""TESTNET worker: the PAPER decision pipeline, executed as real orders on Binance's
virtual-funds Spot Testnet (or Demo Mode).

* Signals use the same live public market data as PAPER; order rules, book
  prices and valuation use the testnet exchange itself.
* The portfolio is DERIVED from exchange-confirmed orders in the write-ahead
  order ledger (budget = ``initial_cash``), so an order that is resolved late
  is counted exactly once, without editing earlier step records.
* Every step first reconciles unresolved orders. While any remains unresolved,
  the step is recorded as ``order_unresolved`` and no new order is sent.
* Exchange balances must cover the ledger's holdings and cash; otherwise the
  worker halts and alerts (e.g. after a monthly testnet reset).
"""
from decimal import Decimal
import json

from .binance_data import BinanceDataError, PublicClient
from .binance_signed import TEST_ENVIRONMENTS, OrderAPIError
from .spot_paper import Position, SpotPortfolio
from .testnet_orders import TERMINAL, OrderLedger, TestnetExecutor, balances
from .worker import PaperWorker

ZERO = Decimal(0)


def _fees(row):
    out = {}
    for f in json.loads(row["fills"]):
        out[f["commission_asset"]] = out.get(f["commission_asset"], ZERO) + Decimal(f["commission"])
    return out


def derive_portfolio(rows, initial_cash, quote="USDT"):
    """Fold exchange-confirmed executions into a SpotPortfolio.

    Returns (portfolio, {client_id: realized_pnl}). Fees in the base asset
    reduce the received/sold quantity; fees in the quote asset reduce cash;
    fees in any other asset are not deducted (recorded on the order only).
    """
    pf = SpotPortfolio(quote, Decimal(initial_cash))
    realized = {}
    for row in rows:
        executed = Decimal(row["executed_qty"])
        if row["state"] not in TERMINAL or executed <= 0:
            continue
        symbol = row["symbol"]
        if not symbol.endswith(quote):
            raise ValueError("only quote-asset pairs are supported")
        base = symbol[: -len(quote)]
        amount = Decimal(row["cum_quote"])
        fees = _fees(row)
        fee_base, fee_quote = fees.get(base, ZERO), fees.get(quote, ZERO)
        avg = amount / executed
        pos = pf.position(symbol)
        if row["side"] == "BUY":
            pos = Position(pos.qty + executed - fee_base, pos.cost + amount + fee_quote)
            pf.cash -= amount + fee_quote
            realized[row["client_id"]] = ZERO
        else:
            out = executed + fee_base
            if out > pos.qty:
                raise ValueError("ledger sold more than it holds; reconciliation required")
            cost_out = pos.cost * out / pos.qty
            proceeds = amount - fee_quote
            pnl = proceeds - cost_out
            pf.cash += proceeds
            pf.realized_pnl += pnl
            realized[row["client_id"]] = pnl
            pos = Position(pos.qty - out, pos.cost - cost_out)
        pf.fees_quote += fee_quote + fee_base * avg
        pf.positions[symbol] = pos
    return pf, realized


class TestnetWorker(PaperWorker):
    __test__ = False
    MODE = "testnet"

    def __init__(self, root, config, *, signed_client, exec_market, environment,
                 client=None, clock_ms=None, sender=None):
        super().__init__(root, config, client=client, clock_ms=clock_ms, sender=sender)
        self.ledger = OrderLedger(self.root / "testnet_orders.sqlite").bind_environment(environment)
        self.executor = TestnetExecutor(signed_client, self.ledger, clock_ms=self.clock_ms)
        self.signed, self.exec_market = signed_client, exec_market
        self._unresolved, self._balances = [], {}

    def tick(self):
        # Keep resolving ambiguous orders every minute, not only at the next bar.
        if not self.halted and self.ledger.unresolved():
            try:
                self.executor.reconcile()
            except OrderAPIError:
                pass
        return super().tick()

    def _rules(self, symbol):
        return self.exec_market.symbol_rules(symbol)

    def _book(self, symbol):
        return self.exec_market.book_ticker(symbol)

    def _fetch(self, step, now):
        market = super()._fetch(step, now)
        try:
            self._unresolved = self.executor.reconcile()
            self._balances = balances(self.signed.account())
        except OrderAPIError as error:
            raise BinanceDataError("network" if error.kind == "unknown" else error.kind,
                                   "testnet order/account query failed") from None
        return market

    def _portfolio(self, head):
        return derive_portfolio(self.ledger.all_orders(), self.config["initial_cash"])[0]

    def _base_record(self, step, head, status):
        record = super()._base_record(step, head, status)
        record["unresolved_orders"] = len(self.ledger.unresolved())
        return record

    def _before_trade(self, step, head, pf):
        if self._unresolved:
            return "order_unresolved", ["불명확 주문 대조 중이라 이번 구간 신규 주문 없음"]
        for symbol, pos in pf.positions.items():
            base = symbol[:-4]
            if self._balances.get(base, ZERO) < pos.qty:
                raise ValueError(f"exchange {base} balance below ledger holdings; testnet reset?")
        if self._balances.get("USDT", ZERO) < pf.cash:
            raise ValueError("exchange USDT balance below ledger cash; testnet reset or budget too high")
        return None, []

    def _execute(self, pf, intents, market, rules, fee, slip, step):
        prefix = f"tn{step // 1000}-"
        done, unresolved = [], False
        for intent in intents:
            client_id = prefix + str(self.ledger.count_prefix(prefix))
            state = self.executor.submit_market(intent.symbol, intent.side, intent.qty, client_id)
            row = self.ledger.get(client_id)
            if Decimal(row["executed_qty"]) > 0 and state in TERMINAL:
                done.append(row)
            if state not in TERMINAL:
                unresolved = True
                break
        pf, realized = derive_portfolio(self.ledger.all_orders(), self.config["initial_cash"])
        fills = []
        for row in done:
            executed, amount, fees = Decimal(row["executed_qty"]), Decimal(row["cum_quote"]), _fees(row)
            base = row["symbol"][:-4]
            price = amount / executed
            fee_quote = fees.get("USDT", ZERO) + fees.get(base, ZERO) * price
            fills.append({"symbol": row["symbol"], "side": row["side"], "qty": str(executed),
                          "price": str(price), "notional": str(amount), "client_id": row["client_id"],
                          "exchange_status": row["exchange_status"], "fee_quote": str(fee_quote),
                          "fees": {k: str(v) for k, v in fees.items()},
                          "realized_pnl": str(realized.get(row["client_id"], ZERO))})
        return pf, fills, unresolved


def build_testnet_worker(root, config, environ, *, sender=None):
    from .testnet_cli import _client, _environment
    environment = _environment(environ)
    return TestnetWorker(root, config, signed_client=_client(environ),
                         exec_market=PublicClient(TEST_ENVIRONMENTS[environment]),
                         environment=environment, sender=sender)
