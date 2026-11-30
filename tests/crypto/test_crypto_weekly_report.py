from decimal import Decimal as D

import pytest

from astral_stock_agent.crypto.weekly_report import account_summary, main, render, run, window_stats
from astral_stock_agent.crypto.worker import initialize

from test_crypto_worker import CONFIG, DAY, T0, make

START = T0 + 40 * DAY + 2 * 60_000


@pytest.fixture
def account(tmp_path):
    root = tmp_path / "paper"
    root.mkdir(mode=0o700)
    initialize(root, CONFIG)
    w, client, sender, clock = make(root, START)
    for day in range(10):  # 10 daily steps, prices rising 1%/day
        clock["t"] = START + day * DAY
        w.tick()
    return root, START + 9 * DAY + 3_600_000


def test_summary_windows_and_benchmark(account):
    root, now = account
    s = account_summary("paper", root, now)
    assert s["strategy"] == "sma3" and s["held"] == ["BTCUSDT", "ETHUSDT"]
    assert s["total"]["steps"] == 10 and s["week"]["steps"] == 7
    assert s["total"]["fills"] >= 2 and s["total"]["fees"] > 0
    assert s["total"]["benchmark"] > 0 and s["week"]["return"] > 0  # rising market
    assert s["total"]["max_drawdown"] >= 0


def test_window_uses_equity_before_window_as_base():
    steps = [{"step_ms": i * DAY, "equity": str(e), "fills": [], "status": "no_trade", "market": {}}
             for i, e in enumerate([100, 110, 99, 121])]
    st = window_stats(steps, 2 * DAY)
    assert st["return"] == D(121) / D(110) - 1 and st["max_drawdown"] == D(1) - D(99) / D(110)
    assert st["benchmark"] is None and window_stats(steps, 10 * DAY) is None


def test_run_sends_once_per_iso_week_and_reports_unreadable(account, tmp_path):
    root, now = account
    state = tmp_path / "w"
    state.mkdir(mode=0o700)
    assert main(["--state", str(state), "--init"], {}) == 0

    class Sender:
        sent = []

        def send(self, body):
            self.sent.append(body)
            return "1"

    s = Sender()
    accounts = [("paper", str(root)), ("missing", str(tmp_path / "nope"))]
    assert run(accounts, state, now_ms=now, sender=s)["status"] == "ok"
    run(accounts, state, now_ms=now + 3_600_000, sender=s)  # same week, same content
    assert len(s.sent) == 1
    body = s.sent[0]
    assert "주간 성과 비교" in body and "단순보유" in body and "missing: 원장을 읽을 수 없음" in body
    assert "12주 전에는" in body and "실제 자금 수익이 아닙니다" in body


def test_render_empty_and_cli_guards(tmp_path):
    assert "기록 없음" in render([{"name": "x", "empty": True}], START)
    assert main(["--state", str(tmp_path), "--account", "Bad=/x"], {}) == 2
    assert main(["--state", str(tmp_path)], {"GITHUB_ACTIONS": "true"}) == 2


def test_shipped_weekly_units_read_only():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-weekly.service").read_text()
    for dst in ("/src/paper,readonly", "/src/paper_tsmom30,readonly", "/src/testnet,readonly"):
        assert dst in unit
    assert "testnet.env" not in unit  # no exchange keys
    timer = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-weekly.timer").read_text()
    assert "OnCalendar=Mon *-*-* 00:20:00 UTC" in timer
