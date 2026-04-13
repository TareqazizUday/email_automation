from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright


@dataclass(frozen=True)
class CrawledPage:
    url: str
    html: str
    fetched_at: float


def _same_domain(url: str, base: str) -> bool:
    try:
        u = urlparse(url)
        b = urlparse(base)
        return (u.netloc or "").lower() == (b.netloc or "").lower()
    except Exception:
        return False


def crawl_site(
    *,
    start_url: str,
    max_pages: int = 40,
    max_depth: int = 2,
    timeout_ms: int = 20000,
    user_agent: Optional[str] = None,
) -> list[CrawledPage]:
    """
    Minimal same-domain crawler using Playwright.
    - Uses browser navigation (handles SPAs reasonably)
    - Limits pages + depth
    """
    start_url = (start_url or "").strip()
    if not start_url:
        return []

    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(start_url, 0)]
    out: list[CrawledPage] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=user_agent) if user_agent else browser.new_context()
        page = ctx.new_page()

        while queue and len(out) < max_pages:
            url, depth = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)

            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                # Give client-side rendering a brief moment.
                page.wait_for_timeout(400)
                html = page.content()
            except Exception:
                continue

            out.append(CrawledPage(url=url, html=html, fetched_at=time.time()))

            if depth >= max_depth:
                continue

            # Extract links from DOM.
            try:
                hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
            except Exception:
                hrefs = []

            for href in hrefs or []:
                if not href:
                    continue
                nxt = urljoin(url, href)
                if not nxt.lower().startswith(("http://", "https://")):
                    continue
                if not _same_domain(nxt, start_url):
                    continue
                # Avoid fragments.
                nxt = nxt.split("#", 1)[0]
                if nxt and nxt not in seen:
                    queue.append((nxt, depth + 1))

        ctx.close()
        browser.close()

    return out

