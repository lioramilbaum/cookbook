"""Recipe card photos live in the database, not in *_posts_assets/ files."""

from __future__ import annotations

import sys

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from migration_helpers import load_migration
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from cookbook import recipe_photo_fetch, recipe_photo_import
from cookbook.database import Base, session_scope
from cookbook.models import Post, Recipe, RecipePhoto
from cookbook.recipe_photo_fetch import PhotoBackfill
from cookbook.recipe_photo_repository import (
    insert_recipe_photo,
    load_recipe_photo,
    photo_ids,
    replace_recipe_photo,
)


@pytest.fixture
def factory():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _recipe(code: str, image_url: str = "https://cdn.example/x.jpg") -> Recipe:
    recipe = Recipe(id=code, image_url=image_url, caption="", timestamp_utc="2026-01-01")
    recipe.post = Post(shortcode=code, url="https://example.com", typename="GraphImage", is_video=False)
    return recipe


def _reel(code: str, image_url: str = "https://cdn.example/x.jpg") -> Recipe:
    recipe = Recipe(id=code, image_url=image_url, caption="", timestamp_utc="2026-01-01")
    recipe.post = Post(shortcode=code, url="https://example.com", typename="GraphVideo", is_video=True)
    return recipe


def test_photo_is_stored_once_and_never_replaced(factory) -> None:
    assert insert_recipe_photo(factory, "a", "image/jpeg", b"first")
    assert not insert_recipe_photo(factory, "a", "image/png", b"second")
    assert load_recipe_photo(factory, "a") == (b"first", "image/jpeg")
    assert load_recipe_photo(factory, "missing") is None
    assert photo_ids(factory) == {"a"}


def test_explicit_photo_refresh_replaces_a_stale_copy(factory) -> None:
    insert_recipe_photo(factory, "a", "image/png", b"placeholder")

    replace_recipe_photo(factory, "a", "image/jpeg", b"correct cover")

    assert load_recipe_photo(factory, "a") == (b"correct cover", "image/jpeg")


def test_only_recipes_without_a_photo_are_downloaded(factory, monkeypatch) -> None:
    insert_recipe_photo(factory, "stored", "image/jpeg", b"kept")
    downloaded = []

    def download(recipe):
        downloaded.append(recipe.id)
        return (b"fresh", "image/jpeg") if recipe.id != "broken" else None

    monkeypatch.setattr(recipe_photo_fetch, "download_photo", download)
    # "local" has empty image_url and no post, so it should be skipped (not downloaded)
    local_recipe = _recipe("local", image_url="")
    local_recipe.post = None
    recipes = [_recipe("stored"), _recipe("new"), _recipe("broken"), local_recipe]
    assert recipe_photo_fetch.store_missing_photos(factory, recipes) == 1
    assert downloaded == ["new", "broken"]
    assert photo_ids(factory) == {"stored", "new"}
    assert load_recipe_photo(factory, "stored") == (b"kept", "image/jpeg")


def test_import_command_loads_existing_asset_files_and_keeps_them(factory, tmp_path, monkeypatch, capsys) -> None:
    assets = tmp_path / "lizapanelim_posts_assets"
    assets.mkdir()
    (assets / "BCP_gsMu-WY.jpg").write_bytes(b"jpg")
    (assets / "other.png").write_bytes(b"png")
    (assets / "notes.txt").write_text("not a photo")
    insert_recipe_photo(factory, "other", "image/png", b"database copy wins")
    monkeypatch.setattr(sys, "argv", ["import", "--directory", str(assets)])
    monkeypatch.setattr(recipe_photo_import, "create_session_factory", lambda: factory)
    monkeypatch.setattr(recipe_photo_import, "load_dotenv", lambda: None)

    recipe_photo_import.main()

    assert load_recipe_photo(factory, "BCP_gsMu-WY") == (b"jpg", "image/jpeg")
    assert load_recipe_photo(factory, "other") == (b"database copy wins", "image/png")
    assert "Imported 1 of 2" in capsys.readouterr().out
    assert sorted(path.name for path in assets.iterdir()) == ["BCP_gsMu-WY.jpg", "notes.txt", "other.png"]


def test_migration_creates_the_table_the_model_expects() -> None:
    engine = create_engine("sqlite://")
    migration = load_migration("20260921_01_recipe_photos.py")
    assert migration.down_revision == "20260919_03"
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
    columns = {column["name"] for column in inspect(engine).get_columns("recipe_photos")}
    assert columns == {column.name for column in RecipePhoto.__table__.columns}
    engine.dispose()


