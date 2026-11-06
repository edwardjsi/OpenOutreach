# linkedin/actions/catchup.py
"""Scrape and send LinkedIn Catch Up messages.

The Catch Up page (`/mynetwork/catch-up/`) presents one card per event
(birthday, work anniversary, new position). Each card has a ``Message``
button that opens an overlay with LinkedIn's pre-filled text. The daemon
reads that text, classifies the event, and sends it back through the same
overlay so LinkedIn marks the event as handled.
"""
from __future__ import annotations

import logging
import re

from linkedin.browser.nav import goto_page

logger = logging.getLogger(__name__)

CATCHUP_URL = "https://www.linkedin.com/mynetwork/catch-up/"

MESSAGE_BUTTON = 'main button[aria-label^="Message"]'

_EVENT_RULES = (
    ("Happy Belated Birthday", ("belated",)),
    ("Happy Birthday", ("birthday",)),
    ("Work Anniversary", ("anniversary",)),
    (
        "Starting a New Position",
        ("new position", "new role", "started a new", "start a new"),
    ),
)

_NAME_IN_LABEL = re.compile(r"Message\s+(.+)", re.IGNORECASE)


def classify_event(text: str) -> str:
    """Map LinkedIn's pre-filled message to a follow-up sequence name."""
    lowered = (text or "").lower()
    for event_type, needles in _EVENT_RULES:
        if any(needle in lowered for needle in needles):
            return event_type
    return "Catch Up"


def _open_catchup_page(session) -> None:
    goto_page(
        session,
        action=lambda: session.page.goto(
            CATCHUP_URL, wait_until="domcontentloaded",
        ),
        expected_url_pattern="catch-up",
        error_message="Failed to navigate to the Catch Up page",
    )
    session.wait(2, 4)
    for _ in range(4):
        session.page.evaluate("window.scrollBy(0, 900)")
        session.wait(1, 2)


def _open_dialog(page):
    dialog = page.locator("dialog[open]")
    if dialog.count() > 0:
        return dialog.first
    form = page.locator("div.msg-form__contenteditable")
    if form.count() > 0:
        return form.first.locator("xpath=ancestor::div[contains(@class, 'msg-overlay')][1]")
    return dialog.first  # empty locator; caller checks count()


def _dialog_text(dialog) -> str:
    textarea = dialog.locator("textarea")
    if textarea.count() > 0:
        value = textarea.first.input_value().strip()
        if value:
            return value
    editable = dialog.locator("div.msg-form__contenteditable")
    if editable.count() > 0:
        return editable.first.inner_text().strip()
    return ""


def _dialog_profile(dialog) -> tuple[str, str]:
    link = dialog.locator("a.msg-overlay-bubble-header__profile-link")
    if link.count() == 0:
        link = dialog.locator('a[href*="/in/"]')
    if link.count() == 0:
        return "", ""
    name = link.first.inner_text().strip()
    href = link.first.get_attribute("href") or ""
    clean = href.split("?")[0]
    if clean and not clean.endswith("/"):
        clean += "/"
    return name, clean


def _close_dialog(page) -> None:
    for selector in (
        'button[aria-label="Dismiss"]',
        "button.msg-overlay-bubble-header__control--close-btn",
    ):
        button = page.locator(selector)
        if button.count() > 0:
            try:
                button.first.click()
            except Exception:
                pass
            return
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass


def scan_catchup_cards(session) -> list[dict]:
    """Return one dict per Catch Up card.

    Each dict has ``name``, ``profile_url``, ``draft_text``, and
    ``event_type``. Cards without a usable profile URL or pre-filled text
    are skipped.
    """
    session.ensure_browser()
    _open_catchup_page(session)
    page = session.page

    cards: list[dict] = []
    seen: set[str] = set()
    button_count = page.locator(MESSAGE_BUTTON).count()
    logger.info("Catch Up: found %d message button(s)", button_count)

    for index in range(button_count):
        try:
            button = page.locator(MESSAGE_BUTTON).nth(index)
            if not button.is_visible():
                continue
            button.scroll_into_view_if_needed()
            label = button.get_attribute("aria-label") or ""
            button.click()
            page.wait_for_timeout(800)

            dialog = _open_dialog(page)
            if dialog.count() == 0:
                logger.debug("Catch Up card %d: no dialog opened", index)
                continue

            text = _dialog_text(dialog)
            name, profile_url = _dialog_profile(dialog)
            if not name:
                match = _NAME_IN_LABEL.search(label)
                name = match.group(1).strip() if match else ""
            if not text or not profile_url or profile_url in seen:
                logger.debug(
                    "Catch Up card %d skipped (name=%r url=%r text=%r)",
                    index, name, profile_url, bool(text),
                )
                continue

            seen.add(profile_url)
            cards.append({
                "name": name or profile_url.rstrip("/").rsplit("/", 1)[-1],
                "profile_url": profile_url,
                "draft_text": text,
                "event_type": classify_event(text),
            })
        except Exception as exc:
            logger.warning("Catch Up card %d failed: %s", index, exc)
        finally:
            _close_dialog(page)
            session.wait(0.5, 1)

    logger.info("Catch Up: captured %d card(s)", len(cards))
    return cards


def send_catchup_message(session, name: str, message: str) -> bool:
    """Send *message* from the Catch Up card belonging to *name*.

    Returns True after the send button is clicked. Raises RuntimeError when
    the card, overlay, or send button cannot be found so the caller can
    count the attempt.
    """
    session.ensure_browser()
    _open_catchup_page(session)
    page = session.page

    buttons = page.locator(MESSAGE_BUTTON).all()
    visible = [
        button for button in buttons
        if button.is_visible()
        and (button.get_attribute("aria-label") or "").lower()
    ]

    # Full name first; fall back to individual name parts only if needed.
    target = next(
        (
            button for button in visible
            if name.lower() in (button.get_attribute("aria-label") or "").lower()
        ),
        None,
    )
    if target is None:
        parts = [part.lower() for part in name.split() if part]
        target = next(
            (
                button for button in visible
                if any(part in (button.get_attribute("aria-label") or "").lower() for part in parts)
            ),
            None,
        )
    if target is None:
        raise RuntimeError(f"Catch Up card not found for {name!r}")

    target.scroll_into_view_if_needed()
    target.click()
    page.wait_for_timeout(800)

    dialog = _open_dialog(page)
    if dialog.count() == 0:
        raise RuntimeError(f"Catch Up dialog did not open for {name!r}")

    textarea = dialog.locator("textarea")
    if textarea.count() > 0:
        textarea.first.fill(message)
    else:
        editable = dialog.locator("div.msg-form__contenteditable")
        if editable.count() == 0:
            raise RuntimeError(f"Catch Up message box not found for {name!r}")
        editable.first.click()
        page.keyboard.press("Control+A")
        page.keyboard.type(message)

    send = None
    for selector in ("button.msg-form__send-button", 'button:has-text("Send")'):
        candidate = dialog.locator(selector)
        if candidate.count() > 0:
            send = candidate.first
            break
    if send is None:
        raise RuntimeError(f"Catch Up send button not found for {name!r}")

    send.click()
    session.wait(2, 4)
    logger.info("Catch Up: sent message to %s", name)
    return True
