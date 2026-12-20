"""Browser checks for the editor's full-search button, with the page's requests sent to the real server handler."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import pytest
from instagram_fakes import (
    TOKEN,
    USERNAME,
    FakeGraph,
    error_body,
    json_response,
    make_item,
)
from playwright.sync_api import expect
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cookbook import instagram_api, recipe_photo_fetch, server
from cookbook.database import Base, session_scope
from cookbook.i18n import Translator
from cookbook.models import Post, Recipe
from cookbook.post_repository import load_recipes
from cookbook.profile_import_repository import set_backfill_complete
from cookbook.rating_repository import get_rating, set_rating
from cookbook.recipe_state_repository import load_recipe_state, save_recipe_state
from cookbook.site_pages import render_html, render_notes_html

BASE = "http://cookbook.test"
DEEP = "https://www.instagram.com/p/Sc0101/"
MISSING = "https://www.instagram.com/p/Sc9999/"
TOP = "https://www.instagram.com/p/Sc0001/"
ONE_MORE = "https://www.instagram.com/p/Sc0002/"
WAFFLES = "https://www.instagram.com/p/Sc0102/"
TEXT = Translator("en")


@pytest.fixture
def factory(tmp_path):
    # A file, not ":memory:": the server may touch the database from another thread, and each in-memory connection is its own empty database.
    engine = create_engine(f"sqlite:///{tmp_path / 'cookbook.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / "cookbook.toml").write_text(f'username = "{USERNAME}"\nreverse = true\nenv_file = ".env"\n', encoding="utf-8")
    (tmp_path / ".env").write_text(f"INSTAGRAM_API_TOKEN={TOKEN}\n", encoding="utf-8")
    monkeypatch.setenv("INSTAGRAM_API_TOKEN", "")
    monkeypatch.setattr(recipe_photo_fetch, "_fetch", lambda url: b"\xff\xd8synthetic-photo")
    return tmp_path


def _profile(monkeypatch, numbers=range(1, 108)) -> FakeGraph:
    graph = FakeGraph([make_item(n) for n in numbers])
    monkeypatch.setattr(instagram_api, "_default_transport", graph)
    return graph


def _store_posts(factory, numbers, *, complete: bool = True) -> None:
    """Stored posts with their recipes, and the profile marker that turns on the early stop."""

    with session_scope(factory) as session:
        for n in numbers:
            shortcode = f"Sc{n:04d}"
            session.add(Post(shortcode=shortcode, url=f"https://www.instagram.com/p/{shortcode}/",
                             typename="GraphImage", is_video=False, is_recipe=True))
            session.add(Recipe(id=shortcode, image_url="", caption="", timestamp_utc="2026-12-01T00:00:00+00:00",
                               title="", source=USERNAME, added_via="instagram"))
    set_backfill_complete(factory, USERNAME, complete)


def _add_manual(factory, recipe_id: str, title: str) -> None:
    with session_scope(factory) as session:
        session.add(Recipe(id=recipe_id, image_url="", caption="", timestamp_utc="2026-12-02T00:00:00+00:00",
                           title=title, source="unknown", added_via="manual"))


def _dispatch(handler_type, method: str, path: str, body: bytes) -> tuple[int, Any]:
    """Run one request through the real handler and return its (status, payload)."""

    replies: list[tuple[int, Any]] = []
    handler = object.__new__(handler_type)
    handler._json_response = lambda status, payload: replies.append((status, payload))
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(body)
    handler.path = path
    getattr(handler, f"do_{method}")()
    return replies.pop()


@dataclass
class _Served:
    """The page's requests. While ``hold`` is set, imports wait for ``release``; while ``hold_saves`` is set, saves wait for ``release_saves``."""

    imports: list[dict] = field(default_factory=list)
    hold: bool = False
    held: list[Callable[[], None]] = field(default_factory=list)
    saves: int = 0
    hold_saves: bool = False
    held_saves: list[Callable[[], None]] = field(default_factory=list)
    hold_pages: bool = False
    held_pages: list[Callable[[], None]] = field(default_factory=list)
    loads: int = 0  # page loads served, so each reload adds one

    def release(self, count: int | None = None) -> None:
        """Let the first ``count`` held imports reach the server; all of them by default."""

        sends, self.held = self.held[:count], self.held[count:]
        for send in sends:
            send()

    def release_saves(self) -> None:
        sends, self.held_saves = self.held_saves, []
        for send in sends:
            send()

    def release_pages(self) -> None:
        sends, self.held_pages = self.held_pages, []
        for send in sends:
            send()


def _serve(page, root, factory) -> _Served:
    """Route the page to the real server; record the bodies of the import requests it sends."""

    handler_type = server.make_handler(root, factory)
    served = _Served()

    def answer(route, method: str, path: str, body: bytes) -> None:
        status, payload = _dispatch(handler_type, method, path, body)
        route.fulfill(status=status, json=payload)

    def api(route) -> None:
        request = route.request
        body = request.post_data_buffer or b""
        path = urlsplit(request.url).path
        is_import = path == "/api/import-instagram-url" and request.method == "POST"
        if is_import:
            served.imports.append(json.loads(body))
        if request.method == "PUT":
            served.saves += 1
        waiting = served.held if is_import and served.hold else served.held_saves if request.method == "PUT" and served.hold_saves else None
        if waiting is not None:
            waiting.append(lambda: answer(route, request.method, path, body))
            return
        answer(route, request.method, path, body)

    page.route(f"{BASE}/api/import-instagram-url", api)
    page.route(f"{BASE}/api/recipe-state", api)
    page.route(f"{BASE}/api/recipe-types", lambda route: route.fulfill(json=[]))
    page.route(f"{BASE}/api/import-post", lambda route: route.fulfill(json={"status": "idle", "message": ""}))
    def page_html(route) -> None:
        # A held page stands in for a reload that is still loading: the old page keeps running until the new one arrives.
        if served.hold_pages:
            served.held_pages.append(lambda: page_html(route))
            return
        served.loads += 1
        route.fulfill(
            content_type="text/html",
            body=render_html(load_recipes(factory, reverse=True), "favicon.svg"),
        )

    page.route(f"{BASE}/index.html*", page_html)
    return served


def _wait_for_held(page, served: _Served) -> None:
    """Let the page send its import request; the reply is then held in the route."""

    for _ in range(200):
        if served.held:
            return
        page.wait_for_timeout(25)
    raise AssertionError("the page did not send the import request")


def _wait_for_imports(page, served: _Served, count: int) -> None:
    for _ in range(200):
        if len(served.imports) >= count:
            return
        page.wait_for_timeout(25)
    raise AssertionError("the page did not send the import request")


def _wait_for_saves(page, served: _Served) -> None:
    for _ in range(200):
        if served.held_saves:
            return
        page.wait_for_timeout(25)
    raise AssertionError("the page did not save")


def _settle(page) -> None:
    """Give the page time to handle a released reply before asserting that nothing changed."""

    page.wait_for_timeout(500)


