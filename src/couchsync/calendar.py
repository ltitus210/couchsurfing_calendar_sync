from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event

from .config import Config
from .models import Record


def generate(rows: list[dict], cfg: Config, feed: str = "all") -> bytes:
    cal = Calendar()
    cal.add("prodid", "-//Couchsync//Private calendars//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", cfg.name)
    settings = cfg.feeds.get(feed, {})
    cutoff = datetime.now(UTC).date() - timedelta(days=cfg.retention_days)
    for row in rows:
        r = Record(**json.loads(row["payload"]))
        if not r.start or not r.end:
            continue  # Still retained in database diagnostics; no invented dates.
        if feed == "organized" and "organizing" not in r.relationships and r.status != "organizing":
            continue
        if feed == "events" and r.kind != "event":
            continue
        if feed == "hosting" and (r.kind != "hosting" or r.direction != "incoming"):
            continue
        if feed == "stays" and (r.kind != "hosting" or r.direction != "outgoing"):
            continue
        if feed == "confirmed" and (r.kind != "hosting" or r.status != "confirmed"):
            continue
        start, end = r.dates()
        end_day = end.date() if isinstance(end, datetime) else end
        if end_day < cutoff:
            continue
        if r.kind == "hosting" and end == start:
            end += timedelta(days=1)  # Explicit same-day stays occupy that day.
        if isinstance(start, datetime):
            # Compare elapsed time in UTC: wall-clock subtraction can be wrong at DST.
            duration = end.astimezone(UTC) - start.astimezone(UTC)
            if duration > timedelta(hours=12):
                zone = cfg.all_day_timezone or r.timezone
                if zone:
                    start, end = start.astimezone(ZoneInfo(zone)), end.astimezone(ZoneInfo(zone))
                # ICS all-day DTEND is exclusive. Midnight already ends the previous
                # day; any other end time includes that calendar date.
                start_day = start.date()
                end_day = end.date() + timedelta(days=int(end.time() != time.min))
                start, end = start_day, max(start_day + timedelta(days=1), end_day)
            else:
                # Keep short events timed with explicit UTC timestamps.
                start, end = start.astimezone(UTC), end.astimezone(UTC)
        privacy = settings.get(
            f"{r.kind if r.kind == 'hosting' else 'event'}_privacy",
            cfg.hosting_privacy if r.kind == "hosting" else cfg.event_privacy,
        )
        category = (
            "Event"
            if r.kind == "event"
            else "Stay"
            if r.direction == "outgoing"
            else "Hosting Request"
        )
        prefix = cfg.prefixes.get(r.status, f"[{r.status.title()}]")
        if privacy in {"busy", "private"}:
            title = "Couchsurfing Busy"
        elif r.kind == "hosting":
            person = (
                r.title
                if privacy in {"full", "limited"}
                else ("Host" if r.direction == "outgoing" else "Guest")
            )
            title = f"Couchsurfing {category} {prefix}: {person}"
        else:
            detail = f" {r.title}" if privacy in {"full", "limited"} else ""
            title = f"Couchsurfing {category} {prefix}{detail}"
        ev = Event()
        ev.add("uid", row["uid"])
        ev.add("dtstart", start)
        ev.add("dtend", end)
        stamp = datetime.fromisoformat(row["modified"])
        ev.add("dtstamp", stamp)
        ev.add("last-modified", stamp)
        ev.add("sequence", row["sequence"])
        ev.add("summary", title)
        ev.add("status", "CANCELLED" if row["canceled"] else "CONFIRMED")
        ev.add("transp", "OPAQUE" if cfg.busy.get(r.status, False) else "TRANSPARENT")
        ev.add("class", "PRIVATE")
        if privacy not in {"busy", "private"}:
            ev.add("categories", [category])
            if r.kind == "hosting":
                ev.add("x-couchsync-direction", r.direction)
            ev.add("x-couchsync-status", r.status)
            ev.add("x-couchsync-relationships", ",".join(r.relationships))
        if privacy == "full" or (r.kind == "event" and privacy == "limited"):
            ev.add("description", r.description)
            ev.add("location", r.location)
        if privacy in {"full", "limited"} and r.url:
            ev.add("url", r.url)
        cal.add_component(ev)
    return cal.to_ical()
