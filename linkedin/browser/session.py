# linkedin/browser/session.py
from __future__ import annotations

import logging
import random
import time
from functools import cached_property

from linkedin.conf import MIN_DELAY, MAX_DELAY

logger = logging.getLogger(__name__)

# The main LinkedIn auth cookie
_AUTH_COOKIE_NAME = "li_at"


def is_page_crash_error(exc: BaseException) -> bool:
    """True when a Playwright error reports a dead page/renderer process."""
    return "crashed" in str(exc).lower()


def random_sleep(min_val, max_val):
    delay = random.uniform(min_val, max_val)
    logger.debug(f"Pause: {delay:.2f}s")
    time.sleep(delay)


class AccountSession:
    def __init__(self, linkedin_profile):
        self.linkedin_profile = linkedin_profile
        self.django_user = linkedin_profile.user

        # Active campaign — set by the daemon before each lane execution
        self.campaign = None

        # Playwright objects – created on first access or after crash
        self.page = None
        self.context = None
        self.browser = None
        self.playwright = None
        self._page_crashed = False

    @cached_property
    def campaigns(self):
        """All campaigns this user belongs to (cached)."""
        from linkedin.models import Campaign
        return list(Campaign.objects.filter(users=self.django_user))

    def mark_page_crashed(self, page=None):
        """Flag the page as dead so ``ensure_browser()`` relaunches Chromium.

        Playwright passes the crashing page to ``crash`` listeners; ignore
        events from a page that was already replaced by a relaunch.
        """
        if page is not None and page is not self.page:
            return
        if not self._page_crashed:
            logger.warning("Browser page crashed — relaunching on next use (%s)", self)
        self._page_crashed = True

    def _browser_alive(self) -> bool:
        if not self.page or not self.browser:
            return False
        if self._page_crashed or self.page.is_closed():
            return False
        try:
            return self.browser.is_connected()
        except Exception:
            return False

    def ensure_browser(self):
        """Launch or recover browser + login if needed. Call before using .page"""
        from linkedin.browser.login import start_browser_session

        if not self._browser_alive():
            if self.page or self.browser:
                logger.warning("Browser unavailable — relaunching for %s", self)
                self.close()
            else:
                logger.debug("Launching/recovering browser for %s", self)
            start_browser_session(session=self)
        else:
            self._maybe_refresh_cookies()

    @cached_property
    def self_profile(self) -> dict:
        """Authenticated user's profile dict, fetched once per session.

        The dict isn't persisted to DB (we dropped ``Lead.profile_data``),
        so the first access per session triggers a Voyager call; the
        ``cached_property`` keeps it warm for the rest of the session.
        """
        from linkedin.setup.self_profile import discover_self_profile

        self.ensure_browser()
        return discover_self_profile(self)

    def wait(self, min_delay=MIN_DELAY, max_delay=MAX_DELAY):
        random_sleep(min_delay, max_delay)
        self.page.wait_for_load_state("domcontentloaded")

    def reauthenticate(self):
        """Force a fresh login: close browser, clear saved cookies, re-launch."""
        from linkedin.browser.login import start_browser_session

        logger.warning("Re-authenticating %s — clearing saved session", self)
        self.close()
        self.linkedin_profile.cookie_data = None
        self.linkedin_profile.save(update_fields=["cookie_data"])
        start_browser_session(session=self)

    def _maybe_refresh_cookies(self):
        """Re-login if the li_at auth cookie in the saved DB state is expired."""
        from linkedin.browser.login import start_browser_session

        self.linkedin_profile.refresh_from_db(fields=["cookie_data"])
        cookie_data = self.linkedin_profile.cookie_data
        if not cookie_data:
            return
        for cookie in cookie_data.get("cookies", []):
            if cookie.get("name") == _AUTH_COOKIE_NAME:
                expires = cookie.get("expires", -1)
                if expires > 0 and expires < time.time():
                    logger.warning("Auth cookie expired for %s — re-authenticating", self)
                    self.close()
                    start_browser_session(session=self)
                return

    def close(self):
        resources = (
            ("context", self.context, "close"),
            ("browser", self.browser, "close"),
            ("playwright", self.playwright, "stop"),
        )
        had_browser = any(res is not None for _, res, _ in resources)
        clean = True
        for name, resource, method in resources:
            if resource is None:
                continue
            try:
                getattr(resource, method)()
            except Exception as e:
                clean = False
                logger.debug("Error closing %s: %s", name, e)
        if had_browser and clean:
            logger.info("Browser closed gracefully (%s)", self)
        self.page = self.context = self.browser = self.playwright = None
        self._page_crashed = False

        logger.info("Account session closed → %s", self)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def __repr__(self) -> str:
        return self.linkedin_profile.linkedin_username
