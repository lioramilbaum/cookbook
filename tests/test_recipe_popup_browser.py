"""Open a recipe as a popup over the home page and return home on save."""
from __future__ import annotations

from playwright.sync_api import expect

from cookbook.models import Post, Recipe
from cookbook.recipe_state_repository import valid_state
from cookbook.site_pages import render_html

BASE = "http://cookbook.test"


def _recipe(recipe_id: str, title: str, image_url: str = "") -> Recipe:
    recipe = Recipe(
        id=recipe_id, image_url=image_url, caption=title, timestamp_utc="2026-08-24T12:00:00Z",
        title=title, recipe_url="", recipe_name="", source="lizapanelim",
    )
    recipe.post = Post(
        shortcode=recipe_id, url=f"https://www.instagram.com/p/{recipe_id}/", typename="GraphImage", is_video=False,
    )
    return recipe


def _serve(page) -> dict:
    store = {"state": {"overrides": {}, "custom": []}, "revision": 1, "puts": []}

    def recipe_state(route):
        if route.request.method == "PUT":
            body = route.request.post_data_json
            if body["revision"] != store["revision"] or not valid_state(body["state"]):
                route.fulfill(status=409 if valid_state(body["state"]) else 400, json={"error": "rejected"})
                return
            store["state"], store["revision"] = body["state"], store["revision"] + 1
            store["puts"].append(body["state"])
            route.fulfill(json={"revision": store["revision"]})
        else:
            route.fulfill(json={"revision": store["revision"], "state": store["state"]})

    page.route(f"{BASE}/api/recipe-state", recipe_state)
    page.route(f"{BASE}/api/recipe-types", lambda route: route.fulfill(status=201, json={"id": 1, "name": "x"})
               if route.request.method == "POST" else route.fulfill(json=[]))
    page.route(f"{BASE}/api/import-post", lambda route: route.fulfill(json={"status": "idle", "message": ""}))
    page.route(
        f"{BASE}/wide.svg",
        lambda route: route.fulfill(
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="400" height="100"><rect width="400" height="100" fill="red"/></svg>',
        ),
    )
    page.route(
        f"{BASE}/tall.svg",
        lambda route: route.fulfill(
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="100" height="400"><rect width="100" height="400" fill="blue"/></svg>',
        ),
    )
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(
        content_type="text/html",
        body=render_html(
            [
                _recipe("r1", "Salad", f"{BASE}/wide.svg"),
                _recipe("r2", "Soup", f"{BASE}/tall.svg"),
            ],
            "favicon.svg",
        )))
    return store


def test_clicking_a_recipe_opens_a_popup_over_the_home_page(page) -> None:
    _serve(page)
    page.goto(f"{BASE}/index.html")
    page.locator("#recipe-grid .recipe-detail-link", has_text="Soup").click()

    popup = page.locator("#recipe-page")
    popup.wait_for()
    assert popup.evaluate("dialog => dialog.open")
    assert page.url == f"{BASE}/index.html?recipe=r2"
    assert page.locator("#recipe-title").input_value() == "Soup"
    assert popup.locator("#recipe-form").is_visible()
    assert page.locator("#recipe-grid [data-recipe-id]:visible").count() == 2  # home page stays behind


def _assert_equal_squares_in_one_row(boxes) -> None:
    sides = [box[side] for box in boxes for side in ("width", "height")]
    assert min(sides) > 0
    assert max(sides) - min(sides) <= 1
    assert abs(boxes[0]["y"] - boxes[1]["y"]) <= 1


def test_recipe_images_have_identical_square_frames_in_grid_and_popup(page) -> None:
    _serve(page)
    page.goto(f"{BASE}/index.html")
    page.locator("#recipe-grid [data-recipe-id]").first.wait_for()
    images = page.locator("#recipe-grid .card-image img")
    assert images.count() == 2
    images.nth(1).wait_for()

    grid_boxes = [images.nth(index).bounding_box() for index in range(2)]
    assert grid_boxes[0] is not None
    assert grid_boxes[1] is not None
    _assert_equal_squares_in_one_row(grid_boxes)

    page.set_viewport_size({"width": 200, "height": 600})
    narrow_boxes = [images.nth(index).bounding_box() for index in range(2)]
    assert narrow_boxes[0] is not None
    assert narrow_boxes[1] is not None
    _assert_equal_squares_in_one_row(narrow_boxes)

    page.set_viewport_size({"width": 1280, "height": 720})
    page.locator("#recipe-grid .recipe-detail-link", has_text="Soup").click()
    popup_image = page.locator("#recipe-page .card-image img")
    popup_image.wait_for()
    popup_box = popup_image.bounding_box()
    assert popup_box is not None
    assert popup_box["width"] == popup_box["height"] == 220


def test_saving_closes_the_popup_and_returns_to_the_home_page(page) -> None:
    store = _serve(page)
    page.goto(f"{BASE}/index.html")
    page.locator("#recipe-grid .recipe-detail-link", has_text="Salad").click()
    page.locator("#recipe-title").fill("Green salad")
    page.locator("#recipe-form button[type=submit]").click()

    page.wait_for_function("!document.getElementById('recipe-page').open")
    page.wait_for_url(f"{BASE}/index.html")
    assert store["puts"][-1]["overrides"]["r1"]["title"] == "Green salad"
    assert page.locator("#recipe-grid .recipe-detail-link").all_inner_texts() == ["Green salad", "Soup"]
    # The form went back to the add-recipe dialog, so adding still works.
    page.locator("#add-recipe").click()
    assert page.locator("#recipe-dialog #recipe-form").is_visible()


