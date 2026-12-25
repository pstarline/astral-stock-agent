"""Simulated spot accounting for crypto (fractional quantities, Decimal money).

Fee model mirrors Binance spot defaults without BNB discount: a BUY pays the
commission in the received base asset, a SELL pays it in the received quote
asset. Because of that, positions can hold sub-stepSize "dust" that cannot be
sold; it stays in the books and is marked to market.

Execution model (shared by backtest and Paper worker): a decision made from
the bar that closed at T is filled at the open of the bar starting at T, with
adverse slippage. This is a simulation, never evidence of a real fill.
"""
from dataclasses import dataclass, field, asdict
from decimal import Decimal

ZERO = Decimal(0)
Q8 = Decimal("0.00000001")


def q8(value):
    return Decimal(value).quantize(Q8)


@dataclass
class Position:
    qty: Decimal = ZERO
    cost: Decimal = ZERO  # total quote spent incl. fees, for remaining qty

    @property
    def avg_price(self):
        return self.cost / self.qty if self.qty > 0 else ZERO


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    side: str  # BUY / SELL
    qty: Decimal
    reason: str


@dataclass(frozen=True)
class Fill:
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    notional: Decimal
    fee_asset: str
    fee_amount: Decimal
    fee_quote: Decimal
    realized_pnl: Decimal

    def to_dict(self):
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}


@dataclass
class SpotPortfolio:
    quote_asset: str
    cash: Decimal
    positions: dict = field(default_factory=dict)
    realized_pnl: Decimal = ZERO
    fees_quote: Decimal = ZERO

    def position(self, symbol):
        return self.positions.get(symbol) or Position()

    def equity(self, prices):
        total = self.cash
        for symbol, pos in self.positions.items():
            if pos.qty > 0:
                total += pos.qty * prices[symbol]
        return total

    def unrealized(self, prices):
        return sum((pos.qty * prices[s] - pos.cost for s, pos in self.positions.items()
                    if pos.qty > 0), ZERO)

    def weights(self, prices):
        equity = self.equity(prices)
        if equity <= 0:
            return {}
        return {s: p.qty * prices[s] / equity for s, p in self.positions.items() if p.qty > 0}

    def apply(self, intent, *, open_price, base_asset, fee_rate, slippage_bps):
        """Fill an intent at ``open_price`` with adverse slippage."""
        if intent.qty <= 0 or open_price <= 0:
            raise ValueError("positive qty and price required")
        slip = Decimal(slippage_bps) / Decimal(10_000)
        fee_rate = Decimal(fee_rate)
        pos = self.position(intent.symbol)
        if intent.side == "BUY":
            price = open_price * (1 + slip)
            notional = intent.qty * price
            if notional > self.cash:
                raise ValueError("insufficient simulated cash")
            fee_base = intent.qty * fee_rate
            self.cash -= notional
            pos = Position(pos.qty + intent.qty - fee_base, pos.cost + notional)
            fill = Fill(intent.symbol, "BUY", intent.qty, price, notional, base_asset,
                        fee_base, fee_base * price, ZERO)
        elif intent.side == "SELL":
            if intent.qty > pos.qty:
                raise ValueError("insufficient simulated position")
            price = open_price * (1 - slip)
            notional = intent.qty * price
            fee_quote = notional * fee_rate
            cost_out = pos.cost * intent.qty / pos.qty
            realized = notional - fee_quote - cost_out
            self.cash += notional - fee_quote
            pos = Position(pos.qty - intent.qty, pos.cost - cost_out)
            self.realized_pnl += realized
            fill = Fill(intent.symbol, "SELL", intent.qty, price, notional, self.quote_asset,
                        fee_quote, fee_quote, realized)
        else:
            raise ValueError("side must be BUY or SELL")
        self.fees_quote += fill.fee_quote
        self.positions[intent.symbol] = pos
        return fill

    def to_dict(self):
        return {
            "quote_asset": self.quote_asset, "cash": str(self.cash),
            "realized_pnl": str(self.realized_pnl), "fees_quote": str(self.fees_quote),
            "positions": {s: {"qty": str(p.qty), "cost": str(p.cost)}
                          for s, p in sorted(self.positions.items())},
        }

    @classmethod
    def from_dict(cls, data):
        return cls(data["quote_asset"], Decimal(data["cash"]),
                   {s: Position(Decimal(p["qty"]), Decimal(p["cost"]))
                    for s, p in data["positions"].items()},
                   Decimal(data["realized_pnl"]), Decimal(data["fees_quote"]))


def plan_rebalance(portfolio, targets, prices, rules, *, band=Decimal("0.05"),
                   slippage_bps=0, fee_rate=0, exec_prices=None):
    """Turn target weights into exchange-valid intents; sells come first.

    A non-zero target is traded only when its weight differs by more than
    ``band`` (avoids fee churn). Moving to zero always sells what is sellable.
    Buys are sized from cash remaining after the planned sells. Returns
    (intents, skipped) where skipped lists (symbol, reason) for transparency.

    ``exec_prices`` ({symbol: (bid, ask)}) are the prices fills will use:
    sell proceeds are estimated at the bid and buys sized at the ask, so a
    wide spread can never plan more spending than the cash available (an
    all-in small-cap account halted on 2026-12-25 when buys were sized at mid).
    """
    def sell_px(symbol):
        return exec_prices[symbol][0] if exec_prices and symbol in exec_prices else prices[symbol]

    def buy_px(symbol):
        return exec_prices[symbol][1] if exec_prices and symbol in exec_prices else prices[symbol]

    equity = portfolio.equity(prices)
    current = portfolio.weights(prices)
    slip = Decimal(slippage_bps) / Decimal(10_000)
    intents, skipped, cash = [], [], portfolio.cash
    buys = []
    for symbol in sorted(set(targets) | set(current)):
        if symbol not in rules:
            continue  # no exchange rules this step (e.g. carried-forward dust): never trade it
        target = Decimal(targets.get(symbol, 0))
        now = current.get(symbol, ZERO)
        r, price = rules[symbol], prices[symbol]
        if target == 0 and now > 0:
            qty = r.floor_qty(portfolio.position(symbol).qty)
            if qty * price < r.min_notional or qty < r.min_qty:
                continue  # unsellable dust left by base-asset fees; stays on the books
            problem = r.check_order(qty, price)
            if problem:
                skipped.append((symbol, "exit: " + problem))
                continue
            intents.append(OrderIntent(symbol, "SELL", qty, "exit"))
            cash += qty * sell_px(symbol) * (1 - slip) * (1 - Decimal(fee_rate))
        elif abs(target - now) > band:
            delta = (target - now) * equity
            if delta < 0:
                qty = r.floor_qty(min(-delta / price, portfolio.position(symbol).qty))
                problem = r.check_order(qty, price)
                if problem:
                    skipped.append((symbol, "reduce: " + problem))
                    continue
                intents.append(OrderIntent(symbol, "SELL", qty, "reduce"))
                cash += qty * sell_px(symbol) * (1 - slip) * (1 - Decimal(fee_rate))
            else:
                buys.append((symbol, delta))
    for symbol, delta in buys:
        r, price = rules[symbol], buy_px(symbol)
        budget = min(delta, cash * Decimal("0.999"))
        qty = r.floor_qty(budget / (price * (1 + slip)))
        problem = r.check_order(qty, price)
        if problem:
            skipped.append((symbol, "entry: " + problem))
            continue
        intents.append(OrderIntent(symbol, "BUY", qty, "entry" if current.get(symbol, 0) == 0 else "add"))
        cash -= qty * price * (1 + slip)
    return intents, skipped
