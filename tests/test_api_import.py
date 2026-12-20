"""The import job against an in-memory database and the fake Graph API (no network)."""

from __future__ import annotations

import http.client
import json
import re
import sys
import time
from urllib.error import URLError

import pytest
from instagram_fakes import (
    ACCOUNT_ID,
    NAME,
    TOKEN,
    USERNAME,
    FakeGraph,
    error_body,
    json_response,
    make_item,
    make_video,
)
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from cookbook import import_service, instagram_api, post_import_job, recipe_photo_fetch
from cookbook import main as cli
from cookbook.database import Base, session_scope
from cookbook.instagram_api import InstagramApiError
from cookbook.models import Post, Recipe, RecipePhoto, RecipeState
from cookbook.post_import_job import (
    ImportRun,
    SearchStoppedEarly,
    import_new_posts,
    import_post_by_url,
)
from cookbook.post_repository import classify_source, mark_not_recipe
from cookbook.profile_import_repository import (
    is_backfill_complete,
    set_backfill_complete,
)
from cookbook.recipe_photo_repository import load_recipe_photo, replace_recipe_photo
from cookbook.recipe_state_repository import load_recipe_state

_PACING = 2.5
_REAL_SLEEP = time.sleep
_LINE = re.compile(r"IMPORT-(PROGRESS|TOTAL|IMPORTED|WAIT|RESULT|REASON): ([0-9]{1,10}|[A-Za-z0-9_-]{1,64})")


