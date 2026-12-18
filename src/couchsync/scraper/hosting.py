"""Conservative read-only adapter for the observed Messages / Stays interface.

Incoming panel labels are explicit shared-layout assumptions, not live-confirmed fixtures.
Unknown panels are reported, never treated as proof that previous stays disappeared.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date
from urllib.parse import urljoin, urlsplit

from playwright.async_api import TimeoutError as BrowserTimeout, expect

from ..models import Record, deduplicate
from ..util import https_url
from . import traffic
from .selectors import SelectorError

MONTHS = {
    name: i
    for i, name in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        1,
    )
}
DATE_PART = re.compile(r"\b(" + "|".join(MONTHS) + r")\s+(\d{1,2})(?:,?\s+(\d{4}))?\b", re.I)
STAY_LINK = re.compile(r"^(?:(Pending|Confirmed|Upcoming|Accepted) Stay|Want to host .+\?)$", re.I)
CHAT_PATH = r"/c/chat/(?:request/(?:all|received|sent)/)?[A-Za-z0-9_-]+"


class LayoutUnavailable(Exception):
    pass


def stay_dates(text: str) -> tuple[str, str]:
    """Parse displayed English dates; require a source year, never use today's year."""
    matches = DATE_PART.findall(text)
    if not matches or len(matches) > 2:
        return "", ""
    values = [
        (MONTHS[m.lower()], int(day), int(year) if year else None) for m, day, year in matches
    ]
    years = [y for _, _, y in values if y is not None]
    if not years:
        return "", ""
    if len(values) == 1:
        m, d, y = values[0]
        try:
            return date(y or years[0], m, d).isoformat(), ""
        except ValueError:
            return "", ""
    (am, ad, ay), (dm, dd, dy) = values
    if ay is None:
        ay = dy - int((am, ad) > (dm, dd))
    if dy is None:
        dy = ay + int((dm, dd) < (am, ad))
    try:
        arrival, departure = date(ay, am, ad), date(dy, dm, dd)
        if departure < arrival:
            return "", ""
        return arrival.isoformat(), departure.isoformat()
    except ValueError:
        return "", ""


def incoming_status(
    heading: str, text: str, banner: str, accept: bool, decline: bool, outgoing_trip: bool
) -> str | None:
    if re.search(r"\byour request\b", heading, re.I) or outgoing_trip:
        return None
    if accept and decline:
        return "pending"
    host = re.search(
        r"\b(your guests?|you[’']re hosting|you are hosting|hosting (request|stay|arrangement))\b",
        heading + " " + text,
        re.I,
    )
    if not host:
        return None
    if re.fullmatch(r"(Confirmed|Upcoming) Stay", banner, re.I):
        return "confirmed"
    if re.search(r"pending|awaiting|waiting.*confirm|accepted", banner + " " + text, re.I):
        return "pending"
    return None


async def request_panel(page):
    for heading in await page.get_by_role("heading", level=4).all():
        # Never use headings from a conversation/message list as stay metadata.
        if await heading.locator(
            "xpath=ancestor::*[@role='list' or @role='log' or self::ul or self::ol]"
        ).count():
            continue
        title = (await heading.inner_text()).strip()
        if not re.search(r"request|guest|stay|hosting", title, re.I):
            continue
        node = heading
        for _ in range(10):
            node = node.locator("xpath=..")
            if not await node.count():
                break
            if (
                await node.get_by_role("textbox").count()
                or await node.locator("[role=log], [role=list], ul, ol").count()
                or await node.get_by_role("heading", level=4).count() > 1
            ):
                break
            if (
                await node.get_by_text("When", exact=True).count()
                and await node.get_by_text("Travelers", exact=True).count()
            ):
                return node, title
    raise LayoutUnavailable()


async def when_text(panel) -> str:
    label = panel.get_by_text("When", exact=True)
    if await label.count() != 1:
        return ""
    node = label
    for _ in range(3):
        node = node.locator("xpath=..")
        text = await node.inner_text()
        if DATE_PART.search(text):
            return text[:1000]
    return ""


