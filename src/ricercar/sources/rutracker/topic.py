"""Topic pages: availability, and capturing the ``.torrent`` download.

``page.expect_download()`` means no filesystem watcher is needed — the download
event itself tells us when the file is complete.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from playwright.async_api import Download, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from ricercar.browser.navigation import goto, wait_for_cloudflare
from ricercar.log import get_logger
from ricercar.models import TopicInfo
from ricercar.sources.base import (
    SelectorsBrokenError,
    SessionExpiredError,
    SiteUnderMaintenanceError,
    TorrentUnavailableError,
)
from ricercar.sources.rutracker.diagnose import (
    TOPIC_UNAVAILABLE_MARKERS,
    diagnose_topic,
    is_cloudflare_challenge,
    is_maintenance_page,
)
from ricercar.sources.rutracker.selectors import DEFAULT_SELECTORS, Selectors

DOWNLOAD_TIMEOUT = 60_000
"""Milliseconds to wait for the download event after clicking the link."""


def parse_topic(html: str, url: str, selectors: Selectors = DEFAULT_SELECTORS) -> TopicInfo:
    """Read a topic page: its title, and whether the torrent can be downloaded."""
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(strip=True) if soup.title else ""
    return TopicInfo(
        url=url,
        title=title,
        downloadable=soup.select_one(selectors.download_link) is not None,
    )


async def open_topic(
    page: Page,
    url: str,
    *,
    selectors: Selectors = DEFAULT_SELECTORS,
) -> TopicInfo:
    """Navigate to a topic page and read its information.

    Raises:
        SiteUnderMaintenanceError: the tracker is unusable right now.
        SessionExpiredError: a challenge or the login form replaced the topic page.
        SelectorsBrokenError: the page is not a topic page at all, and no known
            session problem explains it (a layout the selectors no longer match).
    """
    await goto(page, url)
    await wait_for_cloudflare(page)
    html = await page.content()
    issues = diagnose_topic(html, selectors)
    if issues:
        if any("maintenance" in issue for issue in issues):
            raise SiteUnderMaintenanceError("; ".join(issues))
        if any("challenge" in issue.lower() or "login form" in issue.lower() for issue in issues):
            raise SessionExpiredError("; ".join(issues))
        raise SelectorsBrokenError(issues)
    return parse_topic(html, page.url, selectors)


def _raise_for_download_navigation(html: str, url: str, selectors: Selectors) -> None:
    """Classify the HTML page that replaced a torrent download and raise the right error."""
    soup = BeautifulSoup(html, "lxml")
    if is_cloudflare_challenge(html, soup):
        msg = (
            "the download link led to a Cloudflare challenge, not a .torrent — "
            "solve it in your browser, then retry"
        )
        raise SessionExpiredError(msg)
    if soup.select_one(selectors.login_username) is not None:
        msg = "the download link led to the login form, so the session is gone"
        raise SessionExpiredError(msg)
    marker = is_maintenance_page(html, soup, selectors)
    if marker is not None:
        msg = f"the download endpoint returned an error/maintenance page ({marker!r}) on {url}"
        raise SiteUnderMaintenanceError(msg)
    text = soup.get_text(" ", strip=True).lower()
    for unavailable in TOPIC_UNAVAILABLE_MARKERS:
        if unavailable in text:
            msg = f"the tracker refused the download ({unavailable!r}) on {url}"
            raise TorrentUnavailableError(msg)
    msg = f"Clicking download link navigated to {url} instead of starting a download"
    raise PlaywrightError(msg)


async def download(
    page: Page,
    out_dir: Path,
    *,
    fallback_name: str = "torrent",
    selectors: Selectors = DEFAULT_SELECTORS,
) -> Path:
    """Capture the ``.torrent`` of the topic page currently open.

    Races the browser's ``download`` event against an unexpected main-frame
    navigation (such as a Cloudflare 520/5xx error page, challenge interstitial, or
    expired session on ``dl.php``) so failures are detected immediately instead of
    waiting out the full :data:`DOWNLOAD_TIMEOUT`.

    Raises:
        TorrentUnavailableError: there is no download link on the page, or the tracker
            refused the download.
        SiteUnderMaintenanceError: ``dl.php`` returned a 5xx or maintenance page.
        SessionExpiredError: ``dl.php`` redirected to a Cloudflare challenge or login form.
        PlaywrightTimeout: neither a download nor a navigation happened in time.
    """
    link = page.locator(selectors.download_link).first
    if await link.count() == 0:
        msg = f"No download link on {page.url}"
        raise TorrentUnavailableError(msg)

    out_dir.mkdir(parents=True, exist_ok=True)
    loop = asyncio.get_running_loop()
    download_future: asyncio.Future[Download] = loop.create_future()
    nav_future: asyncio.Future[None] = loop.create_future()

    def on_download(dl: Download) -> None:
        if not download_future.done():
            download_future.set_result(dl)

    def on_domcontentloaded(_page: Page) -> None:
        if not nav_future.done():
            nav_future.set_result(None)

    page.on("download", on_download)
    page.on("domcontentloaded", on_domcontentloaded)
    try:
        # `no_wait_after=True`: a slow `dl.php` response must not fail under the shorter
        # `action_timeout`; DOWNLOAD_TIMEOUT governs the wait below instead.
        await link.click(no_wait_after=True)
        waiters: set[asyncio.Future[Any]] = {download_future, nav_future}
        await asyncio.wait(
            waiters,
            timeout=DOWNLOAD_TIMEOUT / 1000.0,
            return_when=asyncio.FIRST_COMPLETED,
        )

        if not download_future.done() and nav_future.done():
            # Keep the download listener attached while waiting out a possible
            # Cloudflare check on `dl.php`, in case clearing it triggers the download.
            await wait_for_cloudflare(page)
            if not download_future.done():
                _raise_for_download_navigation(await page.content(), page.url, selectors)

        if not download_future.done():
            msg = f"Download did not start within {DOWNLOAD_TIMEOUT}ms on {page.url}"
            raise PlaywrightTimeout(msg)

        dl = download_future.result()
    finally:
        page.remove_listener("download", on_download)
        page.remove_listener("domcontentloaded", on_domcontentloaded)

    failure = await dl.failure()
    if failure:
        msg = f"Browser download failed on {page.url}: {failure}"
        raise PlaywrightError(msg)

    dest = out_dir / (dl.suggested_filename or f"{fallback_name}.torrent")
    await dl.save_as(dest)
    size = dest.stat().st_size
    if size == 0:
        dest.unlink(missing_ok=True)
        msg = f"Downloaded torrent {dest.name} was empty on {page.url}"
        raise PlaywrightError(msg)
    get_logger().info("Downloaded {} ({} bytes)", dest.name, size)
    return dest


async def fetch_torrent(
    page: Page,
    url: str,
    out_dir: Path,
    *,
    selectors: Selectors = DEFAULT_SELECTORS,
) -> tuple[TopicInfo, Path]:
    """Open a topic and capture its ``.torrent``.

    Raises:
        TorrentUnavailableError: the torrent is not available for download.
        PlaywrightTimeout: the download never started.
    """
    info = await open_topic(page, url, selectors=selectors)
    if not info.downloadable:
        msg = f"Torrent is not available on {url}"
        raise TorrentUnavailableError(msg)

    path = await download(page, out_dir, selectors=selectors)
    return info, path


__all__ = [
    "DOWNLOAD_TIMEOUT",
    "download",
    "fetch_torrent",
    "open_topic",
    "parse_topic",
]
