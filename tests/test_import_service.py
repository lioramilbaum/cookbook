"""Test application imports without contacting Instagram."""
from __future__ import annotations

import io
import re
import subprocess
import threading

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cookbook import import_service, post_import_job, server
from cookbook.browser_scraper import BatchResult
from cookbook.database import Base
from cookbook.models import Post, Recipe
from cookbook.post_repository import (
    insert_missing_recipes,
    load_recipes,
    mark_not_recipe,
)
from cookbook.recipe_photo_repository import insert_recipe_photo, load_recipe_photo


def batch(imported=0, remaining=0):
    return BatchResult(imported=imported, remaining=remaining, scan_mode='full',
                       scan_complete=True, newest_taken_at=None, stopped_early=False)


def test_import_selects_one_unseen_post_and_preserves_existing_data(tmp_path, monkeypatch, capsys):
    (tmp_path / 'cookbook.toml').write_text('username = "example"\nlimit = 9\nignore_cached_posts = true\n')
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    def recipe(code):
        item = Recipe(id=code, image_url='', caption='', timestamp_utc='2026-01-01')
        item.post = Post(shortcode=code, url='https://example.com', typename='GraphImage', is_video=False)
        return item
    insert_missing_recipes(factory, [recipe('hidden'), recipe('known')])
    mark_not_recipe(factory, 'hidden')
    calls = []
    cached = []
    def fetch(username, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            kwargs['on_recipe'](recipe('next'))
            return batch(imported=1)
        return batch()
    monkeypatch.setattr(post_import_job, 'import_unseen_browser', fetch)
    monkeypatch.setattr(post_import_job, 'store_missing_photos', lambda factory, recipes: cached.append(recipes))
    monkeypatch.setattr(post_import_job, 'load_dotenv', lambda *args: None)
    assert post_import_job.import_next_post(tmp_path, factory) == 1
    assert calls[0]['seen_shortcodes'] == {'hidden', 'known'}
    assert calls[0]['max_posts'] == 1 and calls[0]['headless'] is True
    assert calls[0]['synced_through'] is None
    assert {item.id for item in load_recipes(factory, False)} == {'known', 'next'}
    assert len(cached) == 1
    assert capsys.readouterr().err == f'{import_service.RESULT_PREFIX}next\n{import_service.IMPORTED_PREFIX}1\n'
    assert post_import_job.import_next_post(tmp_path, factory) == 0
    assert len(cached) == 1
    assert capsys.readouterr().err == ""
    engine.dispose()


@pytest.mark.parametrize('code,status', [(0, 'succeeded'), (3, 'empty'), (1, 'failed'), (4, 'failed')])
def test_worker_outcomes_do_not_expose_scraper_output(tmp_path, monkeypatch, code, status):
    refreshed = []
    monkeypatch.setattr(import_service, 'run_scraper',
                        lambda root, progress, on_imported: (code, '', '', int(code == 0), 0))
    service = import_service.ImportService(tmp_path, lambda: refreshed.append(True))
    service._run()
    assert service.status()['status'] == status
    assert bool(refreshed) == (code == 0)


def test_worker_rejects_overlapping_requests_and_allows_retry(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def run(*args, **kwargs):
        entered.set()
        release.wait(3)
        return 3, '', '', 0, 0
    monkeypatch.setattr(import_service, 'run_scraper', run)
    service = import_service.ImportService(tmp_path, lambda: None)
    assert service.start()
    assert entered.wait(2)
    assert not service.start()
    assert service.status()['status'] == 'running'
    release.set()


def test_timeout_is_reported_without_private_details(tmp_path, monkeypatch):
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired('private details', 1800)
    monkeypatch.setattr(import_service, 'run_scraper', run)
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['status'] == 'failed' and service.status()['code'] == 'timeout'
    assert 'timed out' in service.status()['message']
    assert 'private details' not in service.status()['message']


def test_import_http_status_and_duplicate_request(tmp_path, monkeypatch):
    class FakeService:
        running = False
        def __init__(self, *args): pass
        def status(self): return {'status': 'running' if self.running else 'idle', 'message': ''}
        def start(self):
            if self.running: return False
            self.running = True
            return True
    monkeypatch.setattr(server, 'ImportService', FakeService)
    handler = object.__new__(server.make_handler(tmp_path, None))
    handler.path = '/api/import-post'
    responses = []
    handler._json_response = lambda code, body: responses.append((code, body))
    handler.do_GET()
    assert responses.pop()[1]['status'] == 'idle'
    def post(body, content_type='application/json'):
        handler.headers = {'Content-Length': str(len(body)), 'Content-Type': content_type}
        handler.rfile = io.BytesIO(body)
        handler.do_POST()
        return responses.pop()[0]
    assert post(b'{}', 'text/plain') == 400
    assert post(b'{"command":"anything"}') == 400
    assert post(b'{}') == 202
    assert post(b'{}') == 409


def test_timeout_terminates_browser_process_group(tmp_path, monkeypatch):
    killed = []
    class Process:
        pid = 12345
        returncode = -9
        calls = 0
        stderr = io.StringIO()
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def wait(self, timeout=None):
            self.calls += 1
            if timeout is not None:
                assert timeout == 1800
                raise subprocess.TimeoutExpired('worker', timeout)
    def popen(command, **kwargs):
        assert command[1:3] == ['-m', 'cookbook.post_import_job']
        assert kwargs['start_new_session'] is True
        assert kwargs['stdout'] == subprocess.DEVNULL and kwargs['stderr'] == subprocess.PIPE
        return Process()
    monkeypatch.setattr(import_service.subprocess, 'Popen', popen)
    monkeypatch.setattr(import_service.os, 'killpg', lambda pid, sig: killed.append(pid))
    with pytest.raises(subprocess.TimeoutExpired):
        import_service.run_scraper(tmp_path)
    assert killed == [12345]


def test_failed_import_logs_the_scraper_output_and_shows_only_the_safe_reason(tmp_path, monkeypatch, capsys):
    """Regression: a failed import gave no clue why, because the scraper's output was discarded."""
    errors = (
        "Traceback ... password=hunter2 ...\n"
        f"{import_service.REASON_PREFIX}pagination_unconfirmed\n"
    )
    monkeypatch.setattr(import_service, 'run_scraper', lambda root, progress, on_imported: (4, errors, '', 0, 0))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()

    status = service.status()
    assert 'Instagram did not confirm the profile pagination end' in status['message']
    assert (status['code'], status['reason_code']) == ('incomplete', 'pagination_unconfirmed')
    assert 'hunter2' not in str(status) and 'Traceback' not in str(status)
    logged = capsys.readouterr().err
    assert 'exited with code 4' in logged and 'pagination_unconfirmed' in logged


def test_unknown_reason_from_the_job_is_not_passed_to_the_page(tmp_path, monkeypatch):
    monkeypatch.setattr(import_service, 'run_scraper', lambda root, progress, on_imported: (4, f"{import_service.REASON_PREFIX}password=hunter2\n", '', 0, 0))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['reason_code'] == '' and 'hunter2' not in str(service.status())


def test_every_status_carries_a_code_the_page_can_localize(tmp_path, monkeypatch):
    def run(code, errors=''):
        monkeypatch.setattr(import_service, 'run_scraper', lambda root, progress, on_imported: (code, errors, '', 0, 0))
        service = import_service.ImportService(tmp_path, lambda: None)
        service._run()
        return service.status()['code']
    assert [run(0), run(3), run(1), run(4)] == ['succeeded', 'empty', 'failed', 'incomplete']
    assert import_service.ImportService(tmp_path, lambda: None).status()['code'] == ''



def test_failed_import_without_a_reason_keeps_the_generic_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(import_service, 'run_scraper', lambda root, progress, on_imported: (1, 'Traceback: boom', '', 0, 0))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()

    assert 'boom' not in service.status()['message']
    assert 'Traceback: boom' in capsys.readouterr().err


def test_job_reports_why_the_scan_was_incomplete(tmp_path, monkeypatch, capsys):
    def incomplete(root, factory, **kwargs):
        raise post_import_job.IncompleteProfileError('pagination_incomplete')
    monkeypatch.setattr(post_import_job, 'import_new_posts', incomplete)
    monkeypatch.setattr(post_import_job, 'create_session_factory', lambda: None)
    monkeypatch.setattr(post_import_job, 'load_dotenv', lambda *args: None)
    monkeypatch.setattr('sys.argv', ['job', '--directory', str(tmp_path)])

    with pytest.raises(SystemExit) as exit_info:
        post_import_job.main()

    assert exit_info.value.code == 4
    assert f"{import_service.REASON_PREFIX}pagination_incomplete" in capsys.readouterr().err


def test_run_scraper_returns_the_job_stderr(tmp_path, monkeypatch):
    class Process:
        returncode = 4
        def __enter__(self): return self
        def __exit__(self, *args): pass
        stderr = io.StringIO('reason text')
        def wait(self, timeout=None): return 4
    monkeypatch.setattr(import_service.subprocess, 'Popen', lambda command, **kwargs: Process())

    assert import_service.run_scraper(tmp_path) == (4, 'reason text', '', 0, 0)


def test_import_post_by_url_scrapes_and_stores_recipe(tmp_path, monkeypatch):
    """Regression: manually adding an Instagram URL must create a Recipe+Post in the DB."""
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    fetched_paths = []

    def fake_fetch(media_path, **kwargs):
        fetched_paths.append(media_path)
        item = Recipe(
            id="Dcnm2wQtTVk", image_url="https://images.example/post.jpg",
            caption="test", timestamp_utc="2026-01-01",
        )
        item.post = Post(shortcode="Dcnm2wQtTVk", url="https://www.instagram.com/p/Dcnm2wQtTVk/", typename="GraphImage", is_video=False)
        return item

    monkeypatch.setattr(post_import_job, "fetch_post_by_url_browser", fake_fetch)
    monkeypatch.setattr(post_import_job, "store_missing_photos", lambda f, r: None)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)

    result = post_import_job.import_post_by_url(
        tmp_path, factory, "https://www.instagram.com/p/Dcnm2wQtTVk/"
    )

    assert result is not None
    shortcode, source, _name, image_url = result
    assert shortcode == "Dcnm2wQtTVk"
    assert image_url == "https://images.example/post.jpg"
    assert fetched_paths == ["/p/Dcnm2wQtTVk/"]
    assert {r.id for r in load_recipes(factory, False)} == {"Dcnm2wQtTVk"}
    engine.dispose()


def test_import_post_by_url_refreshes_existing_image_and_cached_photo(tmp_path, monkeypatch):
    """Re-importing a URL must replace a stale Instagram cover without losing its title."""
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    existing = Recipe(
        id="reel1", image_url="https://cdn.example/placeholder.png", caption="old",
        timestamp_utc="2026-01-01", title="Peach Syrup", added_via="instagram",
    )
    existing.post = Post(
        shortcode="reel1", url="https://www.instagram.com/reel/reel1/",
        typename="GraphVideo", is_video=True,
    )
    insert_missing_recipes(factory, [existing])
    insert_recipe_photo(factory, "reel1", "image/png", b"placeholder")

    def fake_fetch(media_path, **kwargs):
        item = Recipe(
            id="reel1", image_url="https://cdn.example/cover.jpg?stp=required",
            caption="fresh", timestamp_utc="2026-02-01",
        )
        item.post = Post(
            shortcode="reel1", url="https://www.instagram.com/reel/reel1/",
            typename="GraphVideo", is_video=True,
        )
        item._photo_bytes = b"correct cover"
        item._photo_content_type = "image/jpeg"
        return item

    monkeypatch.setattr(post_import_job, "fetch_post_by_url_browser", fake_fetch)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)

    result = post_import_job.import_post_by_url(
        tmp_path, factory, "https://www.instagram.com/reel/reel1/"
    )

    assert result is not None
    refreshed = load_recipes(factory, False)[0]
    assert refreshed.title == "Peach Syrup"
    assert refreshed.image_url == "https://cdn.example/cover.jpg?stp=required"
    assert load_recipe_photo(factory, "reel1") == (b"correct cover", "image/jpeg")
    engine.dispose()


