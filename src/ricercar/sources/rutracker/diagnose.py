"""What the site looks like when it is not what we expected.

A page can fail in ways a stack trace cannot explain: Cloudflare decides this client
is a robot, the session quietly expired, or the layout changed and no row matches
``a[data-topic_id]`` any more. These functions read the HTML and say so in words,
which is what gets saved next to the page when a failure is captured (see
:mod:`ricercar.diagnostics`).

Pure functions: HTML in, problems out — no browser, no I/O, so a saved fixture is
enough to check what a diagnosis would have said.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from bs4 import BeautifulSoup

from ricercar.sources.rutracker.selectors import DEFAULT_SELECTORS, Selectors

CHALLENGE_MARKERS = (
    "just a moment",
    "cf-chl-",
    "checking your browser",
    "attention required",
    "正在进行安全验证",
    "verify you are human",
    "verifying you are human",
)
"""Fallback text markers for Cloudflare interstitials lacking full scripts."""

CHALLENGE_HTML_MARKERS = (
    "/cdn-cgi/challenge-platform/",
    "challenges.cloudflare.com/turnstile",
    "_cf_chl_opt",
    "cf-chl-",
    "cf-turnstile-response",
    "challenge-error-text",
)
"""Language-independent structural markers that only appear on Cloudflare challenges."""

CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "请稍候",
    "один момент",
)
"""Localized Cloudflare interstitial ``<title>`` markers."""

MAINTENANCE_MARKERS = (
    "under maintenance",
    "temporarily unavailable",
    "the site is currently unavailable",
    "site is under maintenance",
    "форум временно отключен",
    "профилактические работы",
    "сайт временно недоступен",
    "технические работы",
    "500 internal server error",
    "internal server error",
    "502 bad gateway",
    "503 service",
    "503 service unavailable",
    "service temporarily unavailable",
    "504 gateway",
    "429 too many requests",
    "общая ошибка",
    "critical error",
    "520: web server",
    "521: web server",
    "522: connection timed out",
    "523: origin is unreachable",
    "524: a timeout occurred",
    "525: ssl handshake failed",
    "526: invalid ssl",
    "527:",
    "530:",
    "error 520",
    "error 521",
    "error 522",
    "error 523",
    "error 524",
    "error 525",
    "error 526",
    "error 1015",
    "you are being rate limited",
    "too many requests",
    "ssl handshake failed",
    "web server is returning an unknown error",
    "web server is down",
    "origin is unreachable",
    "bad gateway",
    "gateway time-out",
    "gateway timeout",
)
"""Text suggesting the tracker is undergoing maintenance or returning a 5xx gateway error."""

TOPIC_UNAVAILABLE_MARKERS = (
    "тема не найдена",
    "запрошенной темы не существует",
    "торрент не зарегистрирован",
    "раздел не найден",
    "форум не найден",
    "вы не можете скачивать",
    "превысили суточный лимит",
)
"""Tracker messages indicating a topic or torrent cannot be downloaded right now."""

_TRACKER_SHELL_SELECTOR = "#page_container, #logged-in-username"
"""Selectors present on normal rutracker forum pages."""


def is_cloudflare_challenge(html: str, soup: BeautifulSoup | None = None) -> bool:
    """Whether *html* is a Cloudflare challenge interstitial rather than the tracker.

    Prefers structural markers so localized challenges (e.g. Chinese ``请稍候…``) are
    caught while normal forum pages whose posts happen to mention ``"Just a Moment"``
    are never misclassified.
    """
    parsed = soup if soup is not None else BeautifulSoup(html, "lxml")

    # Real forum pages carry the site shell — user content or referrer parameters on a
    # loaded forum page must never be misclassified as a Cloudflare interstitial.
    if parsed.select_one(_TRACKER_SHELL_SELECTOR) is not None:
        return False

    lowered = html.lower()
    if any(marker in lowered for marker in CHALLENGE_HTML_MARKERS):
        return True

    if parsed.select_one(
        'input[name="cf-turnstile-response"], [id^="cf-chl-widget-"], '
        "#challenge-error-text, #challenge-running, #challenge-stage"
    ):
        return True

    title = parsed.title.get_text(" ", strip=True).lower() if parsed.title else ""
    if any(marker in title for marker in CHALLENGE_TITLE_MARKERS):
        return True

    text = parsed.get_text(" ", strip=True).lower()
    return any(marker in text for marker in CHALLENGE_MARKERS)


def is_maintenance_page(
    html: str,
    soup: BeautifulSoup | None = None,
    selectors: Selectors = DEFAULT_SELECTORS,
) -> str | None:
    """Return the matched maintenance marker if *html* is a maintenance page."""
    parsed = soup if soup is not None else BeautifulSoup(html, "lxml")
    # A full forum page with real results or a torrent download link is live, even if
    # a post body happens to mention a maintenance phrase.
    if parsed.select_one(_TRACKER_SHELL_SELECTOR) is not None and (
        parsed.select_one(selectors.download_link) is not None
        or re.search(selectors.results_count, parsed.get_text(" ", strip=True)) is not None
    ):
        return None

    text = parsed.get_text(" ", strip=True).lower()
    for marker in MAINTENANCE_MARKERS:
        if marker in text:
            return marker
    return None


def diagnose_results(html: str, selectors: Selectors = DEFAULT_SELECTORS) -> tuple[str, ...]:
    """Problems that stop a search-results page from being usable."""
    soup = BeautifulSoup(html, "lxml")
    issues = list(_page_level(soup, html, selectors))

    header = re.search(selectors.results_count, soup.get_text(" ", strip=True))
    if header is None:
        if not issues:
            issues.append(
                f"the results header matching {selectors.results_count!r} is missing — "
                f"the search did not return a results page"
            )
        return tuple(issues)

    announced = int(header.group(1))
    rows = len(soup.select(selectors.result_link))
    if announced and not rows:
        issues.append(
            f"the header announces {announced} result(s) but no row matches "
            f"{selectors.result_link!r}"
        )
    return tuple(issues)


def diagnose_topic(html: str, selectors: Selectors = DEFAULT_SELECTORS) -> tuple[str, ...]:
    """Problems that stop a topic page from being usable."""
    soup = BeautifulSoup(html, "lxml")
    issues = list(_page_level(soup, html, selectors))

    if soup.select_one(selectors.download_link) is not None:
        return tuple(issues)

    # rutracker withholds the download link for closed topics, so a topic page
    # without one is normal — unless it is not a topic page at all.
    if _looks_like_topic(html):
        return tuple(issues)

    issues.append(
        f"the page is not a topic page: no {selectors.download_link!r} and no topic markers"
    )
    return tuple(issues)


def diagnose(html: str, selectors: Selectors = DEFAULT_SELECTORS) -> tuple[str, ...]:
    """Problems with *html*, whichever kind of page it was meant to be."""
    if re.search(selectors.results_count, BeautifulSoup(html, "lxml").get_text(" ", strip=True)):
        return diagnose_results(html, selectors)
    if _looks_like_topic(html):
        return diagnose_topic(html, selectors)
    return diagnose_results(html, selectors)


# ── Internals ─────────────────────────────────────────────────────────────


def _page_level(
    soup: BeautifulSoup,
    html: str,
    selectors: Selectors = DEFAULT_SELECTORS,
) -> tuple[str, ...]:
    """Problems that make the page unusable whatever it was supposed to be."""
    issues: list[str] = []

    if is_cloudflare_challenge(html, soup):
        issues.append(
            "the page is a Cloudflare challenge, not the tracker — solve it in your "
            "browser, then retry"
        )

    if not issues:
        marker = is_maintenance_page(html, soup, selectors)
        if marker is not None:
            issues.append(
                f"the tracker appears to be under maintenance (text contains "
                f"{marker!r}) — will retry with a longer back-off"
            )

    if soup.select_one(selectors.login_username) is not None:
        issues.append("the page is the login form, so the session is gone")

    return tuple(issues)


def _looks_like_topic(html: str) -> bool:
    """Whether the document carries the markers only a topic page has."""
    lowered = html.lower()
    return (
        "viewtopic" in lowered
        or "скачать .torrent" in lowered
        or any(marker in lowered for marker in TOPIC_UNAVAILABLE_MARKERS)
    )


def _most_common_selector(tags: Sequence[object], tag_name: str, fallback: str) -> str:
    """Pick the most frequent ``tag.class`` among *tags*, or *fallback*."""
    from collections import Counter

    classes: Counter[str] = Counter()
    for tag in tags:
        raw = getattr(tag, "get", lambda *_a: None)("class")
        if isinstance(raw, list) and raw:
            classes[f"{tag_name}.{'.'.join(str(c) for c in raw[:2])}"] += 1
    if classes:
        return classes.most_common(1)[0][0]
    return fallback


def suggest_selector_fixes(
    html: str,
    selectors: Selectors = DEFAULT_SELECTORS,
) -> dict[str, tuple[str, str, str]]:
    """Heuristically suggest replacement selectors when *html* is live but selectors broke.

    Returns ``{selector_field: (current_value, suggested_value, reason)}``.  Only runs
    when the page is not a Cloudflare challenge, maintenance/5xx error, or login form.
    """
    soup = BeautifulSoup(html, "lxml")
    if _page_level(soup, html, selectors):
        return {}

    suggestions: dict[str, tuple[str, str, str]] = {}
    text = soup.get_text(" ", strip=True)

    # 1. Result links (e.g. a[data-topic_id] renamed/removed)
    topic_anchors = soup.select('a[href*="viewtopic.php?t="]')
    if not soup.select(selectors.result_link) and topic_anchors:
        candidate = _most_common_selector(list(topic_anchors), "a", 'a[href*="viewtopic.php?t="]')
        if candidate != selectors.result_link:
            suggestions["result_link"] = (
                selectors.result_link,
                candidate,
                f"Found {len(topic_anchors)} topic link(s) matching viewtopic.php?t=",
            )

    # 2. Uploader cell (e.g. td.u-name-col renamed)
    if not soup.select(selectors.result_uploader):
        pid_links = soup.select('a[href*="tracker.php?pid="]')
        parent_tds = [td for link in pid_links if (td := link.find_parent("td")) is not None]
        if parent_tds:
            candidate = _most_common_selector(
                parent_tds, "td", "td:has(a[href*='tracker.php?pid='])"
            )
            if candidate != selectors.result_uploader:
                suggestions["result_uploader"] = (
                    selectors.result_uploader,
                    candidate,
                    f"Found {len(parent_tds)} uploader cell(s) containing tracker.php?pid=",
                )

    # 3. Author filter input & submit button on tracker pages
    is_tracker_page = soup.select_one(_TRACKER_SHELL_SELECTOR) is not None and (
        "tracker.php" in html.lower()
        or re.search(selectors.results_count, text) is not None
        or bool(topic_anchors)
    )
    if is_tracker_page:
        if soup.select_one(selectors.author_filter_field) is None:
            for inp in soup.select("form input"):
                name = str(inp.get("name") or "")
                inp_id = str(inp.get("id") or "")
                placeholder = str(inp.get("placeholder") or "").lower()
                if any(
                    tok in f"{name} {inp_id} {placeholder}".lower()
                    for tok in ("pn", "author", "uploader", "автор")
                ):
                    cand = f'input[name="{name}"]' if name else f"#{inp_id}"
                    if cand != selectors.author_filter_field:
                        suggestions["author_filter_field"] = (
                            selectors.author_filter_field,
                            cand,
                            "Found candidate author filter input in search form",
                        )
                    break

        if soup.select_one(selectors.author_filter_submit) is None:
            for btn in soup.select('form input[type="submit"], form button[type="submit"]'):
                btn_id = str(btn.get("id") or "")
                cand = (
                    f"#{btn_id}"
                    if btn_id
                    else _most_common_selector([btn], btn.name, 'input[type="submit"]')
                )
                if cand != selectors.author_filter_submit:
                    suggestions["author_filter_submit"] = (
                        selectors.author_filter_submit,
                        cand,
                        "Found submit control inside search form",
                    )
                break

        # 4. Pager links
        pages_match = re.search(selectors.results_pages, text)
        if pages_match and int(pages_match.group(2)) > 1 and not soup.select(selectors.pager_link):
            start_links = soup.select('a[href*="start="]')
            if start_links:
                cand = _most_common_selector(list(start_links), "a", 'a[href*="start="]')
                if cand != selectors.pager_link:
                    suggestions["pager_link"] = (
                        selectors.pager_link,
                        cand,
                        f"Found {len(start_links)} pagination link(s) with start=",
                    )

        # 5. Category dropdown
        if not soup.select(selectors.category_list):
            for sel in soup.select("select"):
                opts = sel.select('option[value]:not([value="-1"])')
                sel_id = str(sel.get("id") or "")
                if len(opts) >= 20 and sel_id:
                    cand = f'#{sel_id} option[value]:not([value="-1"])'
                    if cand != selectors.category_list:
                        suggestions["category_list"] = (
                            selectors.category_list,
                            cand,
                            f"Found <select id={sel_id!r}> with {len(opts)} category options",
                        )
                    break

    # 6. Topic download link (e.g. a.dl-link[href*="dl.php"] class changed)
    if _looks_like_topic(html) and soup.select_one(selectors.download_link) is None:
        dl_links = soup.select('a[href*="dl.php"]')
        if dl_links:
            cand = _most_common_selector(list(dl_links), "a", 'a[href*="dl.php"]')
            if cand != selectors.download_link:
                suggestions["download_link"] = (
                    selectors.download_link,
                    cand,
                    f"Found {len(dl_links)} download anchor(s) pointing to dl.php",
                )

    return suggestions


__all__ = [
    "CHALLENGE_HTML_MARKERS",
    "CHALLENGE_MARKERS",
    "CHALLENGE_TITLE_MARKERS",
    "MAINTENANCE_MARKERS",
    "TOPIC_UNAVAILABLE_MARKERS",
    "diagnose",
    "diagnose_results",
    "diagnose_topic",
    "is_cloudflare_challenge",
    "is_maintenance_page",
    "suggest_selector_fixes",
]