def test_a_recipe_link_opens_the_popup_and_closing_it_shows_the_home_page(page) -> None:
    _serve(page)
    page.goto(f"{BASE}/index.html?recipe=r1")
    page.wait_for_function("document.getElementById('recipe-page').open")
    assert page.locator("#recipe-title").input_value() == "Salad"

    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    page.wait_for_url(f"{BASE}/index.html")
    assert page.locator("#recipe-grid [data-recipe-id]:visible").count() == 2


def test_back_button_closes_the_popup(page) -> None:
    _serve(page)
    page.goto(f"{BASE}/index.html")
    page.locator("#recipe-grid .recipe-detail-link", has_text="Soup").click()
    page.wait_for_function("document.getElementById('recipe-page').open")

    page.go_back()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    page.wait_for_url(f"{BASE}/index.html")


def test_notes_typed_in_the_popup_keep_the_type_chosen_there(page) -> None:
    """The popup card is a copy; edits must build on the grid card's latest recipe."""
    store = _serve(page)
    page.goto(f"{BASE}/index.html")
    page.locator("#recipe-grid .recipe-detail-link", has_text="Salad").click()
    page.locator("#recipe-type").fill("Soups")
    page.locator("#recipe-type").press("Enter")
    page.wait_for_function("document.getElementById('save-status').textContent !== ''")
    page.locator("#recipe-page .recipe-notes summary").click()
    page.locator("#recipe-page .recipe-notes textarea").fill("Less salt")
    page.wait_for_function("document.querySelector('#recipe-page .recipe-notes-status').textContent !== ''")
    page.wait_for_timeout(100)

    saved = store["puts"][-1]["overrides"]["r1"]
    assert saved["type"] == "Soups"
    assert saved["notes"] == "Less salt"


def test_popup_secondary_sections_collapsed_by_default(page) -> None:
    _serve(page)
    page.goto(f"{BASE}/index.html")
    page.locator("#recipe-grid .recipe-detail-link", has_text="Salad").click()
    page.locator("#recipe-page").wait_for(state="visible")
    expect(page.locator("#recipe-page #recipe-form")).to_be_visible()
    expect(page.locator("#recipe-page .mark-made")).to_be_visible()
    expect(page.locator("#recipe-page .rate-up")).to_be_visible()
    expect(page.locator("#recipe-page .recipe-notes textarea")).to_be_hidden()
    expect(page.locator("#recipe-page .recipe-prerequisite select")).to_be_hidden()
    page.locator("#recipe-page .recipe-notes summary").click()
    expect(page.locator("#recipe-page .recipe-notes textarea")).to_be_visible()


def test_notes_and_prerequisite_panels_open_only_when_they_hold_data(page) -> None:
    store = _serve(page)
    store["state"] = {
        "overrides": {
            "r1": {
                "id": "r1", "title": "Salad", "sourceUrl": "", "source": "lizapanelim",
                "recipeUrl": "", "recipeName": "", "recipeUrls": [], "recipeNames": [], "imageUrl": "",
                "ingredients": [], "instructions": "", "prerequisiteId": "r2", "notes": "Less salt",
            }
        },
        "custom": [],
    }
    page.goto(f"{BASE}/index.html?recipe=r1")
    popup = page.locator("#recipe-page")
    expect(popup).to_be_visible()
    expect(popup.locator(".recipe-notes")).to_have_attribute("open", "")
    expect(popup.locator(".recipe-prerequisite-panel")).to_have_attribute("open", "")

    page.goto(f"{BASE}/index.html?recipe=r2")
    expect(popup).to_be_visible()
    expect(page.locator("#recipe-title")).to_have_value("Soup")
    expect(popup.locator(".recipe-notes")).not_to_have_attribute("open", "")
    expect(popup.locator(".recipe-prerequisite-panel")).not_to_have_attribute("open", "")


def test_prerequisite_survives_saving_and_can_be_cleared_from_the_popup(page) -> None:
    store = _serve(page)
    store["state"] = {
        "overrides": {
            "r1": {
                "id": "r1", "title": "Salad", "sourceUrl": "", "source": "lizapanelim",
                "recipeUrl": "", "recipeName": "", "recipeUrls": [], "recipeNames": [], "imageUrl": "",
                "ingredients": [], "instructions": "", "prerequisiteId": "r2", "notes": "",
            }
        },
        "custom": [],
    }
    page.goto(f"{BASE}/index.html")
    grid_picker_options = page.locator('#recipe-grid [data-recipe-id="r1"] .recipe-prerequisite select option')
    popup = page.locator("#recipe-page")
    prerequisite = popup.locator(".recipe-prerequisite select")

    page.locator("#recipe-grid .recipe-detail-link", has_text="Salad").click()
    expect(popup).to_be_visible()
    expect(prerequisite).to_have_value("r2")
    expect(popup.locator(".prerequisite-link")).to_be_visible()
    expect(popup.locator(".prerequisite-link")).to_have_attribute("data-open-recipe", "r2")
    expect(grid_picker_options).to_have_count(1)

    # The popup form is the edit form; saving it without changes keeps the prerequisite.
    popup.locator("#recipe-form button[type=submit]").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    assert store["puts"][-1]["overrides"]["r1"]["prerequisiteId"] == "r2"
    expect(grid_picker_options).to_have_count(1)

    page.locator("#recipe-grid .recipe-detail-link", has_text="Salad").click()
    expect(popup).to_be_visible()
    prerequisite.select_option("")
    page.wait_for_function("document.querySelector('#recipe-page .prerequisite-status').textContent !== ''")
    assert store["puts"][-1]["overrides"]["r1"]["prerequisiteId"] == ""
    expect(grid_picker_options).to_have_count(1)

    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    page.locator("#recipe-grid .recipe-detail-link", has_text="Salad").click()
    expect(popup).to_be_visible()
    expect(prerequisite).to_have_value("")
    expect(popup.locator(".prerequisite-link")).to_be_hidden()