def test_backfill_downloads_manual_recipe_override_image_url(factory, monkeypatch) -> None:
    # A manual recipe with an external imageUrl in state.overrides should get its photo cached.
    recipe = Recipe(id="custom-1", image_url="", caption="", timestamp_utc="2026-01-01", added_via="manual")
    with session_scope(factory) as s:
        s.add(recipe)
    from cookbook.recipe_state_repository import save_recipe_state
    save_recipe_state(factory, {
        "overrides": {"custom-1": {"id": "custom-1", "imageUrl": "https://cdn.example/a.png"}},
        "custom": [],
    }, 0)

    downloaded = []
    def fake_download(r):
        downloaded.append(r.image_url)
        return (b"img", "image/png")
    monkeypatch.setattr(recipe_photo_fetch, "download_photo", fake_download)

    refreshed = []
    backfill = PhotoBackfill(factory, lambda: refreshed.append(1))
    count = backfill.run_once()

    assert count == 1
    assert downloaded == ["https://cdn.example/a.png"]
    assert load_recipe_photo(factory, "custom-1") == (b"img", "image/png")
    assert refreshed


def test_backfill_retries_failed_download_after_backoff(factory, monkeypatch) -> None:
    recipe = Recipe(id="r1", image_url="https://cdn.example/r1.jpg", caption="", timestamp_utc="2026-01-01")
    with session_scope(factory) as s:
        s.add(recipe)

    monkeypatch.setattr(recipe_photo_fetch, "download_photo", lambda r: None)
    clock = [0.0]
    backfill = PhotoBackfill(factory, lambda: None, clock=lambda: clock[0], initial_retry=100.0)
    backfill.run_once()  # fails, sets backoff

    # Should NOT retry while still in backoff window
    calls = []
    monkeypatch.setattr(recipe_photo_fetch, "download_photo", lambda r: (calls.append(r) or (b"ok", "image/jpeg")))
    backfill.run_once()
    assert not calls

    # Advance past the backoff
    clock[0] = 200.0
    backfill.run_once()
    assert calls


def test_backfill_never_replaces_stored_photo_without_request(factory, monkeypatch) -> None:
    insert_recipe_photo(factory, "r1", "image/jpeg", b"original")
    recipe = Recipe(id="r1", image_url="https://cdn.example/r1.jpg", caption="", timestamp_utc="2026-01-01")
    with session_scope(factory) as s:
        s.add(recipe)

    calls = []
    monkeypatch.setattr(recipe_photo_fetch, "download_photo", lambda r: calls.append(r) or (b"new", "image/jpeg"))
    backfill = PhotoBackfill(factory, lambda: None)
    backfill.run_once()

    assert not calls
    assert load_recipe_photo(factory, "r1") == (b"original", "image/jpeg")


def test_backfill_replacement_overwrites_only_on_successful_download(factory, monkeypatch) -> None:
    insert_recipe_photo(factory, "r1", "image/jpeg", b"old")
    recipe = Recipe(id="r1", image_url="https://cdn.example/r1.jpg", caption="", timestamp_utc="2026-01-01")
    with session_scope(factory) as s:
        s.add(recipe)

    # First: request replacement with a failing download
    monkeypatch.setattr(recipe_photo_fetch, "download_image_url", lambda url: None)
    backfill = PhotoBackfill(factory, lambda: None)
    backfill.request_replacements({"r1": "https://cdn.example/new.jpg"})
    backfill.run_once()
    assert load_recipe_photo(factory, "r1") == (b"old", "image/jpeg")

    # Second: successful download replaces
    monkeypatch.setattr(recipe_photo_fetch, "download_image_url", lambda url: (b"new", "image/jpeg"))
    backfill.request_replacements({"r1": "https://cdn.example/new.jpg"})
    backfill.run_once()
    assert load_recipe_photo(factory, "r1") == (b"new", "image/jpeg")


def test_backfill_caps_downloads_per_pass(factory, monkeypatch) -> None:
    for i in range(3):
        r = Recipe(id=f"r{i}", image_url=f"https://cdn.example/r{i}.jpg", caption="", timestamp_utc="2026-01-01")
        with session_scope(factory) as s:
            s.add(r)

    calls = []
    monkeypatch.setattr(recipe_photo_fetch, "download_photo", lambda r: (calls.append(r) or (b"x", "image/jpeg")))
    backfill = PhotoBackfill(factory, lambda: None, max_per_pass=2)
    backfill.run_once()
    assert len(calls) == 2


def test_empty_image_url_is_not_downloaded(factory, monkeypatch) -> None:
    requested = []
    monkeypatch.setattr(recipe_photo_fetch, "_fetch", lambda url: requested.append(url) or b"image")
    # A post without a picture URL is imported without a photo; nothing is requested.
    reel = _reel("reel-empty", image_url="")
    assert recipe_photo_fetch.store_missing_photos(factory, [reel]) == 0
    assert requested == []
    assert photo_ids(factory) == set()


def test_download_photo_requests_only_the_stored_url(monkeypatch) -> None:
    requested = []
    monkeypatch.setattr(recipe_photo_fetch, "_fetch", lambda url: requested.append(url) or b"image")
    recipe = _reel("reel-url", image_url="https://cdn.example/cover.jpg")
    assert recipe_photo_fetch.download_photo(recipe) == (b"image", "image/jpeg")
    assert requested == ["https://cdn.example/cover.jpg"]
    assert all("instagram.com" not in url for url in requested)