def test_import_post_by_url_supports_reel_urls(tmp_path, monkeypatch):
    """Regression: reel URLs must extract /reel/ media path, not /p/."""
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    fetched_paths = []

    def fake_fetch(media_path, **kwargs):
        fetched_paths.append(media_path)
        item = Recipe(id="DMTxeG4J0H3", image_url="", caption="", timestamp_utc="2026-01-01")
        item.post = Post(shortcode="DMTxeG4J0H3", url="https://www.instagram.com/reel/DMTxeG4J0H3/", typename="GraphVideo", is_video=True)
        return item

    monkeypatch.setattr(post_import_job, "fetch_post_by_url_browser", fake_fetch)
    monkeypatch.setattr(post_import_job, "store_missing_photos", lambda f, r: None)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)

    result = post_import_job.import_post_by_url(
        tmp_path, factory, "https://www.instagram.com/reel/DMTxeG4J0H3/"
    )

    assert result is not None
    shortcode, _, __, ___ = result
    assert shortcode == "DMTxeG4J0H3"
    assert fetched_paths == ["/reel/DMTxeG4J0H3/"]
    engine.dispose()


def test_import_post_by_url_normalizes_plural_reels_urls(tmp_path, monkeypatch):
    """Instagram share URLs sometimes use /reels/, which the scraper expects as /reel/."""
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    fetched_paths = []

    def fake_fetch(media_path, **kwargs):
        fetched_paths.append(media_path)
        item = Recipe(id="DcJrkA1qjH9", image_url="https://images.example/peach.jpg", caption="", timestamp_utc="2026-01-01")
        item.post = Post(shortcode=item.id, url="https://www.instagram.com/reel/DcJrkA1qjH9/", typename="GraphVideo", is_video=True)
        return item

    monkeypatch.setattr(post_import_job, "fetch_post_by_url_browser", fake_fetch)
    monkeypatch.setattr(post_import_job, "store_missing_photos", lambda f, r: None)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)

    result = post_import_job.import_post_by_url(
        tmp_path, factory, "https://www.instagram.com/reels/DcJrkA1qjH9/"
    )

    assert result is not None
    assert result[0] == "DcJrkA1qjH9"
    assert fetched_paths == ["/reel/DcJrkA1qjH9/"]
    engine.dispose()


