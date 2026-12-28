"""The home page shows recipes as a grid of square photo tiles that open the recipe popup."""
from __future__ import annotations

import re
import threading
from http.server import ThreadingHTTPServer

import pytest
from playwright.sync_api import expect
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cookbook.database import Base
from cookbook.models import Post, Recipe
from cookbook.recipe_state_repository import valid_state
from cookbook.server import make_handler
from cookbook.site_pages import render_html

BASE = "http://cookbook.test"
PHOTO = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="100"><rect width="400" height="100" fill="red"/></svg>'
# The page hides titles until hover or focus only when this matches.
HOVER_ONLY = 'matchMedia("(hover: hover) and (not (any-pointer: coarse))").matches'


def _recipe(recipe_id: str, title: str, photo: bool = True, image_url: str = "") -> Recipe:
    recipe = Recipe(
        id=recipe_id, image_url=image_url or (f"{BASE}/photos/{recipe_id}.svg" if photo else ""), caption=title,
        timestamp_utc="2026-08-24T12:00:00Z", title=title, recipe_url="", recipe_name="", source="lizapanelim",
    )
    recipe.post = Post(
        shortcode=recipe_id, url=f"https://www.instagram.com/p/{recipe_id}/", typename="GraphImage", is_video=False,
    )
    return recipe


def _open(
    page, recipes: list[Recipe], locale: str = "en", ratings: dict[str, str] | None = None,
    overrides: dict[str, dict] | None = None,
) -> dict:
    """Serve the page, open it, and return what the server saw."""
    store = {"state": {"overrides": overrides or {}, "custom": []}, "revision": 1, "photos": []}
    document = render_html(recipes, "favicon.svg", locale=locale)

    def recipe_state(route):
        if route.request.method == "PUT":
            body = route.request.post_data_json
            if body["revision"] != store["revision"] or not valid_state(body["state"]):
                route.fulfill(status=409 if valid_state(body["state"]) else 400, json={"error": "rejected"})
                return
            store["state"], store["revision"] = body["state"], store["revision"] + 1
            route.fulfill(json={"revision": store["revision"]})
        else:
            route.fulfill(json={"revision": store["revision"], "state": store["state"]})

    def photo(route):
        store["photos"].append(route.request.url)
        route.fulfill(content_type="image/svg+xml", body=PHOTO)

    # The last matching route wins, so everything not served below is a 404.
    page.route(f"{BASE}/**", lambda route: route.fulfill(status=404, body=""))
    page.route(f"{BASE}/photos/*.svg", photo)
    page.route(f"{BASE}/api/recipe-state", recipe_state)
    page.route(f"{BASE}/api/recipe-types", lambda route: route.fulfill(status=201, json={"id": 1, "name": "x"})
               if route.request.method == "POST" else route.fulfill(json=[]))
    page.route(f"{BASE}/api/import-post", lambda route: route.fulfill(json={"status": "idle", "message": ""}))
    page.route(f"{BASE}/api/recipe-ratings", lambda route: route.fulfill(json={"ratings": ratings or {}}))
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(content_type="text/html", body=document))
    page.goto(f"{BASE}/index.html")
    expect(page.locator("#recipe-grid [data-recipe-id]")).to_have_count(len(recipes))
    return store


def _tile(page, recipe_id: str):
    return page.locator(f'#recipe-grid [data-recipe-id="{recipe_id}"]')


def _box(page, recipe_id: str) -> dict:
    box = _tile(page, recipe_id).bounding_box()
    assert box is not None
    return box


def _assert_equal_squares(boxes: list[dict]) -> None:
    sides = [box[side] for box in boxes for side in ("width", "height")]
    assert min(sides) > 0
    assert max(sides) - min(sides) <= 1


