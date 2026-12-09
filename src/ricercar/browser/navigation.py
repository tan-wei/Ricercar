"""Navigation plumbing shared by every source."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import Literal

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response
from playwright.async_api import TimeoutError as PlaywrightTimeout
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from ricercar.log import get_logger
from ricercar.notify.progress import report_activity

NAVIGATION_TIMEOUT = 30_000
"""Milliseconds to wait for a page to become usable."""

CF_WAIT_TIMEOUT = 90_000
"""Milliseconds to wait for a Cloudflare challenge to clear before giving up."""

CF_POLL_INTERVAL = 1.0
"""Seconds between each poll while Cloudflare is still on screen."""

_CF_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-chl-",
    "checking your browser",
    "attention required",
    "正在进行安全验证",
    "verify you are human",
    "verifying you are human",
)
"""Fallback text markers for lightweight challenge pages lacking Cloudflare scripts."""

_CF_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "请稍候",
    "один момент",
)
"""Localized Cloudflare interstitial ``<title>`` substrings."""

_CF_STRUCTURAL_SELECTOR = (
    'input[name="cf-turnstile-response"], '
    '[id^="cf-chl-widget-"], '
    "#challenge-error-text, "
    "#challenge-running, "
    "#challenge-stage, "
    'script[src*="/cdn-cgi/challenge-platform/"], '
    'script[src*="challenges.cloudflare.com/turnstile"], '
    'iframe[src*="challenges.cloudflare.com"]'
)
"""DOM selectors present only on Cloudflare challenge interstitials (any language)."""

_TRACKER_SHELL_SELECTOR = "#page_container, #logged-in-username"
"""DOM selectors present on normal forum pages; guards fallback text checks."""

_NAVIGATING_ERROR_HINTS = (
    "execution context was destroyed",
    "cannot find context",
    "most likely because of a navigation",
    "navigation in progress",
)

_TRANSIENT_NAV_ERROR_HINTS = (
    "net::err_aborted",
    "net::err_connection_reset",
    "net::err_connection_closed",
    "net::err_connection_refused",
    "net::err_timed_out",
    "net::err_network_changed",
    "net::err_internet_disconnected",
    "net::err_name_not_resolved",
    "net::err_empty_response",
    "net::err_http2_protocol_error",
    "net::err_quic_protocol_error",
    "net::err_ssl_protocol_error",
    "net::err_proxy_connection_failed",
    "net::err_socket_not_connected",
    "net::err_tunnel_connection_failed",
)


_TRANSIENT_HTTP_STATUSES = frozenset(
    {429, 500, 502, 504, 520, 521, 522, 523, 524, 525, 526, 527, 530}
)
"""Server, rate-limit, or Cloudflare origin error codes that are transient."""


def _is_retryable_goto_error(exc: BaseException) -> bool:
    """Whether a ``page.goto`` failure is transient and worth retrying."""
    if isinstance(exc, PlaywrightTimeout) or type(exc).__name__ == "SiteUnderMaintenanceError":
        return True
    if isinstance(exc, PlaywrightError):
        message = str(exc).lower()
        return any(hint in message for hint in _TRANSIENT_NAV_ERROR_HINTS)
    return False


_CF_CHALLENGE_JS = """({ structural, shell, titleMarkers, textMarkers }) => {
    if (document.querySelector(shell)) return "clear";
    if (typeof window._cf_chl_opt !== "undefined") return "challenge";
    if (document.querySelector(structural)) return "challenge";
    const title = (document.title || "").trim().toLowerCase();
    if (titleMarkers.some((marker) => title.includes(marker))) return "challenge";
    if (document.readyState === "loading" || !document.body) return "navigating";
    const bodyText = (document.body.innerText || "").toLowerCase();
    if (bodyText.length < 4000 && textMarkers.some((marker) => bodyText.includes(marker))) {
        return "challenge";
    }
    return "clear";
}"""


@retry(
    retry=retry_if_exception(_is_retryable_goto_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=2, max=16),
    reraise=True,
)
async def goto(page: Page, url: str) -> Response | None:
    """Navigate to *url*, retrying transient timeouts, network blips, and 5xx origin errors."""
    report_activity("Opening tracker page")
    response = await page.goto(url, wait_until="domcontentloaded")
    status = getattr(response, "status", None)
    if isinstance(status, int) and status in _TRANSIENT_HTTP_STATUSES:
        from ricercar.sources.base import SiteUnderMaintenanceError  # noqa: PLC0415

        msg = f"HTTP {status} from {url} — server or origin gateway error"
        raise SiteUnderMaintenanceError(msg)
    return response


async def _challenge_probe(page: Page) -> Literal["challenge", "clear", "navigating"]:
    """Inspect *page* in the browser for a Cloudflare challenge interstitial.

    Checks language-independent DOM/script markers first (so localized interstitials
    such as Chinese ``请稍候…`` are detected reliably) and distinguishes transient
    mid-navigation errors from a settled page.
    """
    evaluate = getattr(page, "evaluate", None)
    if evaluate is None:
        return "clear"
    try:
        result = await evaluate(
            _CF_CHALLENGE_JS,
            {
                "structural": _CF_STRUCTURAL_SELECTOR,
                "shell": _TRACKER_SHELL_SELECTOR,
                "titleMarkers": list(_CF_TITLE_MARKERS),
                "textMarkers": list(_CF_CHALLENGE_MARKERS),
            },
        )
    except PlaywrightError as exc:
        message = str(exc).lower()
        if any(hint in message for hint in _NAVIGATING_ERROR_HINTS):
            return "navigating"
        get_logger().debug("Cloudflare probe failed: {}", exc)
        return "clear"
    except Exception as exc:
        get_logger().debug("Cloudflare probe error: {}", exc)
        return "clear"
    if result == "challenge":
        return "challenge"
    if result == "clear":
        return "clear"
    if result == "navigating":
        return "navigating"
    return "challenge" if bool(result) else "clear"


async def _is_challenge_page(page: Page) -> bool:
    """Quick check — does the current page look like a Cloudflare challenge?"""
    return await _challenge_probe(page) == "challenge"


async def wait_for_cloudflare(page: Page, *, timeout: float = CF_WAIT_TIMEOUT) -> bool:
    """Wait for a Cloudflare challenge interstitial to clear.

    When reusing an attached browser that holds a valid ``cf_clearance`` cookie,
    Cloudflare still runs a quick check (1–5 s) before letting the request through.
    This function polls the page until the challenge markers are gone or *timeout*
    elapses, and returns whether Cloudflare cleared.

    Safe to call on any page — if no challenge is detected, returns ``True``
    immediately.
    """
    log = get_logger()
    deadline = time.monotonic() + timeout / 1000.0
    waiting = False

    while time.monotonic() < deadline:
        state = await _challenge_probe(page)
        if state == "clear":
            if waiting:
                wait_for_load = getattr(page, "wait_for_load_state", None)
                if callable(wait_for_load):
                    with suppress(PlaywrightError):
                        await wait_for_load("domcontentloaded", timeout=5_000)
                if await _challenge_probe(page) != "clear":
                    await asyncio.sleep(CF_POLL_INTERVAL)
                    continue
                log.info("Cloudflare verification cleared")
                report_activity("Cloudflare verification cleared")
            return True
        if state == "challenge":
            remaining = int(deadline - time.monotonic())
            if not waiting:
                waiting = True
                log.info("Waiting for Cloudflare to clear ({}s left)…", remaining)
                report_activity(
                    "Waiting for Cloudflare verification",
                    wait_seconds=max(deadline - time.monotonic(), 0),
                )
            elif remaining > 0 and remaining % 5 == 0:
                log.info("Waiting for Cloudflare to clear ({}s left)…", remaining)
        await asyncio.sleep(CF_POLL_INTERVAL)

    report_activity(
        "Cloudflare verification required",
        issue="Cloudflare challenge did not clear; complete verification in the attached browser.",
    )
    return False


__all__ = [
    "NAVIGATION_TIMEOUT",
    "CF_WAIT_TIMEOUT",
    "goto",
    "wait_for_cloudflare",
]