def test_import_post_by_url_includes_extracted_instagram_username(tmp_path, monkeypatch):
    """Regression: source must come from the scraped page, not be hardcoded."""
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    def fake_fetch(media_path, **kwargs):
        item = Recipe(id="Dcnm2wQtTVk", image_url="", caption="", timestamp_utc="2026-01-01")
        item.post = Post(shortcode="Dcnm2wQtTVk", url="https://www.instagram.com/p/Dcnm2wQtTVk/", typename="GraphImage", is_video=False)
        item._instagram_username = "lizapanelim"
        return item

    monkeypatch.setattr(post_import_job, "fetch_post_by_url_browser", fake_fetch)
    monkeypatch.setattr(post_import_job, "store_missing_photos", lambda f, r: None)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)

    result = post_import_job.import_post_by_url(
        tmp_path, factory, "https://www.instagram.com/p/Dcnm2wQtTVk/"
    )

    assert result[:2] == ("Dcnm2wQtTVk", "lizapanelim")
    engine.dispose()


def test_import_post_by_url_returns_none_for_non_instagram_url(tmp_path, monkeypatch):
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)
    assert post_import_job.import_post_by_url(tmp_path, factory, "https://example.com/recipe") is None
    engine.dispose()


def test_import_post_by_url_returns_none_when_scraper_fails(tmp_path, monkeypatch):
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(post_import_job, "fetch_post_by_url_browser", lambda *args, **kwargs: None)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)
    result = post_import_job.import_post_by_url(
        tmp_path, factory, "https://www.instagram.com/reel/DMTxeG4J0H3/"
    )
    assert result is None
    engine.dispose()


