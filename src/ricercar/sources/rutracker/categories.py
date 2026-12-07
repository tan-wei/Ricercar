"""Category-list scraping for rutracker.

Extracts the full forum-section dropdown (``<select id="fs-main">``) from the search
page and returns it as ``{id: russian_name}``.  This is the baseline the pipeline uses
to detect when the site's section structure has changed (new categories, renames,
deletions).
"""

from __future__ import annotations

from playwright.async_api import Page

from ricercar.browser.navigation import goto, wait_for_cloudflare
from ricercar.sources.rutracker.selectors import DEFAULT_SELECTORS, Selectors


async def fetch_categories(
    page: Page,
    *,
    selectors: Selectors = DEFAULT_SELECTORS,
) -> dict[int, str]:
    """Navigate to the search page and extract the full category list.

    Returns ``{forum_id: russian_name}`` for every section in the dropdown,
    including sub-forums (indented with ``|-`` in the name).
    """
    url = selectors.search_url("", None)
    await goto(page, url)

    # Cloudflare 检查 — 复用已有 cf_clearance 的浏览器通常很快通过，
    # 但如果 clearance 过期了需要等手动处理。
    await wait_for_cloudflare(page)

    # Wait for the category dropdown options to be attached to the DOM.
    await page.wait_for_selector(selectors.category_list, state="attached", timeout=15_000)

    categories: dict[int, str] = {}
    eval_all = getattr(page, "eval_on_selector_all", None)
    if callable(eval_all):
        pairs = await eval_all(
            selectors.category_list,
            "els => els.map(el => [el.getAttribute('value'), (el.textContent || '').trim()])",
        )
        for value, name in pairs:
            if value and str(value).isdigit():
                vid = int(value)
                cleaned = str(name or "").strip()
                if vid > 0 and cleaned:
                    categories[vid] = cleaned
        return categories

    options = await page.query_selector_all(selectors.category_list)
    for option in options:
        value = await option.get_attribute("value")
        text = await option.inner_text()
        if value and value.isdigit():
            vid = int(value)
            name = (text or "").strip()
            if vid > 0 and name:
                categories[vid] = name

    return categories


async def fetch_categories_from_html(
    html: str,
    *,
    selectors: Selectors = DEFAULT_SELECTORS,
) -> dict[int, str]:
    """Extract categories from a raw HTML page (used in tests / offline mode).

    Parses the ``#fs-main`` select and returns ``{id: russian_name}``.
    """
    from playwright.async_api import async_playwright  # noqa: PLC0415

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html, wait_until="domcontentloaded")
        try:
            return await fetch_categories(page, selectors=selectors)
        finally:
            await browser.close()


__all__ = ["fetch_categories", "fetch_categories_from_html"]
