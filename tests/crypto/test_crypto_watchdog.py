import sqlite3

import pytest

from astral_stock_agent.crypto.watchdog import check_target, main, run
from astral_stock_agent.crypto.worker import initialize, write_health
from astral_stock_agent.delivery import Outbox

from test_crypto_worker import CONFIG, DAY, T0, make

STEP_NOW = T0 + 40 * DAY + 2 * 60_000


@pytest.fixture
def worker_root(tmp_path):
    r = tmp_path / "paper"
    r.mkdir(mode=0o700)
    initialize(r, CONFIG)
    return r


@pytest.fixture
def state(tmp_path):
    s = tmp_path / "wd"
    s.mkdir(mode=0o700)
    assert main(["--state", str(s), "--init"], {}) == 0
    return s


def ids(problems):
    return sorted(p[0] for p in problems)


def test_healthy_worker_has_no_problems(worker_root):
    w, *_ = make(worker_root, STEP_NOW)
    w.tick()
    write_health(worker_root, STEP_NOW, "traded")
    assert check_target("paper", worker_root, STEP_NOW + 60_000) == []
    later = STEP_NOW + 20 * 3_600_000  # same UTC day, before tomorrow's deadline
    write_health(worker_root, later, "idle")
    assert check_target("paper", worker_root, later + 60_000) == []


def test_stale_heartbeat_missed_step_and_halt(worker_root):
    w, *_ = make(worker_root, STEP_NOW)
    w.tick()
    write_health(worker_root, STEP_NOW, "traded")
    next_day = STEP_NOW + DAY + 45 * 60_000  # past next bar's deadline, no new step
    assert ids(check_target("paper", worker_root, next_day)) == ["missed_step", "stale"]
    write_health(worker_root, next_day, "halted")
    assert "halted" in ids(check_target("paper", worker_root, next_day + 60_000))


def test_missing_files_kill_switch_and_stuck_delivery(worker_root, tmp_path):
    assert ids(check_target("paper", tmp_path / "nowhere", STEP_NOW)) == [
        "ledger_unreadable", "outbox_unreadable", "stale"]
    (worker_root / "KILL").write_text("")
    write_health(worker_root, STEP_NOW, "waiting")
    db = sqlite3.connect(worker_root / "outbox" / "reports.sqlite")
    db.execute("INSERT INTO reports VALUES ('k', 'body', 'unknown', NULL)")
    db.commit()
    db.close()
    assert {"kill", "delivery"} <= set(ids(check_target("paper", worker_root, STEP_NOW)))


def test_alerts_once_per_day_and_never_write_worker_storage(worker_root, state):
    before = sorted((p.name, p.stat().st_mtime_ns) for p in worker_root.rglob("*"))

    class Sender:
        sent = []

        def send(self, body):
            self.sent.append(body)
            return str(len(self.sent))

    s = Sender()
    targets = [("paper", str(worker_root))]
    first = run(targets, state, now_ms=STEP_NOW + DAY, sender=s)
    again = run(targets, state, now_ms=STEP_NOW + DAY + 600_000, sender=s)
    assert first and again == [] and all("감시 경고" in m for m in s.sent)
    assert sorted((p.name, p.stat().st_mtime_ns) for p in worker_root.rglob("*")) == before
    assert Outbox(state / "watchdog.sqlite").status_counts()["sent"] == len(first)


def test_cli_rejects_bad_targets_and_ci(state):
    assert main(["--state", str(state), "--target", "live=/x"], {}) == 2
    assert main(["--state", str(state), "--target", "paper=relative"], {}) == 2
    assert main(["--state", str(state)], {"GITHUB_ACTIONS": "true"}) == 2


def test_shipped_watchdog_unit_mounts_workers_read_only():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-watchdog.service").read_text()
    assert "dst=/var/lib/astral-crypto,readonly" in unit
    assert "dst=/var/lib/astral-crypto-tn,readonly" in unit
    assert "Type=oneshot" in unit and "crypto.watchdog" in unit
    timer = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-watchdog.timer").read_text()
    assert "OnUnitActiveSec=10min" in timer


def test_watchdog_knows_second_paper_account(state, worker_root):
    assert main(["--state", str(state), "--target", f"paper_tsmom30={worker_root}"], {}) == 0


def test_disk_usage_alert_once_per_day(worker_root, state):
    from collections import namedtuple
    from astral_stock_agent.crypto.watchdog import disk_problem
    St = namedtuple("St", "f_blocks f_frsize f_bavail")
    full = lambda path: St(1000, 4096, 100)    # 90% used
    roomy = lambda path: St(1000, 4096, 600)   # 40% used
    assert disk_problem("/x", statvfs=roomy) is None
    assert "90%" in disk_problem("/x", statvfs=full)

    class Sender:
        sent = []

        def send(self, body):
            self.sent.append(body)
            return str(len(self.sent))

    s = Sender()
    w, *_ = make(worker_root, STEP_NOW)
    w.tick()
    write_health(worker_root, STEP_NOW, "traded")
    run([("paper", str(worker_root))], state, now_ms=STEP_NOW + 60_000, sender=s, statvfs=full)
    run([("paper", str(worker_root))], state, now_ms=STEP_NOW + 600_000, sender=s, statvfs=full)
    disk_alerts = [m for m in s.sent if "디스크" in m]
    assert len(disk_alerts) == 1 and "[감시 경고 · 서버]" in disk_alerts[0]
