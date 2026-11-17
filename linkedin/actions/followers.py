"""Scrape the authenticated user's LinkedIn followers list."""
from __future__ import annotations

import logging

from linkedin.browser.nav import goto_page
from linkedin.url_utils import public_id_to_url, url_to_public_id

logger = logging.getLogger(__name__)

FOLLOWERS_URL = "https://www.linkedin.com/mynetwork/network-manager/people-follow/followers/"
PROFILE_LINKS = 'main a[href*="/in/"]'
ANY_PROFILE_LINKS = 'a[href*="/in/"]'
MAX_IDLE_SCROLLS = 4


def scan_followers(session, limit: int = 2000) -> list[str]:
    """Return unique profile URLs from the followers page.

    Scrolls until the list stops growing (``MAX_IDLE_SCROLLS`` consecutive
    scrolls with no new profiles) or *limit* is reached. The daemon must not
    be using the same account while this runs.
    """
    session.ensure_browser()
    goto_page(
        session,
        action=lambda: session.page.goto(FOLLOWERS_URL, wait_until="domcontentloaded"),
        expected_url_pattern="followers",
        error_message="Failed to navigate to the followers page",
    )
    session.wait(2, 4)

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
        session.page.evaluate("window.scrollBy(0, 1200)")
        session.wait(1.5, 3)
        idle = idle + 1 if len(seen) == before else 0

    logger.info("Followers scan: %d profile(s)", len(seen))
    return seen
