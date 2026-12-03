from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from filelock import FileLock, Timeout

from couchsync.cli import execute, parser
from couchsync.config import Config
from couchsync.database import Database
from couchsync.models import Record
from couchsync.scraper.selectors import SelectorError
from couchsync.sync import run
from couchsync.util import atomic_write, now


@pytest.fixture
def cfg(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path / "config.toml", tmp_path / "logs")
    cfg.initialize()
    return cfg


def result():
    return [
        Record(
            "synthetic",
            "event",
            "Synthetic event",
            "2026-12-10T18:00:00Z",
            "2026-12-10T20:00:00Z",
            status="going",
        )
    ], {"complete": True, "requests": 1}


def test_manual_force_bypasses_interval_but_normal_sync_still_waits(cfg):
    with patch("couchsync.sync.scrape", AsyncMock(return_value=result())) as scrape:
        assert run(cfg, None, None)["result"] == "success"
        assert run(cfg, None, None)["result"] == "not_due"
        assert run(cfg, None, None, force=True)["result"] == "success"
        assert run(cfg, None, None)["result"] == "not_due"
        assert scrape.await_count == 2


def test_force_keeps_the_exclusive_worker_lock(cfg):
    with (
        FileLock(str(cfg.data / "sync.lock")),
        patch("couchsync.sync.scrape", AsyncMock()) as scrape,
    ):
        with pytest.raises(Timeout):
            run(cfg, None, None, force=True)
        scrape.assert_not_awaited()


def test_forced_access_failure_preserves_snapshot_and_records_attempt(cfg):
    snapshot = cfg.data / "snapshots/all.ics"
    atomic_write(snapshot, b"previous good snapshot")
    db = Database(cfg.data / "couchsync.db")
    with db.transaction():
        db.meta("last_attempt", now())
    db.close()
    with patch(
        "couchsync.sync.scrape",
        AsyncMock(side_effect=SelectorError("Account access restriction encountered; stopping")),
    ) as scrape:
        with pytest.raises(SelectorError):
            run(cfg, None, None, force=True)
        assert run(cfg, None, None)["result"] == "not_due"
        scrape.assert_awaited_once()
    assert snapshot.read_bytes() == b"previous good snapshot"


def test_forced_dry_run_does_not_replace_saved_or_published_files(cfg):
    cfg.local_publish_dir = str(cfg.data.parent / "published")
    with patch("couchsync.sync.scrape", AsyncMock(return_value=result())):
        run(cfg, None, None)
        snapshot = (cfg.data / "snapshots/all.ics").read_bytes()
        published = (Path(cfg.local_publish_dir) / "couchsurfing.ics").read_bytes()
        assert run(cfg, None, None, dry_run=True, force=True)["result"] == "dry_run"
    assert (cfg.data / "snapshots/all.ics").read_bytes() == snapshot
    assert (Path(cfg.local_publish_dir) / "couchsurfing.ics").read_bytes() == published


def test_cli_forwards_force_only_for_explicit_manual_sync(cfg):
    args = parser().parse_args(["sync", "--force"])
    assert not parser().parse_args(["sync"]).force
    session, vault = object(), object()
    with (
        patch("couchsync.cli.Config.load", return_value=cfg),
        patch("couchsync.cli.auth_objects", return_value=(vault, session)),
        patch("couchsync.cli.run", return_value={"result": "success"}) as worker,
    ):
        execute(args)
    worker.assert_called_once_with(cfg, session, vault, False, force=True)