def _open_card(page, title: str) -> None:
    # The grid hides the edit button by CSS; the grid's own click listener is what opens the editor.
    page.locator("#recipe-grid .card", has_text=title).locator(".edit-recipe").dispatch_event("click")


HOLD_BACK = """
(() => {
  const back = history.back.bind(history);
  let held = null;
  history.back = () => { held = back; };
  window.__releaseBack = () => { const run = held; held = null; if (run) run(); };
})()
"""


def _hold_back(page) -> None:
    """Make history.back() wait for __releaseBack(), so the popstate of a popup close stays pending."""

    page.evaluate(HOLD_BACK)


def _click_grid_link_on_close(page, recipe_id: str) -> None:
    """Click the recipe's grid link as its popup closes: the Back is still pending, so the click is queued."""

    selector = json.dumps(f'[data-recipe-id="{recipe_id}"] a[data-open-recipe]')
    page.evaluate(
        "document.getElementById('recipe-page').addEventListener('close', () => "
        f"document.querySelector({selector}).click(), {{ once: true }})"
    )


def _open_popup(page, title: str) -> None:
    page.locator("#recipe-grid .card", has_text=title).locator("a[data-open-recipe]").first.click()
    page.wait_for_function("document.getElementById('recipe-page').open")


def test_new_recipe_from_a_deep_link_runs_the_full_search_on_one_click_and_saves_it(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    _profile(monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    page.locator("#recipe-title").fill("Cake")
    page.locator("#source-url").fill(DEEP)

    expect(page.locator("#full-search")).to_be_visible()
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_not_recent"))
    # The click blurs the link field first; that must not start a second lookup and hide the button.
    page.locator("#full-search").click()
    expect(page.locator("#full-search")).to_be_hidden()
    expect(page.locator("#save-status")).to_have_text("")
    assert served.imports == [{"url": DEEP}, {"url": DEEP, "fullSearch": True}]

    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_function("!document.getElementById('recipe-dialog').open")
    with factory() as session:
        assert session.get(Recipe, "Sc0101") is not None
    assert load_recipe_state(factory)["state"]["overrides"]["Sc0101"]["title"] == "Cake"


def test_refresh_of_a_manual_recipe_full_searches_with_replaces_and_replaces_it(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": DEEP}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    page.locator("#reimport-source").click()
    expect(page.locator("#full-search")).to_be_visible()
    with page.expect_navigation():
        page.locator("#full-search").click()

    assert served.imports == [
        {"url": DEEP},
        {"url": DEEP, "fullSearch": True},
    ]
    with factory() as session:
        assert session.get(Recipe, "m1") is None
        assert session.get(Recipe, "Sc0101") is not None


def test_no_button_after_a_plain_not_found(page, root, factory, monkeypatch):
    _profile(monkeypatch)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    page.locator("#source-url").fill(MISSING)
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_failed"))
    expect(page.locator("#full-search")).to_be_hidden()


def test_no_button_after_a_rate_limit(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    graph = _profile(monkeypatch)
    graph.plan(json_response(error_body(4), 400), when="business_discovery")
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    page.locator("#source-url").fill(DEEP)
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_rate_limited"))
    expect(page.locator("#full-search")).to_be_hidden()


def test_button_goes_away_when_the_link_is_edited(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    _profile(monkeypatch)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    page.locator("#source-url").fill(DEEP)
    expect(page.locator("#full-search")).to_be_visible()
    page.locator("#source-url").fill("https://example.com/recipe/")
    expect(page.locator("#full-search")).to_be_hidden()


def test_button_goes_away_when_another_recipe_is_opened(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    _profile(monkeypatch)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    page.locator("#source-url").fill(DEEP)
    expect(page.locator("#full-search")).to_be_visible()
    page.locator("#cancel-recipe").click()
    page.locator("#add-recipe").click()
    expect(page.locator("#full-search")).to_be_hidden()


def test_refresh_locks_the_editor_until_it_finishes_and_cancel_still_works(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": TOP}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)

    for control in ("#recipe-title", "#recipe-type", "#source-url", "#recipe-instructions", "#add-ingredient",
                    "#reimport-source", "#delete-recipe", "#not-recipe"):
        expect(page.locator(control)).to_be_disabled()
    expect(page.get_by_role("button", name="Save", exact=True)).to_be_disabled()
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_loading"))
    expect(page.locator("#cancel-recipe")).to_be_focused()
    # Submitting the form, as Enter in a field would, must not save while the editor is locked.
    page.evaluate("document.getElementById('recipe-form').requestSubmit()")
    _settle(page)
    assert served.saves == 0

    page.locator("#cancel-recipe").click()
    page.wait_for_function("!document.getElementById('recipe-dialog').open")
    assert served.imports == [{"url": TOP}]


def test_late_lookup_clears_loading_text_when_the_link_becomes_empty(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n not in (1, 101)])
    _profile(monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    served.hold = True
    page.locator("#source-url").fill(DEEP)
    _wait_for_held(page, served)
    page.locator("#source-url").fill("https://example.com/recipe/")
    expect(page.locator("#save-status")).to_have_text("")
    served.release()
    _settle(page)

    expect(page.locator("#save-status")).to_have_text("")
    expect(page.locator("#full-search")).to_be_hidden()


@pytest.mark.parametrize("link", [TOP, DEEP], ids=["found", "stopped-early"])
def test_late_lookup_for_the_same_link_does_not_fill_another_editor(page, root, factory, monkeypatch, link):
    # Sc0001 is unstored and on the first page (found); DEEP is unstored and stops the search early.
    _store_posts(factory, [n for n in range(2, 108) if n != 101])
    _profile(monkeypatch)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    served.hold = True
    page.locator("#source-url").fill(link)
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    page.locator("#add-recipe").click()
    # Set without firing input events, so the new editor does not start its own lookup.
    page.evaluate(f"document.getElementById('source-url').value = {json.dumps(link)}")
    served.release()
    _settle(page)

    expect(page.locator("#recipe-title")).to_have_value("")
    expect(page.locator("#save-status")).to_have_text("")
    expect(page.locator("#full-search")).to_be_hidden()


def test_late_refresh_failure_does_not_touch_the_editor_that_is_open(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": DEEP},
        "m2": {"id": "m2", "sourceUrl": WAFFLES},
    }, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    _open_card(page, "Waffles")
    served.release()
    _settle(page)

    expect(page.locator("#save-status")).to_have_text("")
    expect(page.locator("#full-search")).to_be_hidden()
    expect(page.locator("#reimport-source")).to_be_enabled()


def test_late_refresh_success_keeps_the_open_editor_and_reloads_when_it_closes(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP},
        "m2": {"id": "m2", "title": "Waffles"},
    }, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    _open_card(page, "Waffles")
    page.locator("#recipe-title").fill("Soup")
    served.release()
    _settle(page)

    # The import is stored, but the unsaved edit in the open editor survives and the page has not reloaded.
    expect(page.locator("#recipe-title")).to_have_value("Soup")
    with factory() as session:
        assert session.get(Recipe, "Sc0001") is not None

    with page.expect_navigation():
        page.get_by_role("button", name="Save", exact=True).click()
    with factory() as session:
        assert session.get(Recipe, "m1") is None
        assert session.get(Recipe, "Sc0001") is not None
    state = load_recipe_state(factory)["state"]
    assert state["overrides"]["m2"]["title"] == "Soup"
    assert "m1" not in state["overrides"]
    assert "Sc0001" in state["order"]



DETAILS = {
    "type": "Desserts",
    "notes": "my notes",
    "instructions": "mix",
    "ingredients": [{"name": "flour", "varieties": "", "amount": "1"}],
}


def _assert_imported_in_place(state: dict, imported: str, replaced: str, order_start: list[str], details=DETAILS) -> None:
    """The imported recipe keeps the replaced one's details and its place in the order."""

    assert {key: state["overrides"][imported][key] for key in details} == details
    assert replaced not in state["overrides"]
    assert state["order"][: len(order_start)] == order_start
    assert replaced not in state["order"]


def test_refresh_then_switching_recipes_keeps_the_imported_details_and_position(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {
        "overrides": {"m1": {"id": "m1", "sourceUrl": TOP, **DETAILS}, "m2": {"id": "m2", "title": "Waffles"}},
        "custom": [],
        "order": ["Sc0002", "m1", "m2"],
    }, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    _open_card(page, "Waffles")
    page.locator("#recipe-title").fill("Soup")
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        served.release()

    # The open editor keeps its unsaved edit, and the page has not reloaded yet.
    expect(page.locator("#recipe-title")).to_have_value("Soup")
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001", "m2"])
    with factory() as session:
        assert session.get(Recipe, "m1") is None

    with page.expect_navigation():
        page.get_by_role("button", name="Save", exact=True).click()
    assert load_recipe_state(factory)["state"]["overrides"]["m2"]["title"] == "Soup"


def test_refresh_with_the_editor_open_keeps_the_imported_details_and_position(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {
        "overrides": {"m1": {"id": "m1", "sourceUrl": TOP, **DETAILS}},
        "custom": [],
        "order": ["Sc0002", "m1"],
    }, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    with page.expect_navigation():
        served.release()

    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])
    with factory() as session:
        assert session.get(Recipe, "m1") is None


def test_a_failed_refresh_unlocks_the_editor_and_full_search_runs_on_one_click(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": DEEP}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    expect(page.locator("#recipe-title")).to_be_disabled()
    served.hold = False
    served.release()

    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_not_recent"))
    expect(page.locator("#full-search")).to_be_visible()
    expect(page.locator("#recipe-title")).to_be_enabled()
    expect(page.locator("#reimport-source")).to_be_enabled()
    expect(page.get_by_role("button", name="Save", exact=True)).to_be_enabled()
    with page.expect_navigation():
        page.locator("#full-search").click()

    assert served.imports == [
        {"url": DEEP},
        {"url": DEEP, "fullSearch": True},
    ]
    with factory() as session:
        assert session.get(Recipe, "m1") is None
        assert session.get(Recipe, "Sc0101") is not None


def test_reopening_a_recipe_during_its_refresh_opens_it_locked_and_the_success_leaves_nothing_behind(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": TOP, **DETAILS}}, "custom": [], "order": ["Sc0002", "m1"]}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()

    _open_card(page, "Pancakes")
    expect(page.locator("#recipe-title")).to_be_disabled()
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_loading"))
    with page.expect_navigation():
        served.release()

    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])
    with factory() as session:
        assert session.get(Recipe, "m1") is None


def test_reopening_a_recipe_during_its_failed_refresh_unlocks_it_and_full_search_runs_on_one_click(page, root, factory, monkeypatch):
    _store_posts(factory, [n for n in range(1, 108) if n != 101])
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": DEEP}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()

    _open_card(page, "Pancakes")
    expect(page.locator("#recipe-title")).to_be_disabled()
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_loading"))
    served.hold = False
    served.release()

    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_not_recent"))
    expect(page.locator("#full-search")).to_be_visible()
    expect(page.locator("#recipe-title")).to_be_enabled()
    expect(page.locator("#reimport-source")).to_be_enabled()
    with page.expect_navigation():
        page.locator("#full-search").click()
    assert served.imports == [
        {"url": DEEP},
        {"url": DEEP, "fullSearch": True},
    ]


def test_two_refreshes_in_flight_each_only_touch_their_own_editor(page, root, factory, monkeypatch):
    _store_posts(factory, range(3, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP, **DETAILS},
        "m2": {"id": "m2", "sourceUrl": ONE_MORE, "title": "Waffles"},
    }, "custom": [], "order": ["Sc0003", "m1", "m2"]}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    _open_card(page, "Waffles")
    page.locator("#reimport-source").click()
    _wait_for_imports(page, served, 2)
    expect(page.locator("#recipe-title")).to_be_disabled()

    served.release(1)
    _settle(page)
    # The Pancakes refresh finished while Waffles is open: Waffles stays locked with its own status.
    expect(page.locator("#recipe-title")).to_be_disabled()
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_loading"))
    with page.expect_navigation():
        served.release(1)

    state = load_recipe_state(factory)["state"]
    assert {key: state["overrides"]["Sc0001"][key] for key in DETAILS} == DETAILS
    assert "Sc0002" in state["overrides"]
    assert "m1" not in state["overrides"] and "m2" not in state["overrides"]
    assert state["order"][1:3] == ["Sc0001", "Sc0002"]


def test_notes_typed_in_the_popup_during_a_refresh_are_kept_and_the_page_reloads_without_the_old_id(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": TOP, **DETAILS}}, "custom": [], "order": ["Sc0002", "m1"]}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#recipe-grid .card", has_text="Pancakes").locator("a[data-open-recipe]").first.click()
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    # The note is saved before the import's reply reaches the server, as it would be in use.
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.locator("#recipe-page-card .recipe-notes textarea").fill("Typed during refresh")
    # expect_navigation would also match the same-document replaceState that drops the old id from the URL; wait for the reload.
    with page.expect_event("load"):
        served.release()

    assert "m1" not in page.url
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"],
                              details={**DETAILS, "notes": "Typed during refresh"})


def test_notes_typed_after_a_replacing_refresh_do_not_save_to_the_old_id(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": TOP, **DETAILS}}, "custom": [], "order": ["Sc0002", "m1"]}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#recipe-grid .card", has_text="Pancakes").locator("a[data-open-recipe]").first.click()
    served.hold = True
    served.hold_saves = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    served.release()
    _wait_for_saves(page, served)
    saves = served.saves

    # The import is stored and its save is waiting; a note typed now must not be saved under the replaced id.
    page.locator("#recipe-page-card .recipe-notes textarea").fill("Too late")
    _settle(page)
    assert served.saves == saves
    served.hold_saves = False
    served.hold_pages = True
    served.release_saves()
    for _ in range(200):
        if served.held_pages:
            break
        page.wait_for_timeout(25)
    _settle(page)
    # The old page is still running while its reload is held; a late note must not be saved at all.
    assert served.saves == saves
    served.hold_pages = False
    with page.expect_navigation():
        served.release_pages()

    state = load_recipe_state(factory)["state"]
    assert "m1" not in state["overrides"]
    assert "Too late" not in json.dumps(state)


def test_a_lookup_in_flight_when_refresh_is_clicked_does_not_fill_or_overwrite_the_locked_editor(page, root, factory, monkeypatch):
    _store_posts(factory, range(3, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": TOP}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#source-url").fill(ONE_MORE)
    _wait_for_held(page, served)
    page.locator("#reimport-source").click()
    _wait_for_imports(page, served, 2)
    expect(page.locator("#recipe-title")).to_be_disabled()

    served.release(1)  # the lookup's reply arrives while the Refresh runs
    _settle(page)
    expect(page.locator("#save-status")).to_have_text(TEXT.text("reimport_source_loading"))
    expect(page.locator("#recipe-title")).to_have_value("Pancakes")
    with page.expect_navigation():
        served.release(1)
    assert served.imports[1] == {"url": ONE_MORE}


def test_a_failed_save_after_a_refresh_is_shown_on_the_page(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": TOP}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    _open_card(page, "Waffles")
    # Another tab saves the recipes first, so this page's save conflicts when the refresh finishes.
    current = load_recipe_state(factory)
    save_recipe_state(factory, current["state"], current["revision"])
    served.release()

    _settle(page)
    page.locator("#cancel-recipe").click()
    expect(page.get_by_text(TEXT.text("recipes_conflict"), exact=True)).to_be_visible()
    expect(page.locator("#save-status")).to_have_text("")


def test_a_failed_save_with_the_editor_open_shows_the_error_and_does_not_reload(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "sourceUrl": TOP}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    # Another tab saves first, so this page's save conflicts when the refresh finishes.
    current = load_recipe_state(factory)
    save_recipe_state(factory, current["state"], current["revision"])
    served.release()

    expect(page.locator("#save-status")).to_have_text(TEXT.text("recipes_conflict"))
    expect(page.locator("#recipe-title")).to_be_enabled()
    _settle(page)
    expect(page.locator("#save-status")).to_have_text(TEXT.text("recipes_conflict"))


CAPTION = "First line\r\n\r\n  Second line, 2 cups flour  \r\n#hashtag https://example.com/x <b>bold</b> </script>"
CAPTION_LF = CAPTION.replace("\r\n", "\n")
NEW_CAPTION = "Refreshed caption\nLine two"


def _profile_with_caption(monkeypatch, caption: str) -> None:
    items = [make_item(n) for n in range(1, 108)]
    items[0] = make_item(1, caption=caption)
    monkeypatch.setattr(instagram_api, "_default_transport", FakeGraph(items))


def _store_captioned(factory, caption: str, *, title: str = "Cake") -> None:
    """A stored Instagram recipe, Sc0001, whose caption is kept exactly as given."""

    with session_scope(factory) as session:
        session.add(Post(shortcode="Sc0001", url=TOP, typename="GraphImage", is_video=False, is_recipe=True))
        session.add(Recipe(id="Sc0001", image_url="", caption=caption, timestamp_utc="2026-12-01T00:00:00+00:00",
                           title=title, source=USERNAME, added_via="instagram"))


def _override(factory, recipe_id: str) -> dict:
    return load_recipe_state(factory)["state"]["overrides"][recipe_id]


def _stored_caption(factory, recipe_id: str) -> str:
    with factory() as session:
        return session.get(Recipe, recipe_id).caption


def _wait_for_dialog_closed(page) -> None:
    page.wait_for_function("!document.getElementById('recipe-dialog').open")


def test_refresh_of_a_manual_recipe_keeps_its_own_fields_and_does_not_parse_the_caption(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile_with_caption(monkeypatch, CAPTION)
    _add_manual(factory, "m1", "Pancakes")
    save_recipe_state(factory, {"overrides": {"m1": {
        "id": "m1", "sourceUrl": TOP, "title": "Pancakes", "ingredients": [], "instructions": "  ",
        "type": "Desserts", "notes": "my notes",
    }}, "custom": [], "order": ["Sc0002", "m1"]}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    with page.expect_navigation():
        page.locator("#reimport-source").click()

    imported = _override(factory, "Sc0001")
    assert (imported["title"], imported["type"], imported["notes"]) == ("Pancakes", "Desserts", "my notes")
    assert not imported.get("ingredients")
    assert not imported.get("instructions", "").strip()
    assert "caption" not in imported
    assert _stored_caption(factory, "Sc0001") == CAPTION


def test_the_popup_shows_the_caption_exactly_as_stored(page, root, factory):
    _store_captioned(factory, CAPTION)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_popup(page, "Cake")
    expect(page.locator("#recipe-caption")).to_have_value(CAPTION_LF)
    assert page.evaluate("document.querySelectorAll('b').length") == 0


@pytest.mark.parametrize("change", ["title", "type", "note"])
def test_saving_without_touching_the_caption_stores_no_caption_edit(page, root, factory, change):
    _store_captioned(factory, CAPTION)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    if change == "note":
        _open_popup(page, "Cake")
        page.locator("#recipe-page .recipe-notes summary").click()
        with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
            page.locator("#recipe-page-card .recipe-notes textarea").fill("A note")
    else:
        _open_card(page, "Cake")
        page.locator("#recipe-title" if change == "title" else "#recipe-type").fill(
            "Renamed" if change == "title" else "Desserts")
        with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
            page.get_by_role("button", name="Save", exact=True).click()
        _wait_for_dialog_closed(page)

    assert "caption" not in _override(factory, "Sc0001")
    assert _stored_caption(factory, "Sc0001") == CAPTION


def test_an_edited_caption_shows_after_reload_and_the_original_stays(page, root, factory):
    _store_captioned(factory, CAPTION)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Cake")
    page.locator("#recipe-caption").fill("My version\nWith more")
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)
    assert _override(factory, "Sc0001")["caption"] == "My version\nWith more"
    assert _stored_caption(factory, "Sc0001") == CAPTION

    page.goto(f"{BASE}/index.html")
    _open_popup(page, "Cake")
    expect(page.locator("#recipe-caption")).to_have_value("My version\nWith more")
    page.locator("#recipe-page .recipe-notes summary").click()
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.locator("#recipe-page-card .recipe-notes textarea").fill("Later note")
    assert _override(factory, "Sc0001")["caption"] == "My version\nWith more"
    assert _override(factory, "Sc0001")["notes"] == "Later note"


def test_refresh_updates_the_original_and_keeps_the_edit_until_the_field_is_cleared(page, root, factory, monkeypatch):
    _store_captioned(factory, CAPTION)
    _profile_with_caption(monkeypatch, NEW_CAPTION)
    save_recipe_state(factory, {"overrides": {"Sc0001": {"id": "Sc0001", "caption": "My edit"}}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Cake")
    with page.expect_navigation():
        page.locator("#reimport-source").click()
    assert _stored_caption(factory, "Sc0001") == NEW_CAPTION
    assert _override(factory, "Sc0001")["caption"] == "My edit"

    _open_card(page, "Cake")
    expect(page.locator("#recipe-caption")).to_have_value("My edit")
    page.locator("#recipe-caption").fill("")
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)
    assert "caption" not in _override(factory, "Sc0001")

    page.goto(f"{BASE}/index.html")
    _open_card(page, "Cake")
    expect(page.locator("#recipe-caption")).to_have_value(NEW_CAPTION)


def test_a_caption_over_the_limit_is_refused_before_any_request(page, root, factory):
    _store_captioned(factory, CAPTION)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Cake")
    too_long = "a" * 10_001
    page.locator("#recipe-caption").fill(too_long)
    saves = served.saves
    page.get_by_role("button", name="Save", exact=True).click()

    expect(page.locator("#save-status")).to_have_text(TEXT.text("caption_too_long").replace("{limit}", "10000"))
    _settle(page)
    assert served.saves == saves
    assert served.imports == []
    assert page.locator("#recipe-caption").input_value() == too_long
    assert page.evaluate("document.getElementById('recipe-dialog').open") is True


def test_adding_a_post_by_link_fills_the_blank_title_and_shows_the_original_caption(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile_with_caption(monkeypatch, CAPTION)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    page.locator("#source-url").fill(TOP)
    expect(page.locator("#recipe-title")).to_have_value("First line")
    loads = served.loads
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)

    assert "caption" not in _override(factory, "Sc0001")
    _open_popup(page, "First line")
    expect(page.locator("#recipe-caption")).to_have_value(CAPTION_LF)
    assert served.loads == loads


@pytest.mark.parametrize("path", ["refresh", "save"])
@pytest.mark.parametrize("case, manual_caption, typed, imported_edit, expected", [
    ("typed-text-is-kept", "", "Typed text", None, "Typed text"),
    ("same-as-instagram-stores-no-edit", CAPTION, None, None, None),
    ("imported-edit-is-kept", "", None, "Imported edit", "Imported edit"),
    ("both-texts-are-kept", "", "Typed text", "Imported edit", "Imported edit\n\nTyped text"),
    ("manual-original-is-carried-over", "Manual text", None, None, "Manual text"),
])
def test_replacing_a_manual_recipe_with_an_import_keeps_the_text_shown(
        page, root, factory, monkeypatch, path, case, manual_caption, typed, imported_edit, expected):
    _store_posts(factory, range(2, 108))
    _profile_with_caption(monkeypatch, CAPTION)
    _add_manual(factory, "m1", "Pancakes")
    with session_scope(factory) as session:
        session.get(Recipe, "m1").caption = manual_caption
    overrides = {"m1": {"id": "m1", "sourceUrl": TOP, "title": "Pancakes"}}
    if path == "refresh" and typed:
        overrides["m1"]["caption"] = typed  # Refresh discards unsaved typing, so the text is saved first.
    if imported_edit:
        overrides["Sc0001"] = {"id": "Sc0001", "caption": imported_edit}
    save_recipe_state(factory, {"overrides": overrides, "custom": [], "order": ["Sc0002", "m1"]}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    if path == "refresh":
        with page.expect_navigation():
            page.locator("#reimport-source").click()
    else:
        if typed and not overrides["m1"].get("caption"):
            page.locator("#recipe-caption").fill(typed)
        with page.expect_navigation():
            page.get_by_role("button", name="Save", exact=True).click()

    with factory() as session:
        assert session.get(Recipe, "m1") is None
    overrides = load_recipe_state(factory)["state"]["overrides"]
    assert "m1" not in overrides
    if expected is None:
        assert "caption" not in overrides["Sc0001"], case
    else:
        assert overrides["Sc0001"]["caption"] == expected, case


def test_a_note_saved_on_the_notes_page_keeps_the_caption_edit(page, root, factory):
    _store_captioned(factory, CAPTION)
    save_recipe_state(factory, {"overrides": {"Sc0001": {"id": "Sc0001", "caption": "My edit"}}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.route(f"{BASE}/notes.html*", lambda route: route.fulfill(
        content_type="text/html", body=render_notes_html(load_recipes(factory, reverse=True), "favicon.svg")))
    page.goto(f"{BASE}/notes.html?id=Sc0001")

    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.locator("#notes-grid textarea").fill("A note")
    assert served.saves == 1
    assert _override(factory, "Sc0001")["caption"] == "My edit"
    assert _override(factory, "Sc0001")["notes"] == "A note"


def _prerequisite_state(prerequisite: str) -> dict:
    return {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP, "title": "Pancakes"},
        "m2": {"id": "m2", "title": "Waffles", "prerequisiteId": prerequisite},
    }, "custom": [], "order": ["Sc0002", "m1", "m2"]}


def _assert_prerequisite_link_opens(page, recipe_id: str) -> None:
    """After the reload, the Waffles popup's prerequisite link still opens the imported recipe."""

    page.locator("#recipe-grid .card", has_text="Waffles").locator("a[data-open-recipe]").first.click()
    page.locator("#recipe-page-card .prerequisite-link").click()
    page.wait_for_function(f"new URLSearchParams(location.search).get('recipe') === {json.dumps(recipe_id)}")


def test_refresh_of_a_manual_recipe_moves_the_prerequisite_links_to_the_import(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, _prerequisite_state("m1"), 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    with page.expect_navigation():
        page.locator("#reimport-source").click()

    state = load_recipe_state(factory)["state"]
    assert state["overrides"]["m2"]["prerequisiteId"] == "Sc0001"
    _assert_prerequisite_link_opens(page, "Sc0001")


def test_the_replaced_recipe_is_never_its_own_prerequisite(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP, "title": "Pancakes", "prerequisiteId": "m1"},
        "m2": {"id": "m2", "title": "Waffles", "prerequisiteId": "m1"},
    }, "custom": [], "order": ["Sc0002", "m1", "m2"]}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    with page.expect_navigation():
        page.locator("#reimport-source").click()

    state = load_recipe_state(factory)["state"]
    assert state["overrides"]["Sc0001"]["prerequisiteId"] == ""
    assert state["overrides"]["m2"]["prerequisiteId"] == "Sc0001"


def test_saving_a_manual_recipe_with_an_instagram_link_moves_the_prerequisite_links(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, _prerequisite_state("m1") | {"overrides": {
        **_prerequisite_state("m1")["overrides"],
        "m1": {"id": "m1", "sourceUrl": TOP, "title": "Pancakes"},
    }}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    page.locator("#recipe-title").fill("Pancakes, edited")
    with page.expect_navigation():
        page.get_by_role("button", name="Save", exact=True).click()

    state = load_recipe_state(factory)["state"]
    assert "m1" not in state["overrides"]
    assert state["overrides"]["m2"]["prerequisiteId"] == "Sc0001"
    _assert_prerequisite_link_opens(page, "Sc0001")


@pytest.mark.parametrize("close", ["button", "escape", "back"])
def test_a_refresh_that_finishes_while_another_popup_is_open_ends_on_home_with_the_popup_closed(page, root, factory, monkeypatch, close):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP, **DETAILS},
        "m2": {"id": "m2", "title": "Waffles"},
    }, "custom": [], "order": ["Sc0002", "m1", "m2"]}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    page.locator("#recipe-grid .card", has_text="Waffles").locator("a[data-open-recipe]").first.click()
    served.release()
    _settle(page)

    with page.expect_event("load"):
        if close == "button":
            page.locator("#close-recipe-page").click()
        elif close == "escape":
            page.keyboard.press("Escape")
        else:
            page.go_back()
    assert page.evaluate("document.getElementById('recipe-page').open") is False
    assert "recipe=" not in page.url
    assert "Sc0001" in load_recipe_state(factory)["state"]["order"]


def test_a_popup_opened_directly_closes_to_home_and_stays_closed(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {"m2": {"id": "m2", "title": "Waffles"}}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html?recipe=m2")
    page.wait_for_function("document.getElementById('recipe-page').open")

    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    page.wait_for_function("!location.search.includes('recipe=')")


def test_ordinary_popup_browsing_keeps_history_as_on_main(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {"m1": {"id": "m1", "title": "Pancakes"}, "m2": {"id": "m2", "title": "Waffles"}}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    start = page.evaluate("history.length")

    for title in ("Pancakes", "Waffles", "Pancakes"):
        page.locator("#recipe-grid .card", has_text=title).locator("a[data-open-recipe]").first.click()
        page.wait_for_function("document.getElementById('recipe-page').open")
        page.locator("#close-recipe-page").click()
        page.wait_for_function("!document.getElementById('recipe-page').open && !location.search.includes('recipe=')")
    # Open and close leave no extra entries behind: each close goes back over its own open.
    assert page.evaluate("history.length") == start + 1

    # Forward reopens the popup that Back closed, as on main.
    page.go_forward()
    page.wait_for_function("document.getElementById('recipe-page').open")
    assert "recipe=m1" in page.url


@pytest.mark.parametrize("popup", ["own", "other"])
def test_a_popup_closed_while_the_refresh_save_is_held_reloads_once_on_home(page, root, factory, monkeypatch, popup):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP, **DETAILS},
        "m2": {"id": "m2", "title": "Waffles"},
    }, "custom": [], "order": ["Sc0002", "m1", "m2"]}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    # The Refresh is of Pancakes; its popup is either open, or the popup of another recipe is open while the Refresh runs.
    served.hold = True
    if popup == "own":
        _open_popup(page, "Pancakes")
    else:
        _open_card(page, "Pancakes")
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    if popup == "other":
        page.locator("#cancel-recipe").click()
        _open_popup(page, "Waffles")
    served.hold_saves = True
    served.release()
    _wait_for_saves(page, served)

    loads = served.loads
    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    # The reload waits for the save: none may start while the save is still held.
    _settle(page)
    assert served.loads == loads
    with page.expect_event("load"):
        served.release_saves()
    _settle(page)

    assert served.loads == loads + 1
    assert page.url == f"{BASE}/index.html"
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])


def test_popups_opened_while_a_refresh_is_in_flight_leave_no_history_behind(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    _add_manual(factory, "m3", "Soup")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP, **DETAILS},
        "m2": {"id": "m2", "title": "Waffles"},
        "m3": {"id": "m3", "title": "Soup"},
    }, "custom": [], "order": ["Sc0002", "m1", "m2", "m3"]}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()

    start = page.evaluate("history.length")
    for title in ("Waffles", "Soup", "Waffles"):
        _open_popup(page, title)
        page.locator("#close-recipe-page").click()
        page.wait_for_function("!document.getElementById('recipe-page').open && !location.search.includes('recipe=')")
        # Other popups close over their own entries while the Refresh is still in flight.
        assert page.evaluate("history.length") == start + 1

    page.go_forward()
    page.wait_for_function("document.getElementById('recipe-page').open")
    assert "recipe=m2" in page.url

    loads = served.loads
    served.release()
    _settle(page)
    # The Refresh is saved while the last popup is open, so the reload waits for that popup to close.
    assert served.loads == loads
    with page.expect_event("load"):
        page.locator("#close-recipe-page").click()
    _settle(page)

    assert served.loads == loads + 1
    assert page.url == f"{BASE}/index.html"
    assert page.evaluate("document.getElementById('recipe-page').open") is False
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])


