"""Exercise the recipe-type combobox in a real browser against a mocked API."""
from __future__ import annotations

import pytest

from cookbook.i18n import LOCALES
from cookbook.models import Post, Recipe
from cookbook.recipe_state_repository import valid_state
from cookbook.site_pages import render_html

BASE = "http://cookbook.test"


def _recipe() -> Recipe:
    recipe = Recipe(
        id="r1", image_url="", caption="Salad", timestamp_utc="2026-08-24T12:00:00Z",
        title="Salad", recipe_url="", recipe_name="", source="lizapanelim",
    )
    recipe.post = Post(shortcode="r1", url="https://www.instagram.com/p/r1/", typename="GraphImage", is_video=False)
    return recipe


def _open_recipe_page(page, existing_types):
    calls = {"types": [], "state_puts": []}
    types = [{"id": i + 1, "name": name} for i, name in enumerate(existing_types)]

    def recipe_types(route):
        if route.request.method == "POST":
            name = route.request.post_data_json["name"]
            calls["types"].append(name)
            types.append({"id": len(types) + 1, "name": name})
            route.fulfill(status=201, json=types[-1])
        else:
            route.fulfill(json=types)

    def recipe_state(route):
        if route.request.method == "PUT":
            calls["state_puts"].append(route.request.post_data_json)
            route.fulfill(json={"revision": 2})
        else:
            route.fulfill(json={"revision": 1, "state": {"overrides": {}, "custom": []}})

    page.route(f"{BASE}/api/recipe-types", recipe_types)
    page.route(f"{BASE}/api/recipe-state", recipe_state)
    page.route(f"{BASE}/api/import-post", lambda route: route.fulfill(json={"status": "idle", "message": ""}))
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(
        content_type="text/html", body=render_html([_recipe()], "favicon.svg", locale="he")))
    page.goto(f"{BASE}/index.html?recipe=r1")
    page.locator("#recipe-type").wait_for()
    return calls


def test_enter_creates_the_type_and_updates_the_recipe(page):
    calls = _open_recipe_page(page, ["עוגה"])
    field = page.locator("#recipe-type")
    assert field.input_value() == "לא ידוע"

    field.fill("מרק")
    assert page.locator("#recipe-type-list li.new").inner_text() == 'הוספת "מרק"'
    field.press("Enter")

    page.wait_for_function("document.getElementById('save-status').textContent !== ''")
    assert calls["types"] == ["מרק"]
    assert field.input_value() == "מרק"
    assert page.locator("#recipe-type-list").is_hidden()
    assert page.locator("#recipe-title").input_value() == "Salad"  # Enter did not submit or reset the form
    saved = calls["state_puts"][-1]["state"]["overrides"]["r1"]
    assert saved["type"] == "מרק"
    # Regression: the real server rejected recipes carrying a `source` field, so the type never
    # persisted. Whatever the page sends must pass the server's validation.
    assert valid_state(calls["state_puts"][-1]["state"])
    assert "מרק" in page.locator("#search-type option").all_inner_texts()


def test_choosing_an_existing_type_does_not_create_a_duplicate(page):
    calls = _open_recipe_page(page, ["עוגה", "סלט"])
    page.locator("#recipe-type").click()
    assert page.locator("#recipe-type-list li").all_inner_texts() == ["סלט", "עוגה", "לא ידוע"]
    page.locator("#recipe-type-list li", has_text="סלט").click()

    page.wait_for_function("document.getElementById('save-status').textContent !== ''")
    assert calls["types"] == []
    assert page.locator("#recipe-type").input_value() == "סלט"
    assert calls["state_puts"][-1]["state"]["overrides"]["r1"]["type"] == "סלט"


def test_arrow_keys_and_enter_pick_a_filtered_type(page):
    calls = _open_recipe_page(page, ["עוגה", "עוגיות", "סלט"])
    field = page.locator("#recipe-type")
    field.fill("עוג")
    assert page.locator("#recipe-type-list li").all_inner_texts() == ["עוגה", "עוגיות", 'הוספת "עוג"']
    field.press("ArrowDown")
    field.press("ArrowDown")
    field.press("Enter")

    page.wait_for_function("document.getElementById('save-status').textContent !== ''")
    assert field.input_value() == "עוגיות"
    assert calls["types"] == []


