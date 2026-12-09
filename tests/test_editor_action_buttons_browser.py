"""Regression: the popup's not-recipe and delete buttons stay usable on the next recipe."""

from __future__ import annotations

from playwright.sync_api import expect

from cookbook.models import Post, Recipe
from cookbook.recipe_state_repository import valid_state
from cookbook.site_pages import render_html

BASE = "http://cookbook.test"


def _recipe(recipe_id: str, title: str, added_via: str = "instagram") -> Recipe:
    recipe = Recipe(
        id=recipe_id,
        image_url="",
        caption=title,
        timestamp_utc="2026-08-24T12:00:00Z",
        title=title,
        recipe_url="",
        recipe_name="",
        source="lizapanelim" if added_via == "instagram" else "unknown",
        added_via=added_via,
    )
    recipe.post = Post(
        shortcode=recipe_id,
        url=f"https://www.instagram.com/p/{recipe_id}/",
        typename="GraphImage",
        is_video=False,
    )
    return recipe


def _serve(page, recipes: list[Recipe]) -> dict:
    store = {"state": {"overrides": {}, "custom": []}, "revision": 1}
    calls: dict[str, list[str]] = {"not_recipe": [], "delete": []}

    def recipe_state(route):
        if route.request.method == "PUT":
            body = route.request.post_data_json
            if body["revision"] != store["revision"] or not valid_state(body["state"]):
                route.fulfill(
                    status=409 if valid_state(body["state"]) else 400,
                    json={"error": "rejected"},
                )
                return
            store["state"], store["revision"] = body["state"], store["revision"] + 1
            route.fulfill(json={"revision": store["revision"]})
        else:
            route.fulfill(json={"revision": store["revision"], "state": store["state"]})

    def not_recipe(route):
        calls["not_recipe"].append(route.request.url.split("/")[-2])
        route.fulfill(json={"ok": True})

    def delete_recipe(route):
        if route.request.method != "DELETE":
            route.fallback()
            return
        calls["delete"].append(route.request.url.rsplit("/", 1)[-1])
        route.fulfill(json={"ok": True})

    page.route(f"{BASE}/api/recipe-state", recipe_state)
    page.route(f"{BASE}/api/recipe-types", lambda route: route.fulfill(json=[]))
    page.route(
        f"{BASE}/api/import-post",
        lambda route: route.fulfill(json={"status": "idle", "message": ""}),
    )
    page.route(f"{BASE}/api/recipes/*/not-recipe", not_recipe)
    page.route(f"{BASE}/api/recipes/*", delete_recipe)
    page.route(
        f"{BASE}/index.html*",
        lambda route: route.fulfill(
            content_type="text/html",
            body=render_html(recipes, "favicon.svg"),
        ),
    )
    return calls


def test_not_recipe_button_is_usable_on_the_next_recipe_after_marking_one(page) -> None:
    calls = _serve(page, [_recipe("r1", "Salad"), _recipe("r2", "Soup")])
    page.goto(f"{BASE}/index.html")

    page.locator("#recipe-grid .recipe-detail-link", has_text="Salad").click()
    page.locator("#not-recipe").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")

    page.locator("#recipe-grid .recipe-detail-link", has_text="Soup").click()
    expect(page.locator("#recipe-page")).to_be_visible()
    expect(page.locator("#not-recipe")).to_be_enabled()
    page.locator("#not-recipe").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    assert calls["not_recipe"] == ["r1", "r2"]


def test_delete_button_is_usable_on_the_next_manual_recipe_after_deleting_one(
    page,
) -> None:
    calls = _serve(
        page,
        [
            _recipe("m1", "Pancakes", added_via="manual"),
            _recipe("m2", "Waffles", added_via="manual"),
        ],
    )
    page.goto(f"{BASE}/index.html")

    page.locator("#recipe-grid .recipe-detail-link", has_text="Pancakes").click()
    page.locator("#delete-recipe").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")

    page.locator("#recipe-grid .recipe-detail-link", has_text="Waffles").click()
    expect(page.locator("#recipe-page")).to_be_visible()
    expect(page.locator("#delete-recipe")).to_be_enabled()
    page.locator("#delete-recipe").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    assert calls["delete"] == ["m1", "m2"]