def _refresh_pancakes_while_waffles_closes(page, served) -> None:
    """Pancakes' Refresh is started and its reply is held; the Waffles popup is open with its Back held."""

    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    _open_popup(page, "Waffles")


def _setup_pancakes_waffles_soup(factory, monkeypatch) -> None:
    _store_posts(factory, range(2, 108))
    _profile(monkeypatch)
    _add_manual(factory, "m1", "Pancakes")
    _add_manual(factory, "m2", "Waffles")
    _add_manual(factory, "m3", "Soup")
    save_recipe_state(factory, {"overrides": {
        "m1": {"id": "m1", "sourceUrl": TOP, **DETAILS},
        "m2": {"id": "m2", "title": "Waffles"},
        "m3": {"id": "m3", "title": "Soup"},
    }, "custom": [], "order": ["Sc0002", "m1", "m2", "m3"]}, 0)


def test_a_popstate_onto_a_recipe_while_the_reload_waits_opens_it_and_the_reload_waits_for_it_to_close(page, root, factory, monkeypatch):
    _setup_pancakes_waffles_soup(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    # The entry the Waffles popup's Back lands on is a recipe entry, so that popstate carries ?recipe=.
    page.evaluate("history.replaceState(null, '', 'index.html?recipe=m3')")
    _hold_back(page)
    _refresh_pancakes_while_waffles_closes(page, served)
    served.hold_saves = True
    served.release()
    _wait_for_saves(page, served)

    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    loads = served.loads
    served.release_saves()
    _settle(page)
    # The Refresh is saved while its Back is pending: the reload waits for the Back.
    assert served.loads == loads

    page.evaluate("window.__releaseBack()")
    page.wait_for_function("document.getElementById('recipe-page').open && location.search.includes('recipe=m3')")
    _settle(page)
    # Soup is on screen, so the reload waits for it to close.
    assert served.loads == loads
    with page.expect_event("load"):
        page.locator("#close-recipe-page").click()
    _settle(page)

    assert served.loads == loads + 1
    assert page.url == f"{BASE}/index.html"
    assert page.evaluate("document.getElementById('recipe-page').open") is False
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])