LINK = "https://lizapanelim.com/%D7%A1%D7%99%D7%A8-%D7%97%D7%95%D7%A8%D7%A4%D7%99"


def _click_end_of_type_and_paste(page, text):
    """Copy the text from the recipe link field, then paste it where a click at the end of the type puts the caret."""
    page.locator("#recipe-url").fill(text)
    page.locator("#recipe-url").press("ControlOrMeta+a")
    page.locator("#recipe-url").press("ControlOrMeta+c")
    field = page.locator("#recipe-type")
    field.click(position={"x": 4, "y": field.bounding_box()["height"] / 2})  # Hebrew text ends on the left
    field.press("ControlOrMeta+v")


def _assert_link_refused(page):
    assert page.locator("#type-error").is_visible()
    # _open_recipe_page renders the Hebrew page, so the Hebrew text is the one shown.
    assert page.locator("#type-error").inner_text() == LOCALES["he"].strings["type_link_refused"]


def test_pasting_into_the_clicked_type_field_replaces_the_current_type(page):
    """Regression: the pasted text was added to the "unknown" placeholder type."""
    _open_recipe_page(page, ["עוגה"])
    assert page.locator("#recipe-type").input_value() == "לא ידוע"

    _click_end_of_type_and_paste(page, "https://a.test/b")

    assert page.locator("#recipe-type").input_value() == "https://a.test/b"


def test_saving_with_a_link_pasted_into_the_type_field_saves_nothing(page):
    """Regression: the link, cut at 60 characters, was saved as a new type."""
    calls = _open_recipe_page(page, ["עוגה"])
    page.locator("#recipe-title").fill("Changed title")
    _click_end_of_type_and_paste(page, LINK)

    page.locator("#recipe-form button[type=submit]").click()
    page.wait_for_timeout(500)

    saved_types = [put["state"]["overrides"]["r1"]["type"] for put in calls["state_puts"]]
    assert (calls["types"], saved_types) == ([], [])
    _assert_link_refused(page)
    assert page.locator("#recipe-page").is_visible()
    assert page.locator("#recipe-title").input_value() == "Changed title"
    assert not [name for name in page.locator("#search-type option").all_text_contents() if "http" in name]


@pytest.mark.parametrize("link", ["https://a.test", "HTTP://a.test", "www.a.test"])
def test_enter_with_a_link_in_the_type_field_saves_nothing(page, link):
    """Enter saves the type at once, without the form's Save button."""
    calls = _open_recipe_page(page, ["עוגה"])
    field = page.locator("#recipe-type")
    field.fill(link)
    assert page.locator("#recipe-type-list li.new").count() == 0
    field.press("Enter")
    page.wait_for_timeout(500)

    assert (calls["types"], calls["state_puts"]) == ([], [])
    _assert_link_refused(page)

    page.keyboard.type("מרק")  # The refused link is selected, so typing replaces it.
    assert page.locator("#type-error").is_hidden()
    field.press("Enter")
    page.wait_for_function("document.getElementById('save-status').textContent !== ''")
    assert calls["types"] == ["מרק"]
    assert calls["state_puts"][-1]["state"]["overrides"]["r1"]["type"] == "מרק"


def test_a_paste_that_maxlength_would_cut_before_its_link_is_refused(page):
    """Only "... https" would fit in the field, which the link check cannot recognise."""
    calls = _open_recipe_page(page, ["עוגה"])
    _click_end_of_type_and_paste(page, "x" * 54 + " " + LINK)
    page.wait_for_timeout(500)

    _assert_link_refused(page)
    assert page.locator("#recipe-type").input_value() == "לא ידוע"
    assert page.locator("#recipe-type-list").is_hidden()  # So there is no "Add" option to pick.
    assert (calls["types"], calls["state_puts"]) == ([], [])

    page.locator("#recipe-url").fill("")  # The copied text is not a URL, so it would block Save.
    with _state_put(page):
        page.locator("#recipe-form button[type=submit]").click()

    assert page.locator("#type-error").evaluate("error => error.hidden")
    assert calls["state_puts"][-1]["state"]["overrides"]["r1"]["type"] == "לא ידוע"
    assert calls["types"] == []


