"""Tests for the cookbook server."""

import io
import json
import os
from typing import Any

from cookbook import server
from cookbook.server import _valid_items


def test_valid_shopping_items() -> None:
    assert _valid_items([{"id": "item-1", "name": "Milk", "done": False}])
    assert _valid_items([])


def test_rejects_malformed_shopping_items() -> None:
    assert not _valid_items({"id": "item-1"})
    assert not _valid_items([{"id": "item-1", "name": "Milk"}])
    assert not _valid_items([{"id": "item-1", "name": "x" * 121, "done": False}])


def test_creates_card_in_named_board_first_open_list(monkeypatch: Any) -> None:
    monkeypatch.setenv("TRELLO_API_KEY", "key")
    monkeypatch.setenv("TRELLO_API_TOKEN", "token")
    monkeypatch.setenv("TRELLO_BOARD_NAME", "My To Do List")
    monkeypatch.delenv("TRELLO_LIST_NAME", raising=False)
    calls: list[tuple[str, str, dict[str, str] | None]] = []

    def fake_request(
        method: str,
        path: str,
        _api_key: str,
        _token: str,
        parameters: dict[str, str] | None = None,
    ) -> Any:
        calls.append((method, path, parameters))
        if path == "members/me/boards":
            return [{"id": "board-1", "name": "My To Do List"}]
        if path == "boards/board-1/lists":
            return [{"id": "list-1", "name": "Tasks"}]
        if path == "lists/list-1/cards":
            return []
        if path == "cards":
            return {"id": "card-1", "url": "https://trello.com/c/card-1"}
        if path == "cards/card-1/checklists":
            return {"id": "checklist-1"}
        return {"id": "check-item-1"}

    monkeypatch.setattr(server, "_trello_request", fake_request)
    result = server._create_trello_card(
        [{"id": "item-1", "name": "Milk", "done": False}]
    )

    assert result == {
        "id": "card-1",
        "url": "https://trello.com/c/card-1",
        "action": "created",
    }
    assert calls[-3:] == [
        (
        "POST",
        "cards",
        {"idList": "list-1", "name": "רשימת קניות"},
        ),
        ("POST", "cards/card-1/checklists", {"name": "רשימת קניות"}),
        (
            "POST",
            "checklists/checklist-1/checkItems",
            {"name": "Milk", "checked": "false"},
        ),
    ]


def test_updates_existing_card_instead_of_creating_another(monkeypatch: Any) -> None:
    monkeypatch.setenv("TRELLO_API_KEY", "key")
    monkeypatch.setenv("TRELLO_API_TOKEN", "token")
    monkeypatch.setenv("TRELLO_BOARD_NAME", "My To Do List")
    monkeypatch.setenv("TRELLO_LIST_NAME", "Today")
    calls: list[tuple[str, str, dict[str, str] | None]] = []

    def fake_request(
        method: str,
        path: str,
        _api_key: str,
        _token: str,
        parameters: dict[str, str] | None = None,
    ) -> Any:
        calls.append((method, path, parameters))
        responses: dict[str, Any] = {
            "members/me/boards": [{"id": "board-1", "name": "My To Do List"}],
            "boards/board-1/lists": [{"id": "list-1", "name": "Today"}],
            "lists/list-1/cards": [
                {"id": "card-1", "name": "רשימת קניות", "url": "https://trello.com/c/card-1"}
            ],
            "cards/card-1/checklists": [
                {
                    "id": "checklist-1",
                    "name": "רשימת קניות",
                    "checkItems": [
                        {"id": "check-item-1", "name": "Milk", "state": "incomplete"}
                    ],
                }
            ],
        }
        if method == "POST" and path == "cards/card-1/checklists":
            return {"id": "checklist-1"}
        return responses[path]

    monkeypatch.setattr(server, "_trello_request", fake_request)
    result = server._create_trello_card(
        [{"id": "item-1", "name": "Milk", "done": False}]
    )

    assert result["id"] == "card-1"
    assert result["action"] == "updated"
    assert not any(method == "POST" and path == "cards" for method, path, _ in calls)
    assert not any(method in {"POST", "PUT", "DELETE"} for method, _, _ in calls)