@pytest.fixture
def factory():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture(autouse=True)
def no_ambient_token(monkeypatch):
    # An empty variable wins over any real token in the developer's shell; the .env file is used.
    monkeypatch.setenv("INSTAGRAM_API_TOKEN", "")


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    # Pacing and rate-limit waits would otherwise take real minutes; tests record them instead.
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "cookbook.toml").write_text(
        f'username = "{USERNAME}"\nreverse = true\nenv_file = ".env"\n'
        f"request_delay_seconds = {_PACING}\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(f"INSTAGRAM_API_TOKEN={TOKEN}\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def fetched(monkeypatch) -> list[str]:
    """Every photo URL the job asks for; no request leaves the test."""

    urls: list[str] = []

    def fake_fetch(url: str) -> bytes | None:
        urls.append(url)
        return b"\xff\xd8synthetic-photo"

    monkeypatch.setattr(recipe_photo_fetch, "_fetch", fake_fetch)
    return urls


@pytest.fixture
def insert_calls(monkeypatch) -> list[str]:
    """Shortcodes the job tries to insert, in order. Seen and hidden posts must never be tried."""

    calls: list[str] = []
    real_insert = post_import_job.insert_missing_recipes

    def spy(factory_, recipes, *args, **kwargs):
        recipes = list(recipes)
        calls.extend(recipe.id for recipe in recipes)
        return real_insert(factory_, recipes, *args, **kwargs)

    monkeypatch.setattr(post_import_job, "insert_missing_recipes", spy)
    return calls


def _run(root, factory, graph) -> tuple[ImportRun, list[str], list[float]]:
    lines: list[str] = []
    sleeps: list[float] = []
    run = import_new_posts(
        root / "cookbook.toml", factory, transport=graph, sleep=sleeps.append, report=lines.append
    )
    return run, lines, sleeps


def _count(factory, model) -> int:
    with factory() as session:
        return session.scalar(select(func.count()).select_from(model))


def _seed_recipe(factory, shortcode: str, *, title: str = "", image_url: str = "") -> None:
    with session_scope(factory) as session:
        session.add(Post(shortcode=shortcode, url=f"https://www.instagram.com/p/{shortcode}/",
                         typename="GraphImage", is_video=False, is_recipe=True))
        session.add(Recipe(id=shortcode, image_url=image_url, caption="", timestamp_utc="2026-12-01T00:00:00+00:00",
                           title=title, source=USERNAME, added_via="instagram"))


def _expected_source() -> str:
    """The source a post-backed recipe is stored with, computed by the code under test."""
    post = Post(shortcode="x", url="", typename="GraphImage", is_video=False, is_recipe=True)
    return classify_source(Recipe(id="x", image_url="", caption="", timestamp_utc="", post=post))


def _seed_hidden(factory, shortcode: str) -> None:
    with session_scope(factory) as session:
        session.add(Post(shortcode=shortcode, url=f"https://www.instagram.com/p/{shortcode}/",
                         typename="GraphImage", is_video=False, is_recipe=False))


def test_run_imports_every_unseen_post_across_pages_and_skips_seen_and_hidden(root, factory, fetched, insert_calls):
    known, hidden = "Sc0010", "Sc0101"  # known on page 1, hidden on page 3
    _seed_recipe(factory, known, title="Kept title")
    _seed_hidden(factory, hidden)
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    run, _, _ = _run(root, factory, graph)

    assert run == ImportRun(imported=105, reviewed=107, total=107, skipped=0, photos_missing=0, stopped="")
    assert insert_calls == [f"Sc{n:04d}" for n in range(1, 108) if n not in (10, 101)]
    assert _count(factory, Post) == 107
    assert _count(factory, Recipe) == 106
    assert _count(factory, RecipePhoto) == 105
    with factory() as session:
        assert session.get(Recipe, hidden) is None
        assert session.get(Post, hidden).is_recipe is False
        assert session.get(Recipe, known).title == "Kept title"
    assert all("instagram.com" not in url for url in fetched)


def test_second_run_imports_nothing_and_exits_3(root, factory, fetched, insert_calls, monkeypatch):
    monkeypatch.setattr(post_import_job, "create_session_factory", lambda: factory)
    monkeypatch.setattr(instagram_api, "_default_transport", FakeGraph([make_item(n) for n in range(1, 108)]))
    monkeypatch.setattr(sys, "argv", ["cookbook-job", "--directory", str(root)])
    with pytest.raises(SystemExit) as first:
        post_import_job.main()
    assert first.value.code == 0

    insert_calls.clear()
    with pytest.raises(SystemExit) as second:
        post_import_job.main()
    assert second.value.code == 3
    assert insert_calls == []  # every post is already stored, so none is even tried
    assert _count(factory, Post) == 107


def test_video_uses_its_thumbnail_and_a_reel_url(root, factory, fetched):
    run, _, _ = _run(root, factory, FakeGraph([make_video(1)]))

    assert run.imported == 1
    with factory() as session:
        recipe = session.get(Recipe, "Sc0001")
        post = session.get(Post, "Sc0001")
    assert recipe.image_url == "https://cdn.example/Sc0001-cover.jpg"
    assert post.is_video is True
    assert post.typename == "GraphVideo"
    assert post.url == "https://www.instagram.com/reel/Sc0001/"
    assert fetched == ["https://cdn.example/Sc0001-cover.jpg"]


def test_missing_picture_urls_still_import_the_post_without_a_download(root, factory, fetched):
    run, _, _ = _run(root, factory, FakeGraph([make_item(1, media_url=None), make_video(2, thumbnail_url=None)]))

    assert run.imported == 2
    assert run.photos_missing == 2
    assert fetched == []
    with factory() as session:
        assert session.get(Recipe, "Sc0001").image_url == ""
        assert session.get(Recipe, "Sc0002").image_url == ""


def test_carousel_uses_its_first_image_child(root, factory, fetched):
    children = {"data": [
        {"media_type": "VIDEO", "media_url": "https://cdn.example/c1.mp4"},
        {"media_type": "IMAGE", "media_url": "https://cdn.example/c2.jpg"},
        {"media_type": "IMAGE", "media_url": "https://cdn.example/c3.jpg"},
    ]}
    item = make_item(4, media_type="CAROUSEL_ALBUM", media_url=None, children=children)

    _run(root, factory, FakeGraph([item]))

    with factory() as session:
        recipe = session.get(Recipe, "Sc0004")
        assert session.get(Post, "Sc0004").typename == "GraphSidecar"
    assert recipe.image_url == "https://cdn.example/c2.jpg"


def test_field_mapping_from_the_api_item(root, factory, fetched):
    run, _, _ = _run(root, factory, FakeGraph([make_item(5)]))

    assert run.imported == 1
    with factory() as session:
        recipe = session.get(Recipe, "Sc0005")
        post = session.get(Post, "Sc0005")
    assert recipe.timestamp_utc == "2026-12-03T06:05:43+00:00"
    assert recipe.caption == "Synthetic caption 5"
    assert recipe.source_name == "Example Profile"
    expected = classify_source(Recipe(id="x", image_url="", caption="", timestamp_utc="", post=post))
    assert recipe.source == expected  # a post is always classified by the same rule
    assert recipe.added_via == "instagram"
    assert post.url == "https://www.instagram.com/p/Sc0005/"
    assert post.typename == "GraphImage"
    assert post.is_video is False
    assert post.is_recipe is True


def test_invalid_permalink_or_timestamp_is_skipped_and_counted(root, factory, fetched):
    media = [
        make_item(1),
        make_item(2, permalink="https://example.com/p/Sc0002/"),
        make_item(3, timestamp="yesterday"),
        make_item(4, permalink=None),
    ]

    run, _, _ = _run(root, factory, FakeGraph(media))

    assert (run.imported, run.reviewed, run.total, run.skipped) == (1, 4, 4, 3)
    assert _count(factory, Post) == 1


def test_network_failure_on_page_two_keeps_page_one_and_the_next_run_finishes(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    graph = FakeGraph(media)
    for _ in range(4):
        graph.plan(URLError("network down"), when="after(C1)")

    run, _, _ = _run(root, factory, graph)

    assert run.stopped == "unavailable"
    assert run.imported == 50
    assert _count(factory, Post) == 50

    second, _, _ = _run(root, factory, FakeGraph(media))
    assert second.stopped == ""
    assert second.imported == 57
    assert _count(factory, Post) == 107
    assert _count(factory, Recipe) == 107


def test_truncated_response_is_retried_once_inside_a_run(root, factory, fetched):
    graph = FakeGraph([make_item(n) for n in range(1, 4)])
    graph.plan(http.client.IncompleteRead(b'{"data"'), when="business_discovery")

    run, _, sleeps = _run(root, factory, graph)

    assert run.stopped == ""
    assert run.imported == 3
    assert sleeps == [10, _PACING, _PACING]  # one retry wait, then the pacing between downloads


def test_truncated_response_every_time_stops_the_run_as_unavailable(root, factory, fetched):
    graph = FakeGraph([make_item(n) for n in range(1, 4)])
    for _ in range(4):
        graph.plan(http.client.IncompleteRead(b""), when="business_discovery")

    run, _, _ = _run(root, factory, graph)

    assert run.stopped == "unavailable"
    assert run.imported == 0


def test_photo_storage_failure_keeps_the_post_and_the_run_going(root, factory, fetched, monkeypatch):
    def broken(factory_, recipes):
        raise OSError("disk full")

    monkeypatch.setattr(post_import_job, "store_missing_photos", broken)

    run, lines, _ = _run(root, factory, FakeGraph([make_item(n) for n in range(1, 4)]))

    assert run.imported == 3
    assert run.photos_missing == 3
    assert run.stopped == ""
    assert "Photo storage skipped: OSError" in lines


def test_insert_conflict_counts_the_post_as_seen_and_the_run_continues(root, factory, fetched, monkeypatch):
    real_insert = post_import_job.insert_missing_recipes

    def conflicting(factory_, recipes):
        if any(recipe.id == "Sc0002" for recipe in recipes):
            raise IntegrityError("INSERT", {}, Exception("duplicate key"))
        return real_insert(factory_, recipes)

    monkeypatch.setattr(post_import_job, "insert_missing_recipes", conflicting)

    run, _, _ = _run(root, factory, FakeGraph([make_item(n) for n in range(1, 4)]))

    assert (run.imported, run.reviewed, run.stopped) == (2, 3, "")
    with factory() as session:
        assert session.get(Post, "Sc0002") is None


def test_sleeps_between_photo_downloads_only(root, factory, fetched):
    run, _, sleeps = _run(root, factory, FakeGraph([make_item(n) for n in range(1, 4)]))

    assert run.imported == 3
    assert len(fetched) == 3
    assert sleeps == [_PACING, _PACING]


def test_import_stores_the_caption_exactly_and_leaves_the_state_alone(root, factory, fetched):
    with session_scope(factory) as session:
        session.add(RecipeState(id=1, revision=1, payload={"overrides": {}, "custom": []}))
    caption = (
        "  עוגת שוקולד  \r\n\r\n  מצרכים: 2 כוסות קמח #baking https://example.com/r?a=1&b=2\r\n"
        "\u200d\U0001F469\u200d\U0001F373 \u200f\u2067RTL\u2069 <b>bold</b> </script>\r\n  "
    )
    _run(root, factory, FakeGraph([make_item(1, caption=caption)]))

    with factory() as session:
        stored = session.get(Recipe, "Sc0001").caption
    state = load_recipe_state(factory)
    assert stored == caption
    assert state["revision"] == 1
    assert state["state"]["overrides"] == {}


def test_url_import_replaces_the_original_caption_and_leaves_the_state_alone(root, factory, fetched):
    with session_scope(factory) as session:
        session.add(RecipeState(id=1, revision=1, payload={"overrides": {}, "custom": []}))
    _seed_recipe(factory, "Sc0002")

    import_post_by_url(root, factory, "https://www.instagram.com/p/Sc0002/",
                       transport=FakeGraph([make_item(n, caption=f"Caption {n}") for n in range(1, 3)]))

    with factory() as session:
        stored = session.get(Recipe, "Sc0002").caption
    state = load_recipe_state(factory)
    assert stored == "Caption 2"
    assert state["revision"] == 1
    assert state["state"]["overrides"] == {}


def test_report_lines_are_counters_codes_or_fixed_texts_only(root, factory, fetched):
    graph = FakeGraph([make_item(n) for n in range(1, 61)])
    graph.plan(json_response(error_body(4), 400), when="after(C1)")

    _, lines, _ = _run(root, factory, graph)

    assert "IMPORT-WAIT: 3600" in lines and "IMPORT-WAIT: 0" in lines
    for line in lines:
        if line.startswith("IMPORT-"):
            assert _LINE.fullmatch(line), line
        assert TOKEN not in line
        assert USERNAME not in line
        assert "Synthetic caption" not in line


def test_missing_token_makes_no_request_and_stops_with_token_missing(root, factory, fetched):
    (root / ".env").write_text("OTHER_SETTING=1\n", encoding="utf-8")
    graph = FakeGraph([make_item(1)])

    run, _, _ = _run(root, factory, graph)

    assert run.stopped == "token_missing"
    assert run.imported == 0
    assert graph.requests == []


def test_token_is_reread_from_the_env_file_on_every_run(root, factory, fetched):
    rotated = "TOKEN-SENTINEL-rotated"
    graph = FakeGraph([make_item(1)])
    _run(root, factory, graph)

    (root / ".env").write_text(f"INSTAGRAM_API_TOKEN={rotated}\n", encoding="utf-8")
    _run(root, factory, graph)

    headers = [headers["Authorization"] for _, headers in graph.requests]
    assert headers[0] == f"Bearer {TOKEN}"
    assert headers[-1] == f"Bearer {rotated}"


def test_token_never_reaches_stdout_stderr_or_the_run_even_when_meta_echoes_it(root, factory, fetched, monkeypatch, capsys):
    graph = FakeGraph([make_item(1)])
    graph.plan(json_response(error_body(100, f"bad token {TOKEN}"), 400), when="business_discovery")
    monkeypatch.setattr(post_import_job, "create_session_factory", lambda: factory)
    monkeypatch.setattr(instagram_api, "_default_transport", graph)
    monkeypatch.setattr(sys, "argv", ["cookbook-job", "--directory", str(root)])

    with pytest.raises(SystemExit) as caught:
        post_import_job.main()
    captured = capsys.readouterr()
    assert caught.value.code == 4
    assert "IMPORT-REASON: api_error" in captured.err
    assert TOKEN not in captured.out + captured.err

    graph.plan(json_response(error_body(100, f"bad token {TOKEN}"), 400), when="business_discovery")
    run, lines, _ = _run(root, factory, graph)
    assert run.stopped == "api_error"
    assert TOKEN not in " ".join(lines) and TOKEN not in repr(run)


def test_service_status_never_carries_the_token(tmp_path, monkeypatch):
    def job(root, update=None):
        # The same two lines the job prints for a stop, including Meta's text is never among them.
        stderr = "Instagram API stopped: reason=api_error http=400 code=100 subcode=0\nIMPORT-REASON: api_error\n"
        return import_service.JobResult(4, stderr, "")

    monkeypatch.setattr(import_service, "run_import_job", job)
    service = import_service.ImportService(tmp_path, refresh=lambda: None)
    service.start()
    for _ in range(500):
        if service.status()["status"] != "running":
            break
        _REAL_SLEEP(0.01)

    status = service.status()
    assert status["code"] == "incomplete"
    assert status["reason_code"] == "api_error"
    assert TOKEN not in str(status)


def test_job_stopped_exits_4_and_prints_the_reason_code(root, factory, fetched, monkeypatch, capsys):
    graph = FakeGraph([make_item(1)])
    graph.plan(json_response({}, 401), when="assigned_instagram_accounts")
    monkeypatch.setattr(post_import_job, "create_session_factory", lambda: factory)
    monkeypatch.setattr(instagram_api, "_default_transport", graph)
    monkeypatch.setattr(sys, "argv", ["cookbook-job", "--directory", str(root)])

    with pytest.raises(SystemExit) as caught:
        post_import_job.main()

    err = capsys.readouterr().err
    assert caught.value.code == 4
    assert "IMPORT-REASON: token_invalid" in err
    assert "Instagram API stopped: reason=token_invalid http=401 code=0 subcode=0" in err


def test_unexpected_error_exits_1_and_prints_only_the_exception_type(root, monkeypatch, capsys):
    def broken():
        raise RuntimeError("secret caption text")

    monkeypatch.setattr(post_import_job, "create_session_factory", broken)
    monkeypatch.setattr(sys, "argv", ["cookbook-job", "--directory", str(root)])

    with pytest.raises(SystemExit) as caught:
        post_import_job.main()

    err = capsys.readouterr().err
    assert caught.value.code == 1
    assert "Import job failed: RuntimeError" in err
    assert "secret caption text" not in err


def test_cli_stores_recipes_and_photos_and_writes_no_report_files(root, factory, fetched, monkeypatch):
    monkeypatch.setattr(cli, "create_session_factory", lambda: factory)
    monkeypatch.setattr(instagram_api, "_default_transport", FakeGraph([make_item(1), make_item(2)]))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(sys, "argv", ["cookbook", "--config", str(root / "cookbook.toml")])

    cli.main()

    assert _count(factory, Recipe) == 2
    assert _count(factory, RecipePhoto) == 2
    assert not list(root.glob("*.html"))
    assert not list(root.glob("*.json"))


def test_cli_stop_exits_4_with_the_fixed_reason(root, factory, fetched, monkeypatch, capsys):
    graph = FakeGraph([make_item(1)])
    graph.plan(json_response({}, 500), when="assigned_instagram_accounts")
    graph.plan(URLError("down"), when="assigned_instagram_accounts")
    graph.plan(URLError("down"), when="assigned_instagram_accounts")
    graph.plan(URLError("down"), when="assigned_instagram_accounts")
    monkeypatch.setattr(cli, "create_session_factory", lambda: factory)
    monkeypatch.setattr(instagram_api, "_default_transport", graph)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(sys, "argv", ["cookbook", "--config", str(root / "cookbook.toml")])

    with pytest.raises(SystemExit) as caught:
        cli.main()

    assert caught.value.code == 4
    assert "Instagram could not be reached" in capsys.readouterr().out


def test_url_import_finds_the_post_on_page_three_and_stops_paging_there(root, factory, fetched):
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    result = import_post_by_url(root, factory, "https://www.instagram.com/p/Sc0101/", transport=graph)

    assert result == ("Sc0101", _expected_source(), "Example Profile", "https://cdn.example/Sc0101.jpg")
    profile_calls = [url for url in graph.urls() if "business_discovery" in url]
    assert len(profile_calls) == 3


def test_url_import_returns_the_source_the_row_is_stored_with(root, factory, fetched):
    """The editor keeps the returned source, so it must equal the stored one, not the poster's name."""
    result = import_post_by_url(root, factory, "https://www.instagram.com/p/Sc0004/",
                                transport=FakeGraph([make_item(n) for n in range(1, 5)]))

    with factory() as session:
        stored = session.get(Recipe, "Sc0004").source
    assert result is not None and result[1] == stored == _expected_source()
    assert stored != USERNAME


def test_url_of_another_account_returns_none_and_changes_nothing(root, factory, fetched):
    graph = FakeGraph([make_item(1)])

    assert import_post_by_url(root, factory, "https://www.instagram.com/p/OtherAcc1/", transport=graph) is None
    assert _count(factory, Post) == 0
    assert fetched == []


def test_url_import_refreshes_image_and_photo_but_keeps_the_title(root, factory, fetched):
    _seed_recipe(factory, "Sc0003", title="My title", image_url="https://cdn.example/old.jpg")
    replace_recipe_photo(factory, "Sc0003", "image/jpeg", b"old-photo")

    import_post_by_url(root, factory, "https://www.instagram.com/p/Sc0003/",
                       transport=FakeGraph([make_item(n) for n in range(1, 4)]))

    with factory() as session:
        recipe = session.get(Recipe, "Sc0003")
        post = session.get(Post, "Sc0003")
    assert recipe.title == "My title"
    assert recipe.image_url == "https://cdn.example/Sc0003.jpg"
    assert post.is_recipe is True
    assert fetched == ["https://cdn.example/Sc0003.jpg"]
    assert load_recipe_photo(factory, "Sc0003")[0] == b"\xff\xd8synthetic-photo"


def test_url_import_restores_a_hidden_post_without_a_duplicate_row(root, factory, fetched):
    _seed_hidden(factory, "Sc0002")

    import_post_by_url(root, factory, "https://www.instagram.com/p/Sc0002/",
                       transport=FakeGraph([make_item(n) for n in range(1, 4)]))

    with factory() as session:
        assert session.get(Recipe, "Sc0002") is not None
        assert session.get(Post, "Sc0002").is_recipe is True
    assert _count(factory, Post) == 1


def test_reels_url_is_normalized(root, factory, fetched):
    result = import_post_by_url(root, factory, "https://www.instagram.com/reels/Sc0007/",
                                transport=FakeGraph([make_video(7)]))

    assert result is not None and result[0] == "Sc0007"
    with factory() as session:
        assert session.get(Post, "Sc0007").url == "https://www.instagram.com/reel/Sc0007/"


def test_non_instagram_url_returns_none_without_a_request(root, factory, fetched):
    graph = FakeGraph([make_item(1)])

    assert import_post_by_url(root, factory, "https://example.com/recipe/", transport=graph) is None
    assert graph.requests == []


def test_url_import_raises_at_once_on_rate_limit(root, factory, fetched):
    graph = FakeGraph([make_item(n) for n in range(1, 4)])
    graph.plan(json_response(error_body(4), 400), when="business_discovery")

    with pytest.raises(InstagramApiError) as caught:
        import_post_by_url(root, factory, "https://www.instagram.com/p/Sc0002/", transport=graph)

    assert caught.value.reason == "rate_limited"
    assert len(graph.requests) == 2  # the account lookup and one profile page


def test_a_rate_limited_run_reports_numbers_only_lines_that_match_the_logged_shapes(root, factory):
    graph = FakeGraph([make_item(n) for n in range(1, 4)])
    app = json.dumps({"call_count": 91, "total_cputime": 2, "total_time": 3})
    graph.plan(json_response(error_body(4), 400, {"x-app-usage": app}), when="business_discovery")
    lines: list[str] = []

    run = import_new_posts(root / "cookbook.toml", factory, transport=graph, report=lines.append)

    operator = [line for line in lines if line.startswith("Instagram API ")]
    assert run.imported == 3 and run.stopped == ""
    assert operator == [
        "Instagram API waiting: http=400 code=4 subcode=- wait=3600 requests=2 app_usage=91/2/3 buc_usage=-/-/-",
        "Instagram API usage: requests=3 app_usage=91/2/3 buc_usage=-/-/-",
    ]
    assert all(import_service._OPERATOR_LINE_RE.fullmatch(line) for line in operator)
    assert not any(TOKEN in line for line in lines)


def test_every_run_ends_with_a_usage_line_even_when_no_request_is_made(root, factory):
    (root / ".env").write_text("", encoding="utf-8")
    lines: list[str] = []

    run = import_new_posts(root / "cookbook.toml", factory, transport=FakeGraph([]), report=lines.append)

    assert run.stopped == "token_missing"
    assert lines[-1] == "Instagram API usage: requests=0 app_usage=-/-/- buc_usage=-/-/-"
    assert [line for line in lines if line.startswith("Instagram API usage")] == [lines[-1]]


def test_run_with_nothing_new_stops_after_the_first_page(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(media))

    graph = FakeGraph(media)
    run, _, _ = _run(root, factory, graph)

    assert (run.imported, run.reviewed, run.total) == (0, 50, 107)
    assert len(graph.requests) == 2  # the account lookup and the first page


def test_new_posts_are_imported_and_the_run_stops_at_the_first_known_page(root, factory, fetched):
    old = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(old))

    graph = FakeGraph([make_item(108), make_item(109), *old])
    run, _, _ = _run(root, factory, graph)

    assert run.imported == 2
    assert len(graph.requests) == 3
    with factory() as session:
        assert session.get(Post, "Sc0108") is not None
        assert session.get(Post, "Sc0109") is not None


def test_run_after_an_interrupted_first_import_imports_every_missing_post(root, factory, fetched):
    # The flag is off from the start here; clearing it is covered by the interrupted incremental run test.
    media = [make_item(n) for n in range(1, 108)]
    graph = FakeGraph(media)
    for _ in range(4):
        graph.plan(URLError("network down"), when="after(C1)")

    run, _, _ = _run(root, factory, graph)

    assert run.stopped == "unavailable"
    assert _count(factory, Post) == 50
    assert is_backfill_complete(factory, USERNAME) is False

    second, _, _ = _run(root, factory, FakeGraph(media))
    assert second.imported == 57

    third = FakeGraph(media)
    _run(root, factory, third)
    assert len(third.requests) == 2


def test_run_after_an_interrupted_incremental_run_fills_the_gap(root, factory, fetched):
    old = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(old))
    media = [make_item(n) for n in range(108, 228)] + old

    graph = FakeGraph(media)
    for _ in range(4):
        graph.plan(URLError("network down"), when="after(C1)")
    run, _, _ = _run(root, factory, graph)

    assert run.stopped == "unavailable"
    assert _count(factory, Post) == 107 + 50
    assert is_backfill_complete(factory, USERNAME) is False

    second, _, _ = _run(root, factory, FakeGraph(media))
    assert second.stopped == ""
    assert second.imported == 70
    assert _count(factory, Post) == 227


