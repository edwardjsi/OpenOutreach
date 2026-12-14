# linkedin/actions/catchup.py
"""Scrape and send LinkedIn Catch Up messages.

The Catch Up page (`/mynetwork/catch-up/`) presents one card per event
(birthday, work anniversary, new position). Each card has a ``Message``
button whose ``aria-label`` carries both the person and the suggested text:

    Message Harish S: Wishing you a very happy birthday!

The scan reads every card from that label plus the card's profile link; it
never opens the compose dialog. The send path opens the dialog belonging to
a stored draft name, waits for LinkedIn's server-driven "Send message"
dialog to replace its loader with the compose box, overwrites the prefill
with the stored draft text, and clicks Send.
"""
from __future__ import annotations

import logging
import re
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from linkedin.browser.nav import goto_page

logger = logging.getLogger(__name__)

CATCHUP_URL = "https://www.linkedin.com/mynetwork/catch-up/"

MESSAGE_BUTTON = 'main button[aria-label^="Message"]'
CARD_PROFILE_LINK = 'a[href*="/in/"]'
COMPOSE_BOX = "textarea, div.msg-form__contenteditable"

# The "Send message" dialog renders a loader first; the compose box lands about
# a second later. Wait well past that before giving up on a card.
COMPOSE_TIMEOUT_MS = 20_000

# The card list is its own scroll container (``<main>``, ~670px tall on a
# 1080p display) and it is virtualised: cards render only when its scrollTop
# moves. Scrolling the window does nothing, so each round jumps every
# scrollable element to its bottom and waits for the next batch of cards.
_SCROLL_LIST_JS = """
() => {
  let moved = false;
  window.scrollTo(0, document.body.scrollHeight);
  for (const el of document.querySelectorAll('*')) {
    const style = getComputedStyle(el);
    if (!['auto', 'scroll'].includes(style.overflowY)) continue;
    if (el.scrollHeight - el.clientHeight <= 20) continue;
    if (el.scrollTop < el.scrollHeight - el.clientHeight) {
      el.scrollTop = el.scrollHeight;
      moved = true;
    }
  }
  return moved;
}
"""
SCROLL_WAIT_MS = 1200
SCROLL_SETTLE_ROUNDS = 3
SCAN_MAX_SCROLL_ROUNDS = 40

_EVENT_RULES = (
    ("Happy Belated Birthday", ("belated",)),
    ("Happy Birthday", ("birthday",)),
    ("Work Anniversary", ("anniversary",)),
    (
        "Starting a New Position",
        ("new position", "new role", "started a new", "start a new", "promotion"),
    ),
)

_NAME_IN_LABEL = re.compile(r"^Message\s+(.+?):\s*(.*)$", re.IGNORECASE | re.DOTALL)


def classify_event(text: str) -> str:
    """Map LinkedIn's suggested message to a follow-up sequence name."""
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
    try:
        session.page.locator(MESSAGE_BUTTON).first.wait_for(
            state="visible", timeout=5000,
        )
    except PlaywrightTimeoutError:
        logger.warning("Catch Up: no Message button rendered")


def _scroll_list(page) -> bool:
    """Jump every scrollable element (the catch-up ``<main>``) to its bottom."""
    return bool(page.evaluate(_SCROLL_LIST_JS))


def _load_all_cards(page, max_rounds: int = SCAN_MAX_SCROLL_ROUNDS) -> int:
    """Scroll the lazy list until no new cards render; return the card count."""
    previous = -1
    settled = 0
    for _ in range(max_rounds):
        _scroll_list(page)
        page.wait_for_timeout(SCROLL_WAIT_MS)
        count = page.locator(MESSAGE_BUTTON).count()
        if count == previous:
            settled += 1
            if settled >= SCROLL_SETTLE_ROUNDS:
                return count
        else:
            settled = 0
        previous = count
    return page.locator(MESSAGE_BUTTON).count()


def _match_button(page, lowered_name: str):
    """Return the visible Message button whose label contains *lowered_name*."""
    return next(
        (
            button for button in page.locator(MESSAGE_BUTTON).all()
            if button.is_visible()
            and lowered_name in (button.get_attribute("aria-label") or "").lower()
        ),
        None,
    )


def _find_card(page, name: str, max_rounds: int = SCAN_MAX_SCROLL_ROUNDS):
    """Scroll the lazy list until the card for *name* is rendered."""
    lowered = name.lower()
    previous = -1
    stagnant = 0
    for _ in range(max_rounds):
        target = _match_button(page, lowered)
        if target is not None:
            return target
        count = page.locator(MESSAGE_BUTTON).count()
        if count == previous:
            stagnant += 1
            if stagnant >= SCROLL_SETTLE_ROUNDS:
                return None
        else:
            stagnant = 0
        previous = count
        _scroll_list(page)
        page.wait_for_timeout(SCROLL_WAIT_MS)
    return _match_button(page, lowered)