@pytest.mark.parametrize(("prefix_length", "refused"), [(53, False), (54, True)])
def test_a_paste_over_the_selected_type_is_refused_only_when_its_link_marker_is_cut(page, prefix_length, refused):
    """The selected type makes room, so a marker that ends at character 60 still fits."""
    _open_recipe_page(page, ["עוגה"])
    text = "x" * prefix_length + "http://a"
    _click_end_of_type_and_paste(page, text)

    assert page.locator("#type-error").is_visible() == refused
    assert page.locator("#recipe-type").input_value() == ("לא ידוע" if refused else text[:60])


def _drag_to_type_field(page, text):
    """Select the text in the title field and drag it onto the type field with the mouse."""
    title = page.locator("#recipe-title")
    title.fill(text)
    title.press("ControlOrMeta+a")
    for target, action in ((title, page.mouse.down), (page.locator("#recipe-type"), page.mouse.up)):
        box = target.bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, steps=5)
        action()
        page.wait_for_timeout(300)  # On macOS, a text drag starts only after a short hold.


@pytest.mark.parametrize(("prefix_length", "refused"), [(46, False), (47, True)])
def test_a_drop_is_refused_only_when_its_link_marker_is_cut(page, prefix_length, refused):
    """The check counts on the 7-character type staying in the field, which leaves room for 53 characters."""
    calls = _open_recipe_page(page, ["עוגה"])
    text = "x" * prefix_length + "http://a"
    _drag_to_type_field(page, text)

    assert page.locator("#type-error").is_visible() == refused
    assert page.locator("#recipe-type").input_value() == ("לא ידוע" if refused else text)
    assert page.locator("#recipe-title").input_value() == (text if refused else "")  # A refused drop moves nothing.
    assert (calls["types"], calls["state_puts"]) == ([], [])


def test_arrow_down_opens_the_list_after_enter_refuses_a_link(page):
    """The list must not stay filtered by the refused link, which matches no type."""
    _open_recipe_page(page, ["עוגה"])
    field = page.locator("#recipe-type")
    field.fill("www.a.test")
    field.press("Enter")
    _assert_link_refused(page)

    field.press("ArrowDown")

    assert page.locator("#recipe-type-list").is_visible()
    assert page.locator("#recipe-type-list li").all_inner_texts() == ["עוגה", "לא ידוע"]


def test_pasting_after_picking_a_type_replaces_it(page):
    """The field keeps focus after a pick, so only the click can select its text."""
    _open_recipe_page(page, ["עוגה"])
    page.locator("#recipe-url").fill("מרק")
    page.locator("#recipe-url").press("ControlOrMeta+a")
    page.locator("#recipe-url").press("ControlOrMeta+c")
    field = page.locator("#recipe-type")
    field.click()
    page.locator("#recipe-type-list li", has_text="עוגה").click()
    assert field.input_value() == "עוגה"

    field.click()
    field.press("ControlOrMeta+v")

    assert field.input_value() == "מרק"


def test_a_new_recipe_with_a_link_as_type_is_not_created(page):
    """The type is checked before the request that creates an empty recipe."""
    calls = _open_recipe_page(page, [])
    created = []
    page.route(f"{BASE}/api/recipes", lambda route: (
        created.append(route.request.post_data_json), route.fulfill(status=201, json={"id": "custom-id"})
    ))
    page.locator("#close-recipe-page").click()
    page.locator("#add-recipe").click()
    page.locator("#recipe-title").fill("New recipe")
    page.locator("#recipe-type").fill(LINK)
    page.locator("#recipe-form button[type=submit]").click()
    page.wait_for_timeout(500)

    assert (created, calls["types"], calls["state_puts"]) == ([], [], [])
    _assert_link_refused(page)


def test_refusing_a_link_clears_an_earlier_saved_message(page):
    """An earlier "Saved" must not sit next to "Nothing was saved\"."""
    _open_recipe_page(page, [])
    saved = LOCALES["he"].strings["saved"]
    field = page.locator("#recipe-type")
    field.fill("מרק")
    field.press("Enter")
    page.locator("#save-status", has_text=saved).wait_for()

    field.fill("www.a.test")
    page.locator("#recipe-form button[type=submit]").click()

    _assert_link_refused(page)
    assert page.locator("#save-status").text_content() == ""


