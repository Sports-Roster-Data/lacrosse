"""BrowserFetcher concurrency plumbing (needs a Chromium install)."""

import pytest

pytest.importorskip("playwright")

import lacrosse_scraper as ls  # noqa: E402


def test_fetcher_launch_and_fetch_many():
    fetcher = ls.BrowserFetcher(max_concurrency=3, max_per_host=2,
                                min_delay=0, max_delay=0)
    try:
        results = fetcher.fetch_many(["https://example.com/", "https://example.org/"])
        assert len(results) == 2
        for status, html, _final in results:
            assert status in (0, 200)
            if status == 0:
                continue
            assert b"<" in html.encode() if isinstance(html, str) else b"<" in html
    finally:
        fetcher.close()


def test_build_fetcher_browser_mode():
    fetcher = ls.build_fetcher('browser', max_concurrency=2)
    try:
        assert getattr(fetcher, "fetch_many", None)
    finally:
        fetcher.close()
