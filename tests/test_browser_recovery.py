# tests/test_browser_recovery.py
"""Browser crash detection and relaunch behaviour."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from playwright.sync_api import Error as PlaywrightError

from linkedin.api.client import PlaywrightLinkedinAPI
from linkedin.browser.session import AccountSession, is_page_crash_error


class _Profile:
    linkedin_username = "test@example.com"
    user = object()


class _Page:
    def __init__(self, *, closed=False):
        self._closed = closed
        self.crash_handler = None

    def is_closed(self):
        return self._closed

    def on(self, event, handler):
        if event == "crash":
            self.crash_handler = handler


class _Browser:
    def __init__(self, connected=True):
        self.connected = connected

    def is_connected(self):
        return self.connected

    def close(self):
        self.connected = False


class _Resource:
    def __init__(self, name, calls, *, fail=False):
        self.name = name
        self.calls = calls
        self.fail = fail

    def close(self):
        self.calls.append(self.name)
        if self.fail:
            raise RuntimeError(f"{self.name} close failed")


class _Playwright:
    def __init__(self, calls, *, fail=False):
        self.calls = calls
        self.fail = fail

    def stop(self):
        self.calls.append("playwright")
        if self.fail:
            raise RuntimeError("playwright stop failed")


def _session(page=None, browser=None, context=None, playwright=None):
    session = AccountSession(_Profile())
    session.page = page
    session.browser = browser
    session.context = context
    session.playwright = playwright
    return session


class TestEnsureBrowser:
    def test_launches_when_no_browser(self):
        session = _session()
        with patch("linkedin.browser.login.start_browser_session") as start:
            session.ensure_browser()
        start.assert_called_once_with(session=session)

    def test_keeps_live_browser(self, monkeypatch):
        session = _session(page=_Page(), browser=_Browser())
        monkeypatch.setattr(session, "_maybe_refresh_cookies", lambda: None)
        with patch("linkedin.browser.login.start_browser_session") as start:
            session.ensure_browser()
        start.assert_not_called()

    def test_relaunches_after_page_crash(self):
        page = _Page()
        browser = _Browser()
        context = MagicMock()
        playwright = MagicMock()
        session = _session(page=page, browser=browser, context=context, playwright=playwright)

        session.mark_page_crashed(page)

        with patch("linkedin.browser.login.start_browser_session") as start:
            session.ensure_browser()

        start.assert_called_once_with(session=session)
        context.close.assert_called_once()
        playwright.stop.assert_called_once()
        assert session.page is None
        assert not session._page_crashed

    def test_relaunches_when_browser_disconnected(self):
        session = _session(
            page=_Page(),
            browser=_Browser(connected=False),
            context=MagicMock(),
            playwright=MagicMock(),
        )
        with patch("linkedin.browser.login.start_browser_session") as start:
            session.ensure_browser()
        start.assert_called_once_with(session=session)

    def test_relaunches_when_page_closed(self):
        session = _session(
            page=_Page(closed=True),
            browser=_Browser(),
            context=MagicMock(),
            playwright=MagicMock(),
        )
        with patch("linkedin.browser.login.start_browser_session") as start:
            session.ensure_browser()
        start.assert_called_once_with(session=session)

    def test_ignores_crash_event_from_replaced_page(self):
        session = _session(page=_Page(), browser=_Browser())
        session.mark_page_crashed(_Page())
        assert not session._page_crashed


class TestClose:
    def test_closes_browser_and_playwright_when_context_close_fails(self):
        calls = []
        session = _session(
            page=_Page(),
            browser=_Resource("browser", calls),
            context=_Resource("context", calls, fail=True),
            playwright=_Playwright(calls),
        )

        session.close()

        assert calls == ["context", "browser", "playwright"]
        assert session.page is None
        assert session.context is None
        assert session.browser is None
        assert session.playwright is None

    def test_close_resets_crash_flag(self):
        session = _session(
            page=_Page(),
            browser=_Browser(),
            context=MagicMock(),
            playwright=MagicMock(),
        )
        session.mark_page_crashed()
        session.close()
        assert not session._page_crashed


class TestCrashClassification:
    def test_detects_target_crashed(self):
        assert is_page_crash_error(PlaywrightError("Page.evaluate: Target crashed"))

    def test_detects_page_crashed(self):
        assert is_page_crash_error(PlaywrightError("Page.goto: Page crashed"))

    def test_ignores_other_errors(self):
        assert not is_page_crash_error(PlaywrightError("Timeout 30000ms exceeded"))


class _EvaluatingPage(_Page):
    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)
        self.calls = 0

    def evaluate(self, _script, arg):
        self.calls += 1
        outcome = self.responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeContext:
    def cookies(self):
        return [{"name": "JSESSIONID", "value": '"ajax:123"'}]


class _RecoveringSession:
    def __init__(self, page, fresh_page):
        self.page = page
        self.context = _FakeContext()
        self.fresh_page = fresh_page
        self.crashed = False
        self.ensure_calls = 0

    def mark_page_crashed(self, page=None):
        self.crashed = True

    def ensure_browser(self):
        self.ensure_calls += 1
        self.page = self.fresh_page


def test_fetch_relaunches_and_retries_after_crash():
    old_page = _EvaluatingPage([PlaywrightError("Page.evaluate: Target crashed")])
    new_page = _EvaluatingPage([{"status": 200, "ok": True, "body": '{"hello": 1}'}])
    session = _RecoveringSession(old_page, new_page)

    api = PlaywrightLinkedinAPI(session=session)
    res = api.get("https://www.linkedin.com/voyager/api/x")

    assert res.status == 200
    assert res.json() == {"hello": 1}
    assert session.crashed
    assert session.ensure_calls == 1
    assert old_page.calls == 1
    assert new_page.calls == 1
    assert api.page is new_page


def test_fetch_reraises_non_crash_error():
    page = _EvaluatingPage([PlaywrightError("Timeout 30000ms exceeded")])
    session = _RecoveringSession(page, _EvaluatingPage([]))
    api = PlaywrightLinkedinAPI(session=session)

    with pytest.raises(PlaywrightError):
        api.get("https://www.linkedin.com/voyager/api/x")

    assert not session.crashed
    assert session.ensure_calls == 0


def test_fetch_propagates_failed_recovery():
    old_page = _EvaluatingPage([PlaywrightError("Page.evaluate: Target crashed")])
    new_page = _EvaluatingPage([PlaywrightError("Page.goto: Page crashed")])
    session = _RecoveringSession(old_page, new_page)
    api = PlaywrightLinkedinAPI(session=session)

    with pytest.raises(PlaywrightError):
        api.get("https://www.linkedin.com/voyager/api/x")

    assert session.ensure_calls == 1


def test_send_message_crash_propagates():
    from linkedin.actions import message as message_module

    session = MagicMock()
    profile = {"public_identifier": "alice", "urn": "urn:li:fsd_profile:X"}
    with patch(
        "linkedin.actions.message.goto_page",
        side_effect=PlaywrightError("Page.goto: Page crashed"),
    ):
        with pytest.raises(PlaywrightError):
            message_module._send_message(session, profile, "hello")

    session.mark_page_crashed.assert_called_once()


def test_start_browser_session_registers_crash_listener(monkeypatch):
    from linkedin.browser import login

    page = MagicMock()
    monkeypatch.setattr(
        login,
        "launch_browser",
        lambda storage_state=None: (page, MagicMock(), MagicMock(), MagicMock()),
    )
    monkeypatch.setattr(login, "goto_page", lambda *args, **kwargs: None)
    monkeypatch.setattr(login, "dismiss_comply_gate", lambda *args, **kwargs: False)

    class _LinkedInProfile:
        linkedin_username = "test@example.com"
        cookie_data = {"cookies": []}

        def refresh_from_db(self, fields=None):
            pass

    session = AccountSession(_Profile())
    session.linkedin_profile = _LinkedInProfile()
    login.start_browser_session(session)

    page.on.assert_called_once_with("crash", session.mark_page_crashed)


def test_start_browser_session_raises_login_failed_error_for_invalid_saved_session(monkeypatch):
    from linkedin.browser import login
    from linkedin.exceptions import LoginFailedError

    class _LinkedInProfile:
        linkedin_username = "test@example.com"
        cookie_data = {"cookies": []}

        def refresh_from_db(self, fields=None):
            pass

    session = AccountSession(_Profile())
    session.linkedin_profile = _LinkedInProfile()
    session.close = MagicMock()
    monkeypatch.setattr(
        login, "launch_browser",
        lambda storage_state=None: (MagicMock(), MagicMock(), MagicMock(), MagicMock()),
    )
    monkeypatch.setattr(
        login, "goto_page",
        MagicMock(side_effect=RuntimeError(
            "Saved session invalid → expected '/feed' | got 'https://www.linkedin.com/login/'",
        )),
    )

    with pytest.raises(LoginFailedError, match="Saved session invalid"):
        login.start_browser_session(session)

    session.close.assert_called_once()


def test_start_browser_session_raises_login_failed_error_for_failed_login(monkeypatch):
    from linkedin.browser import login
    from linkedin.exceptions import LoginFailedError

    class _LinkedInProfile:
        linkedin_username = "test@example.com"
        cookie_data = None

        def refresh_from_db(self, fields=None):
            pass

    session = AccountSession(_Profile())
    session.linkedin_profile = _LinkedInProfile()
    session.close = MagicMock()
    monkeypatch.setattr(
        login, "launch_browser",
        lambda storage_state=None: (MagicMock(), MagicMock(), MagicMock(), MagicMock()),
    )
    monkeypatch.setattr(
        login, "playwright_login",
        MagicMock(side_effect=RuntimeError("Login failed – no redirect to feed")),
    )

    with pytest.raises(LoginFailedError, match="Login failed"):
        login.start_browser_session(session)

    session.close.assert_called_once()
