"""Fixtures shared by the browser tests."""
from __future__ import annotations

import os

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright


@pytest.fixture
def page():
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except PlaywrightError as error:
            # CI sets this so that a missing browser fails the run instead of skipping the tests.
            if os.environ.get("COOKBOOK_REQUIRE_BROWSER") == "1":
                raise
            pytest.skip(f"Chromium unavailable: {type(error).__name__}")
        page = browser.new_page()
        yield page
        browser.close()