def test_a_grid_click_queued_on_the_recipe_a_refresh_replaces_reloads_once_on_home(page, root, factory, monkeypatch):
    _setup_pancakes_waffles_soup(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _hold_back(page)
    _refresh_pancakes_while_waffles_closes(page, served)
    # Pancakes is clicked while the Waffles Back is pending; the Refresh then replaces Pancakes, so the click opens nothing.
    _click_grid_link_on_close(page, "m1")

    loads = served.loads
    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    served.release()
    _settle(page)
    assert served.loads == loads
    with page.expect_event("load"):
        page.evaluate("window.__releaseBack()")
    _settle(page)

    assert served.loads == loads + 1
    assert page.url == f"{BASE}/index.html"
    assert page.evaluate("document.getElementById('recipe-page').open") is False
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])


def test_a_refresh_that_settles_before_the_popstate_of_a_popup_close_reloads_once_on_home(page, root, factory, monkeypatch):
    _setup_pancakes_waffles_soup(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _hold_back(page)
    _refresh_pancakes_while_waffles_closes(page, served)
    served.hold_saves = True
    served.release()
    _wait_for_saves(page, served)

    loads = served.loads
    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")
    served.release_saves()
    _settle(page)
    # The Refresh has settled, but its popstate has not arrived: the reload must not start yet.
    assert served.loads == loads
    with page.expect_event("load"):
        page.evaluate("window.__releaseBack()")
    _settle(page)

    assert served.loads == loads + 1
    assert page.url == f"{BASE}/index.html"
    assert page.evaluate("document.getElementById('recipe-page').open") is False
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])