def stay_state(heading: str, banner: str, accept: bool, decline: bool, outgoing_trip: bool):
    """Identify the account's role from dedicated request metadata, never chat text."""
    outgoing = bool(re.search(r"\byour request\b", heading, re.I)) or outgoing_trip
    if re.fullmatch(r"Want to host .+\?", banner, re.I):
        # This dedicated banner belongs to a received, not-yet-accepted chat request.
        if outgoing:
            return None
        if re.fullmatch(r"Pending Request", heading, re.I):
            return "incoming", "pending"
        return None
    if outgoing:
        # Contradictory traveler/host controls require layout repair.
        if accept or decline:
            return None
        if re.fullmatch(r"(Confirmed|Upcoming) Stay", banner, re.I):
            return "outgoing", "confirmed"
        if re.fullmatch(r"(Pending|Accepted) Stay", banner, re.I):
            return "outgoing", "pending"
        return None
    status = incoming_status(heading, "", banner, accept, decline, False)
    return ("incoming", status) if status else None


def person_name(page_title: str, banner: str, direction: str) -> str:
    """Names come only from dedicated stay metadata or the chat's page title."""
    if direction == "incoming":
        match = re.fullmatch(r"Want to host (.+)\?", banner, re.I)
        if match:
            return match.group(1).strip()
    suffix = " - Messages - Couchsurfing"
    if page_title.endswith(suffix):
        name = page_title[: -len(suffix)].strip()
        if name:
            return name
    return "Host" if direction == "outgoing" else "Guest"


async def parse_stay(page, banner: str) -> Record:
    await page.get_by_role("heading", level=4).first.wait_for(state="visible")
    await page.get_by_text("When", exact=True).first.wait_for(state="visible")
    panel, heading = await request_panel(page)
    outgoing = bool(await panel.get_by_role("button", name="View Your Trip", exact=True).count())
    accept = bool(
        await panel.get_by_role("button", name=re.compile(r"^Accept (Stay|Request)$", re.I)).count()
    )
    decline = bool(
        await panel.get_by_role(
            "button", name=re.compile(r"^Decline( Stay| Request)?$", re.I)
        ).count()
    )
    # Classify only dedicated metadata/control labels, never conversation text.
    state = stay_state(heading, banner, accept, decline, outgoing)
    if state is None:
        raise LayoutUnavailable()
    direction, status = state
    https_url(page.url, couchsurfing=True)
    match = re.fullmatch(CHAT_PATH + r"/stays/([A-Za-z0-9_]+)", urlsplit(page.url).path)
    if not match:
        raise LayoutUnavailable()
    start, end = stay_dates(await when_text(panel))
    person = person_name(await page.title(), banner, direction)
    record = Record(
        source_id=match.group(1),
        kind="hosting",
        title=person,
        start=start,
        end=end,
        status=status,
        raw_status=banner,
        url=urlsplit(page.url)._replace(query="", fragment="").geturl(),
        direction=direction,
    )
    record.validate()
    return record


async def sidebar(page):
    search = page.get_by_role("searchbox").first
    if not await search.count():
        raise LayoutUnavailable()
    node = search
    for _ in range(12):
        node = node.locator("xpath=..")
        if not await node.count():
            break
        toggle = node.get_by_role("button", name="Stays", exact=True)
        # Pending/Confirmed appear only after Stays is selected on the live site.
        if await toggle.count() == 1:
            return node, toggle
    raise LayoutUnavailable()


async def chat_links(page):
    """Read sidebar hrefs only, without extracting chat previews or message bodies."""
    search = page.get_by_role("searchbox").first
    if not await search.count():
        raise LayoutUnavailable()
    node = search
    for _ in range(12):
        node = node.locator("xpath=..")
        if not await node.count() or await node.get_by_role("textbox").count():
            break
        links = []
        for link in await node.locator("a[href]").all():
            url = urljoin(page.url, await link.get_attribute("href") or "")
            parts = urlsplit(url)
            if (
                parts.scheme == "https"
                and parts.hostname in {"www.couchsurfing.com", "couchsurfing.com"}
                and re.fullmatch(CHAT_PATH, parts.path)
            ):
                links.append(parts._replace(query="", fragment="").geturl())
        if links:
            return links
        # A sidebar with a recognized explicit empty caption can legitimately have no links.
        if await node.get_by_text(re.compile(r"^No (Stays|Requests|Chats|Pending|Confirmed) Yet", re.I)).count():
            return []
    raise LayoutUnavailable()