def _expect_popup(page, title: str) -> None:
    expect(page.locator("#recipe-page")).to_be_visible()
    expect(page.locator("#recipe-title")).to_have_value(title)


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 720}, {"width": 360, "height": 740}])
def test_tiles_are_equal_squares_in_three_columns(page, viewport) -> None:
    page.set_viewport_size(viewport)
    _open(page, [
        _recipe("r1", "Salad"), _recipe("r2", "Soup", photo=False), _recipe("r3", "Pancakes" * 40), _recipe("r4", "Bread"),
    ])
    boxes = [_box(page, recipe_id) for recipe_id in ("r1", "r2", "r3", "r4")]

    _assert_equal_squares(boxes)
    assert boxes[0]["y"] == pytest.approx(boxes[1]["y"], abs=1)
    assert boxes[0]["y"] == pytest.approx(boxes[2]["y"], abs=1)
    assert boxes[0]["x"] < boxes[1]["x"] < boxes[2]["x"]
    assert boxes[3]["y"] >= boxes[0]["y"] + boxes[0]["height"]
    assert boxes[3]["x"] == pytest.approx(boxes[0]["x"], abs=1)
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def test_a_tile_opens_its_recipe_by_click_and_by_enter(page) -> None:
    _open(page, [_recipe("r1", "Salad"), _recipe("r2", "Soup")])
    for recipe_id in ("r1", "r2"):
        expect(_tile(page, recipe_id).locator("a[data-open-recipe]:visible")).to_have_count(1)

    _tile(page, "r1").click(position={"x": 5, "y": 5})  # Far from the title: the link covers the whole tile.
    _expect_popup(page, "Salad")
    page.locator("#close-recipe-page").click()
    expect(page.locator("#recipe-page")).to_be_hidden()
    page.wait_for_url(f"{BASE}/index.html")

    _tile(page, "r2").locator(".recipe-detail-link").focus()
    page.keyboard.press("Enter")
    _expect_popup(page, "Soup")


@pytest.fixture
def home_url(tmp_path):
    """Serve two recipes from the real server: Playwright routes can miss the first request of a new tab."""
    recipes = [_recipe("r1", "Salad", photo=False), _recipe("r2", "Soup", photo=False)]
    (tmp_path / "index.html").write_text(render_html(recipes, "favicon.svg", locale="en"), encoding="utf-8")
    engine = create_engine(f"sqlite:///{tmp_path / 'cookbook.db'}")
    Base.metadata.create_all(engine)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_path, sessionmaker(bind=engine)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/index.html"
    server.shutdown()
    server.server_close()
    thread.join()
    engine.dispose()


def test_a_modified_click_opens_the_recipe_in_a_new_tab(page, home_url) -> None:
    page.goto(home_url)
    with page.context.expect_page() as opened:
        _tile(page, "r2").click(position={"x": 5, "y": 5}, modifiers=["ControlOrMeta"])

    new_page = opened.value
    new_page.wait_for_url(f"{home_url}?recipe=r2")
    _expect_popup(new_page, "Soup")
    expect(page.locator("#recipe-page")).to_be_hidden()
    assert page.url == home_url


def test_tiles_without_a_working_photo_show_their_title(page) -> None:
    untitled = _recipe("r4", "")
    _open(page, [
        _recipe("r1", "Salad"), _recipe("r2", "Soup", photo=False),
        _recipe("r3", "Bread", image_url=f"{BASE}/missing.jpg"), untitled,
    ])
    page.mouse.move(0, 0)
    expect(_tile(page, "r1")).not_to_have_class(re.compile(r"\bno-photo\b"))
    for recipe_id, title in (("r2", "Soup"), ("r3", "Bread")):
        tile = _tile(page, recipe_id)
        expect(tile).to_have_class(re.compile(r"\bno-photo\b"))
        expect(tile.locator("img")).to_have_count(0)
        expect(tile.locator(".card-header")).to_have_css("opacity", "1")
        _assert_equal_squares([_box(page, "r1"), _box(page, recipe_id)])
        tile.click()
        _expect_popup(page, title)
        page.locator("#close-recipe-page").click()
        expect(page.locator("#recipe-page")).to_be_hidden()
        page.wait_for_url(f"{BASE}/index.html")

    expect(_tile(page, "r4").get_by_role("link", name="Untitled recipe", exact=True)).to_have_count(1)


def test_hover_and_keyboard_focus_show_the_title_and_rating(page) -> None:
    _open(page, [_recipe("r1", "Salad"), _recipe("r2", "Soup")], ratings={"r1": "up"})
    assert page.evaluate(HOVER_ONLY)
    page.mouse.move(0, 0)
    first, second = (_tile(page, recipe_id).locator(".card-header") for recipe_id in ("r1", "r2"))

    expect(first).to_have_css("opacity", "0")
    expect(second).to_have_css("opacity", "0")
    # Hidden only from sight: a screen reader still finds each recipe once, by its title.
    expect(page.locator("#recipe-grid").get_by_role("link")).to_have_count(2)
    expect(page.get_by_role("link", name="Salad", exact=True)).to_have_count(1)
    expect(first.locator(".rating-badge.up")).to_have_attribute("aria-label", re.compile(".+"))

    _tile(page, "r1").hover()
    expect(first).to_have_css("opacity", "1")
    expect(first.locator(".rating-badge")).to_be_visible()
    expect(second).to_have_css("opacity", "0")

    page.mouse.move(0, 0)
    expect(first).to_have_css("opacity", "0")
    _tile(page, "r1").locator(".recipe-detail-link").focus()
    page.keyboard.press("Tab")
    expect(_tile(page, "r2").locator(".recipe-detail-link")).to_be_focused()
    expect(second).to_have_css("opacity", "1")
    expect(first).to_have_css("opacity", "0")


