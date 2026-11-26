from pathlib import Path
from unittest.mock import patch

import pytest
from icalendar import Calendar

from couchsync.cli import calendar_command, parser
from couchsync.config import Config
from couchsync.models import Record
from couchsync.publisher import publish_local
from couchsync.sync import run


@pytest.fixture
def cfg(tmp_path):
    cfg = Config(tmp_path / "private", tmp_path / "config.toml", tmp_path / "logs")
    cfg.local_publish_dir = str(tmp_path / "published-calendars")
    cfg.initialize()
    return cfg


def test_local_folder_publishes_only_selected_calendars_and_replaces_same_filename(cfg):
    cfg.feeds = {"all": {}, "events": {}}
    destination = Path(cfg.local_publish_dir)
    publish_local(cfg, {"all": b"first", "events": b"events"})
    other = destination / "keep.txt"
    other.write_text("unrelated")
    publish_local(cfg, {"all": b"updated"})
    assert (destination / "couchsurfing.ics").read_bytes() == b"updated"
    assert (destination / "events.ics").read_bytes() == b"events"
    assert other.read_text() == "unrelated"
    assert sorted(p.name for p in destination.iterdir()) == [
        "couchsurfing.ics",
        "events.ics",
        "keep.txt",
    ]


def test_publish_saved_snapshot_needs_no_login_and_does_not_scrape(cfg):
    snapshot = cfg.data / "snapshots" / "all.ics"
    snapshot.parent.mkdir()
    snapshot.write_bytes(b"saved ICS")
    args = parser().parse_args(["calendar", "publish"])
    with (
        patch("couchsync.cli.auth_objects", side_effect=AssertionError("credentials unnecessary")),
        patch("couchsync.sync.scrape", side_effect=AssertionError("must not scrape")),
    ):
        calendar_command(cfg, args)
    assert (Path(cfg.local_publish_dir) / "couchsurfing.ics").read_bytes() == snapshot.read_bytes()


@pytest.mark.parametrize("dry_run,fail", [(False, False), (True, False), (False, True)])
def test_sync_exports_filtered_calendar_only_on_success(cfg, dry_run, fail):
    destination = Path(cfg.local_publish_dir)
    destination.mkdir(parents=True)
    target = destination / "couchsurfing.ics"
    target.write_bytes(b"previous good file")
    cfg.event_privacy = "private"
    record = Record(
        "fixture",
        "event",
        "PRIVATE TITLE",
        "2026-12-01T18:00:00Z",
        "2026-12-01T20:00:00Z",
        status="going",
        description="PRIVATE ABOUT",
        location="PRIVATE ADDRESS",
    )

    async def scrape(*args):
        if fail:
            raise RuntimeError("fixture failure")
        return [record], {"complete": True, "requests": 1}

    with patch("couchsync.sync.scrape", scrape):
        if fail:
            with pytest.raises(RuntimeError):
                run(cfg, None, None)
        else:
            run(cfg, None, None, dry_run=dry_run)
    if dry_run or fail:
        assert target.read_bytes() == b"previous good file"
    else:
        data = target.read_bytes()
        assert data == (cfg.data / "snapshots" / "all.ics").read_bytes()
        assert b"PRIVATE" not in data.replace(b"CLASS:PRIVATE", b"")
        assert len(Calendar.from_ical(data).walk("VEVENT")) == 1
    assert sorted(p.name for p in destination.iterdir()) == ["couchsurfing.ics"]


def test_local_directory_config_round_trip_and_invalid_paths(cfg):
    cfg.config.write_text('local_publish_dir = "~/Calendars/Couchsurfing"\n')
    assert Config.load(cfg.config).local_publish_dir == "~/Calendars/Couchsurfing"
    for invalid in ("relative/path", 123):
        cfg.local_publish_dir = invalid
        with pytest.raises(ValueError):
            cfg.validate()
