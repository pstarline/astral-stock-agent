"""Korean Telegram text for the Binance spot Paper account (from stored records only)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

KST = timezone(timedelta(hours=9), "KST")
STATUS_KO = {"traded": "가상 체결 있음", "no_trade": "변경 없음",
             "skipped_late": "지연으로 이번 구간 거래 생략", "risk_halt": "긴급 정지 중",
             "order_unresolved": "불명확 주문 대조 중 — 신규 주문 차단"}
MODE_TITLE = {"paper": "모의매매 · Binance 현물 · PAPER",
              "testnet": "Testnet 실주문 검증 · Binance 현물 · TESTNET(가상 자금)"}
FOOTER = {"paper": "※ 가상 자금 모의매매입니다. 실제 주문·체결·수익이 아닙니다.",
          "testnet": "※ Binance Testnet 가상 자금 주문입니다. 실제 자금·수익이 아닙니다."}


def kst(ms):
    return datetime.fromtimestamp(ms / 1000, KST).strftime("%Y-%m-%d %H:%M KST")


def _m(value, places=2):
    d = Decimal(str(value))
    return f"{d:,.{places}f}"


def _signed(value, places=2):
    d = Decimal(str(value))
    return ("+" if d >= 0 else "") + f"{d:,.{places}f}"


def _qty(value):
    text = f"{Decimal(str(value)):.8f}".rstrip("0").rstrip(".")
    return text or "0"


def render_step(record, *, initial_cash, day_realized, base_assets, alerts=()):
    pf = record["portfolio"]
    quote = pf["quote_asset"]
    equity = Decimal(record["equity"])
    initial = Decimal(initial_cash)
    peak = Decimal(record["peak_equity"])
    dd = 1 - equity / peak if peak > 0 else Decimal(0)
    lines = [
        f"[{MODE_TITLE[record.get('mode', 'paper')]}] {kst(record['step_ms'])}",
        f"상태: {STATUS_KO[record['status']]}",
        f"전략: {record['strategy']['id']} v{record['strategy']['version']} "
        f"({record['strategy']['hash']})",
        "",
        "시장(이번 구간 기준가):",
    ]
    if "selection" in record:
        picks = ", ".join(x[:-4] for x in record["selection"]) or "없음(현금)"
        lines.insert(3, f"모멘텀 선정: {picks} · 후보군 {len(record.get('universe') or [])}개")
    elif record.get("universe"):
        lines.insert(3, "거래 대상: " + ", ".join(x[:-4] if x.endswith("USDT") else x
                                              for x in record["universe"]))
    for sym, m in sorted(record["market"].items()):
        if m.get("stale"):
            continue
        sig = record["signals"].get(sym)
        sig_ko = "자료부족" if sig is None else ("보유 신호" if Decimal(sig) > 0 else "현금 신호")
        lines.append(f"- {sym} {_m(m['mid'])} (직전 봉 종가 {_m(m['last_close'])}) · {sig_ko}")
    unrealized = Decimal(0)
    holdings = []
    for sym, pos in sorted(pf["positions"].items()):
        qty, cost = Decimal(pos["qty"]), Decimal(pos["cost"])
        if qty <= 0:
            continue
        mark = Decimal(record["market"][sym]["mid"]) if sym in record["market"] else None
        if mark is None:
            holdings.append(f"- {sym} {_qty(qty)} (시세 없음)")
            continue
        value = qty * mark
        pnl = value - cost
        unrealized += pnl
        holdings.append(f"- {base_assets.get(sym, sym)} {_qty(qty)} · 평단 {_m(cost / qty)} · "
                        f"평가 {_m(value)} {quote} · 미실현 {_signed(pnl)}")
    lines += [
        "",
        f"평가액: {_m(equity)} {quote} (시작 {_m(initial, 0)} 대비 "
        f"{_signed((equity / initial - 1) * 100)}%)",
        f"현금: {_m(pf['cash'])} {quote}",
        "보유:" if holdings else "보유: 없음",
        *holdings,
        f"미실현 손익: {_signed(unrealized)} {quote}",
        f"실현 손익: 오늘(UTC 기준일) {_signed(day_realized)} / 누적 {_signed(pf['realized_pnl'])} {quote}",
        f"누적 수수료: {_m(pf['fees_quote'])} {quote}",
        f"고점 대비 낙폭: {_m(dd * 100)}%",
        "",
    ]
    if record["fills"]:
        lines.append("이번 가상 체결:")
        for f in record["fills"]:
            side = "매수" if f["side"] == "BUY" else "매도"
            lines.append(f"- {side} {f['symbol']} {_qty(f['qty'])} @ {_m(f['price'])} "
                         f"(수수료 {_m(f['fee_quote'], 4)} {quote})")
    else:
        lines.append("이번 가상 체결: 없음")
    for sym, reason in record.get("skipped", []):
        lines.append(f"- 주문 생략 {sym}: {reason}")
    if record.get("mode", "paper") == "paper":
        lines.append("미체결 주문: 없음 (Paper는 즉시 가상 체결)")
    else:
        lines.append("미해결 주문: " + (str(record.get("unresolved_orders", 0)) + "건"))
    risk = record["risk"]
    if risk["halted"]:
        risk_ko = "긴급 정지 — 모든 신규 주문 중단"
    elif risk["flatten"]:
        risk_ko = "최대낙폭 한도 도달 — 전량 정리, 신규 진입 중단(운영자 확인 필요)"
    elif risk["entries_blocked"]:
        risk_ko = "일일 손실 한도 도달 — 신규 진입 중단"
    else:
        risk_ko = "정상"
    lines.append(f"위험관리: {risk_ko}")
    for reason in risk["reasons"][:6]:
        lines.append(f"- {reason}")
    lines.append("오류·복구: " + ("; ".join(alerts) if alerts else "없음"))
    lines += ["", FOOTER[record.get("mode", "paper")]]
    return "\n".join(lines)


def render_alert(title, detail, *, now_ms, mode="paper"):
    return (f"[경고 · Binance 현물 {mode.upper()}] {kst(now_ms)}\n{title}\n{detail}\n"
            "※ 실제 주문 권한 없음. 자동 재주문·재전송은 하지 않습니다.")