def _save_during_instagram_lookup(page):
    """Enter an Instagram link and press Save. Return the lookup's route, still unanswered."""
    lookups = []
    page.route(f"{BASE}/api/import-instagram-url", lambda route: lookups.append(route))
    with page.expect_request(f"{BASE}/api/import-instagram-url"):
        page.locator("#source-url").fill("https://www.instagram.com/reels/NewShortcode/")
    page.locator("#recipe-form button[type=submit]").click()
    assert len(lookups) == 1
    return lookups[0]


def test_refusing_a_link_keeps_the_progress_of_a_running_lookup(page):
    """Only an earlier "Saved" is cleared, not the text of a lookup that is still running."""
    _open_recipe_page(page, [])
    page.route(f"{BASE}/api/import-instagram-url", lambda route: None)  # Never answered.
    with page.expect_request(f"{BASE}/api/import-instagram-url"):
        page.locator("#source-url").fill("https://www.instagram.com/reels/NewShortcode/")
    progress = page.locator("#save-status").text_content()
    assert progress

    page.locator("#recipe-type").fill("www.a.test")
    page.locator("#recipe-type").press("Enter")

    _assert_link_refused(page)
    assert page.locator("#save-status").text_content() == progress


def _state_put(page):
    return page.expect_response(lambda response: response.url.endswith("/api/recipe-state") and response.request.method == "PUT")


@pytest.mark.parametrize("is_new", [False, True], ids=["existing recipe", "new recipe"])
def test_a_type_picked_while_save_waits_for_instagram_is_saved(page, is_new):
    """Existing behaviour that the early type check must not break: the type picked last is the one saved."""
    calls = _open_recipe_page(page, ["סלט"])
    if is_new:
        page.locator("#close-recipe-page").click()
        page.locator("#add-recipe").click()
        page.locator("#recipe-title").fill("New recipe")
    lookup = _save_during_instagram_lookup(page)

    page.locator("#recipe-type").click()
    option = page.locator("#recipe-type-list li", has_text="סלט")
    if is_new:
        option.click()
    else:
        with _state_put(page):  # Picking a type saves an existing recipe at once.
            option.click()
    with _state_put(page):
        lookup.fulfill(json={"id": "NewShortcode", "source": "otherchef"})

    recipe_id = "NewShortcode" if is_new else "r1"
    saved_types = [put["state"]["overrides"][recipe_id]["type"] for put in calls["state_puts"]]
    assert saved_types == (["סלט"] if is_new else ["סלט", "סלט"])


def test_a_link_typed_while_save_waits_for_instagram_is_refused(page):
    """The type is checked again after the lookup, still before the request that creates an empty recipe."""
    calls = _open_recipe_page(page, [])
    created = []
    page.route(f"{BASE}/api/recipes", lambda route: (
        created.append(route.request.post_data_json), route.fulfill(status=201, json={"id": "custom-id"})
    ))
    page.locator("#close-recipe-page").click()
    page.locator("#add-recipe").click()
    page.locator("#recipe-title").fill("New recipe")
    lookup = _save_during_instagram_lookup(page)

    page.locator("#recipe-type").fill(LINK)
    lookup.fulfill(status=502, json={"error": "failed"})  # Without an imported post, Save creates the recipe.
    page.wait_for_timeout(500)

    assert (created, calls["types"], calls["state_puts"]) == ([], [], [])
    _assert_link_refused(page)


def test_all_recipes_show_initially_and_filters_update_immediately(page):
    other = Recipe(
        id="r2", image_url="", caption="Jam", timestamp_utc="2026-08-25T12:00:00Z",
        title="Jam", recipe_url="https://example.com/jam", recipe_name="Jam", source="unknown",
    )
    _open_recipe_page(page, ["עוגה"])
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(
        content_type="text/html", body=render_html([_recipe(), other], "favicon.svg")))
    page.goto(f"{BASE}/index.html")
    page.locator("#recipe-search").wait_for()
    assert page.get_by_role("button", name="חיפוש").count() == 0
    assert page.locator("[data-recipe-id]:visible").count() == 2
    assert page.locator("#no-filter-results").is_hidden()

    page.select_option("#search-source", "unknown")
    assert page.locator("[data-recipe-id]:visible").count() == 1
    assert page.locator("#no-filter-results").is_hidden()

    page.select_option("#search-source", "lizapanelim")
    assert page.locator("[data-recipe-id]:visible").count() == 1

    page.select_option("#search-type", "עוגה")
    assert page.locator("[data-recipe-id]:visible").count() == 0
    page.select_option("#search-type", "לא ידוע")
    assert page.locator("[data-recipe-id]:visible").count() == 1


