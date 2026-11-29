"""Official Binance spot public market data (no API key, no order authority).

Default host is Binance's public market-data-only endpoint
``data-api.binance.vision`` (documented in the Binance Spot API docs). It serves
the same ``/api/v3`` market endpoints without account or trading routes.

Every failure is raised as :class:`BinanceDataError` with a stable ``code`` so
operators can tell network, rate-limit, location, format and validation errors
apart without logging URLs, bodies or secrets (lesson from issue #98).
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_BASE_URL = "https://data-api.binance.vision"
INTERVAL_MS = {
    "15m": 15 * 60_000, "1h": 3_600_000, "4h": 4 * 3_600_000,
    "1d": 86_400_000,
}
MAX_BODY = 8 * 1024 * 1024
KLINE_LIMIT = 1000


class BinanceDataError(RuntimeError):
    """``code`` is one of: network, rate_limited, ip_banned, restricted_location,
    http_status, format, validation, stale, gap, not_trading."""

    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _dec(value, field):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise BinanceDataError("format", f"non-numeric {field}") from None
    if not number.is_finite():
        raise BinanceDataError("format", f"non-finite {field}")
    return number


def plain(value):
    """Decimal -> plain decimal string for the exchange: never scientific
    notation (str(Decimal('5.4E+4')) would be rejected), no trailing zeros."""
    d = Decimal(str(value))
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


@dataclass(frozen=True)
class Bar:
    open_time: int  # ms since epoch, UTC
    close_time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal
    trades: int

    @classmethod
    def from_kline(cls, row):
        if not isinstance(row, list) or len(row) < 9:
            raise BinanceDataError("format", "kline row shape")
        if type(row[0]) is not int or type(row[6]) is not int or type(row[8]) is not int:
            raise BinanceDataError("format", "kline integer fields")
        return cls(row[0], row[6], _dec(row[1], "open"), _dec(row[2], "high"),
                   _dec(row[3], "low"), _dec(row[4], "close"), _dec(row[5], "volume"),
                   _dec(row[7], "quote_volume"), row[8])


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    base_asset: str
    quote_asset: str
    status: str
    spot_allowed: bool
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal

    def floor_qty(self, qty):
        if qty <= 0:
            return Decimal(0)
        steps = (qty / self.step_size).to_integral_value(rounding=ROUND_DOWN)
        return (steps * self.step_size).normalize()

    def floor_price(self, price):
        steps = (price / self.tick_size).to_integral_value(rounding=ROUND_DOWN)
        return (steps * self.tick_size).normalize()

    def check_order(self, qty, price):
        """Return None if a market order of ``qty`` at ``price`` meets filters."""
        if self.status != "TRADING" or not self.spot_allowed:
            return "symbol not trading"
        if qty <= 0 or qty < self.min_qty:
            return "below LOT_SIZE minQty"
        if qty > self.max_qty:
            return "above LOT_SIZE maxQty"
        if qty != self.floor_qty(qty):
            return "qty not multiple of stepSize"
        if qty * price < self.min_notional:
            return "below NOTIONAL minNotional"
        return None


def parse_symbol_rules(info):
    try:
        filters = {f["filterType"]: f for f in info["filters"]}
        lot, price = filters["LOT_SIZE"], filters["PRICE_FILTER"]
        notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL")
        rules = SymbolRules(
            symbol=info["symbol"], base_asset=info["baseAsset"],
            quote_asset=info["quoteAsset"], status=info["status"],
            spot_allowed=info.get("isSpotTradingAllowed") is True,
            tick_size=_dec(price["tickSize"], "tickSize"),
            step_size=_dec(lot["stepSize"], "stepSize"),
            min_qty=_dec(lot["minQty"], "minQty"), max_qty=_dec(lot["maxQty"], "maxQty"),
            min_notional=_dec(notional["minNotional"], "minNotional") if notional else Decimal(0),
        )
    except (KeyError, TypeError):
        raise BinanceDataError("format", "exchangeInfo symbol shape") from None
    if rules.tick_size <= 0 or rules.step_size <= 0:
        raise BinanceDataError("format", "non-positive tick/step")
    return rules


def validate_bars(bars, interval):
    """Strict continuity and OHLC sanity; raises on the first problem."""
    step = INTERVAL_MS[interval]
    previous = None
    for bar in bars:
        if bar.close_time != bar.open_time + step - 1:
            raise BinanceDataError("validation", "close_time does not match interval")
        if not (bar.low > 0 and bar.low <= min(bar.open, bar.close)
                and bar.high >= max(bar.open, bar.close) and bar.volume >= 0):
            raise BinanceDataError("validation", "OHLCV sanity")
        if previous is not None:
            if bar.open_time <= previous.open_time:
                raise BinanceDataError("validation", "bars not strictly increasing")
            if bar.open_time != previous.open_time + step:
                raise BinanceDataError("gap", "missing bar between "
                                       f"{previous.open_time} and {bar.open_time}")
        previous = bar
    return bars


def clean_bars(bars, interval):
    """RESEARCH ONLY: drop exchange-maintenance bars whose close_time does not
    match the interval and accept the resulting gaps. Ordering and OHLC sanity
    stay strict. Returns (bars, {"dropped": n, "gaps": n}). The Paper/Testnet
    workers never use this; they refuse irregular data instead."""
    step = INTERVAL_MS[interval]
    kept, dropped, gaps = [], 0, 0
    for bar in bars:
        if bar.close_time != bar.open_time + step - 1:
            dropped += 1
            continue
        if not (bar.low > 0 and bar.low <= min(bar.open, bar.close)
                and bar.high >= max(bar.open, bar.close) and bar.volume >= 0):
            raise BinanceDataError("validation", "OHLCV sanity")
        if kept and bar.open_time <= kept[-1].open_time:
            raise BinanceDataError("validation", "bars not strictly increasing")
        if kept and bar.open_time != kept[-1].open_time + step:
            gaps += 1
        kept.append(bar)
    return kept, {"dropped": dropped, "gaps": gaps}


class PublicClient:
    """Minimal REST client. ``opener`` and ``sleep`` are injectable for tests."""

    def __init__(self, base_url=DEFAULT_BASE_URL, *, opener=None, timeout=10,
                 sleep=time.sleep, min_interval=0.05):
        if not base_url.startswith("https://"):
            raise BinanceDataError("validation", "https base URL required")
        self.base_url = base_url.rstrip("/")
        self._opener = opener or build_opener(_NoRedirect())
        self._timeout = timeout
        self._sleep = sleep
        self._min_interval = min_interval
        self.last_used_weight = None

    def _get(self, path, params=None):
        url = self.base_url + path + ("?" + urlencode(params) if params else "")
        request = Request(url, headers={"User-Agent": "spot-paper-client"}, method="GET")
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                weight = response.headers.get("x-mbx-used-weight-1m")
                body = response.read(MAX_BODY + 1)
        except HTTPError as error:
            code = error.code
            error.close()
            if code == 429:
                raise BinanceDataError("rate_limited", "HTTP 429") from None
            if code == 418:
                raise BinanceDataError("ip_banned", "HTTP 418") from None
            if code == 451:
                raise BinanceDataError("restricted_location", "HTTP 451") from None
            raise BinanceDataError("http_status", f"HTTP {code}") from None
        except (URLError, TimeoutError, OSError):
            raise BinanceDataError("network", "request failed") from None
        if len(body) > MAX_BODY:
            raise BinanceDataError("format", "response too large")
        try:
            data = json.loads(body)
        except ValueError:
            raise BinanceDataError("format", "invalid JSON") from None
        if weight and weight.isdigit():
            self.last_used_weight = int(weight)
            if self.last_used_weight > 4000:  # documented limit is 6000/min
                self._sleep(30)
        self._sleep(self._min_interval)
        return data

    def server_time(self):
        data = self._get("/api/v3/time")
        if not isinstance(data, dict) or type(data.get("serverTime")) is not int:
            raise BinanceDataError("format", "time shape")
        return data["serverTime"]

    def symbol_rules(self, symbol):
        data = self._get("/api/v3/exchangeInfo", {"symbol": symbol})
        try:
            (info,) = data["symbols"]
        except (KeyError, TypeError, ValueError):
            raise BinanceDataError("format", "exchangeInfo shape") from None
        if info.get("symbol") != symbol:
            raise BinanceDataError("format", "exchangeInfo symbol mismatch")
        return parse_symbol_rules(info)

    def book_ticker(self, symbol):
        data = self._get("/api/v3/ticker/bookTicker", {"symbol": symbol})
        if not isinstance(data, dict) or data.get("symbol") != symbol:
            raise BinanceDataError("format", "bookTicker shape")
        bid, ask = _dec(data["bidPrice"], "bid"), _dec(data["askPrice"], "ask")
        if not 0 < bid <= ask:
            raise BinanceDataError("validation", "crossed or empty book")
        return bid, ask

    def ticker_24h_all(self):
        """All symbols' rolling 24h stats (one request, weight 80)."""
        data = self._get("/api/v3/ticker/24hr")
        if not isinstance(data, list):
            raise BinanceDataError("format", "ticker/24hr shape")
        return data

    def book_ticker_all(self):
        data = self._get("/api/v3/ticker/bookTicker")
        if not isinstance(data, list):
            raise BinanceDataError("format", "bookTicker shape")
        return data

    def exchange_info_many(self, symbols):
        """exchangeInfo for a list of symbols (chunks of 50). The full listing
        is ~18 MB, so callers pre-filter by volume first."""
        out = []
        symbols = sorted(set(symbols))
        for i in range(0, len(symbols), 50):
            chunk = symbols[i:i + 50]
            data = self._get("/api/v3/exchangeInfo",
                             {"symbols": json.dumps(chunk, separators=(",", ":"))})
            if not isinstance(data, dict) or not isinstance(data.get("symbols"), list):
                raise BinanceDataError("format", "exchangeInfo shape")
            out.extend(data["symbols"])
        return out

    def klines(self, symbol, interval, *, start_ms=None, end_ms=None, limit=KLINE_LIMIT):
        if interval not in INTERVAL_MS:
            raise BinanceDataError("validation", "unsupported interval")
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_ms is not None:
            params["startTime"] = start_ms
        if end_ms is not None:
            params["endTime"] = end_ms
        data = self._get("/api/v3/klines", params)
        if not isinstance(data, list):
            raise BinanceDataError("format", "klines shape")
        return [Bar.from_kline(row) for row in data]


def fetch_bars(client, symbol, interval, *, start_ms, server_time_ms, include_open=False,
               strict=True):
    """Paginate klines from ``start_ms``. Only closed bars (close_time <
    server time) are returned unless ``include_open``; the result is validated."""
    step = INTERVAL_MS[interval]
    bars, cursor = [], start_ms
    while cursor <= server_time_ms:
        page = client.klines(symbol, interval, start_ms=cursor)
        if not page:
            break
        for bar in page:
            if bars and bar.open_time <= bars[-1].open_time:
                raise BinanceDataError("validation", "page overlap out of order")
            bars.append(bar)
        cursor = page[-1].open_time + step
        if len(page) < KLINE_LIMIT:
            break
    if not include_open:
        bars = [b for b in bars if b.close_time < server_time_ms]
    return validate_bars(bars, interval) if strict else clean_bars(bars, interval)[0]
