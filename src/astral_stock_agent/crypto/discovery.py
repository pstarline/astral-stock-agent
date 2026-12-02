"""Role ④b: weekly discovery of promising pairs with evidence (public data only).

Takes the liquid, mature USDT pairs from the market screen (BTC/ETH excluded,
they are the base universe), then for each candidate measures:

* profile: trend vs 50/200-day MA, 30/90-day momentum, 90-day relative
  strength vs BTC, 30-day volatility, 1-year correlation with BTC, 1-year MDD;
* strategy fit: the operating rule on that asset alone (costs included) over
  its full history and the last 2 years, against holding it;
* portfolio contribution: BTC+ETH vs BTC+ETH+candidate with the operating rule
  over the candidate's history (same engine, costs, equal weight).

Pre-declared thresholds sort candidates into "review" or "excluded" with
reasons. Nothing is added to any trading universe automatically: candidates
are survivors chosen today (survivorship bias) and adding one needs a
separate Paper trial approved by the user.

    python -m astral_stock_agent.crypto.discovery --state DIR [--init]
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time

from ..delivery import DeliveryError, Outbox, Telegram
from .backtest import CostModel, run_backtest
from .binance_data import BinanceDataError, PublicClient, fetch_bars
from .market_scan import screen
from .report import kst

DAY = 86_400_000
BASE = ("BTCUSDT", "ETHUSDT")
RULE = {"id": "sma50", "version": 1, "rule": "sma_trend", "params": {"window": 50}}
HOLD = {"id": "buy_hold", "version": 1, "rule": "buy_hold", "params": {}}
HISTORY_START = "2019-01-01"
MAX_CANDIDATES = 10
# Small-cap OBSERVATION track (user-approved 2026-12-02, stage 1: report only, never
# traded and never part of "results", which the dynamic universe reads).
SMALL_SCREEN = {"min_quote_volume": 1_000_000, "max_quote_volume": 10_000_000,
                "max_spread_bps": 30, "min_age_days": 180, "max_candidates": 10, "age_checks": 40}
SMALL_COSTS = CostModel(slippage_bps=Decimal(30))
THRESHOLDS = {"min_history_days": 730, "min_fit_sharpe": 0.7, "min_recent_sharpe": 0.5,
              "max_corr_btc": 0.9, "min_portfolio_sharpe_delta": 0.05}


def _closes(bars):
    return [float(b.close) for b in bars]


def _logrets(closes):
    return [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]


def profile(bars, btc_bars):
    c = _closes(bars)
    out = {"history_days": len(c), "close": c[-1]}
    if len(c) >= 200:
        out["vs_sma50"] = round(c[-1] / (sum(c[-50:]) / 50) - 1, 4)
        out["vs_sma200"] = round(c[-1] / (sum(c[-200:]) / 200) - 1, 4)
    for d in (30, 90):
        if len(c) > d:
            out[f"mom_{d}d"] = round(c[-1] / c[-d - 1] - 1, 4)
    btc = {b.open_time: float(b.close) for b in btc_bars}
    pairs = [(float(b.close), btc[b.open_time]) for b in bars[-366:] if b.open_time in btc]
    if len(pairs) > 91:
        a = _logrets([p[0] for p in pairs])
        b = _logrets([p[1] for p in pairs])
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
        var_a, var_b = sum((x - ma) ** 2 for x in a), sum((y - mb) ** 2 for y in b)
        out["corr_btc_1y"] = round(cov / math.sqrt(var_a * var_b), 3) if var_a and var_b else None
        out["rel_strength_90d"] = round((pairs[-1][0] / pairs[-91][0]) / (pairs[-1][1] / pairs[-91][1]) - 1, 4)
    r30 = _logrets(c[-31:])
    if len(r30) > 2:
        m = sum(r30) / len(r30)
        out["vol_30d_ann"] = round(math.sqrt(sum((x - m) ** 2 for x in r30) / (len(r30) - 1) * 365), 3)
    peak, mdd = c[-366] if len(c) > 366 else c[0], 0.0
    for v in c[-365:]:
        peak = max(peak, v)
        mdd = max(mdd, 1 - v / peak)
    out["mdd_1y"] = round(mdd, 4)
    return out


def strategy_fit(sym, bars, rules, now_ms, costs=CostModel()):
    data, r = {sym: bars}, {sym: rules}
    full, *_ = run_backtest(RULE, data, r, "1d", costs=costs)
    recent, *_ = run_backtest(RULE, data, r, "1d", costs=costs, start_ms=now_ms - 730 * DAY)
    hold, *_ = run_backtest(HOLD, data, r, "1d", costs=costs)
    return {"sharpe": full.get("sharpe"), "mdd": full.get("max_drawdown"), "cagr": full.get("cagr"),
            "recent_2y_sharpe": recent.get("sharpe"), "hold_sharpe": hold.get("sharpe"),
            "hold_mdd": hold.get("max_drawdown")}


def portfolio_delta(sym, bars, base_bars, rules, costs=CostModel()):
    start = bars[0].open_time + 60 * DAY  # let the candidate's own signal warm up
    base, *_ = run_backtest(RULE, base_bars, {s: rules[s] for s in base_bars}, "1d",
                            costs=costs, start_ms=start)
    both = {**base_bars, sym: bars}
    with_c, *_ = run_backtest(RULE, both, {s: rules[s] for s in both}, "1d", costs=costs, start_ms=start)
    return {"base_sharpe": base.get("sharpe"), "with_sharpe": with_c.get("sharpe"),
            "base_mdd": base.get("max_drawdown"), "with_mdd": with_c.get("max_drawdown"),
            "since": datetime.fromtimestamp(start / 1000, timezone.utc).date().isoformat()}


def classify(prof, fit, delta, t=THRESHOLDS):
    reasons = []
    if prof["history_days"] < t["min_history_days"]:
        reasons.append(f"이력 {prof['history_days']}일 < {t['min_history_days']}일")
    if (fit["sharpe"] or -9) < t["min_fit_sharpe"]:
        reasons.append(f"전략 적용 Sharpe {fit['sharpe']} < {t['min_fit_sharpe']}")
    if (fit["recent_2y_sharpe"] or -9) < t["min_recent_sharpe"]:
        reasons.append(f"최근 2년 Sharpe {fit['recent_2y_sharpe']} < {t['min_recent_sharpe']}")
    if (fit["sharpe"] or -9) <= (fit["hold_sharpe"] or -9):
        reasons.append("전략이 단순 보유보다 나쁨")
    corr = prof.get("corr_btc_1y")
    if corr is not None and corr > t["max_corr_btc"]:
        reasons.append(f"BTC 상관 {corr} > {t['max_corr_btc']} (분산 효과 작음)")
    d = (delta["with_sharpe"] or -9) - (delta["base_sharpe"] or -9)
    if d < t["min_portfolio_sharpe_delta"]:
        reasons.append(f"포트폴리오 Sharpe 변화 {d:+.2f} < +{t['min_portfolio_sharpe_delta']}")
    return ("review" if not reasons else "excluded"), reasons


def _evaluate(client, pool, base_bars, rules, *, start, server, now_ms, costs, thresholds):
    results = []
    for sym in pool:
        bars = fetch_bars(client, sym, "1d", start_ms=start, server_time_ms=server, strict=False)
        if len(bars) < 120:
            results.append({"symbol": sym, "status": "excluded", "reasons": ["이력 부족(120일 미만)"]})
            continue
        prof = profile(bars, base_bars["BTCUSDT"])
        fit = strategy_fit(sym, bars, rules[sym], now_ms, costs)
        delta = portfolio_delta(sym, bars, base_bars, rules, costs)
        status, reasons = classify(prof, fit, delta, thresholds)
        results.append({"symbol": sym, "status": status, "reasons": reasons, "profile": prof,
                        "fit": fit, "portfolio": delta})
    order = {"review": 0, "excluded": 1}
    results.sort(key=lambda r: (order[r["status"]], -((r.get("fit") or {}).get("sharpe") or -9)))
    return results


def discover(client, now_ms, *, max_candidates=MAX_CANDIDATES, small_track=True):
    server = client.server_time()
    start = int(datetime.fromisoformat(HISTORY_START).replace(tzinfo=timezone.utc).timestamp() * 1000)
    scan = screen(client, now_ms)
    pool = [c["symbol"] for c in scan["candidates"] if c["symbol"] not in BASE][:max_candidates]
    small_pool = []
    if small_track:
        small_scan = screen(client, now_ms, SMALL_SCREEN)
        small_pool = [c["symbol"] for c in small_scan["candidates"]
                      if c["symbol"] not in BASE and c["symbol"] not in pool][:SMALL_SCREEN["max_candidates"]]
    rules = {s: client.symbol_rules(s) for s in (*BASE, *pool, *small_pool)}
    base_bars = {s: fetch_bars(client, s, "1d", start_ms=start, server_time_ms=server, strict=False)
                 for s in BASE}
    common = dict(start=start, server=server, now_ms=now_ms)
    results = _evaluate(client, pool, base_bars, rules, costs=CostModel(), thresholds=THRESHOLDS,
                        **common)
    snap = {"schema": "discovery-v1", "generated_ms": now_ms, "rule": RULE["id"],
            "thresholds": THRESHOLDS, "results": results}
    if small_track:
        small_t = {**THRESHOLDS, "min_history_days": 365}
        snap["small_track"] = {
            "observation_only": True, "screen": SMALL_SCREEN, "thresholds": small_t,
            "slippage_bps": str(SMALL_COSTS.slippage_bps),
            "results": _evaluate(client, small_pool, base_bars, rules, costs=SMALL_COSTS,
                                 thresholds=small_t, **common)}
    return snap


def _p(x):
    return "n/a" if x is None else f"{x * 100:+.0f}%"


def render(snap):
    lines = [f"[종목 발굴 · Binance 현물] {kst(snap['generated_ms'])}",
             f"기준 규칙: {snap['rule']} · 기존 대상 BTC·ETH에 추가할 가치가 있는지 평가", ""]
    review = [r for r in snap["results"] if r["status"] == "review"]
    lines.append(f"추가 검토 후보 {len(review)}개:" if review else "추가 검토 후보: 없음")
    for r in review:
        p, f, d = r["profile"], r["fit"], r["portfolio"]
        lines.append(f"- {r['symbol']}: 전략 Sharpe {f['sharpe']} (보유 {f['hold_sharpe']}), 최근2년 "
                     f"{f['recent_2y_sharpe']}, 포트폴리오 Sharpe {d['base_sharpe']}→{d['with_sharpe']}, "
                     f"BTC 상관 {p.get('corr_btc_1y')}, 90일 {_p(p.get('mom_90d'))}")
    lines += ["", "제외:"]
    for r in snap["results"]:
        if r["status"] == "excluded":
            lines.append(f"- {r['symbol']}: {'; '.join(r['reasons'][:2])}")
    small = snap.get("small_track")
    if small:
        sr = small["results"]
        passed = [r for r in sr if r["status"] == "review"]
        lines += ["", f"소형 종목 트랙 (관찰 전용·거래 안 함 · 거래대금 1~10M USDT, 슬리피지 "
                      f"{float(small['slippage_bps']) / 100:.1f}% 가정): 평가 {len(sr)}개 · 기준 통과 {len(passed)}개"]
        for r in passed:
            f, d = r["fit"], r["portfolio"]
            lines.append(f"- {r['symbol']}: 전략 Sharpe {f['sharpe']} (보유 {f['hold_sharpe']}), 최근2년 "
                         f"{f['recent_2y_sharpe']}, 포트폴리오 {d['base_sharpe']}→{d['with_sharpe']}")
        failed = [r["symbol"].replace("USDT", "") for r in sr if r["status"] != "review"]
        if failed:
            lines.append("- 미달: " + ", ".join(failed))
    lines += ["", "※ 오늘 살아남은 종목만 평가한 결과라 생존 편향이 있습니다. 자동 편입하지 않으며, "
                  "편입은 별도 Paper 시험과 사용자 승인이 필요합니다."]
    return "\n".join(lines)


def run(state_dir, client, *, now_ms, sender):
    state = Path(state_dir)
    year, week, _ = datetime.fromtimestamp(now_ms / 1000, timezone.utc).isocalendar()
    tag = f"{year}-W{week:02d}"
    path = state / f"discovery-{tag}.json"
    if path.exists():
        snap = json.loads(path.read_text())
    else:
        snap = discover(client, now_ms)
        tmp = state / f".discovery-{tag}.tmp"
        tmp.write_text(json.dumps(snap, sort_keys=True))
        os.replace(tmp, path)
    body = render(snap)
    if len(body) > 4000:
        body = body[:3990] + "\n…"
    key = f"discovery:{tag}:{hashlib.sha256(body.encode()).hexdigest()[:12]}"
    try:
        outbox = Outbox(state / "discovery.sqlite")
        if outbox.enqueue(key, body) and sender is not None:
            outbox.deliver(key, sender)
    except DeliveryError:
        return {"status": "delivery_unconfirmed", "week": tag}
    return {"status": "ok", "week": tag,
            "review": sum(r["status"] == "review" for r in snap["results"]),
            "evaluated": len(snap["results"])}


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(prog="crypto-discovery")
    p.add_argument("--state", required=True)
    p.add_argument("--init", action="store_true")
    a = p.parse_args(argv)
    if environ.get("GITHUB_ACTIONS"):
        print("refused in CI", file=sys.stderr)
        return 2
    if a.init:
        Outbox(Path(a.state) / "discovery.sqlite", create=True)
        print(json.dumps({"initialized": True}))
        return 0
    sender = None
    if environ.get("CRYPTO_REPORTING_ENABLED") == "true":
        sender = Telegram(environ.get("TELEGRAM_BOT_TOKEN"), environ.get("TELEGRAM_CHAT_ID"))
    try:
        out = run(a.state, PublicClient(), now_ms=int(time.time() * 1000), sender=sender)
    except BinanceDataError as error:
        print(json.dumps({"status": "data_error", "code": error.code}))
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