def test_database_shopping_api(tmp_path, monkeypatch) -> None:
    import io
    import json

    from sqlalchemy import create_engine
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import sessionmaker

    from cookbook.database import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    handler_type = server.make_handler(tmp_path, factory)
    handler = object.__new__(handler_type)
    assert handler.guess_type("image.webp") == "image/webp"
    handler.path = "/api/shopping-list"
    responses = []
    handler._json_response = lambda status, payload: responses.append((status, payload))
    legacy = tmp_path / "shopping_list.json"
    legacy.write_text("legacy file remains untouched")
    handler.do_GET()
    assert responses.pop() == (200, {"items": [], "revision": 0})

    def put(payload, revision=0):
        body = json.dumps({"items": payload, "revision": revision}).encode()
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.do_PUT()
        return responses.pop()

    items = [{"id": "a", "name": "Milk", "done": False, "quantity": "2"}]
    assert put(items) == (200, {"revision": 1})
    handler.do_GET()
    assert responses.pop() == (200, {"items": items, "revision": 1})
    assert put(items * 2)[0] == 400
    assert put([{**items[0], "quantity": 2}])[0] == 400
    handler.do_GET()
    assert responses.pop() == (200, {"items": items, "revision": 1})
    assert put(items)[0] == 409
    assert put([], 1)[0] == 200
    handler.do_GET()
    assert responses.pop() == (200, {"items": [], "revision": 2})
    assert legacy.read_text() == "legacy file remains untouched"

    def unavailable(*args):
        raise SQLAlchemyError("private connection details")

    monkeypatch.setattr(server, "save_shopping_list", unavailable)
    assert put(items) == (503, {"error": "Unable to save shopping list"})
    monkeypatch.setattr(server, "load_shopping_state", unavailable)
    handler.do_GET()
    assert responses.pop() == (503, {"error": "Unable to read shopping list"})
    engine.dispose()


