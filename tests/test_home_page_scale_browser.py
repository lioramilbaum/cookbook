"""The home page must render a large cookbook promptly (regression: 1,723 recipes showed none)."""
from __future__ import annotations

import time

from playwright.sync_api import expect

from cookbook.models import Post, Recipe
from cookbook.site_pages import render_html

BASE = "http://cookbook.test"
RECIPE_COUNT = 1500
# Fixed code takes about 1 s here (4.6 s seen once under load). Unfixed code takes about 20 s at 1,000
# recipes and over 90 s at 2,000 (quadratic prerequisite options), so 15 s separates the two with margin.
RENDER_BUDGET_MS = 15000


def _recipe(index: int) -> Recipe:
    recipe = Recipe(
        id=f"r{index}", image_url="", caption=f"Recipe {index}", timestamp_utc="2026-08-24T12:00:00Z",
        title=f"Recipe {index}", recipe_url="", recipe_name="", source="lizapanelim",
    )
    recipe.post = Post(shortcode=f"r{index}", url=f"https://www.instagram.com/p/r{index}/", typename="GraphImage", is_video=False)
    return recipe


def _serve(page, recipes: list[Recipe]) -> None:
    document = render_html(recipes, "favicon.svg")
    page.route(f"{BASE}/api/recipe-state", lambda route: route.fulfill(
        json={"revision": 1, "state": {"overrides": {}, "custom": []}}) if route.request.method == "GET" else route.abort())
    page.route(f"{BASE}/api/recipe-types", lambda route: route.fulfill(json=[]))
    page.route(f"{BASE}/api/import-post", lambda route: route.fulfill(json={"status": "idle", "message": ""}))
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(content_type="text/html", body=document))


def test_home_page_shows_every_recipe_of_a_large_cookbook_quickly(page) -> None:
    _serve(page, [_recipe(index) for index in range(RECIPE_COUNT)])
    started = time.monotonic()
    page.goto(f"{BASE}/index.html", wait_until="commit")
    expect(page.locator("#recipe-grid [data-recipe-id]")).to_have_count(RECIPE_COUNT, timeout=RENDER_BUDGET_MS)
    assert (time.monotonic() - started) * 1000 < RENDER_BUDGET_MS
    # Grid cards keep only the empty prerequisite choice; the popup lists the other recipes.
    assert page.locator("#recipe-grid option").count() == RECIPE_COUNT
    page.get_by_role("link", name="Recipe 7", exact=True).first.click()
    expect(page.locator("#recipe-page .recipe-prerequisite select option")).to_have_count(RECIPE_COUNT)