def _open_dialog(page):
    """Return the open Catch Up dialog, preferring one with a compose box."""
    dialogs = page.locator("dialog[open]")
    for index in range(dialogs.count()):
        dialog = dialogs.nth(index)
        if dialog.locator(COMPOSE_BOX).count() > 0:
            return dialog
    if dialogs.count() > 0:
        return dialogs.first
    # No fallback to the legacy messaging overlay: its compose form stays in
    # the DOM while closed, so matching it here made the send path click a
    # hidden element. The Catch Up compose UI is always a <dialog>.
    return dialogs  # empty locator; caller checks count()


def _wait_for_dialog(page, timeout_ms: int = COMPOSE_TIMEOUT_MS):
    """Poll until the opened dialog has rendered a visible compose box."""
    deadline = time.monotonic() + timeout_ms / 1000
    dialog = _open_dialog(page)
    while time.monotonic() < deadline:
        if dialog.count() > 0:
            box = dialog.locator(COMPOSE_BOX)
            if box.count() > 0 and any(
                box.nth(index).is_visible() for index in range(box.count())
            ):
                return dialog
        page.wait_for_timeout(250)
        dialog = _open_dialog(page)
    return dialog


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


def _clean_profile_url(href: str) -> str:
    """Normalise a card profile href to ``https://.../in/<id>/``."""
    clean = (href or "").split("?")[0]
    if clean and not clean.endswith("/"):
        clean += "/"
    return clean


def _card_for(button):
    """Return the Catch Up card that contains *button*."""
    card = button.locator("xpath=ancestor::*[@role='listitem'][1]")
    if card.count() == 0:
        card = button.locator("xpath=ancestor::li[1]")
    return card


def _card_profile_url(button) -> str:
    card = _card_for(button)
    if card.count() == 0:
        return ""
    link = card.locator(CARD_PROFILE_LINK)
    if link.count() == 0:
        return ""
    return _clean_profile_url(link.first.get_attribute("href") or "")


def parse_message_label(label: str) -> tuple[str, str]:
    """Split ``Message <name>: <suggested text>`` into (name, text)."""
    match = _NAME_IN_LABEL.match((label or "").strip())
    if not match:
        return "", ""
    return match.group(1).strip(), match.group(2).strip()


def _read_draft_from_dialog(page, button) -> str:
    """Fallback: open the card's dialog and read LinkedIn's pre-filled text."""
    button.scroll_into_view_if_needed()
    button.click()
    dialog = _wait_for_dialog(page)
    text = _dialog_text(dialog) if dialog.count() > 0 else ""
    _close_dialog(page)
    return text


def scan_catchup_cards(session) -> list[dict]:
    """Return one dict per Catch Up card.

    Each dict has ``name``, ``profile_url``, ``draft_text``, and
    ``event_type``. Cards without a profile link or suggested text are
    skipped.
    """
    session.ensure_browser()
    _open_catchup_page(session)
    page = session.page

    cards: list[dict] = []
    seen: set[tuple[str, str]] = set()
    button_count = _load_all_cards(page)
    logger.info("Catch Up: found %d message button(s)", button_count)

    for index in range(button_count):
        try:
            button = page.locator(MESSAGE_BUTTON).nth(index)
            if not button.is_visible():
                continue

            label = button.get_attribute("aria-label") or ""
            name, draft_text = parse_message_label(label)
            profile_url = _card_profile_url(button)
            if not profile_url:
                logger.debug("Catch Up card %d skipped: no profile link", index)
                continue
            if not draft_text:
                draft_text = _read_draft_from_dialog(page, button)
            if not draft_text:
                logger.debug(
                    "Catch Up card %d skipped: no suggested text (label=%r)",
                    index, label,
                )
                continue

            event_type = classify_event(draft_text)
            card_key = (profile_url, event_type)
            if card_key in seen:
                continue

            seen.add(card_key)
            cards.append({
                "name": name or profile_url.rstrip("/").rsplit("/", 1)[-1],
                "profile_url": profile_url,
                "draft_text": draft_text,
                "event_type": event_type,
            })
        except Exception as exc:
            logger.warning("Catch Up card %d failed: %s", index, exc)

    logger.info("Catch Up: captured %d card(s)", len(cards))
    return cards


def send_catchup_message(session, name: str, message: str) -> bool:
    """Send *message* from the Catch Up card belonging to *name*.

    Returns True after the send button is clicked. Raises RuntimeError when
    the card, dialog, message box, or send button cannot be found so the
    caller can count the attempt.
    """
    session.ensure_browser()
    _open_catchup_page(session)
    page = session.page

    target = _find_card(page, name)
    if target is None:
        raise RuntimeError(f"Catch Up card not found for {name!r}")

    target.scroll_into_view_if_needed()
    target.click()
    dialog = _wait_for_dialog(page)
    if dialog.count() == 0:
        raise RuntimeError(f"Catch Up dialog did not open for {name!r}")

    textarea = dialog.locator("textarea")
    if textarea.count() > 0 and textarea.first.is_visible():
        textarea.first.fill(message)
    else:
        editable = dialog.locator("div.msg-form__contenteditable")
        if editable.count() == 0 or not editable.first.is_visible():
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