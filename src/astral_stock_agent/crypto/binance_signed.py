"""Signed Binance Spot REST client — VIRTUAL-FUNDS ENVIRONMENTS ONLY.

Only the official Spot Testnet (testnet.binance.vision, keys from that site)
and Spot Demo Mode (demo-api.binance.com, keys from demo.binance.com; prices
similar to live) are accepted. A live host is refused here on
purpose (live trading needs a separate, explicitly approved change). HMAC-SHA256
over the urlencoded parameters, key in ``X-MBX-APIKEY`` (official docs).

Errors carry a ``kind`` so callers never guess:
* ``rejected``      definite refusal; the order was NOT placed (4XX with code)
* ``unknown``       5XX, timeout, -1007, network failure after sending: the
                    execution status is UNKNOWN and must be reconciled by query
* ``not_found``     -2013 order does not exist
* ``rate_limited``  429/418
* ``auth``          bad key/signature/permissions
Keys, secrets, signatures, URLs and bodies never appear in messages.
"""
import hashlib
import hmac
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

TEST_ENVIRONMENTS = {"testnet": "https://testnet.binance.vision",
                     "demo": "https://demo-api.binance.com"}
TESTNET_HOSTS = tuple(TEST_ENVIRONMENTS.values())
RECV_WINDOW_MS = 5000
MAX_BODY = 2 * 1024 * 1024
AUTH_CODES = {-1002, -1022, -2014, -2015}


class OrderAPIError(RuntimeError):
    def __init__(self, kind, code=None, http=None):
        super().__init__(f"{kind} (binance code {code}, http {http})")
        self.kind, self.code, self.http = kind, code, http


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _classify(http, code):
    if code == -1007 or http >= 500:
        return "unknown"
    if http in (429, 418):
        return "rate_limited"
    if code == -2013:
        return "not_found"
    if code in AUTH_CODES or http in (401, 403):
        return "auth"
    if 400 <= http < 500:
        return "rejected"
    return "unknown"


class SignedClient:
    def __init__(self, base_url, api_key, api_secret, *, opener=None, clock_ms=None,
                 timeout=10):
        if base_url not in TESTNET_HOSTS:
            raise ValueError("only official spot testnet/demo hosts are allowed")
        if not (isinstance(api_key, str) and isinstance(api_secret, str)
                and 16 <= len(api_key) <= 256 and 16 <= len(api_secret) <= 256):
            raise ValueError("testnet API key/secret missing or malformed")
        self.base_url = base_url
        self._key, self._secret = api_key, api_secret.encode()
        self._opener = opener or build_opener(_NoRedirect())
        self._clock = clock_ms or (lambda: int(time.time() * 1000))
        self._timeout = timeout

    def signed(self, method, path, params, *, sent_ms=None):
        """Send a signed request. ``sent_ms`` pins the timestamp (used to bound
        when an ambiguous order could still be accepted)."""
        query = dict(params)
        query["timestamp"] = sent_ms if sent_ms is not None else self._clock()
        query["recvWindow"] = RECV_WINDOW_MS
        payload = urlencode(query)
        signature = hmac.new(self._secret, payload.encode(), hashlib.sha256).hexdigest()
        payload += "&signature=" + signature
        headers = {"X-MBX-APIKEY": self._key, "User-Agent": "spot-testnet-client"}
        if method == "GET":
            request = Request(f"{self.base_url}{path}?{payload}", headers=headers, method="GET")
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            request = Request(self.base_url + path, data=payload.encode(), headers=headers,
                              method=method)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                body = response.read(MAX_BODY + 1)
        except HTTPError as error:
            http = error.code
            try:
                code = json.loads(error.read(65536)).get("code")
            except Exception:
                code = None
            finally:
                error.close()
            raise OrderAPIError(_classify(http, code), code, http) from None
        except (URLError, TimeoutError, OSError):
            # The request may have reached the exchange; never assume failure.
            raise OrderAPIError("unknown") from None
        if len(body) > MAX_BODY:
            raise OrderAPIError("unknown")
        try:
            return json.loads(body)
        except ValueError:
            raise OrderAPIError("unknown") from None

    # -- endpoints ------------------------------------------------------------
    def account(self):
        return self.signed("GET", "/api/v3/account", {"omitZeroBalances": "true"})

    def new_market_order(self, symbol, side, quantity, client_id, *, sent_ms):
        return self.signed("POST", "/api/v3/order", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": quantity,
            "newClientOrderId": client_id, "newOrderRespType": "FULL"}, sent_ms=sent_ms)

    def new_limit_order(self, symbol, side, quantity, price, client_id, time_in_force, *, sent_ms):
        return self.signed("POST", "/api/v3/order", {
            "symbol": symbol, "side": side, "type": "LIMIT", "timeInForce": time_in_force,
            "quantity": quantity, "price": price, "newClientOrderId": client_id,
            "newOrderRespType": "FULL"}, sent_ms=sent_ms)

    def get_order(self, symbol, client_id):
        return self.signed("GET", "/api/v3/order",
                           {"symbol": symbol, "origClientOrderId": client_id})

    def cancel_order(self, symbol, client_id):
        return self.signed("DELETE", "/api/v3/order",
                           {"symbol": symbol, "origClientOrderId": client_id})

    def open_orders(self, symbol):
        return self.signed("GET", "/api/v3/openOrders", {"symbol": symbol})

    def my_trades(self, symbol, order_id):
        return self.signed("GET", "/api/v3/myTrades", {"symbol": symbol, "orderId": order_id})