def test_not_recipe_api_hides_post_and_regenerates_report(tmp_path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cookbook.database import Base
    from cookbook.models import Post, Recipe
    from cookbook.post_repository import insert_missing_recipes

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    item = Recipe(
        id="database-recipe", image_url="",
        caption="caption", timestamp_utc="2026-01-01T00:00:00+00:00", title="A recipe",
    )
    item.post = Post(shortcode="database-recipe", url="https://example.com/recipe", typename="GraphImage", is_video=False)
    insert_missing_recipes(factory, [item])

    handler_type = server.make_handler(tmp_path, factory)
    handler = object.__new__(handler_type)
    responses = []
    handler._json_response = lambda status, payload: responses.append((status, payload))

    handler.path = "/api/recipes/missing-recipe/not-recipe"
    handler.do_POST()
    assert responses.pop() == (404, {"error": "Not found"})

    handler.path = "/api/recipes/database-recipe/not-recipe"
    handler.do_POST()
    assert responses.pop() == (200, {})
    assert "A recipe" not in (tmp_path / "index.html").read_text()
    engine.dispose()


def test_reports_use_database_posts_and_preserve_legacy_json(tmp_path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cookbook.database import Base
    from cookbook.models import Post, Recipe
    from cookbook.post_repository import (
        insert_missing_recipes,
        load_recipes,
        mark_not_recipe,
    )

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    legacy = tmp_path / "lizapanelim_posts.json"
    legacy.write_text("invalid legacy JSON must not be read")
    report = tmp_path / "index.html"
    item = Recipe(
        id="database-recipe", image_url="",
        caption="Database recipe caption", timestamp_utc="2026-01-01T00:00:00+00:00",
        title="Database recipe title",
    )
    item.post = Post(shortcode="database-recipe", url="https://example.com/recipe", typename="GraphImage", is_video=False)
    item.image_url = "https://expired.example/recipe.jpg"
    insert_missing_recipes(factory, [item])
    server._render_reports(report, load_recipes(factory, reverse=False), {item.id})
    assert "Database recipe title" in report.read_text()
    assert "recipes/photos/database-recipe" in report.read_text()
    assert "expired.example" not in report.read_text()
    assert load_recipes(factory, reverse=False)[0].image_url == item.image_url
    assert (tmp_path / "notes.html").exists()
    assert (tmp_path / "shopping_list.html").exists()
    mark_not_recipe(factory, item.post.shortcode)
    server._render_reports(report, load_recipes(factory, reverse=False), {item.id})
    assert "Database recipe title" not in report.read_text()
    assert legacy.read_text() == "invalid legacy JSON must not be read"
    engine.dispose()


def test_reload_retries_database_failure_and_only_renders_changes(tmp_path, monkeypatch, capsys) -> None:
    import pytest
    from sqlalchemy.exc import SQLAlchemyError

    snapshots = iter([SQLAlchemyError("secret"), [], [], ["changed"]])
    rendered = []
    polls = 0

    def load(*args, **kwargs):
        snapshot = next(snapshots)
        if isinstance(snapshot, Exception):
            raise snapshot
        return snapshot

    def sleep(_seconds):
        nonlocal polls
        polls += 1
        if polls == 4:
            raise KeyboardInterrupt

    monkeypatch.setattr(server, "load_recipes", load)
    monkeypatch.setattr(server, "photo_ids", lambda factory: set())
    monkeypatch.setattr(server, "_render_reports", lambda path, posts, photos: rendered.append(posts))
    monkeypatch.setattr(server.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        server._watch_and_render(tmp_path / "report.html", None)
    assert rendered == [[], ["changed"]]
    assert "secret" not in capsys.readouterr().out


def test_report_order_honors_config_and_reload_changes(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cookbook.database import Base
    from cookbook.models import Recipe
    from cookbook.post_repository import insert_missing_recipes

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    recipes = [Recipe(
        id=name, image_url="", caption="", timestamp_utc=date,
    ) for name, date in [("newest", "2026-02-01"), ("oldest", "2026-01-01")]]
    insert_missing_recipes(factory, recipes)

    def order():
        return [recipe.id for recipe in server._load_report_recipes(tmp_path, factory)]

    assert order() == ["newest", "oldest"]
    config = tmp_path / "cookbook.toml"
    config.write_text('username = "example"\nreverse = true\n')
    assert order() == ["oldest", "newest"]
    config.write_text('username = "example"\nreverse = false\n')
    assert order() == ["newest", "oldest"]
    engine.dispose()


def test_static_serving_blocks_local_data_and_backups(tmp_path):
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import urlopen

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from cookbook.database import Base

    (tmp_path / 'index.html').write_text('Cookbook')
    (tmp_path / '.env').write_text('private fixture')
    backups = tmp_path / '.private-backups'
    backups.mkdir()
    (backups / 'backup.dump').write_bytes(b'private fixture')
    # Legacy cached photos on disk are no longer served: photos come from the database.
    assets = tmp_path / 'lizapanelim_posts_assets'
    assets.mkdir()
    (assets / 'test.jpg').write_bytes(b'image fixture')
    (assets / 'secret.jpg').symlink_to(backups / 'backup.dump')
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    http = ThreadingHTTPServer(('127.0.0.1', 0), server.make_handler(tmp_path, factory))
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{http.server_port}'
    try:
        with urlopen(base + '/') as response:
            assert response.read() == b'Cookbook'
        for path in ['/.env', '/.private-backups/backup.dump', '/lizapanelim_posts_assets/',
                     '/lizapanelim_posts_assets/test.jpg',
                     '/lizapanelim_posts_assets/secret.jpg', '/%2eenv',
                     '/recipes/apple_cake.html', '/recipes/nested/apple_cake.html',
                     '/recipes/assets/apple-cake.jpg']:
            with pytest.raises(HTTPError) as error:
                urlopen(base + path)
            assert error.value.code == 404
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
        engine.dispose()


def test_recipe_page_served_from_database(tmp_path, monkeypatch) -> None:
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import urlopen

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from cookbook.database import Base
    from cookbook.recipe_page_repository import insert_recipe_page

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    insert_recipe_page(factory, "apple_cake", "<html>Apple cake story</html>")
    http = ThreadingHTTPServer(('127.0.0.1', 0), server.make_handler(tmp_path, factory))
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{http.server_port}'
    try:
        with urlopen(base + '/recipes/apple_cake.html') as response:
            assert response.read() == b"<html>Apple cake story</html>"
            assert response.headers["Content-Type"] == "text/html; charset=utf-8"
        with pytest.raises(HTTPError) as error:
            urlopen(base + '/recipes/missing.html')
        assert error.value.code == 404

        def unavailable(*args):
            raise SQLAlchemyError("private connection details")

        monkeypatch.setattr(server, "load_recipe_page", unavailable)
        with pytest.raises(HTTPError) as error:
            urlopen(base + '/recipes/apple_cake.html')
        assert error.value.code == 503
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
        engine.dispose()


def test_recipe_image_served_from_database(tmp_path, monkeypatch) -> None:
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import urlopen

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from cookbook.database import Base
    from cookbook.recipe_image_repository import insert_recipe_image

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    insert_recipe_image(factory, "apple-cake.jpg", "image/jpeg", b"recipe image fixture")
    http = ThreadingHTTPServer(('127.0.0.1', 0), server.make_handler(tmp_path, factory))
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{http.server_port}'
    try:
        with urlopen(base + '/recipes/assets/apple-cake.jpg') as response:
            assert response.read() == b"recipe image fixture"
            assert response.headers["Content-Type"] == "image/jpeg"
        with pytest.raises(HTTPError) as error:
            urlopen(base + '/recipes/assets/missing.jpg')
        assert error.value.code == 404

        def unavailable(*args):
            raise SQLAlchemyError("private connection details")

        monkeypatch.setattr(server, "load_recipe_image", unavailable)
        with pytest.raises(HTTPError) as error:
            urlopen(base + '/recipes/assets/apple-cake.jpg')
        assert error.value.code == 503
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
        engine.dispose()


def _factory():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cookbook.models import Recipe, RecipeState

    engine = create_engine("sqlite://")
    for model in (Recipe, RecipeState):
        model.__table__.create(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def test_warns_loudly_when_the_database_is_empty() -> None:
    """Regression: deleting Docker storage silently produced an empty cookbook."""
    warning = server.empty_database_warning(_factory())

    assert warning is not None
    assert "make backup" in warning and ".private-backups" in warning
    assert "cookbook-import-post-store" in warning


def test_no_warning_once_the_database_has_recipes_or_saved_edits() -> None:
    from cookbook.models import Recipe, RecipeState

    with_recipe = _factory()
    with with_recipe() as session:
        session.add(Recipe(id="r1", image_url="", caption="", timestamp_utc="t"))
        session.commit()
    assert server.empty_database_warning(with_recipe) is None

    with_state = _factory()
    with with_state() as session:
        session.add(RecipeState(id=1, revision=1, payload={"overrides": {}, "custom": []}))
        session.commit()
    assert server.empty_database_warning(with_state) is None


def test_no_warning_when_the_database_cannot_be_read() -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    assert server.empty_database_warning(sessionmaker(bind=create_engine("sqlite://"))) is None


def test_import_by_url_endpoint_returns_shortcode(tmp_path, monkeypatch) -> None:
    """Regression: POST /api/import-instagram-url must return the imported shortcode."""
    import json

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cookbook.database import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(server, "import_post_by_url", lambda root, fac, url, full_search=False: ("Sc0001", "example_source", "Example Profile", "https://images.example/post.jpg"))
    handler_type = server.make_handler(tmp_path, factory)
    handler = object.__new__(handler_type)
    responses: list[Any] = []
    handler._json_response = lambda code, body: responses.append((code, body))

    body = json.dumps({"url": "https://www.instagram.com/p/Sc0001/"}).encode()
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = __import__("io").BytesIO(body)
    handler.path = "/api/import-instagram-url"
    handler.do_POST()
    assert responses.pop() == (200, {"id": "Sc0001", "source": "example_source", "sourceName": "Example Profile", "imageUrl": "https://images.example/post.jpg"})
    engine.dispose()


def test_import_by_url_endpoint_validates_request_body(tmp_path, monkeypatch) -> None:
    """Regression: the endpoint must reject malformed requests with 400."""
    import json

    monkeypatch.setattr(server, "import_post_by_url", lambda root, fac, url, full_search=False: ("shortcode", "", "", ""))
    handler_type = server.make_handler(tmp_path, None)
    handler = object.__new__(handler_type)
    responses: list[Any] = []
    handler._json_response = lambda code, body: responses.append((code, body))

    def post(body: bytes, content_type: str = "application/json") -> int:
        handler.headers = {"Content-Length": str(len(body)), "Content-Type": content_type}
        handler.rfile = __import__("io").BytesIO(body)
        handler.path = "/api/import-instagram-url"
        handler.do_POST()
        return responses.pop()[0]

    assert post(b"not json") == 400
    assert post(b"{}") == 400
    assert post(b'{"url": 123}') == 400
    assert post(b'{"url": "https://www.instagram.com/p/abc/"}', "text/plain") == 400


def test_import_by_url_endpoint_returns_404_when_post_is_not_in_the_profile(tmp_path, monkeypatch) -> None:
    """A post outside the configured profile is "not found", so the page saves a manual recipe."""
    import json

    monkeypatch.setattr(server, "import_post_by_url", lambda root, fac, url, full_search=False: None)
    handler_type = server.make_handler(tmp_path, None)
    handler = object.__new__(handler_type)
    responses: list[Any] = []
    handler._json_response = lambda code, body: responses.append((code, body))

    body = json.dumps({"url": "https://www.instagram.com/p/Sc0001/"}).encode()
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = __import__("io").BytesIO(body)
    handler.path = "/api/import-instagram-url"
    handler.do_POST()
    assert responses.pop() == (404, {"error": "Post not found in the configured Instagram profile"})


def _post_import_by_url(tmp_path, monkeypatch, fake, payload: dict) -> list[Any]:
    """Send one URL import request to the handler and return the replies it sent."""
    import json

    monkeypatch.setattr(server, "import_post_by_url", fake)
    handler_type = server.make_handler(tmp_path, None)
    handler = object.__new__(handler_type)
    responses: list[Any] = []
    handler._json_response = lambda code, body: responses.append((code, body))

    body = json.dumps(payload).encode()
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = __import__("io").BytesIO(body)
    handler.path = "/api/import-instagram-url"
    handler.do_POST()
    return responses


def test_import_by_url_endpoint_accepts_only_a_boolean_full_search(tmp_path, monkeypatch) -> None:
    url = "https://www.instagram.com/p/Sc0001/"
    def fake(root, fac, url, full_search=False):
        raise AssertionError("a request with a non-boolean fullSearch must not reach the job")

    for value in ["true", 1, None]:
        responses = _post_import_by_url(tmp_path, monkeypatch, fake, {"url": url, "fullSearch": value})
        assert responses[-1][0] == 400


def test_import_by_url_endpoint_passes_full_search_to_the_job(tmp_path, monkeypatch) -> None:
    url = "https://www.instagram.com/p/Sc0001/"
    seen: list[bool] = []

    def fake(root, fac, url, full_search=False):
        seen.append(full_search)

    _post_import_by_url(tmp_path, monkeypatch, fake, {"url": url, "fullSearch": True})
    _post_import_by_url(tmp_path, monkeypatch, fake, {"url": url})

    assert seen == [True, False]


def test_import_by_url_endpoint_reports_an_early_stop_with_its_own_code(tmp_path, monkeypatch) -> None:
    from cookbook.post_import_job import SearchStoppedEarly

    def stopped(root, fac, url, full_search=False):
        raise SearchStoppedEarly

    responses = _post_import_by_url(tmp_path, monkeypatch, stopped, {"url": "https://www.instagram.com/p/Sc0001/"})

    assert responses.pop() == (404, {
        "error": "Post not found among the newest posts of the configured Instagram profile",
        "code": "search_stopped_early",
    })


def test_import_by_url_endpoint_returns_503_with_a_fixed_reason_when_the_api_fails(tmp_path, monkeypatch) -> None:
    """An API failure returns the fixed reason text and never the token."""
    import json

    from cookbook.import_reasons import REASONS
    from cookbook.instagram_api import InstagramApiError
    from instagram_fakes import TOKEN

    def failing(root, fac, url, full_search=False):
        raise InstagramApiError("token_invalid", http_status=401)

    monkeypatch.setattr(server, "import_post_by_url", failing)
    handler_type = server.make_handler(tmp_path, None)
    handler = object.__new__(handler_type)
    responses: list[Any] = []
    handler._json_response = lambda code, body: responses.append((code, body))

    body = json.dumps({"url": "https://www.instagram.com/p/Sc0001/"}).encode()
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = __import__("io").BytesIO(body)
    handler.path = "/api/import-instagram-url"
    handler.do_POST()
    status, payload = responses.pop()
    assert (status, payload) == (503, {"error": REASONS["token_invalid"], "code": "token_invalid"})
    assert TOKEN not in json.dumps(payload)


def test_import_by_url_endpoint_hides_unexpected_errors_behind_a_fixed_reply(tmp_path, monkeypatch, capsys) -> None:
    """Any other failure (bad config, database error) gets a fixed 503, never its message."""
    import json

    sentinel = "SENTINEL-do-not-log-db-detail"

    def broken(root, fac, url, full_search=False):
        raise RuntimeError(f"database said {sentinel}")

    monkeypatch.setattr(server, "import_post_by_url", broken)
    handler_type = server.make_handler(tmp_path, None)
    handler = object.__new__(handler_type)
    responses: list[Any] = []
    handler._json_response = lambda code, body: responses.append((code, body))

    body = json.dumps({"url": "https://www.instagram.com/p/Sc0001/"}).encode()
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(body)
    handler.path = "/api/import-instagram-url"
    handler.do_POST()

    status, payload = responses.pop()
    assert (status, payload) == (503, {"error": "Failed to import post from Instagram", "code": "import_failed"})
    assert sentinel not in json.dumps(payload)
    captured = capsys.readouterr()
    assert sentinel not in captured.out + captured.err
    assert "Instagram URL import failed: RuntimeError" in captured.err


def test_recipe_photo_served_from_database_including_legacy_saved_urls(tmp_path) -> None:
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import urlopen

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from cookbook.database import Base
    from cookbook.recipe_photo_repository import insert_recipe_photo

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    insert_recipe_photo(factory, "BCP_gsMu-WY", "image/jpeg", b"photo bytes")
    http = ThreadingHTTPServer(('127.0.0.1', 0), server.make_handler(tmp_path, factory))
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{http.server_port}'
    try:
        # Saved recipe edits hold the old cache URL, so it must keep resolving.
        for path in ['/recipes/photos/BCP_gsMu-WY', '/lizapanelim_posts_assets/BCP_gsMu-WY.jpg']:
            with urlopen(base + path) as response:
                assert response.read() == b"photo bytes"
                assert response.headers["Content-Type"] == "image/jpeg"
        for path in ['/recipes/photos/missing', '/lizapanelim_posts_assets/missing.jpg',
                     '/recipes/photos/nested/BCP_gsMu-WY']:
            with pytest.raises(HTTPError) as error:
                urlopen(base + path)
            assert error.value.code == 404
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
        engine.dispose()



def test_import_by_url_returns_parsed_fields(tmp_path, monkeypatch):
    """POST /api/import-instagram-url should return parsed caption fields if available."""
    import io
    import json

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cookbook import post_import_job
    from cookbook.database import Base, session_scope
    from cookbook.models import Recipe, RecipeState

    # Create config file
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    # Seed state at revision 1
    with session_scope(factory) as session:
        session.add(
            RecipeState(id=1, revision=1, payload={"overrides": {}, "custom": []})
        )

    # Mock import_post_by_url to insert a real recipe with a caption
    def mock_import_by_url(root, factory, url, full_search=False):
        with session_scope(factory) as session:
            recipe = Recipe(
                id="test_shortcode",
                image_url="https://example.com/photo.jpg",
                caption="עוגת שוקולד\n\nמצרכים:\n2 כוסות קמח\n1 כוס סוכר\n\nאופן ההכנה:\nערבבו הכל",
                timestamp_utc="2026-01-01T00:00:00Z",
                source="test_user",
                source_name="Test User",
            )
            session.add(recipe)
        return "test_shortcode", "test_user", "Test User", "https://example.com/photo.jpg"

    monkeypatch.setattr(post_import_job, "import_post_by_url", mock_import_by_url)
    monkeypatch.setattr(server, "import_post_by_url", mock_import_by_url)

    handler = object.__new__(server.make_handler(tmp_path, factory))
    handler.path = "/api/import-instagram-url"
    responses = []
    handler._json_response = lambda status, payload: responses.append((status, payload))

    body = json.dumps({"url": "https://www.instagram.com/p/test/"}).encode()
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(body)

    handler.do_POST()

    status, payload = responses.pop()
    assert status == 200, f"Got {status} with payload: {payload}"
    assert payload["id"] == "test_shortcode"
    assert "stateRevision" in payload
    assert "parsed" in payload
    assert payload["parsed"].get("ingredients")  # Should have parsed ingredients
    assert payload["stateRevision"] == 2  # Revision should be 2 (was 1, now 2)

    # Verify that the page's follow-up save works
    from cookbook.recipe_state_repository import load_recipe_state, save_recipe_state

    state = load_recipe_state(factory)
    assert state["revision"] == 2
    # Save with revision 2 should work (no conflict)
    new_rev = save_recipe_state(factory, state["state"], 2)
    assert new_rev == 3


def test_trello_card_request_does_not_overwrite_database_url(tmp_path, monkeypatch) -> None:
    """Regression: load_dotenv(override=True) in the Trello handler was overwriting
    DATABASE_URL with the .env file's localhost value, causing import subprocesses to
    fail with Connection Refused on every import attempt after the first Trello request."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cookbook.database import Base

    # .env contains a dev-machine DATABASE_URL pointing at localhost — correct for
    # local dev but wrong inside Docker where Postgres is at the service hostname.
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql://user:pw@127.0.0.1:5432/db\n"
        "TRELLO_API_KEY=key\nTRELLO_API_TOKEN=token\nTRELLO_BOARD_NAME=My Board\n"
    )
    # The process carries the correct Docker URL injected as an environment variable.
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pw@postgres:5432/db")

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    handler_cls = server.make_handler(tmp_path, factory)

    def fake_trello(method, path, *args, **kwargs):
        if path == "members/me/boards":
            return [{"id": "b1", "name": "My Board"}]
        if path == "boards/b1/lists":
            return [{"id": "l1", "name": "Tasks"}]
        if path == "lists/l1/cards":
            return []
        if path == "cards":
            return {"id": "c1", "url": "https://trello.com/c/c1"}
        if path == "cards/c1/checklists":
            return {"id": "cl1"}
        return {"id": "ci1"}

    monkeypatch.setattr(server, "_trello_request", fake_trello)

    body = json.dumps([{"id": "1", "name": "Milk", "done": False}]).encode()
    handler = object.__new__(handler_cls)
    handler.path = "/api/trello/cards"
    handler.headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
    handler.rfile = io.BytesIO(body)
    responses: list[tuple[int, Any]] = []
    handler._json_response = lambda status, payload: responses.append((status, payload))
    handler.do_POST()

    assert responses[-1][0] == 201
    # DATABASE_URL must still point to the Docker Postgres host, not localhost.
    assert os.environ["DATABASE_URL"] == "postgresql+psycopg://user:pw@postgres:5432/db"
    engine.dispose()

    engine.dispose()


def test_import_by_url_endpoint_logs_only_numbers_when_the_api_is_rate_limited(tmp_path, monkeypatch, capsys) -> None:
    """The server log gets the reason and numbers, never the URL, shortcode or Meta's message."""
    import json

    from cookbook.import_reasons import REASONS
    from cookbook.instagram_api import InstagramApiError

    def limited(root, fac, url, full_search=False):
        raise InstagramApiError("rate_limited", http_status=503, code=4)

    monkeypatch.setattr(server, "import_post_by_url", limited)
    handler_type = server.make_handler(tmp_path, None)
    handler = object.__new__(handler_type)
    responses: list[Any] = []
    handler._json_response = lambda code, body: responses.append((code, body))

    body = json.dumps({"url": "https://www.instagram.com/p/Sc0001/"}).encode()
    handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
    handler.rfile = __import__("io").BytesIO(body)
    handler.path = "/api/import-instagram-url"
    handler.do_POST()

    assert responses.pop() == (503, {"error": REASONS["rate_limited"], "code": "rate_limited"})
    err = capsys.readouterr().err
    assert err.splitlines() == ["Instagram URL import stopped: reason=rate_limited http=503 code=4 subcode=0"]
    assert "Sc0001" not in err