def test_crash_while_saving_leaves_the_profile_incomplete(root, factory, fetched, monkeypatch):
    old = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(old))
    assert is_backfill_complete(factory, USERNAME) is True

    def crash(factory_, recipes, *args, **kwargs):
        raise RuntimeError("synthetic save failure")

    monkeypatch.setattr(post_import_job, "insert_missing_recipes", crash)
    with pytest.raises(RuntimeError):
        _run(root, factory, FakeGraph([make_item(108), *old]))

    assert is_backfill_complete(factory, USERNAME) is False


def test_hidden_posts_stay_skipped_and_count_as_stored(root, factory, fetched, insert_calls):
    media = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(media))
    assert mark_not_recipe(factory, "Sc0010") is True
    insert_calls.clear()

    graph = FakeGraph(media)
    run, _, _ = _run(root, factory, graph)

    assert len(graph.requests) == 2
    assert insert_calls == []
    assert run.imported == 0
    with factory() as session:
        assert session.get(Post, "Sc0010").is_recipe is False
        assert session.get(Recipe, "Sc0010") is None


def test_existing_database_without_a_marker_walks_once_then_stops_early(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    for n in range(1, 108):
        _seed_recipe(factory, f"Sc{n:04d}")
    assert is_backfill_complete(factory, USERNAME) is False

    first = FakeGraph(media)
    run, _, _ = _run(root, factory, first)

    assert run.imported == 0
    assert len(first.requests) == 4
    assert is_backfill_complete(factory, USERNAME) is True

    second = FakeGraph(media)
    _run(root, factory, second)
    assert len(second.requests) == 2


def test_pinned_old_posts_do_not_hide_new_ones(root, factory, fetched):
    old = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(old))

    media = [*old[:5], make_item(108), make_item(109), *old[5:]]
    run, _, _ = _run(root, factory, FakeGraph(media))

    assert run.imported == 2
    with factory() as session:
        assert session.get(Post, "Sc0108") is not None
        assert session.get(Post, "Sc0109") is not None