def test_import_next_post_fills_override_from_caption(tmp_path, monkeypatch):
    """import_next_post should parse caption and fill recipe override."""
    from cookbook.models import RecipeState
    from cookbook.database import session_scope

    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    # Seed state at revision 1
    with session_scope(factory) as session:
        session.add(
            RecipeState(id=1, revision=1, payload={"overrides": {}, "custom": []})
        )

    # Mock fetch_posts_browser to return a recipe with Hebrew caption
    def recipe_with_caption(code):
        item = Recipe(
            id=code,
            image_url="",
            caption="עוגת שוקולד\n\nמצרכים:\n2 כוסות קמח\n1 כוס סוכר\n\nאופן ההכנה:\nערבבו הכל",
            timestamp_utc="2026-01-01",
        )
        item.post = Post(shortcode=code, url="https://example.com", typename="GraphImage", is_video=False)
        return item

    def fetch(username, **kwargs):
        kwargs["on_recipe"](recipe_with_caption("new_recipe"))
        return batch(imported=1)

    monkeypatch.setattr(post_import_job, "import_unseen_browser", fetch)
    monkeypatch.setattr(post_import_job, "store_missing_photos", lambda factory, recipes: None)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)

    imported = post_import_job.import_next_post(tmp_path, factory)
    assert imported == 1

    # Check that the state was updated with parsed fields
    from cookbook.recipe_state_repository import load_recipe_state

    state = load_recipe_state(factory)
    assert state["revision"] == 2
    assert "new_recipe" in state["state"]["overrides"]
    override = state["state"]["overrides"]["new_recipe"]
    assert override.get("title") or override.get("ingredients") or override.get("instructions")

    engine.dispose()