def test_the_refreshed_recipes_own_editor_reloads_at_once_when_the_back_arrives(page, root, factory, monkeypatch):
    _setup_pancakes_waffles_soup(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _hold_back(page)
    _open_popup(page, "Waffles")
    page.locator("#close-recipe-page").click()
    page.wait_for_function("!document.getElementById('recipe-page').open")

    # Pancakes is open in the editor, not in a popup, when its Refresh finishes; the Waffles Back is still pending.
    _open_card(page, "Pancakes")
    served.hold = True
    page.locator("#reimport-source").click()
    _wait_for_held(page, served)
    served.release()
    _settle(page)
    loads = served.loads
    with page.expect_event("load"):
        page.evaluate("window.__releaseBack()")
    _settle(page)

    assert served.loads == loads + 1
    assert page.url == f"{BASE}/index.html"
    _assert_imported_in_place(load_recipe_state(factory)["state"], "Sc0001", "m1", ["Sc0002", "Sc0001"])


def _setup_replacement(factory, monkeypatch, *, manual_edit: str | None = None, imported_edit: str | None = None) -> None:
    """A manual Pancakes recipe that a refresh or save replaces with the profile's post Sc0001."""

    _store_posts(factory, range(2, 108))
    _profile_with_caption(monkeypatch, CAPTION)
    _add_manual(factory, "m1", "Pancakes")
    set_rating(factory, "m1", "up")
    overrides = {"m1": {"id": "m1", "sourceUrl": TOP, "title": "Pancakes", "notes": "my notes"}}
    if manual_edit is not None:
        overrides["m1"]["caption"] = manual_edit
    if imported_edit is not None:
        overrides["Sc0001"] = {"id": "Sc0001", "caption": imported_edit}
    save_recipe_state(factory, {"overrides": overrides, "custom": [], "order": ["Sc0002", "m1"]}, 0)


def _start_replacement(page, path: str) -> None:
    """Refresh the manual recipe, or save its editor, which also replaces it."""

    if path == "refresh":
        page.locator("#reimport-source").click()
    else:
        page.get_by_role("button", name="Save", exact=True).click()


def _fail_next_save(page, mode: str, factory, root) -> None:
    """Make the next recipe-state save fail: a stale revision, a lost connection, or a lost reply."""

    handler_type = server.make_handler(root, factory)

    def once(route) -> None:
        if route.request.method != "PUT":
            route.fallback()
            return
        page.unroute(f"{BASE}/api/recipe-state", once)
        body = route.request.post_data_buffer or b""
        if mode == "conflict":
            # Another tab saved first, so the server refuses this save for its old revision.
            current = load_recipe_state(factory)
            save_recipe_state(factory, current["state"], current["revision"])
            status, payload = _dispatch(handler_type, "PUT", "/api/recipe-state", body)
            route.fulfill(status=status, json=payload)
        elif mode == "lost-connection":
            route.abort()
        else:
            # The server saves the change, but the page never hears about it.
            _dispatch(handler_type, "PUT", "/api/recipe-state", body)
            route.abort()

    page.route(f"{BASE}/api/recipe-state", once)


def _replaced_by_post(factory) -> bool:
    with factory() as session:
        return session.get(Recipe, "m1") is None


@pytest.mark.parametrize("path", ["refresh", "save"])
@pytest.mark.parametrize("mode", ["conflict", "lost-connection", "lost-reply"])
def test_a_failed_replacement_keeps_the_manual_recipe_and_a_retry_completes_it(page, root, factory, monkeypatch, path, mode):
    _setup_replacement(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _open_card(page, "Pancakes")
    _fail_next_save(page, mode, factory, root)
    loads = served.loads

    _start_replacement(page, path)

    message = TEXT.text("recipes_conflict") if mode == "conflict" else TEXT.text("recipes_save_failed")
    expect(page.locator("#save-status")).to_have_text(message)
    _settle(page)
    assert served.loads == loads  # No reload: the message is what the user sees.
    expect(page.locator("#recipe-grid .card", has_text="Pancakes")).to_have_count(1)  # Still on screen, before any reload.
    expect(page.locator("#recipe-title")).to_be_enabled()
    assert _replaced_by_post(factory) == (mode == "lost-reply")

    page.goto(f"{BASE}/index.html")
    if mode == "lost-reply":
        # The replacement was saved, so the one card left is the imported recipe, now with the manual one's title.
        expect(page.locator("#recipe-grid .card", has_text="Pancakes")).to_have_count(1)
        assert get_rating(factory, "Sc0001") == "up"
        return
    expect(page.locator("#recipe-grid .card", has_text="Pancakes")).to_have_count(1)
    _open_card(page, "Pancakes")
    with page.expect_event("load"):
        page.get_by_role("button", name="Save", exact=True).click()

    assert _replaced_by_post(factory)
    assert get_rating(factory, "Sc0001") == "up"
    assert "m1" not in load_recipe_state(factory)["state"]["overrides"]


@pytest.mark.parametrize("path", ["refresh", "save"])
def test_a_tab_closed_while_the_replacement_is_saving_leaves_both_and_a_retry_leaves_one(page, root, factory, monkeypatch, path):
    _setup_replacement(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _open_card(page, "Pancakes")
    served.hold_saves = True
    _start_replacement(page, path)
    _wait_for_saves(page, served)

    # The post is imported, but the replacement save never reaches the server.
    page.goto(f"{BASE}/index.html")
    with factory() as session:
        assert session.get(Recipe, "m1") is not None
        assert session.get(Recipe, "Sc0001") is not None

    served.hold_saves = False
    _open_card(page, "Pancakes")
    with page.expect_event("load"):
        page.get_by_role("button", name="Save", exact=True).click()

    assert _replaced_by_post(factory)
    expect(page.locator("#recipe-grid .card", has_text="Pancakes")).to_have_count(1)


@pytest.mark.parametrize("path", ["refresh", "save"])
def test_a_failure_after_the_editor_was_closed_shows_on_the_page(page, root, factory, monkeypatch, path):
    _setup_replacement(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _open_card(page, "Pancakes")
    served.hold_saves = True
    _start_replacement(page, path)
    _wait_for_saves(page, served)
    page.locator("#cancel-recipe").click()
    loads = served.loads

    # Another tab saves first, so the held save is refused.
    current = load_recipe_state(factory)
    save_recipe_state(factory, current["state"], current["revision"])
    served.hold_saves = False
    served.release_saves()

    expect(page.get_by_text(TEXT.text("recipes_conflict"))).to_be_visible()
    _settle(page)
    assert served.loads == loads
    assert not _replaced_by_post(factory)


@pytest.mark.parametrize("path", ["refresh", "save"])
def test_another_recipe_opened_while_saving_keeps_its_text_and_the_reload_waits(page, root, factory, monkeypatch, path):
    _setup_replacement(factory, monkeypatch)
    _add_manual(factory, "m2", "Waffles")
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _open_card(page, "Pancakes")
    served.hold_saves = True
    _start_replacement(page, path)
    _wait_for_saves(page, served)
    page.locator("#cancel-recipe").click()
    _open_popup(page, "Waffles")
    loads = served.loads

    served.release_saves()
    expect(page.locator("#recipe-page .recipe-notes summary")).to_be_visible()
    _settle(page)
    assert _replaced_by_post(factory)
    assert served.loads == loads  # The reload waits until the other recipe is closed.

    served.hold_saves = False
    page.locator("#recipe-page .recipe-notes summary").click()
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.locator("#recipe-page-card .recipe-notes textarea").fill("Typed for waffles")
    with page.expect_event("load"):
        page.locator("#close-recipe-page").click()
    assert served.loads > loads
    assert _override(factory, "m2")["notes"] == "Typed for waffles"


def test_a_note_typed_during_the_import_of_a_save_is_kept(page, root, factory, monkeypatch):
    _setup_replacement(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _open_popup(page, "Pancakes")
    served.hold = True
    page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_held(page, served)
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.locator("#recipe-page-card .recipe-notes textarea").fill("Typed during import")

    with page.expect_event("load"):
        served.release()

    assert _replaced_by_post(factory)
    assert _override(factory, "Sc0001")["notes"] == "Typed during import"


def test_a_lost_import_on_save_saves_the_edit_and_keeps_the_manual_recipe(page, root, factory, monkeypatch):
    _setup_replacement(factory, monkeypatch)
    served = _serve(page, root, factory)
    page.route(f"{BASE}/api/import-instagram-url", lambda route: route.abort())
    page.goto(f"{BASE}/index.html")
    _open_card(page, "Pancakes")
    page.locator("#recipe-caption").fill("My edit")

    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)

    assert not _replaced_by_post(factory)
    assert _override(factory, "m1")["caption"] == "My edit"
    assert served.saves == 1


@pytest.mark.parametrize("path", ["refresh", "save"])
def test_a_joined_caption_over_the_limit_sends_nothing_and_a_shorter_one_saves(page, root, factory, monkeypatch, path):
    long_edit = "B" * 6000
    _setup_replacement(factory, monkeypatch, manual_edit=long_edit if path == "refresh" else None,
                       imported_edit="A" * 6000)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")
    _open_card(page, "Pancakes")
    if path == "save":
        page.locator("#recipe-caption").fill(long_edit)

    _start_replacement(page, path)

    expect(page.locator("#save-status")).to_have_text(TEXT.text("caption_joined_too_long").replace("{limit}", "10000"))
    _settle(page)
    assert served.imports == []
    assert served.saves == 0
    assert _replaced_by_post(factory) is False

    page.locator("#recipe-caption").fill("short")
    with page.expect_event("load"):
        page.get_by_role("button", name="Save", exact=True).click()

    assert _replaced_by_post(factory)
    assert _stored_caption(factory, "Sc0001") == CAPTION
    assert _override(factory, "Sc0001")["caption"] == "A" * 6000 + "\n\nshort"


def test_restoring_the_original_caption_text_stores_no_edit(page, root, factory):
    _store_captioned(factory, CAPTION)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Cake")
    page.locator("#recipe-caption").fill("My edit")
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)
    assert _override(factory, "Sc0001")["caption"] == "My edit"

    _open_card(page, "Cake")
    page.locator("#recipe-caption").fill(CAPTION_LF)
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)
    assert "caption" not in _override(factory, "Sc0001")


def test_adding_a_post_by_link_keeps_the_edit_the_post_already_has(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile_with_caption(monkeypatch, CAPTION)
    save_recipe_state(factory, {"overrides": {"Sc0001": {"id": "Sc0001", "caption": "My edit"}}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    page.locator("#recipe-title").fill("Cake")
    page.locator("#source-url").fill(TOP)
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)

    assert _override(factory, "Sc0001")["caption"] == "My edit"


def test_a_lookup_that_finishes_after_its_editor_closed_changes_nothing_in_the_next_one(page, root, factory, monkeypatch):
    _store_posts(factory, range(2, 108))
    _profile_with_caption(monkeypatch, CAPTION)
    _add_manual(factory, "z1", "Zebra")
    with session_scope(factory) as session:
        session.get(Recipe, "z1").caption = "Other caption"
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    served = _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    page.locator("#add-recipe").click()
    served.hold = True
    page.locator("#source-url").fill(TOP)
    _wait_for_held(page, served)
    page.locator("#cancel-recipe").click()
    _open_card(page, "Zebra")
    served.release()
    _settle(page)

    expect(page.locator("#recipe-title")).to_have_value("Zebra")
    expect(page.locator("#recipe-caption")).to_have_value("Other caption")


def test_a_caption_with_unusual_characters_is_unchanged_after_an_untouched_save(page, root, factory):
    nasty = "\n  lead\r\nmid\rlone CR\u200f\u2067 bidi \U0001F468\u200d\U0001F373 emoji  \u2028 sep </script><!-- x  \n\n"
    _store_captioned(factory, nasty)
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Cake")
    page.locator("#recipe-title").fill("Renamed")
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)

    assert "caption" not in _override(factory, "Sc0001")
    assert _stored_caption(factory, "Sc0001") == nasty


def test_texts_that_differ_only_in_line_breaks_are_joined_once(page, root, factory, monkeypatch):
    _setup_replacement(factory, monkeypatch, manual_edit="A\nB", imported_edit="A\r\nB")
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Pancakes")
    with page.expect_event("load"):
        page.locator("#reimport-source").click()

    assert _override(factory, "Sc0001")["caption"] == "A\r\nB"


def test_an_id_named_like_a_javascript_property_has_no_original_caption(page, root, factory):
    _add_manual(factory, "constructor", "Ctor")
    save_recipe_state(factory, {"overrides": {}, "custom": []}, 0)
    _serve(page, root, factory)
    page.goto(f"{BASE}/index.html")

    _open_card(page, "Ctor")
    expect(page.locator("#recipe-caption")).to_have_value("")
    page.locator("#recipe-title").fill("Ctor renamed")
    with page.expect_response(lambda response: response.request.method == "PUT" and "recipe-state" in response.url):
        page.get_by_role("button", name="Save", exact=True).click()
    _wait_for_dialog_closed(page)

    assert "caption" not in _override(factory, "constructor")
