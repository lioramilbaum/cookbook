"""Replacing a manual recipe with its Instagram import, through the recipe-state save."""

from __future__ import annotations

import io
import json
from datetime import date

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from cookbook import rating_repository, server
from cookbook.database import Base, session_scope
from cookbook.made_date_repository import add_made_date, list_made_dates
from cookbook.models import Recipe, RecipeState
from cookbook.rating_repository import get_rating, set_rating
from cookbook.recipe_state_repository import load_recipe_state, save_recipe_state


def _recipe(recipe_id: str, added_via: str) -> Recipe:
    return Recipe(
        id=recipe_id, image_url="", caption="", timestamp_utc="2026-09-01T00:00:00Z",
        title="Pancakes" if added_via == "manual" else "", recipe_url="", recipe_name="",
        source="unknown", source_name="", added_via=added_via,
    )


@pytest.fixture
def factory(tmp_path) -> sessionmaker[Session]:
    engine = create_engine("sqlite://")

    def _enable_fk(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")

    event.listen(engine, "connect", _enable_fk)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_scope(session_factory) as session:
        session.add(_recipe("m1", "manual"))
        session.add(_recipe("Sc0001", "instagram"))
    add_made_date(session_factory, "m1", date(2026, 1, 1))
    set_rating(session_factory, "m1", "down")
    save_recipe_state(session_factory, {"overrides": {"m1": {"id": "m1", "title": "Pancakes"}},
                                        "custom": [], "order": ["m1"]}, 0)
    yield session_factory
    engine.dispose()


def _edited_state() -> dict:
    return {
        "overrides": {"Sc0001": {"id": "Sc0001", "caption": "My edit", "notes": "Keep"}},
        "custom": [],
        "order": ["Sc0001"],
    }


def _put(factory, tmp_path, state: dict, revision: int, replaces=None) -> tuple[int, dict]:
    handler = object.__new__(server.make_handler(tmp_path, factory))
    handler.path = "/api/recipe-state"
    responses = []
    handler._json_response = lambda status, payload: responses.append((status, payload))
    payload: dict = {"state": state, "revision": revision}
    if replaces is not None:
        payload["replaces"] = replaces
    body = json.dumps(payload).encode()
    handler.headers = {"Content-Length": str(len(body))}
    handler.rfile = io.BytesIO(body)
    handler.do_PUT()
    return responses.pop()


def _assert_untouched(factory) -> None:
    with factory() as session:
        assert session.get(Recipe, "m1") is not None
        assert session.get(Recipe, "Sc0001").caption == ""
    assert list_made_dates(factory, "m1") == ["2026-01-01"]
    assert get_rating(factory, "m1") == "down"
    assert list_made_dates(factory, "Sc0001") == []
    assert get_rating(factory, "Sc0001") is None
    assert load_recipe_state(factory)["revision"] == 1


def test_replacement_moves_dates_and_rating_stores_the_edits_and_refreshes_the_page(factory, tmp_path):
    status, payload = _put(factory, tmp_path, _edited_state(), 1, {"id": "m1", "by": "Sc0001"})

    assert (status, payload) == (200, {"revision": 2})
    with factory() as session:
        assert session.get(Recipe, "m1") is None
    assert list_made_dates(factory, "Sc0001") == ["2026-01-01"]
    assert get_rating(factory, "Sc0001") == "down"
    assert load_recipe_state(factory)["state"]["overrides"]["Sc0001"]["caption"] == "My edit"
    assert "Pancakes" not in (tmp_path / "index.html").read_text(encoding="utf-8")


def test_sending_the_same_replacement_again_changes_nothing_more(factory, tmp_path):
    _put(factory, tmp_path, _edited_state(), 1, {"id": "m1", "by": "Sc0001"})

    status, payload = _put(factory, tmp_path, _edited_state(), 2, {"id": "m1", "by": "Sc0001"})

    assert (status, payload) == (200, {"revision": 3})
    assert list_made_dates(factory, "Sc0001") == ["2026-01-01"]
    assert get_rating(factory, "Sc0001") == "down"


@pytest.mark.parametrize("replaces", [
    {"id": "m1"},
    {"id": "m1", "by": ""},
    {"id": "m1", "by": 5},
    {"id": "m1", "by": "Sc0001", "extra": "x"},
    "m1",
    None,
], ids=["missing-by", "empty-by", "number-by", "extra-key", "string", "null"])
def test_malformed_replaces_is_refused_and_changes_nothing(factory, tmp_path, replaces):
    body = {"state": _edited_state(), "revision": 1, "replaces": replaces}
    handler = object.__new__(server.make_handler(tmp_path, factory))
    handler.path = "/api/recipe-state"
    responses = []
    handler._json_response = lambda status, payload: responses.append((status, payload))
    raw = json.dumps(body).encode()
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = io.BytesIO(raw)
    handler.do_PUT()

    assert responses.pop()[0] == 400
    _assert_untouched(factory)


def test_equal_ids_are_refused_and_change_nothing(factory, tmp_path):
    state = {"overrides": {"Sc0001": {"id": "Sc0001", "caption": "My edit"}}, "custom": [], "order": ["Sc0001"]}

    assert _put(factory, tmp_path, state, 1, {"id": "Sc0001", "by": "Sc0001"})[0] == 400
    _assert_untouched(factory)


def test_imported_id_without_an_entry_in_the_state_is_refused(factory, tmp_path):
    state = {"overrides": {}, "custom": [], "order": []}

    assert _put(factory, tmp_path, state, 1, {"id": "m1", "by": "Sc0001"})[0] == 400
    _assert_untouched(factory)


def test_replaced_recipe_that_is_not_manual_is_refused(factory, tmp_path):
    state = {"overrides": {"Sc0001": {"id": "Sc0001"}, "m1": {"id": "m1"}}, "custom": [], "order": []}

    assert _put(factory, tmp_path, state, 1, {"id": "Sc0001", "by": "m1"})[0] == 400
    _assert_untouched(factory)


def test_imported_recipe_missing_from_the_database_is_a_conflict(factory, tmp_path):
    state = {"overrides": {"Sc0009": {"id": "Sc0009"}}, "custom": [], "order": []}

    assert _put(factory, tmp_path, state, 1, {"id": "m1", "by": "Sc0009"}) == (
        409, {"error": "Recipe state changed; reload before saving"})
    _assert_untouched(factory)


def test_old_revision_is_a_conflict_and_changes_nothing(factory, tmp_path):
    assert _put(factory, tmp_path, _edited_state(), 0, {"id": "m1", "by": "Sc0001"})[0] == 409
    _assert_untouched(factory)


def test_failed_state_write_rolls_back_the_whole_replacement(factory, tmp_path):
    def fail(mapper, connection, target):
        raise SQLAlchemyError("simulated write failure")

    event.listen(RecipeState, "before_update", fail)
    try:
        status, _ = _put(factory, tmp_path, _edited_state(), 1, {"id": "m1", "by": "Sc0001"})
    finally:
        event.remove(RecipeState, "before_update", fail)

    assert status == 503
    _assert_untouched(factory)


def test_failed_rating_move_rolls_back_the_whole_replacement(factory, tmp_path, monkeypatch):
    def fail(session, from_id, to_id):
        raise SQLAlchemyError("simulated rating failure")

    monkeypatch.setattr(rating_repository, "move_rating", fail)

    assert _put(factory, tmp_path, _edited_state(), 1, {"id": "m1", "by": "Sc0001"})[0] == 503
    _assert_untouched(factory)


def test_import_endpoint_refuses_replaces_and_imports_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "import_post_by_url", lambda *args, **kwargs: calls.append(args) or None)
    body = json.dumps({"url": "https://www.instagram.com/p/Sc0001/", "replaces": "m1"}).encode()
    handler = object.__new__(server.make_handler(tmp_path, sessionmaker(bind=create_engine("sqlite://"))))
    handler.path = "/api/import-instagram-url"
    responses = []
    handler._json_response = lambda status, payload: responses.append((status, payload))
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(body)
    handler.do_POST()

    assert responses.pop()[0] == 400
    assert calls == []


def test_import_reply_is_still_ok_without_caption_when_the_database_cannot_be_read(tmp_path, monkeypatch):
    def unavailable():
        raise SQLAlchemyError("database down")

    monkeypatch.setattr(server, "import_post_by_url",
                        lambda *args, **kwargs: ("Sc0001", "lizapanelim", "Liza", "https://img.example/a.jpg"))
    body = json.dumps({"url": "https://www.instagram.com/p/Sc0001/"}).encode()
    handler = object.__new__(server.make_handler(tmp_path, unavailable))
    handler.path = "/api/import-instagram-url"
    responses = []
    handler._json_response = lambda status, payload: responses.append((status, payload))
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(body)
    handler.do_POST()

    assert responses.pop() == (200, {"id": "Sc0001", "source": "lizapanelim", "sourceName": "Liza",
                                     "imageUrl": "https://img.example/a.jpg"})