def test_import_next_post_caption_error_does_not_fail_import(tmp_path, monkeypatch):
    """import_next_post should not fail if caption parsing raises an exception."""
    (tmp_path / "cookbook.toml").write_text('username = "example"\nlimit = 1\n')
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    # Mock fetch_posts_browser to return a recipe
    def recipe(code):
        item = Recipe(id=code, image_url="", caption="test", timestamp_utc="2026-01-01")
        item.post = Post(shortcode=code, url="https://example.com", typename="GraphImage", is_video=False)
        return item

    def fetch(username, **kwargs):
        kwargs["on_recipe"](recipe("test_recipe"))
        return batch(imported=1)

    # Mock populate_recipe_from_caption to raise an exception
    def raise_error(*args, **kwargs):
        raise Exception("Simulated parsing error")

    monkeypatch.setattr(post_import_job, "import_unseen_browser", fetch)
    monkeypatch.setattr(post_import_job, "store_missing_photos", lambda factory, recipes: None)
    monkeypatch.setattr(post_import_job, "load_dotenv", lambda *args: None)
    monkeypatch.setattr(post_import_job, "populate_recipe_from_caption", raise_error)

    # Should still return 1 (successful import) even though parsing failed
    imported = post_import_job.import_next_post(tmp_path, factory)
    assert imported == 1

    engine.dispose()