def test_a_type_set_on_the_recipe_page_finds_the_recipe_in_the_home_page_filter(page):
    """Regression: the new type appeared in the filter dropdown but the recipe was not found."""
    store = {"state": {"overrides": {}, "custom": []}, "revision": 1, "types": []}

    def recipe_types(route):
        if route.request.method == "POST":
            store["types"].append(route.request.post_data_json["name"])
            route.fulfill(status=201, json={"id": len(store["types"]), "name": store["types"][-1]})
        else:
            route.fulfill(json=[{"id": i, "name": name} for i, name in enumerate(store["types"])])

    def recipe_state(route):
        if route.request.method == "PUT":
            body = route.request.post_data_json
            if not valid_state(body["state"]):  # mirror the server, which answers 400
                route.fulfill(status=400, json={"error": "Invalid recipe state"})
                return
            store["state"], store["revision"] = body["state"], store["revision"] + 1
            route.fulfill(json={"revision": store["revision"]})
        else:
            route.fulfill(json={"revision": store["revision"], "state": store["state"]})

    page.route(f"{BASE}/api/recipe-types", recipe_types)
    page.route(f"{BASE}/api/recipe-state", recipe_state)
    page.route(f"{BASE}/api/import-post", lambda route: route.fulfill(json={"status": "idle", "message": ""}))
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(
        content_type="text/html", body=render_html([_recipe()], "favicon.svg")))

    page.goto(f"{BASE}/index.html?recipe=r1")
    page.locator("#recipe-type").fill("מרק")
    page.locator("#recipe-type").press("Enter")
    page.wait_for_function("document.getElementById('save-status').textContent !== ''")

    page.goto(f"{BASE}/index.html")
    page.locator("#search-type").wait_for()
    page.select_option("#search-type", "מרק")
    assert page.locator("[data-recipe-id]:visible").count() == 1


def test_source_filter_uses_unknown_for_recipes_from_other_sites(page):
    """The filter option and the stored source are both "unknown"."""
    other = Recipe(
        id="r2", image_url="", caption="Jam", timestamp_utc="2026-08-25T12:00:00Z",
        title="Jam", recipe_url="https://example.com/jam", recipe_name="Jam", source="unknown",
    )
    _open_recipe_page(page, [])
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(
        content_type="text/html", body=render_html([_recipe(), other], "favicon.svg")))
    page.goto(f"{BASE}/index.html")
    page.locator("#search-source").wait_for()

    options = page.locator("#search-source option")
    assert options.evaluate_all("els => els.map(e => e.value)") == ["", "lizapanelim", "unknown"]
    assert "אחר" not in options.all_inner_texts()

    page.select_option("#search-source", "unknown")
    assert page.locator("[data-recipe-id]:visible").evaluate_all("els => els.map(e => e.dataset.recipeId)") == ["r2"]
    page.select_option("#search-source", "lizapanelim")
    assert page.locator("[data-recipe-id]:visible").evaluate_all("els => els.map(e => e.dataset.recipeId)") == ["r1"]