def test_touch_screens_always_show_the_title(page) -> None:
    touch_page = page.context.browser.new_page(has_touch=True, is_mobile=True, viewport={"width": 360, "height": 740})
    _open(touch_page, [_recipe("r1", "Salad"), _recipe("r2", "Soup")])
    assert not touch_page.evaluate(HOVER_ONLY)

    for recipe_id in ("r1", "r2"):
        expect(_tile(touch_page, recipe_id).locator(".card-header")).to_have_css("opacity", "1")
        title = _tile(touch_page, recipe_id).locator(".recipe-detail-link")
        expect(title).to_be_visible()
        title_box, photo_box = title.bounding_box(), _tile(touch_page, recipe_id).locator("img").bounding_box()
        assert title_box is not None and photo_box is not None
        # The title lies over the photo, not above or below it.
        for start, size in (("x", "width"), ("y", "height")):
            assert title_box[start] >= photo_box[start]
            assert title_box[start] + title_box[size] <= photo_box[start] + photo_box[size]


def test_filtering_leaves_no_gaps_in_the_grid(page) -> None:
    recipes = [_recipe(f"r{index}", f"Recipe {index}") for index in range(1, 6)]
    _open(page, recipes, overrides={
        recipe.id: {"id": recipe.id, "type": "Cakes" if recipe.id in ("r1", "r3") else "Soups"} for recipe in recipes
    })
    first_row = _box(page, "r1")
    page.locator("#search-type").select_option("Soups")

    for recipe_id in ("r1", "r3"):
        expect(_tile(page, recipe_id)).to_be_hidden()
    boxes = [_box(page, recipe_id) for recipe_id in ("r2", "r4", "r5")]
    assert boxes[0]["x"] == pytest.approx(first_row["x"], abs=1)
    assert boxes[0]["x"] < boxes[1]["x"] < boxes[2]["x"]
    for box in boxes:
        assert box["y"] == pytest.approx(first_row["y"], abs=1)


def test_adding_a_photo_in_the_editor_turns_the_tile_into_a_photo(page) -> None:
    _open(page, [_recipe("r1", "Salad", photo=False), _recipe("r2", "Soup")])
    tile = _tile(page, "r1")
    expect(tile).to_have_class(re.compile(r"\bno-photo\b"))

    tile.click()
    _expect_popup(page, "Salad")
    page.locator("#image-url").fill(f"{BASE}/photos/new.svg")
    page.locator("#recipe-form button[type=submit]").click()
    expect(page.locator("#recipe-page")).to_be_hidden()

    expect(tile).not_to_have_class(re.compile(r"\bno-photo\b"))
    expect(tile.locator("img")).to_have_attribute("src", f"{BASE}/photos/new.svg")
    expect(tile.locator("img")).to_be_visible()


def test_hebrew_grid_starts_on_the_right(page) -> None:
    _open(page, [_recipe("r1", "סלט"), _recipe("r2", "מרק")], locale="he")
    first, second = _box(page, "r1"), _box(page, "r2")

    assert first["x"] > second["x"]
    assert first["y"] == pytest.approx(second["y"], abs=1)


def test_photos_far_down_the_page_are_not_requested(page) -> None:
    store = _open(page, [_recipe(f"r{index}", f"Recipe {index}") for index in range(300)])
    page.wait_for_function("document.querySelector('#recipe-grid img').naturalWidth > 0")
    page.wait_for_load_state("networkidle")

    # Three photos to a row make the page shorter, and the last ones must still be out of reach.
    photos = [_tile(page, f"r{index}").locator("img").bounding_box() for index in range(4)]
    assert all(photos)
    assert photos[0]["y"] == photos[1]["y"] == photos[2]["y"] < photos[3]["y"]
    assert f"{BASE}/photos/r0.svg" in store["photos"]
    assert f"{BASE}/photos/r299.svg" not in store["photos"]
