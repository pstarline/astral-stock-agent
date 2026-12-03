import json
import sqlite3

import pytest

from astral_stock_agent.crypto.backup import KEEP_DAYS, main, make_backup, prune, verify
from astral_stock_agent.crypto.worker import initialize, write_health

from test_crypto_worker import CONFIG, DAY, T0, make

NOW = T0 + 40 * DAY + 2 * 60_000


@pytest.fixture
def sources(tmp_path):
    paper = tmp_path / "paper"
    paper.mkdir(mode=0o700)
    initialize(paper, CONFIG)
    w, *_ = make(paper, NOW)
    w.tick()
    write_health(paper, NOW, "traded")
    legacy = tmp_path / "legacy"
    (legacy / "control").mkdir(parents=True, mode=0o700)
    (legacy / "control" / "attempt.json").write_text('{"kind":"attempt"}')
    (legacy / "control" / "half.tmp").write_text("partial")
    dest = tmp_path / "backup"
    dest.mkdir(mode=0o700)
    assert main(["--dest", str(dest), "--init"], {}) == 0
    return paper, legacy, dest


def test_backup_is_consistent_verified_and_leaves_sources_untouched(sources):
    paper, legacy, dest = sources
    before = sorted((str(p), p.stat().st_mtime_ns) for p in paper.rglob("*"))
    out = make_backup([("paper", str(paper)), ("us_stock", str(legacy))], dest, now_ms=NOW)
    assert out["status"] == "ok" and out["ledgers"] == 1
    day = out["day"]
    manifest = json.loads((dest / day / "manifest.json").read_text())
    paths = {f["path"]: f["kind"] for f in manifest["files"]}
    assert paths["paper/crypto_paper.sqlite"] == "sqlite"
    assert paths["paper/outbox/reports.sqlite"] == "sqlite"
    assert paths["us_stock/control/attempt.json"] == "file"
    assert "us_stock/control/half.tmp" not in paths
    assert list(manifest["ledgers"].values()) == [T0 + 40 * DAY]
    assert verify(dest, day)["ok"] is True
    assert sorted((str(p), p.stat().st_mtime_ns) for p in paper.rglob("*")) == before
    assert oct((dest / day / "paper" / "crypto_paper.sqlite").stat().st_mode & 0o777) == "0o600"
    # same day again: not overwritten
    assert make_backup([("paper", str(paper))], dest, now_ms=NOW + 3_600_000)["status"] == "exists"


def test_verify_detects_tampering_and_broken_chain(sources):
    paper, legacy, dest = sources
    day = make_backup([("paper", str(paper))], dest, now_ms=NOW)["day"]
    (dest / day / "paper" / "health.json").write_text("{}")
    db = sqlite3.connect(dest / day / "paper" / "crypto_paper.sqlite")
    db.execute("UPDATE steps SET record=replace(record, 'traded', 'no_trade')")
    db.commit()
    db.close()
    result = verify(dest, day)
    assert not result["ok"]
    assert any("hash mismatch paper/health.json" in p for p in result["problems"])
    assert any("ledger verification failed" in p for p in result["problems"])


def test_prune_keeps_latest_days(tmp_path):
    for i in range(KEEP_DAYS + 3):
        (tmp_path / f"2026-01-{i + 1:02d}").mkdir()
    (tmp_path / ".tmp-x").mkdir()
    removed = prune(tmp_path)
    assert removed == ["2026-01-01", "2026-01-02", "2026-01-03"]
    assert len([p for p in tmp_path.iterdir() if not p.name.startswith(".")]) == KEEP_DAYS


def test_failure_cleans_temp_and_cli_guards(sources, tmp_path):
    paper, legacy, dest = sources
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "x.sqlite").write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)  # corrupt sqlite
    with pytest.raises(Exception):
        make_backup([("bad", str(bad))], dest, now_ms=NOW)
    assert [p.name for p in dest.iterdir() if p.name.startswith(".tmp")] == []
    assert main(["--dest", str(dest), "--target", "Bad Name=/x"], {}) == 2
    assert main(["--dest", str(dest), "--target", "a=relative"], {}) == 2
    assert main(["--dest", str(dest)], {"GITHUB_ACTIONS": "true"}) == 2
    assert main(["--dest", str(dest), "--target", f"bad={bad}"], {}) == 1


def test_shipped_backup_unit_mounts_every_source_read_only():
    from pathlib import Path
    import re
    repo = Path(__file__).resolve().parents[2]
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-backup.service").read_text()
    mounts = re.findall(r"--mount=type=bind,src=([^,]+),dst=([^, ]+)(,readonly)?", unit)
    sources = {src: ro for src, dst, ro in mounts if dst != "/backup"}
    assert set(sources) == {"/var/lib/astral-crypto", "/var/lib/astral-crypto-tsmom30",
                            "/var/lib/astral-crypto-tn", "/var/lib/astral-crypto-testnet",
                            "/var/lib/astral-crypto-watchdog", "/var/lib/astral-crypto-market",
                            "/var/lib/astral-crypto-dynamic", "/var/lib/astral-crypto-discovery",
                            "/var/lib/astral-crypto-smallcap",
                            "/var/lib/astral"}
    assert all(ro == ",readonly" for ro in sources.values())
    assert "--target us_stock=/src/us_stock" in unit and "--dest /backup" in unit


def test_verify_latest_and_missing_day_are_reported_not_raised(sources):
    paper, legacy, dest = sources
    assert verify(dest, "latest")["problems"] == ["no published backup"]
    day = make_backup([("paper", str(paper))], dest, now_ms=NOW)["day"]
    assert verify(dest, "latest")["ok"] is True and verify(dest, "latest")["day"] == day
    missing = verify(dest, "1999-01-01")
    assert missing["ok"] is False and missing["available"] == [day]