async def collect_hosting(page, source, auth_marker):
    from .browser import navigate

    records = []
    unknown = 0
    try:
        await navigate(page, source["url"])
        await page.locator(auth_marker).wait_for(state="visible")
        await page.get_by_role("button", name="Messages", exact=True).click()
        await page.get_by_role("heading", name="Messages", exact=True).first.wait_for(
            state="visible"
        )
        chats = {}
        # Inspect received requests first so a new pending request is not crowded out
        # by older ordinary chats in the bounded observation batch.
        for tab_name in ("Chat Requests", "Chats"):
            tab = page.get_by_role("tab", name=tab_name, exact=True)
            if not await tab.count():
                continue
            await tab.click()
            await expect(tab).to_have_attribute("aria-selected", "true", timeout=15000)
            try:
                if tab_name == "Chat Requests":
                    all_filter = page.get_by_role("button", name="All", exact=True)
                    if await all_filter.count() == 1:
                        await all_filter.click()
                    await asyncio.sleep(1)
                    for url in await chat_links(page):
                        chats.setdefault(url, None)
                    continue
                area, toggle = await sidebar(page)
                if await toggle.get_attribute("aria-pressed") != "true":
                    await toggle.click()
                await page.get_by_role("button", name="Pending", exact=True).wait_for(
                    state="visible"
                )
                await page.get_by_role("button", name="Confirmed", exact=True).wait_for(
                    state="visible"
                )
                for state in ("Pending", "Confirmed"):
                    if traffic.restricted(page.context):
                        raise SelectorError("Account access restriction encountered; stopping")
                    await page.get_by_role("button", name=state, exact=True).click()
                    await asyncio.sleep(1)
                    try:
                        for url in await chat_links(page):
                            chats.setdefault(url, None)
                    except LayoutUnavailable:
                        # An unfamiliar Pending panel must not hide Confirmed stays.
                        unknown += 1
            except (LayoutUnavailable, BrowserTimeout):
                unknown += 1
                continue
        limit = source.get("max_items", 20)
        capped = len(chats) > limit
        for url in list(chats)[:limit]:
            if traffic.restricted(page.context):
                raise SelectorError("Account access restriction encountered; stopping")
            await asyncio.sleep(1)
            await navigate(page, url)
            await page.locator(auth_marker).wait_for(state="visible")
            banners = page.get_by_role("link", name=STAY_LINK)
            try:
                await banners.first.wait_for(state="visible", timeout=3000)
            except BrowserTimeout:
                unknown += 1
                continue
            chosen = None
            for candidate in await banners.all():
                if await candidate.locator(
                    "xpath=ancestor::*[@role='list' or @role='log' or self::ul or self::ol]"
                ).count():
                    continue
                target = urljoin(page.url, await candidate.get_attribute("href") or "")
                if urlsplit(target).path.startswith(urlsplit(url).path + "/stays/"):
                    chosen = candidate
                    break
            if chosen is None:
                unknown += 1
                continue
            banner = (await chosen.get_attribute("aria-label") or await chosen.inner_text()).strip()
            caption = re.match(
                r"^(Want to host [^\n]+?\?|(?:Pending|Confirmed|Upcoming|Accepted) Stay)(?:\s|$)",
                banner,
                re.I,
            )
            if caption:
                banner = caption.group(1)
            target = urljoin(page.url, await chosen.get_attribute("href") or "")
            https_url(target, couchsurfing=True)
            await chosen.click()
            await page.wait_for_url(lambda current: urlsplit(current).path == urlsplit(target).path)
            try:
                record = await parse_stay(page, banner)
            except LayoutUnavailable:
                unknown += 1
                continue
            records.append(record)
        note = (
            "Shared stays layout; full-list coverage unverified; "
            f"incoming hosting requests={sum(r.direction == 'incoming' for r in records)}; "
            f"outgoing stays={sum(r.direction == 'outgoing' for r in records)}"
        )
        if unknown:
            note += f"; {unknown} unrecognized stay panels skipped"
        if capped:
            note += f"; limited to {limit} observed chats"
        if any(not r.start or not r.end for r in records):
            note += "; undated requests retained in diagnostics, omitted from calendar"
        return deduplicate(records), note
    except (LayoutUnavailable, BrowserTimeout):
        if traffic.restricted(page.context):
            raise SelectorError("Account access restriction encountered; stopping") from None
        if not await page.locator(auth_marker).is_visible():
            raise SelectorError(
                "Authenticated account context unavailable; previous data preserved"
            ) from None
        return (
            records,
            "Hosting layout not recognized; previous stays retained; event sources can still update",
        )