def test_short_walk_does_not_mark_the_profile_complete(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    graph = FakeGraph(media)
    # Page 2 comes back without a media block, so the walk ends short of the total.
    graph.plan(
        json_response({"business_discovery": {"username": USERNAME, "name": NAME, "media_count": 107},
                       "id": ACCOUNT_ID}),
        when="after(C1)",
    )

    run, _, _ = _run(root, factory, graph)

    assert (run.imported, run.stopped) == (50, "")
    assert is_backfill_complete(factory, USERNAME) is False

    second, _, _ = _run(root, factory, FakeGraph(media))
    assert second.imported == 57
    assert is_backfill_complete(factory, USERNAME) is True


def test_last_page_without_any_count_does_not_mark_the_profile_complete(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    graph = FakeGraph(media)
    # Page 2 has neither media_count nor media, so its total would read as 0.
    graph.plan(
        json_response({"business_discovery": {"username": USERNAME, "name": NAME}, "id": ACCOUNT_ID}),
        when="after(C1)",
    )

    run, _, _ = _run(root, factory, graph)

    assert (run.imported, run.stopped) == (50, "")
    assert is_backfill_complete(factory, USERNAME) is False

    second, _, _ = _run(root, factory, FakeGraph(media))
    assert second.imported == 57
    assert is_backfill_complete(factory, USERNAME) is True


def test_full_walk_with_no_count_on_the_last_page_still_marks_the_profile_complete(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    graph = FakeGraph(media)
    # The last page keeps its posts but has no media_count; page 1 reported 107, so the walk is complete.
    graph.plan(
        json_response({"business_discovery": {"username": USERNAME, "name": NAME,
                                              "media": {"data": media[100:]}},
                       "id": ACCOUNT_ID}),
        when="after(C2)",
    )

    run, _, _ = _run(root, factory, graph)

    assert (run.imported, run.reviewed, run.stopped) == (107, 107, "")
    assert is_backfill_complete(factory, USERNAME) is True


def test_no_page_reporting_a_media_count_keeps_the_profile_incomplete(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    graph = FakeGraph(media)
    for when, start in [("media.limit(50){", 0), ("after(C1)", 50), ("after(C2)", 100)]:
        block: dict[str, object] = {"data": media[start:start + 50]}
        if start + 50 < len(media):
            block["paging"] = {"cursors": {"before": "B", "after": f"C{start // 50 + 1}"}}
        graph.plan(
            json_response({"business_discovery": {"username": USERNAME, "name": NAME, "media": block},
                           "id": ACCOUNT_ID}),
            when=when,
        )

    run, _, _ = _run(root, factory, graph)

    assert (run.imported, run.reviewed, run.stopped) == (107, 107, "")
    assert is_backfill_complete(factory, USERNAME) is False


def test_unusable_item_does_not_disable_the_early_stop(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    media[4] = make_item(5, permalink="https://example.com/p/Sc0005/")
    _run(root, factory, FakeGraph(media))

    graph = FakeGraph(media)
    _run(root, factory, graph)

    assert len(graph.requests) == 2


def test_marker_belongs_to_one_profile(root, factory, fetched):
    media = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(media))
    assert is_backfill_complete(factory, USERNAME) is True

    (root / "cookbook.toml").write_text(
        f'username = "other_profile"\nreverse = true\nenv_file = ".env"\n'
        f"request_delay_seconds = {_PACING}\n",
        encoding="utf-8",
    )
    graph = FakeGraph(media, username="other_profile")
    _run(root, factory, graph)

    assert len(graph.requests) == 4


@pytest.mark.parametrize("complete", [False, True])
def test_url_import_saves_only_that_post_and_leaves_the_marker_alone(root, factory, fetched, complete):
    for n in range(1, 4):
        _seed_recipe(factory, f"Sc{n:04d}")
    set_backfill_complete(factory, USERNAME, complete)

    import_post_by_url(root, factory, "https://www.instagram.com/p/Sc0101/",
                       transport=FakeGraph([make_item(n) for n in range(1, 108)]))

    assert _count(factory, Post) == 4
    assert is_backfill_complete(factory, USERNAME) is complete


URL = "https://www.instagram.com/p/{}/"


def _store_numbers(factory, numbers, *, complete: bool = True) -> None:
    for n in numbers:
        _seed_recipe(factory, f"Sc{n:04d}")
    set_backfill_complete(factory, USERNAME, complete)


def test_quick_search_for_an_unknown_link_stops_after_the_first_stored_page(root, factory, fetched):
    _store_numbers(factory, range(1, 108))
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    with pytest.raises(SearchStoppedEarly):
        import_post_by_url(root, factory, URL.format("Sc9999"), transport=graph)

    assert len(graph.requests) == 2  # the account lookup and the first page
    assert _count(factory, Post) == 107
    assert is_backfill_complete(factory, USERNAME) is True
    assert fetched == []


def test_one_unstored_post_on_the_first_page_keeps_the_quick_search_going(root, factory, fetched):
    _store_numbers(factory, range(2, 108))
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    with pytest.raises(SearchStoppedEarly):
        import_post_by_url(root, factory, URL.format("Sc9999"), transport=graph)

    assert len(graph.requests) == 3


def test_flag_off_walks_the_whole_profile_for_an_unknown_link(root, factory, fetched):
    _store_numbers(factory, range(1, 108), complete=False)
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    assert import_post_by_url(root, factory, URL.format("Sc9999"), transport=graph) is None
    assert len(graph.requests) == 4


@pytest.mark.parametrize("kind", ["stored", "hidden", "recipe_only"])
def test_a_known_link_on_page_three_is_found_with_the_flag_on(root, factory, fetched, kind):
    for n in range(1, 108):
        if n != 101:
            _seed_recipe(factory, f"Sc{n:04d}")
    if kind == "stored":
        _seed_recipe(factory, "Sc0101")
    elif kind == "hidden":
        _seed_hidden(factory, "Sc0101")
    else:
        with session_scope(factory) as session:
            session.add(Recipe(id="Sc0101", image_url="", caption="", timestamp_utc="2026-12-01T00:00:00+00:00",
                               title="", source=USERNAME, added_via="instagram"))
    set_backfill_complete(factory, USERNAME, True)
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    result = import_post_by_url(root, factory, URL.format("Sc0101"), transport=graph)

    assert result is not None and result[0] == "Sc0101"
    assert len(graph.requests) == 4


def test_quick_search_misses_a_post_missing_from_storage_and_full_search_imports_only_it(root, factory, fetched):
    _store_numbers(factory, [n for n in range(1, 108) if n != 101])
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    with pytest.raises(SearchStoppedEarly):
        import_post_by_url(root, factory, URL.format("Sc0101"), transport=graph)
    result = import_post_by_url(root, factory, URL.format("Sc0101"),
                                transport=FakeGraph([make_item(n) for n in range(1, 108)]), full_search=True)

    assert result is not None and result[0] == "Sc0101"
    assert _count(factory, Post) == 107
    assert is_backfill_complete(factory, USERNAME) is True


def test_full_search_for_an_absent_link_walks_everything_and_returns_none(root, factory, fetched):
    _store_numbers(factory, range(1, 108))
    graph = FakeGraph([make_item(n) for n in range(1, 108)])

    assert import_post_by_url(root, factory, URL.format("Sc9999"), transport=graph, full_search=True) is None
    assert len(graph.requests) == 4


def test_old_pinned_posts_above_new_ones_do_not_hide_either_new_post(root, factory, fetched):
    old = [make_item(n) for n in range(1, 108)]
    _run(root, factory, FakeGraph(old))

    media = [*old[:5], make_item(108), *old[5:54], make_item(109), *old[54:]]
    # The page-two link goes first: once Sc0108 is stored, page one would hold only stored posts.
    on_page_two = import_post_by_url(root, factory, URL.format("Sc0109"), transport=FakeGraph(media))
    on_page_one = import_post_by_url(root, factory, URL.format("Sc0108"), transport=FakeGraph(media))

    assert on_page_two is not None and on_page_two[0] == "Sc0109"
    assert on_page_one is not None and on_page_one[0] == "Sc0108"


def test_a_page_of_only_unusable_posts_does_not_stop_the_quick_search(root, factory, fetched):
    media = [make_item(n, permalink=f"https://example.com/p/Sc{n:04d}/") for n in range(1, 51)]
    media += [make_item(n) for n in range(51, 108)]
    _store_numbers(factory, range(51, 108))
    graph = FakeGraph(media)

    with pytest.raises(SearchStoppedEarly):
        import_post_by_url(root, factory, URL.format("Sc9999"), transport=graph)

    assert len(graph.requests) == 3  # the stop waits for page two, the first page with usable posts


@pytest.mark.parametrize("outcome", ["found", "early_stop", "not_found", "rate_limited"])
def test_every_url_search_logs_exactly_one_usage_line_without_token_or_shortcode(root, factory, fetched, outcome):
    _store_numbers(factory, range(1, 108))
    graph = FakeGraph([make_item(n) for n in range(1, 108)])
    link, full_search = {
        "found": ("Sc0003", False),
        "early_stop": ("Sc9999", False),
        "not_found": ("Sc9999", True),
        "rate_limited": ("Sc0003", False),
    }[outcome]
    if outcome == "rate_limited":
        graph.plan(json_response(error_body(4), 400), when="business_discovery")
    lines: list[str] = []

    try:
        import_post_by_url(root, factory, URL.format(link), transport=graph, full_search=full_search,
                           report=lines.append)
    except (SearchStoppedEarly, InstagramApiError):
        pass

    assert len(lines) == 1
    assert import_service._OPERATOR_LINE_RE.fullmatch(lines[0])
    assert lines[0].startswith("Instagram API usage: requests=")
    assert not any(TOKEN in line or link in line for line in lines)
