"""Scrape the authenticated user's LinkedIn followers list."""
from __future__ import annotations

import logging
import re

from linkedin.browser.nav import goto_page
from linkedin.url_utils import public_id_to_url, url_to_public_id

logger = logging.getLogger(__name__)

FOLLOWERS_URL = "https://www.linkedin.com/mynetwork/network-manager/people-follow/followers/"
PROFILE_LINKS = 'main a[href*="/in/"]'
ANY_PROFILE_LINKS = 'a[href*="/in/"]'
LOAD_MORE_BUTTON = (
    'button:has-text("Load more"), '
    'button:has-text("Show more results"), '
    'button:has-text("Show more")'
)
MAX_IDLE_SCROLLS = 4
_FOLLOWER_COUNT_RE = re.compile(r"([\d,]+)\s+followers?", re.IGNORECASE)


def _parse_reported_total(text: str) -> int | None:
    match = _FOLLOWER_COUNT_RE.search(text or "")
    if not match:
        return None
    digits = match.group(1).replace(",", "")
    return int(digits) if digits.isdigit() else None


def _click_load_more(session) -> bool:
    btn = session.page.locator(LOAD_MORE_BUTTON)
    if btn.count() == 0:
        return False
    target = btn.first
    if not target.is_visible():
        return False
    target.scroll_into_view_if_needed()
    target.click()
    session.wait(1.5, 3)
    return True


def scan_followers_detailed(
    session,
    limit: int = 5000,
) -> tuple[list[str], int | None]:
    """Return ``(profile_urls, reported_total)`` from the followers page.

    Scrolls and clicks visible Load more / Show more buttons until the list
    stops growing (``MAX_IDLE_SCROLLS`` consecutive idle iterations) or
    *limit* is reached. The daemon must not be using the same account while
    this runs.
    """
    session.ensure_browser()
    goto_page(
        session,
        action=lambda: session.page.goto(FOLLOWERS_URL, wait_until="domcontentloaded"),
        expected_url_pattern="followers",
        error_message="Failed to navigate to the followers page",
    )
    session.wait(2, 4)

    reported_total = _parse_reported_total(
        session.page.locator("main").first.inner_text()
        if session.page.locator("main").count() > 0
        else ""
    )

    links = session.page.locator(PROFILE_LINKS)
    if links.count() == 0:
        links = session.page.locator(ANY_PROFILE_LINKS)

    seen: list[str] = []
    known: set[str] = set()
    idle = 0

    while len(seen) < limit and idle < MAX_IDLE_SCROLLS:
        for href in links.evaluate_all("els => els.map(el => el.href)"):
            public_id = url_to_public_id(href)
            if not public_id:
                continue
            url = public_id_to_url(public_id)
            if url in known:
                continue
            known.add(url)
            seen.append(url)
            if len(seen) >= limit:
                break

        before = len(seen)
        clicked = _click_load_more(session)
        if not clicked:
            session.page.evaluate("window.scrollBy(0, 1200)")
            session.wait(1.5, 3)
        idle = idle + 1 if len(seen) == before else 0

    logger.info(
        "Followers scan: %d profile(s) (reported total: %s)",
        len(seen), reported_total if reported_total is not None else "unknown",
    )
    return seen, reported_total


def scan_followers(session, limit: int = 2000) -> list[str]:
    """Return unique profile URLs from the followers page."""
    urls, _total = scan_followers_detailed(session, limit=limit)
    return urls
