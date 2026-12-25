"""Binance spot PAPER worker: real public prices, simulated funds, Telegram reports.

    python -m astral_stock_agent.crypto.worker init     # explicit one-time setup
    python -m astral_stock_agent.crypto.worker run      # long-running loop
    python -m astral_stock_agent.crypto.worker status   # read-only summary

Per bar (e.g. 1d at 00:00 UTC = 09:00 KST): decide from closed bars, pass the
independent risk gate, fill virtually at the current book (ask/bid + slippage),
commit one atomic step, then queue a Korean report. Design rules (issue #98):

* a data/network failure before commit is retried each minute; after a few
  failures one deduplicated Telegram alert is queued — the worker never goes
  silent;
* a missed step (worker down or data unavailable past ``max_fill_delay_ms``) is
  recorded as ``skipped_late`` with no trades; nothing is filled retroactively;
* ledger integrity problems halt trading and alert; nothing is auto-repaired;
* report delivery problems never block or repeat trading;
* ``<root>/KILL`` present -> emergency stop: no simulated orders at all.

No API keys, signed endpoints or real orders exist in this module.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import sys
import time
from threading import Event

from ..delivery import DeliveryError, Outbox, Telegram
from . import IMPLEMENTED_MODES, MODES
from .binance_data import INTERVAL_MS, BinanceDataError, PublicClient, validate_bars
from .report import render_alert, render_step
from .risk import MarketCheck, RiskLimits, gate
from .spot_paper import OrderIntent, SpotPortfolio, plan_rebalance
from .store import PaperStore, StoreError, canonical
from .strategies import decide, spec_hash, validate_spec
from .universe import (base_weights, dynamic_universe, load_snapshots, momentum_selection,
                       small_track_pool)

CONFIG_FIELDS = {"mode", "account_id", "symbols", "interval", "initial_cash", "strategy",
                 "risk", "costs", "rebalance_band", "max_fill_delay_ms", "settle_ms",
                 "history_bars"}
MAX_CLOCK_SKEW_MS = 5_000
ALERT_AFTER_FAILURES = 3


class ConfigError(ValueError):
    pass


UNIVERSE_FIELDS = {"mode", "source_dir", "max_alts", "alt_each_cap", "alt_total_cap"}
MOMENTUM_FIELDS = {"mode", "source_dir", "top_k", "lookback_days", "trend_days"}


def _validate_universe(config):
    u = config["universe"]
    if config["mode"] != "paper" or not isinstance(u, dict):
        raise ConfigError("universe is for paper accounts only")
    if not isinstance(u.get("source_dir"), str) or not u["source_dir"].startswith("/"):
        raise ConfigError("universe needs an absolute source_dir")
    if u.get("mode") == "small_momentum":
        if set(u) != MOMENTUM_FIELDS:
            raise ConfigError("small_momentum needs: " + ", ".join(sorted(MOMENTUM_FIELDS)))
        if type(u["top_k"]) is not int or not 1 <= u["top_k"] <= 5:
            raise ConfigError("top_k must be an int in [1, 5]")
        for key in ("lookback_days", "trend_days"):
            if type(u[key]) is not int or not 5 <= u[key] <= 90:
                raise ConfigError(f"{key} must be an int in [5, 90]")
        if config["history_bars"] <= max(u["lookback_days"], u["trend_days"]) + 1:
            raise ConfigError("history_bars too short for the momentum lookback")
        return
    if u.get("mode") != "dynamic" or set(u) != UNIVERSE_FIELDS:
        raise ConfigError("dynamic universe needs: " + ", ".join(sorted(UNIVERSE_FIELDS)))
    if type(u["max_alts"]) is not int or not 0 <= u["max_alts"] <= 5:
        raise ConfigError("max_alts must be an int in [0, 5]")
    if not (0 < Decimal(u["alt_each_cap"]) <= Decimal(u["alt_total_cap"]) < 1):
        raise ConfigError("need 0 < alt_each_cap <= alt_total_cap < 1")


def validate_config(config):
    if not CONFIG_FIELDS <= set(config) or set(config) - CONFIG_FIELDS - {"universe"}:
        raise ConfigError("config fields must be exactly: " + ", ".join(sorted(CONFIG_FIELDS))
                          + " (+ optional universe)")
    if "universe" in config:
        _validate_universe(config)
    if config["mode"] not in MODES:
        raise ConfigError("unknown mode")
    if config["mode"] not in IMPLEMENTED_MODES:
        raise ConfigError(f"mode {config['mode']} is not implemented and needs user approval")
    prefix = config["mode"] + "-"
    if not isinstance(config["account_id"], str) or not config["account_id"].startswith(prefix):
        raise ConfigError(f"{config['mode']} account_id must start with '{prefix}'")
    syms = config["symbols"]
    min_syms = 0 if (config.get("universe") or {}).get("mode") == "small_momentum" else 1
    if (not isinstance(syms, list) or not min_syms <= len(syms) <= 20 or len(set(syms)) != len(syms)
            or not all(isinstance(s, str) and s.isalnum() and s.isupper() for s in syms)):
        raise ConfigError("symbols must be 1-20 unique uppercase pairs")
    if config["interval"] not in INTERVAL_MS:
        raise ConfigError("unsupported interval")
    validate_spec(config["strategy"])
    RiskLimits.from_dict(config["risk"])
    if set(config["costs"]) != {"fee_rate", "slippage_bps"}:
        raise ConfigError("costs need fee_rate and slippage_bps")
    if not (0 <= Decimal(config["costs"]["fee_rate"]) < Decimal("0.01")
            and 0 <= Decimal(config["costs"]["slippage_bps"]) <= 100):
        raise ConfigError("cost model out of range")
    if not 0 < Decimal(config["initial_cash"]) <= Decimal(10**9):
        raise ConfigError("initial_cash out of range")
    if not 0 <= Decimal(config["rebalance_band"]) < 1:
        raise ConfigError("rebalance_band out of range")
    step = INTERVAL_MS[config["interval"]]
    for key in ("max_fill_delay_ms", "settle_ms"):
        if type(config[key]) is not int or not 0 <= config[key] < step:
            raise ConfigError(f"{key} must be an int in [0, interval)")
    if type(config["history_bars"]) is not int or not 30 <= config["history_bars"] <= 999:
        raise ConfigError("history_bars must be in [30, 999]")
    return config


def _utc_day_start(ms):
    return ms // 86_400_000 * 86_400_000


class PaperWorker:
    MODE = "paper"

    def __init__(self, root, config, *, client=None, clock_ms=None, sender=None):
        self.root = Path(root)
        self.config = validate_config(config)
        if config["mode"] != self.MODE:
            raise ConfigError(f"{type(self).__name__} runs only {self.MODE} configs")
        self.store = PaperStore(self.root / "crypto_paper.sqlite", config=config)
        self.outbox = Outbox(self.root / "outbox" / "reports.sqlite")
        self.client = client or PublicClient()
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.sender = sender
        self.limits = RiskLimits.from_dict(config["risk"])
        self.step_ms = INTERVAL_MS[config["interval"]]
        self.halted = False
        self._failures = {}
        self._plan = None

    # -- helpers -----------------------------------------------------------
    def _portfolio(self, head):
        if head is None:
            return SpotPortfolio("USDT", Decimal(self.config["initial_cash"]))
        return SpotPortfolio.from_dict(head["portfolio"])

    def _queue(self, key, body):
        try:
            self.outbox.enqueue(key, body)
            if self.sender is not None:
                self.outbox.deliver(key, self.sender)
        except DeliveryError as error:
            self.store.log_event(self.clock_ms(), "warn", "report_delivery", str(error))
            return False
        return True

    def _alert(self, key, title, detail):
        return self._queue(f"crypto:{self.config['account_id']}:alert:{key}",
                           render_alert(f"{title} [{self.config['account_id']}]", detail,
                                        now_ms=self.clock_ms(), mode=self.MODE))

    def _fetch(self, step, now):
        server = self.client.server_time()
        if abs(server - now) > MAX_CLOCK_SKEW_MS:
            raise BinanceDataError("validation", "local clock differs from Binance server time")
        history = self.config["history_bars"]
        market = {}
        optional = self._plan.get("optional", set()) if self._plan else set()
        self._dropped = []
        for sym in (self._plan["fetch"] if self._plan else self.config["symbols"]):
            try:
                rules = self._rules(sym)
                if rules.quote_asset != "USDT":
                    raise BinanceDataError("validation", "only USDT-quoted pairs are supported")
                bars = self.client.klines(sym, self.config["interval"],
                                          start_ms=step - history * self.step_ms, limit=history + 1)
                validate_bars(bars, self.config["interval"])
                if (len(bars) < 2 or bars[-1].open_time != step
                        or bars[-2].open_time != step - self.step_ms):
                    raise BinanceDataError("stale", f"{sym} current bar not available yet")
                bid, ask = self._book(sym)
            except BinanceDataError as error:
                # A not-held candidate with bad data is skipped for this step only;
                # held symbols and fixed universes still fail the whole step.
                if sym in optional and error.code in ("validation", "gap", "stale", "format"):
                    self._dropped.append(sym)
                    continue
                raise
            market[sym] = dict(rules=rules, closed=bars[:-1], bid=bid, ask=ask,
                               mid=(bid + ask) / 2, open=bars[-1].open, server=server)
        return market

    def _universe_plan(self, step, head):
        """Universe for this step plus which held symbols must still be priced.
        Held symbols outside the universe are fetched (to be sold) unless their
        last known value is below 1 USDT (fee dust): then the last price is
        carried forward, flagged stale."""
        core, u, note = list(self.config["symbols"]), self.config.get("universe"), None
        universe = core
        if u:
            try:
                snaps = load_snapshots(u["source_dir"])
                if u["mode"] == "small_momentum":
                    pool = small_track_pool(snaps, as_of_ms=step)
                    previous = [s for s in (head or {}).get("selection", []) if s not in pool]
                    universe = pool + previous
                else:
                    universe = dynamic_universe(snaps, core=core, max_alts=u["max_alts"],
                                                as_of_ms=step)
            except (OSError, ValueError, KeyError, TypeError):
                universe = list((head or {}).get("universe") or core)
                note = "발굴 결과를 읽지 못해 직전 거래 대상을 유지했습니다"
        pf = self._portfolio(head)
        head_market = (head or {}).get("market", {})
        fetch, dust = list(universe), {}
        for sym, pos in sorted(pf.positions.items()):
            if pos.qty <= 0 or sym in universe:
                continue
            mid = head_market.get(sym, {}).get("mid")
            if mid is not None and pos.qty * Decimal(mid) < 1:
                dust[sym] = {"mid": mid, "stale": True}
            else:
                fetch.append(sym)
        optional = set()
        if u and u["mode"] == "small_momentum":
            optional = {s for s in universe if pf.position(s).qty <= 0}
        return {"universe": universe, "fetch": fetch, "dust": dust, "note": note,
                "optional": optional}

    # -- hooks overridden by the testnet worker ----------------------------
    def _rules(self, symbol):
        return self.client.symbol_rules(symbol)

    def _book(self, symbol):
        return self.client.book_ticker(symbol)

    def _before_trade(self, step, head, pf):
        """Return (status_override or None, alerts)."""
        return None, []

    def _execute(self, pf, intents, market, rules, fee, slip, step):
        """Fill intents; returns (portfolio, fill dicts, unresolved?)."""
        fills, self._exec_skipped = [], []
        for intent in intents:
            ref = market[intent.symbol]["ask" if intent.side == "BUY" else "bid"]
            if intent.side == "BUY":
                # Last line of defence: never let a sizing gap halt the account. Buy what
                # the simulated cash affords, or skip the order and say why.
                affordable = rules[intent.symbol].floor_qty(
                    pf.cash * Decimal("0.999") / (ref * (1 + slip / Decimal(10_000))))
                if affordable < intent.qty:
                    problem = rules[intent.symbol].check_order(affordable, ref)
                    if problem:
                        self._exec_skipped.append((intent.symbol, "entry: insufficient cash"))
                        continue
                    intent = OrderIntent(intent.symbol, "BUY", affordable, intent.reason)
            fill = pf.apply(intent, open_price=ref, base_asset=rules[intent.symbol].base_asset,
                            fee_rate=fee, slippage_bps=slip)
            fills.append(fill.to_dict())
        return pf, fills, False

    # -- main step ---------------------------------------------------------
    def tick(self):
        if self.halted:
            return {"status": "halted"}
        now = self.clock_ms()
        try:
            head = self.store.verify_chain()
        except (StoreError, ValueError, KeyError) as error:
            return self._halt(now, "ledger", str(error))
        step = now // self.step_ms * self.step_ms
        if head is not None and head["step_ms"] >= step:
            return {"status": "idle", "step_ms": head["step_ms"]}
        if now - step < self.config["settle_ms"]:
            return {"status": "waiting"}
        late = now - step > self.config["max_fill_delay_ms"]
        try:
            self._plan = self._universe_plan(step, head)
            market = self._fetch(step, now)
        except BinanceDataError as error:
            if late:
                return self._commit_without_market(step, now, head, "skipped_late", error.code)
            count = self._failures[step] = self._failures.get(step, 0) + 1
            self.store.log_event(now, "warn", "market_data", error.code)
            if count == ALERT_AFTER_FAILURES:
                self._alert(f"data:{step}", "Binance 시세 조회 실패가 반복됩니다.",
                            f"오류 유형: {error.code}. 이번 구간은 아직 거래하지 않았으며 "
                            "매분 다시 조회합니다. 지연 한도를 넘으면 이번 구간은 거래 없이 기록됩니다.")
            return {"status": "data_retry", "code": error.code, "failures": count}
        except Exception as error:  # unexpected → stop trading, but stay visible
            return self._halt(now, "unexpected", type(error).__name__)
        try:
            return self._trade(step, now, head, market,
                               status_override="skipped_late" if late else None)
        except (StoreError, ValueError, ArithmeticError, KeyError) as error:
            return self._halt(now, "step", type(error).__name__ + ": " + str(error)[:120])

    def _halt(self, now, code, detail):
        self.halted = True
        try:
            self.store.log_event(now, "error", "halt_" + code, detail)
        except Exception:
            pass
        day = datetime.fromtimestamp(now / 1000, timezone.utc).date().isoformat()
        self._alert(f"halt:{code}:{day}", f"{self.MODE.upper()} Worker가 안전을 위해 거래를 중단했습니다.",
                    f"단계: {code}. 원장은 수정하지 않았습니다. 운영자 확인 후 재시작이 필요합니다.")
        return {"status": "halted", "code": code}

    def _base_record(self, step, head, status):
        spec = self.config["strategy"]
        return {"step_ms": step, "status": status, "mode": self.MODE,
                "account_id": self.config["account_id"],
                "strategy": {"id": spec["id"], "version": spec["version"], "hash": spec_hash(spec)},
                "fills": [], "skipped": [], "signals": {}, "targets": {}}

    def _commit_without_market(self, step, now, head, status, code):
        pf = self._portfolio(head)
        market = {s: dict(v) for s, v in (head or {}).get("market", {}).items()}
        marks = {s: Decimal(m["mid"]) for s, m in market.items()}
        held = [s for s, p in pf.positions.items() if p.qty > 0]
        if any(s not in marks for s in held):
            return self._halt(now, "valuation", "no price for held asset")
        equity = pf.equity(marks)
        same_day = head is not None and _utc_day_start(head["step_ms"]) == _utc_day_start(step)
        record = self._base_record(step, head, status)
        record.update(portfolio=pf.to_dict(), market=market, equity=str(equity),
                      peak_equity=str(max(equity, Decimal((head or {}).get("peak_equity", equity)))),
                      day_start_equity=head["day_start_equity"] if same_day else str(equity),
                      risk={"entries_blocked": True, "flatten": False, "halted": False,
                            "reasons": [f"시세 조회 실패({code})로 이번 구간 거래 생략; 직전 가격으로 평가"]})
        self.store.commit_step(record, now_ms=now)
        self._report(record, head, alerts=[f"시세 조회 실패({code})"])
        return {"status": status, "step_ms": step}

    def _trade(self, step, now, head, market, status_override=None):
        costs = self.config["costs"]
        fee, slip = Decimal(costs["fee_rate"]), Decimal(costs["slippage_bps"])
        pf = self._portfolio(head)
        plan = self._plan or {"universe": list(self.config["symbols"]), "dust": {}, "note": None}
        marks = {s: m["mid"] for s, m in market.items()}
        marks.update({s: Decimal(d["mid"]) for s, d in plan["dust"].items()})
        pre_status, alerts = self._before_trade(step, head, pf)
        if plan.get("note"):
            alerts = [*alerts, plan["note"]]
        dropped = getattr(self, "_dropped", [])
        if dropped:
            alerts = [*alerts, "시세 이상으로 이번 구간 후보에서 제외: "
                      + ", ".join(x[:-4] for x in dropped)]
        status_override = status_override or pre_status
        for s, p in pf.positions.items():
            if p.qty > 0 and s not in marks:
                raise ValueError("held asset missing from configured symbols")
        equity = pf.equity(marks)
        same_day = head is not None and _utc_day_start(head["step_ms"]) == _utc_day_start(step)
        day_start = Decimal(head["day_start_equity"]) if same_day else equity
        peak = max(equity, Decimal(head["peak_equity"])) if head else equity
        signals, targets, checks = {}, {}, {}
        u = self.config.get("universe")
        selection = None
        if u and u["mode"] == "small_momentum":
            closes = {s: [float(b.close) for b in m["closed"]] for s, m in market.items()
                      if s in plan["universe"]}
            rebalance = (head is None or "selection" not in head
                         or datetime.fromtimestamp(step / 1000, timezone.utc).weekday() == 0)
            selection = momentum_selection(closes, previous=(head or {}).get("selection", []),
                                           rebalance=rebalance, top_k=u["top_k"],
                                           lookback=u["lookback_days"], trend=u["trend_days"])
            weights = {s: Decimal(1) / u["top_k"] for s in selection}
        elif u:
            weights = base_weights(plan["universe"], self.config["symbols"],
                                   alt_each_cap=u["alt_each_cap"], alt_total_cap=u["alt_total_cap"])
        else:
            weights = {s: Decimal(1) / len(self.config["symbols"]) for s in plan["universe"]}
        for sym, m in market.items():
            if selection is not None:  # cross-sectional pick replaces the per-asset rule
                sig = Decimal(1) if sym in selection else Decimal(0)
            else:
                sig = decide(self.config["strategy"], m["closed"], self.config["interval"])[-1]
            signals[sym] = None if sig is None else str(sig)
            # symbols held but no longer in the universe get target 0 (sold)
            targets[sym] = Decimal(0) if sig is None else sig * weights.get(sym, Decimal(0))
            last = m["closed"][-1]
            spread = (m["ask"] - m["bid"]) / m["mid"] * 10_000
            checks[sym] = MarketCheck(abs(now - m["server"]), spread, last.close / last.open - 1)
        latched = self.store.meta("drawdown_latched") == "true"
        current = {s: w for s, w in pf.weights(marks).items() if s not in plan["dust"]}
        decision = gate(targets, current=current, limits=self.limits, equity=equity,
                        day_start_equity=day_start, peak_equity=peak, checks=checks,
                        kill_switch=(self.root / "KILL").exists(), drawdown_latched=latched)
        rules = {s: m["rules"] for s, m in market.items()}
        fills, skipped, unresolved = [], [], False
        if status_override is None and not decision.halted:
            intents, skipped = plan_rebalance(
                pf, decision.targets, marks, rules, band=Decimal(self.config["rebalance_band"]),
                slippage_bps=slip, fee_rate=fee,
                exec_prices={s: (m["bid"], m["ask"]) for s, m in market.items()})
            self._exec_skipped = []
            pf, fills, unresolved = self._execute(pf, intents, market, rules, fee, slip, step)
            skipped = [*skipped, *getattr(self, "_exec_skipped", [])]
        equity_after = pf.equity(marks)
        status = status_override or ("order_unresolved" if unresolved else
                                     "risk_halt" if decision.halted else
                                     "traded" if fills else "no_trade")
        record = self._base_record(step, head, status)
        record.update(
            portfolio=pf.to_dict(), equity=str(equity_after),
            peak_equity=str(max(peak, equity_after)), day_start_equity=str(day_start),
            signals=signals, targets={s: str(w) for s, w in decision.targets.items()},
            fills=fills, skipped=[list(x) for x in skipped],
            risk={"entries_blocked": decision.entries_blocked, "flatten": decision.flatten,
                  "halted": decision.halted, "reasons": list(decision.reasons)},
            universe=list(plan["universe"]),
            **({"selection": selection} if selection is not None else {}),
            market={**{s: {"open": str(m["open"]), "bid": str(m["bid"]), "ask": str(m["ask"]),
                           "mid": str(m["mid"]), "last_close": str(m["closed"][-1].close)}
                       for s, m in market.items()},
                    **{s: dict(d) for s, d in plan["dust"].items()}})
        meta = [("drawdown_latched", "true")] if decision.flatten and not latched else []
        if not self.store.commit_step(record, now_ms=now, meta_updates=meta):
            return {"status": "idle", "step_ms": step}
        if status_override == "skipped_late":
            alerts.append("Worker 지연으로 이번 구간은 거래 없이 기록")
        if unresolved:
            alerts.append("응답이 불명확한 주문이 있어 거래소 조회 대조 전까지 신규 주문을 차단합니다")
        self._report(record, head, alerts=alerts)
        if unresolved:
            self._alert(f"order:{step}", "주문 상태가 불명확합니다.",
                        "재주문하지 않고 매분 거래소에 조회합니다. 확인 전까지 신규 주문은 차단됩니다.")
        if decision.halted or (decision.flatten and not latched):
            self._alert(f"risk:{step}", "위험관리 정지 상태입니다.",
                        "; ".join(decision.reasons) or "긴급 정지")
        return {"status": status, "step_ms": step, "fills": len(fills)}

    def _report(self, record, head, alerts=()):
        day_ms = _utc_day_start(record["step_ms"])
        first_of_day = head is None or _utc_day_start(head["step_ms"]) != day_ms
        if not (first_of_day or record["fills"] or record["status"] != "no_trade" or alerts):
            return
        day_realized = sum((Decimal(f["realized_pnl"]) for s in self.store.steps_since(day_ms)
                            for f in s["fills"]), Decimal(0))
        bases = {s: s[:-4] if s.endswith("USDT") else s for s in record["market"]}
        body = render_step(record, initial_cash=self.config["initial_cash"],
                           day_realized=day_realized, base_assets=bases, alerts=list(alerts))
        self._queue(f"crypto:{record['account_id']}:step:{record['step_ms']}", body)


# -- entry points --------------------------------------------------------------

def write_health(root, ts_ms, state):
    """Atomic heartbeat for the independent watchdog (tmp file + rename)."""
    tmp = Path(root) / "health.json.tmp"
    tmp.write_text(canonical({"ts_ms": ts_ms, "status": state}))
    os.replace(tmp, Path(root) / "health.json")


def load_config(environ, prefix="CRYPTO_"):
    if environ.get(prefix + "CONFIG_FILE"):
        raw = Path(environ[prefix + "CONFIG_FILE"]).read_text()
    else:
        raw = environ.get(prefix + "CONFIG_JSON", "")
    if not raw or len(raw) > 100_000:
        raise ConfigError("CRYPTO_CONFIG_FILE or CRYPTO_CONFIG_JSON required")
    return validate_config(json.loads(raw))


def initialize(root, config, environment="testnet"):
    root = Path(root)
    validate_config(config)
    info = root.lstat()
    if not root.is_dir() or (info.st_mode & 0o777) != 0o700:
        raise StoreError("create the storage root first with mode 0700")
    if any(root.iterdir()):
        raise StoreError("storage root is not empty; never re-initialize existing records")
    (root / "outbox").mkdir(mode=0o700)
    PaperStore(root / "crypto_paper.sqlite", config=config, create=True)
    Outbox(root / "outbox" / "reports.sqlite", create=True)
    out = {"initialized": True, "account_id": config["account_id"]}
    if config["mode"] == "testnet":
        from .testnet_orders import OrderLedger
        OrderLedger(root / "testnet_orders.sqlite", create=True).bind_environment(environment)
        out["environment"] = environment
    return out


def status(root):
    store = PaperStore(Path(root) / "crypto_paper.sqlite")
    head = store.verify_chain()
    out = {"steps_verified": True, "drawdown_latched": store.meta("drawdown_latched"),
           "outbox": Outbox(Path(root) / "outbox" / "reports.sqlite", read_only=True).status_counts(),
           "kill_switch": (Path(root) / "KILL").exists()}
    ledger_path = Path(root) / "testnet_orders.sqlite"
    if ledger_path.exists():
        from .testnet_orders import OrderLedger
        out["unresolved_orders"] = len(OrderLedger(ledger_path).unresolved())
    if head:
        out.update(last_step_utc=datetime.fromtimestamp(head["step_ms"] / 1000, timezone.utc)
                   .isoformat(), last_status=head["status"], equity=head["equity"])
    return out


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(prog="crypto-paper")
    parser.add_argument("command", choices=("init", "run", "status", "once"))
    parser.add_argument("--storage-root", help="override the storage root (extra accounts)")
    parser.add_argument("--config-file", help="override the config file (extra accounts)")
    parser.add_argument("--testnet", action="store_true",
                        help="use CRYPTO_TESTNET_* storage/config and require a testnet config")
    args = parser.parse_args(argv)
    if environ.get("GITHUB_ACTIONS"):
        print("refused in CI", file=sys.stderr)
        return 2
    prefix = "CRYPTO_TESTNET_" if args.testnet else "CRYPTO_"
    root = environ.get(prefix + "STORAGE_ROOT",
                       "/var/lib/astral-crypto-tn" if args.testnet else "/var/lib/astral-crypto")
    if args.storage_root:
        root = args.storage_root
    if args.command == "status":
        print(json.dumps(status(root), sort_keys=True))
        return 0
    if args.config_file:
        environ = {**environ, prefix + "CONFIG_FILE": args.config_file}
    config = load_config(environ, prefix)
    if (config["mode"] == "testnet") != args.testnet:
        print("config mode does not match --testnet flag", file=sys.stderr)
        return 2
    if args.command == "init":
        print(json.dumps(initialize(root, config, environ.get("BINANCE_TEST_ENV", "testnet"))))
        return 0
    flag = "CRYPTO_TESTNET_ENABLED" if config["mode"] == "testnet" else "CRYPTO_PAPER_ENABLED"
    if environ.get(flag) != "true":
        print(json.dumps({"status": "disabled", "flag": flag}))
        return 0
    sender = None
    if environ.get("CRYPTO_REPORTING_ENABLED") == "true":
        sender = Telegram(environ.get("TELEGRAM_BOT_TOKEN"), environ.get("TELEGRAM_CHAT_ID"))
    if config["mode"] == "testnet":
        from .testnet_worker import build_testnet_worker
        worker = build_testnet_worker(root, config, environ, sender=sender)
    else:
        worker = PaperWorker(root, config, sender=sender)
    if args.command == "once":
        print(json.dumps(worker.tick(), sort_keys=True))
        return 0
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    previous = None
    while not stop.is_set():
        try:
            result = worker.tick()
        except Exception as error:  # last resort; tick handles known failures itself
            result = worker._halt(worker.clock_ms(), "loop", type(error).__name__)
        if result != previous:
            print(json.dumps(result, sort_keys=True), flush=True)
            previous = result
        try:
            write_health(root, worker.clock_ms(), result.get("status"))
        except OSError:
            pass
        stop.wait(60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