def test_saving_existing_custom_instagram_recipe_triggers_import_and_updates_source(page):
    """Regression: a custom-... entry with an Instagram URL must re-import on save,
    replacing the custom id with the real shortcode and setting the correct source profile."""
    custom_id = "custom-1234567890-abc"
    custom_recipe = Recipe(
        id=custom_id, image_url="", caption="Reel Recipe", timestamp_utc="2026-08-24T12:00:00Z",
        title="Reel Recipe", recipe_url="https://www.instagram.com/reel/SomeShortcode/",
        recipe_name="", source="unknown", source_name="", added_via="manual",
    )
    custom_recipe.post = Post(
        shortcode=custom_id, url="https://www.instagram.com/reel/SomeShortcode/",
        typename="GraphReel", is_video=True,
    )
    current_state = [{"overrides": {}, "custom": []}]
    import_calls = []
    puts = []

    def recipe_state(route):
        if route.request.method == "PUT":
            puts.append(route.request.post_data_json)
            current_state[0] = route.request.post_data_json["state"]
            route.fulfill(json={"revision": 2})
        else:
            route.fulfill(json={"revision": 1, "state": current_state[0]})

    def do_import(route):
        import_calls.append(route.request.post_data_json)
        route.fulfill(json={"id": "SomeShortcode", "source": "otherchef"})

    _open_recipe_page(page, [])
    page.route(f"{BASE}/api/recipe-state", recipe_state)
    page.route(f"{BASE}/api/import-instagram-url", do_import)
    page.route(f"{BASE}/index.html*", lambda route: route.fulfill(
        content_type="text/html", body=render_html([_recipe(), custom_recipe], "favicon.svg")))
    page.goto(f"{BASE}/index.html?recipe={custom_id}")
    page.locator("#recipe-title").wait_for()
    assert page.locator("#recipe-title").input_value() == "Reel Recipe"

    # The replacement reloads the page; expect_navigation would also fire on the earlier history.replaceState.
    with page.expect_event("load", timeout=8000):
        page.locator("#recipe-form button[type=submit]").click()

    assert import_calls == [{"url": "https://www.instagram.com/reel/SomeShortcode/"}]
    assert puts[-1]["replaces"] == {"id": custom_id, "by": "SomeShortcode"}
    saved = current_state[0]
    assert not any(r["id"] == custom_id for r in saved.get("custom", []))
    assert "SomeShortcode" in saved.get("overrides", {})
    assert saved["overrides"]["SomeShortcode"]["source"] == "otherchef"


def test_new_recipe_resolves_instagram_image_when_source_url_is_entered(page):
    """A new manual recipe should show its Instagram image before Save and use the imported id."""
    calls = _open_recipe_page(page, [])
    imports = []
    created = []

    def do_import(route):
        imports.append(route.request.post_data_json)
        route.fulfill(json={
            "id": "NewShortcode",
            "source": "otherchef",
            "sourceName": "Other Chef",
            "imageUrl": "https://images.example/new-recipe.jpg",
        })

    page.route(f"{BASE}/api/import-instagram-url", do_import)
    page.route(f"{BASE}/api/recipes", lambda route: (
        created.append(route.request.post_data_json), route.fulfill(status=201, json={"id": "custom-id"})
    ))
    page.locator("#close-recipe-page").click()
    page.locator("#add-recipe").click()
    page.locator("#recipe-title").fill("New recipe")
    page.locator("#source-url").fill("https://www.instagram.com/reels/NewShortcode/")

    page.wait_for_function("document.getElementById('image-url').value !== ''")
    assert page.locator("#image-url").input_value() == "https://images.example/new-recipe.jpg"
    page.locator("#recipe-form button[type=submit]").click()
    page.wait_for_function("document.getElementById('save-status').textContent !== ''")

    assert imports == [{"url": "https://www.instagram.com/reels/NewShortcode/"}]
    assert created == []
    saved = calls["state_puts"][-1]["state"]["overrides"]["NewShortcode"]
    assert saved["imageUrl"] == "https://images.example/new-recipe.jpg"
    assert saved["source"] == "otherchef"


def test_rate_limited_instagram_url_shows_the_hourly_limit_and_saves_a_manual_recipe(page):
    """A rate-limited URL import explains the wait, and the recipe is still saved with its link."""
    import json

    from cookbook.i18n import LOCALES

    url = "https://www.instagram.com/reels/NewShortcode/"
    # _open_recipe_page renders the Hebrew page, so the Hebrew text is the one shown.
    message = LOCALES["he"].strings["reimport_source_rate_limited"]
    calls = _open_recipe_page(page, [])
    created = []

    def rate_limited(route):
        route.fulfill(status=503, json={"error": "Instagram's rate limit is still in effect.", "code": "rate_limited"})

    page.route(f"{BASE}/api/import-instagram-url", rate_limited)
    page.route(f"{BASE}/api/recipes", lambda route: (
        created.append(route.request.post_data_json), route.fulfill(status=201, json={"id": "custom-id"})
    ))
    page.locator("#close-recipe-page").click()
    page.locator("#add-recipe").click()
    page.locator("#recipe-title").fill("New recipe")
    page.locator("#source-url").fill(url)

    page.wait_for_function("document.getElementById('save-status').textContent === " + json.dumps(message))
    page.locator("#recipe-form button[type=submit]").click()
    page.wait_for_timeout(500)

    assert url in json.dumps([calls["state_puts"], created])