def test_progress_streams_before_worker_exit_and_rejects_private_output(tmp_path, monkeypatch):
    """Use a real worker pipe: progress must arrive while the job still runs."""
    import sys

    real_popen = subprocess.Popen
    release = tmp_path / 'release-worker'
    script = (
        "import pathlib,time,sys\n"
        "print('IMPORT-PROGRESS: password=private',file=sys.stderr,flush=True)\n"
        "print('IMPORT-PROGRESS: -1',file=sys.stderr,flush=True)\n"
        "print('IMPORT-PROGRESS: 12',file=sys.stderr,flush=True)\n"
        f"while not pathlib.Path({str(release)!r}).exists(): time.sleep(.01)\n"
        "print('IMPORT-PROGRESS: 24',file=sys.stderr,flush=True)\n"
    )
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    observed = threading.Event()
    counts = []
    result = []
    def progress(count):
        counts.append(count)
        observed.set()
    worker = threading.Thread(target=lambda: result.append(import_service.run_scraper(tmp_path, progress)))
    worker.start()
    try:
        assert observed.wait(3)
        assert worker.is_alive()
        assert counts == [12]
    finally:
        release.touch()
        worker.join(3)
    assert counts == [12, 24]
    assert result[0][0] == 0


def test_reviewed_count_is_retained_at_completion_and_reset_for_each_job(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def run(root, progress, on_imported):
        progress(24)
        progress(12)
        entered.set()
        release.wait(3)
        return 3, '', '', 0, 0
    monkeypatch.setattr(import_service, 'run_scraper', run)
    service = import_service.ImportService(tmp_path, lambda: None)
    assert service.status()['reviewed_posts'] == 0
    assert service.start()
    assert entered.wait(2)
    assert service.status()['reviewed_posts'] == 24
    release.set()
    # Wait for the actual worker to record its terminal status.
    import time
    deadline = time.monotonic() + 2
    while service.status()['status'] == 'running' and time.monotonic() < deadline:
        time.sleep(.01)
    assert service.status()['reviewed_posts'] == 24
    monkeypatch.setattr(import_service.threading, 'Thread', lambda **kwargs: type('Thread', (), {'start': lambda self: None})())
    assert service.start()
    assert service.status()['reviewed_posts'] == 0


def test_timeout_covers_child_stderr_after_parent_exits(tmp_path, monkeypatch):
    """A departed worker's browser child must not keep the import running forever."""
    import os
    import signal
    import sys
    import time

    real_popen = subprocess.Popen
    timeout = .4
    monkeypatch.setattr(import_service, '_JOB_TIMEOUT', timeout)
    child_pid = tmp_path / 'child-pid'
    parent_pid = tmp_path / 'parent-pid'
    script = (
        'import os,pathlib,subprocess,sys\n'
        f'pathlib.Path({str(parent_pid)!r}).write_text(str(os.getpid()))\n'
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'])\n"
        f'pathlib.Path({str(child_pid)!r}).write_text(str(child.pid))\n'
    )
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    groups = []
    real_killpg = os.killpg
    def killpg(pid, sig):
        groups.append((pid, sig))
        real_killpg(pid, sig)
    monkeypatch.setattr(import_service.os, 'killpg', killpg)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            import_service.run_scraper(tmp_path)
        assert time.monotonic() - started < 3
        assert groups == [(int(parent_pid.read_text()), signal.SIGKILL)]
        # Killing the inherited pipe holder closes stderr; the reader cannot finish
        # until that happens. On POSIX the child may briefly remain as a zombie.
        assert child_pid.exists()
    finally:
        if parent_pid.exists():
            try:
                real_killpg(int(parent_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("marker", ["actual_Post-1", "", "bad id", "x" * 65])
def test_result_marker_is_validated_and_survives_diagnostic_tail(tmp_path, monkeypatch, marker):
    import sys
    real_popen = import_service.subprocess.Popen
    script = f"import sys; print('IMPORT-RESULT: {marker}', file=sys.stderr); print('x' * 9000, file=sys.stderr)"
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    code, errors, recipe_id, _, _ = import_service.run_scraper(tmp_path)
    assert code == 0
    assert len(errors) <= import_service._LOG_TAIL
    assert recipe_id == (marker if marker == "actual_Post-1" else "")


@pytest.mark.parametrize("code", [0, 1, 3, 4])
def test_imported_identity_only_available_after_success_and_reset(tmp_path, monkeypatch, code):
    monkeypatch.setattr(import_service, 'run_scraper', lambda *args: (code, '', 'actual_Post-1', int(code == 0), 0))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['imported_recipe_id'] == ('actual_Post-1' if code == 0 else '')
    monkeypatch.setattr(import_service.threading, 'Thread', lambda **kwargs: type('Thread', (), {'start': lambda self: None})())
    assert service.start()
    assert service.status()['imported_recipe_id'] == ''


def test_job_counts_are_parsed_from_stderr_and_reported_to_the_caller(tmp_path, monkeypatch):
    import sys
    real_popen = subprocess.Popen
    script = (
        "import sys\n"
        "print('IMPORT-IMPORTED: 2', file=sys.stderr, flush=True)\n"
        "print('IMPORT-RESULT: abc', file=sys.stderr, flush=True)\n"
        "print('IMPORT-REMAINING: 5', file=sys.stderr, flush=True)\n"
        "print('IMPORT-IMPORTED: password=private', file=sys.stderr, flush=True)\n"
    )
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    seen = []
    assert import_service.run_scraper(tmp_path, None, seen.append) == (
        0, 'IMPORT-IMPORTED: password=private\n', 'abc', 2, 5,
    )
    assert seen == [2]


@pytest.mark.parametrize('imported,recipe_id', [(1, 'only_post'), (2, '')])
def test_recipe_is_opened_only_for_a_single_imported_post(tmp_path, monkeypatch, imported, recipe_id):
    monkeypatch.setattr(import_service, 'run_scraper', lambda *args: (0, '', 'only_post', imported, 0))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['imported_recipe_id'] == recipe_id


def test_more_remaining_is_a_success_that_reports_the_backlog(tmp_path, monkeypatch):
    refreshed = []
    monkeypatch.setattr(import_service, 'run_scraper', lambda *args: (0, '', 'x', 2, 3))
    service = import_service.ImportService(tmp_path, lambda: refreshed.append(True))
    service._run()
    status = service.status()
    assert (status['status'], status['code']) == ('succeeded', 'more_remaining')
    assert (status['imported_posts'], status['remaining_posts']) == (2, 3)
    assert status['imported_recipe_id'] == ''
    assert refreshed == [True]


@pytest.mark.parametrize('outcome', ['succeeded', 'more_remaining', 'empty', 'incomplete', 'failed', 'time_budget', 'timeout'])
def test_every_outcome_writes_one_finish_line_without_scraper_text(tmp_path, monkeypatch, capsys, outcome):
    secret = 'password=hunter2 Traceback'
    if outcome == 'timeout':
        def run(*args):
            raise subprocess.TimeoutExpired(secret, 1800)
    else:
        code, imported, remaining = {
            'succeeded': (0, 1, 0), 'more_remaining': (0, 1, 4), 'empty': (3, 0, 0),
            'incomplete': (4, 0, 0), 'failed': (1, 0, 0), 'time_budget': (5, 0, 3),
        }[outcome]
        def run(*args):
            return code, f"{import_service.REASON_PREFIX}pagination_unconfirmed\n{secret}\n", '', imported, remaining
    monkeypatch.setattr(import_service, 'run_scraper', run)
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['code'] == outcome
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith('Import job finished:')]
    assert len(lines) == 1
    assert re.fullmatch(rf'Import job finished: code={outcome} seconds=\d+\.\d imported=\d+', lines[0])
    assert 'hunter2' not in lines[0] and 'Traceback' not in lines[0]


def test_time_budget_stop_gets_its_own_message_and_no_refresh(tmp_path, monkeypatch):
    refreshed = []
    monkeypatch.setattr(import_service, 'run_scraper', lambda *args: (5, '', '', 0, 3))
    service = import_service.ImportService(tmp_path, lambda: refreshed.append(True))
    service._run()
    status = service.status()
    assert (status['status'], status['code']) == ('failed', 'time_budget')
    assert 'time limit ran out' in status['message']
    assert 'Check Instagram credentials' not in status['message']
    assert refreshed == []
    assert status['remaining_posts'] == 0
