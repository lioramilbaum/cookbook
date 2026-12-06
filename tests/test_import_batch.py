"""Batch import over the profile timeline, driven by scripted fake pages (no browser, no network)."""
from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cookbook import browser_scraper as scraper
from cookbook import post_import_job
from cookbook.browser_scraper import (
    BatchResult,
    IncompleteProfileError,
    PostUnavailableError,
    SessionChallengeError,
)
from cookbook.database import Base
from cookbook.import_service import IMPORTED_PREFIX, RESULT_PREFIX
from cookbook.import_state_repository import load_sync_state, save_sync_state
from cookbook.models import Post, Recipe
from cookbook.post_repository import insert_missing_recipes, load_recipes
from cookbook.profile_timeline import ProfileTimeline

REAL_VERIFY = scraper._verify_profile_access
SYNC = 100


def node(code, taken_at):
    return {'code': code, 'taken_at': taken_at}


def page(*nodes, more=True):
    return {'data': {ProfileTimeline.connection_key: {
        'edges': [{'node': item} for item in nodes], 'page_info': {'has_next_page': more}}}}


def unrelated_feed(*codes):
    return {'data': {'unrelated_feed': {
        'edges': [{'node': node(code, 1)} for code in codes], 'page_info': {'has_next_page': False}}}}


def recipe(code):
    item = Recipe(id=code, image_url='', caption='', timestamp_utc='2026-01-01')
    item.post = Post(shortcode=code, url=f'https://www.instagram.com/p/{code}/', typename='GraphImage', is_video=False)
    return item


class Feed:
    """Scripted Instagram responses. Each event reaches the page that was opened last."""

    def __init__(self, events):
        self.events = list(events)
        self.pages = []
        self.waits = 0
        self.details = []
        self.failures = {}
        self.sleeps = []

    def send(self, payload):
        self.pages[-1].callbacks['response'](
            SimpleNamespace(url='https://instagram.test/graphql', json=lambda: payload))

    def send_next(self):
        if self.events:
            self.send(self.events.pop(0))


class FakePage:
    def __init__(self, feed):
        self.feed = feed
        self.url = 'https://www.instagram.com/example/'
        self.callbacks = {}

    def on(self, name, callback):
        self.callbacks[name] = callback

    def goto(self, url, **kwargs):
        # Navigation to the profile delivers its first timeline page, as in the real browser.
        self.feed.send_next()

    def evaluate(self, script):
        pass

    def wait_for_timeout(self, milliseconds):
        self.feed.waits += 1
        self.feed.send_next()

    def locator(self, selector):
        return SimpleNamespace(inner_text=lambda timeout=None: 'Profile')


def verify_sends_first_page(feed):
    def verify(page_, username, timeout_seconds):
        feed.send_next()
        return True
    return verify


def fake_details(feed):
    def fetch(page_, media_path, timeout_seconds, taken_at=None, strict=False):
        code = media_path.split('/')[2]
        feed.details.append((media_path, taken_at, strict))
        failure = feed.failures.get(code)
        if failure is not None:
            raise failure()
        return recipe(code)
    return fetch


def install(monkeypatch, tmp_path, feed, verify=None):
    session = tmp_path / 'session.browser.json'
    session.touch()

    class Browser:
        def close(self):
            pass

    class Context:
        def new_page(self):
            fake = FakePage(feed)
            feed.pages.append(fake)
            return fake

        def storage_state(self, path):
            pass

        def close(self):
            pass

    class Driver:
        chromium = SimpleNamespace(launch=lambda **kwargs: Browser())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(scraper, '_load_playwright', lambda: SimpleNamespace(sync_playwright=Driver))
    monkeypatch.setattr(scraper, '_new_context', lambda *args, **kwargs: Context())
    monkeypatch.setattr(scraper, '_context_has_session', lambda _: True)
    monkeypatch.setattr(scraper, '_browser_session_path', lambda _: session)
    monkeypatch.setattr(scraper, '_verify_profile_access', verify or verify_sends_first_page(feed))
    monkeypatch.setattr(scraper, '_fetch_post_details', fake_details(feed))
    monkeypatch.setattr(scraper.time, 'sleep', feed.sleeps.append)


def run_batch(tmp_path, monkeypatch, feed, recipes, *, seen=(), max_posts=50,
              synced_through=None, deadline=None, delay=0.0, verify=None):
    install(monkeypatch, tmp_path, feed, verify)
    return scraper.import_unseen_browser(
        'example', login_user='user', login_pass='secret', session_file=str(tmp_path / 'session.json'),
        seen_shortcodes=set(seen), max_posts=max_posts, synced_through=synced_through,
        on_recipe=recipes.append, detail_delay_seconds=delay, deadline=deadline,
    )


def ids(recipes):
    return [item.id for item in recipes]


def test_cold_start_full_scan_imports_the_oldest_unseen_posts_first(tmp_path, monkeypatch, capsys):
    feed = Feed([
        page(node('e', 6), node('d', 5), node('hidden', 2), more=True),
        page(node('c', 4), node('b', 3), node('a', 1), more=False),
    ])
    recipes = []

    result = run_batch(tmp_path, monkeypatch, feed, recipes, seen={'hidden'}, max_posts=2)

    assert ids(recipes) == ['a', 'b']
    assert feed.details == [('/p/a/', 1, True), ('/p/b/', 3, True)]
    assert result == BatchResult(imported=2, remaining=3, scan_mode='full', scan_complete=True,
                                 newest_taken_at=6, stopped_early=False)
    batch_lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith('Batch:')]
    assert len(batch_lines) == 1
    assert batch_lines[0].startswith('Batch: scan=full pages=2 timeline_posts=6 unseen=5 imported=2 remaining=3 ')


def test_new_posts_at_the_top_stop_at_the_sync_point_without_scrolling(tmp_path, monkeypatch):
    old = [node(f'o{number}', number) for number in range(10, 0, -1)]
    feed = Feed([page(node('n2', 201), node('n1', 200), *old, more=True)])
    recipes = []

    result = run_batch(tmp_path, monkeypatch, feed, recipes,
                       seen={f'o{number}' for number in range(1, 11)}, synced_through=SYNC)

    assert feed.waits == 0
    assert ids(recipes) == ['n1', 'n2']
    assert result == BatchResult(imported=2, remaining=0, scan_mode='sync_point', scan_complete=False,
                                 newest_taken_at=201, stopped_early=False)


def test_three_pinned_old_posts_do_not_count_as_reaching_the_sync_point(tmp_path, monkeypatch):
    pinned = [node('pin1', 50), node('pin2', 51), node('pin3', 52)]
    feed = Feed([
        page(*pinned, *[node(f'n{number}', 200 + number) for number in range(9, 0, -1)], more=True),
        page(*[node(f'n{number}', 200 + number) for number in range(12, 9, -1)],
             *[node(f'o{number}', number) for number in range(9, 0, -1)], more=True),
    ])
    recipes = []
    seen = {'pin1', 'pin2', 'pin3'} | {f'o{number}' for number in range(1, 10)}

    result = run_batch(tmp_path, monkeypatch, feed, recipes, seen=seen, synced_through=SYNC)

    assert feed.waits == 1
    assert ids(recipes) == [f'n{number}' for number in range(1, 13)]
    assert result.imported == 12 and result.remaining == 0
    assert result.scan_mode == 'sync_point' and not result.scan_complete


def test_an_observed_unseen_post_before_the_sync_point_keeps_the_scan_full(tmp_path, monkeypatch):
    feed = Feed([
        page(node('n1', 200), node('o1', 10), node('o2', 9), node('o3', 8), node('o4', 7),
             node('ghost', 6), more=True),
        page(node('o5', 5), node('o6', 4), more=False),
    ])
    recipes = []
    seen = {'o1', 'o2', 'o3', 'o4', 'o5', 'o6'}

    result = run_batch(tmp_path, monkeypatch, feed, recipes, seen=seen, synced_through=SYNC)

    assert feed.waits == 1
    assert ids(recipes) == ['ghost', 'n1']
    assert result == BatchResult(imported=2, remaining=0, scan_mode='inconsistent', scan_complete=True,
                                 newest_taken_at=200, stopped_early=False)


def test_a_stall_before_the_sync_point_raises_and_imports_nothing(tmp_path, monkeypatch):
    feed = Feed([page(node('n1', 200), node('o1', 10), more=True)])
    recipes = []

    with pytest.raises(IncompleteProfileError) as info:
        run_batch(tmp_path, monkeypatch, feed, recipes, seen={'o1'}, synced_through=SYNC)

    assert info.value.code == 'pagination_unconfirmed'
    assert recipes == []


def test_an_unrelated_connection_full_of_seen_posts_does_not_stop_the_scan(tmp_path, monkeypatch):
    feed = Feed([
        page(node('n1', 200), more=True),
        unrelated_feed('o1', 'o2', 'o3', 'o4', 'o5'),
    ])
    recipes = []

    with pytest.raises(IncompleteProfileError) as info:
        run_batch(tmp_path, monkeypatch, feed, recipes,
                  seen={'o1', 'o2', 'o3', 'o4', 'o5'}, synced_through=SYNC)

    assert info.value.code == 'pagination_unconfirmed'
    assert recipes == []


def test_an_expired_time_budget_stops_after_the_first_post(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), node('b', 2), node('c', 3), more=False)])
    install(monkeypatch, tmp_path, feed)
    real_fetch = scraper._fetch_post_details
    fetched = []

    def slow_fetch(page_, media_path, timeout_seconds, taken_at=None, strict=False):
        fetched.append(media_path)
        # Use up the budget while the first post is fetched.
        end = time.monotonic() + 0.6
        while time.monotonic() < end:
            pass
        return real_fetch(page_, media_path, timeout_seconds, taken_at, strict)

    monkeypatch.setattr(scraper, '_fetch_post_details', slow_fetch)
    recipes = []
    result = scraper.import_unseen_browser(
        'example', login_user='user', login_pass='secret', session_file=str(tmp_path / 's.json'),
        seen_shortcodes=set(), max_posts=50, synced_through=None, on_recipe=recipes.append,
        detail_delay_seconds=0.0, deadline=time.monotonic() + 0.5,
    )

    assert fetched == ['/p/a/']
    assert ids(recipes) == ['a']
    assert (result.imported, result.remaining, result.stopped_early) == (1, 2, True)


def test_a_session_challenge_stops_the_batch_and_keeps_earlier_posts(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), node('b', 2), node('c', 3), more=False)])
    feed.failures['b'] = SessionChallengeError
    recipes = []

    result = run_batch(tmp_path, monkeypatch, feed, recipes)

    assert ids(recipes) == ['a']
    assert [path for path, _, _ in feed.details] == ['/p/a/', '/p/b/']
    assert (result.imported, result.remaining, result.stopped_early) == (1, 2, True)


def test_a_missing_post_is_skipped_and_not_counted_as_remaining(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), node('b', 2), node('c', 3), more=False)])
    feed.failures['b'] = PostUnavailableError
    recipes = []

    result = run_batch(tmp_path, monkeypatch, feed, recipes)

    assert ids(recipes) == ['a', 'c']
    assert (result.imported, result.remaining, result.stopped_early) == (2, 0, False)


def test_pacing_sleeps_only_between_posts_with_jitter(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), node('b', 2), node('c', 3), more=False)])
    run_batch(tmp_path, monkeypatch, feed, [], delay=1.0)
    assert len(feed.sleeps) == 2
    assert all(0.7 <= seconds <= 1.3 for seconds in feed.sleeps)


def test_a_single_post_is_never_followed_by_a_pause(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), more=False)])
    recipes = []
    run_batch(tmp_path, monkeypatch, feed, recipes, delay=1.0, max_posts=1)
    assert ids(recipes) == ['a']
    assert feed.sleeps == []


def test_profile_is_opened_once_and_its_first_page_is_observed(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), more=False)])
    opened = []
    real_open = scraper._open_profile

    def counting_open(page_, username, timeout_seconds):
        opened.append(username)
        return real_open(page_, username, timeout_seconds)

    monkeypatch.setattr(scraper, '_open_profile', counting_open)
    recipes = []
    run_batch(tmp_path, monkeypatch, feed, recipes, verify=REAL_VERIFY)

    assert opened == ['example']
    assert ids(recipes) == ['a']


def test_relogin_observes_only_the_fresh_page(tmp_path, monkeypatch):
    feed = Feed([])
    attempts = []

    def verify(page_, username, timeout_seconds):
        attempts.append(page_)
        if len(attempts) == 1:
            # A stale, unauthenticated page must not contribute posts.
            feed.send(page(node('stale', 99), more=True))
            return False
        feed.send(page(node('fresh', 5), more=False))
        return True

    monkeypatch.setattr(scraper, '_login_instagram', lambda *args, **kwargs: None)
    recipes = []
    result = run_batch(tmp_path, monkeypatch, feed, recipes, verify=verify)

    assert len(attempts) == 2
    assert ids(recipes) == ['fresh']
    assert result.imported == 1


def test_strict_detail_fetch_reports_missing_posts_and_login_redirects(monkeypatch):
    monkeypatch.setattr(scraper.time, 'sleep', lambda seconds: None)

    class DetailPage:
        def __init__(self, status, landing):
            self.status = status
            self.url = landing

        def goto(self, url, **kwargs):
            return SimpleNamespace(status=self.status)

    with pytest.raises(PostUnavailableError):
        scraper._fetch_post_details(
            DetailPage(404, 'https://www.instagram.com/p/gone/'), '/p/gone/', 5, 1, strict=True)
    with pytest.raises(SessionChallengeError):
        scraper._fetch_post_details(
            DetailPage(200, 'https://www.instagram.com/accounts/login/'), '/p/x/', 5, 1, strict=True)


# Job-level behaviour: SQLite, with the scraper replaced by a function that reports a batch.

def _job(tmp_path):
    (tmp_path / 'cookbook.toml').write_text('username = "example"\n')
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def _fake_batch(monkeypatch, calls, *, ids_to_import=(), remaining=0, stopped_early=False,
                scan_complete=True, newest=None):
    def fake(username, **kwargs):
        calls.append(kwargs)
        for code in ids_to_import:
            kwargs['on_recipe'](recipe(code))
        return BatchResult(imported=len(ids_to_import), remaining=remaining, scan_mode='full',
                           scan_complete=scan_complete, newest_taken_at=newest,
                           stopped_early=stopped_early)
    monkeypatch.setattr(post_import_job, 'import_unseen_browser', fake)
    monkeypatch.setattr(post_import_job, 'store_missing_photos', lambda factory, recipes: None)
    monkeypatch.setattr(post_import_job, 'load_dotenv', lambda *args: None)


def test_resumable_run_keeps_stored_posts_and_the_next_run_continues(tmp_path, monkeypatch):
    engine, factory = _job(tmp_path)
    crash = {'on': True}
    real_insert = post_import_job.insert_missing_recipes

    def inserting(factory_, recipes):
        if crash['on'] and any(item.id == 'c' for item in recipes):
            raise RuntimeError('crash before the third post is stored')
        return real_insert(factory_, recipes)

    def fake(username, **kwargs):
        for code in ('a', 'b', 'c'):
            if code not in kwargs['seen_shortcodes']:
                kwargs['on_recipe'](recipe(code))
        return BatchResult(imported=0, remaining=0, scan_mode='full', scan_complete=True,
                           newest_taken_at=None, stopped_early=False)

    monkeypatch.setattr(post_import_job, 'import_unseen_browser', fake)
    monkeypatch.setattr(post_import_job, 'insert_missing_recipes', inserting)
    monkeypatch.setattr(post_import_job, 'store_missing_photos', lambda factory_, recipes: None)
    monkeypatch.setattr(post_import_job, 'load_dotenv', lambda *args: None)

    with pytest.raises(RuntimeError):
        post_import_job.import_new_posts(tmp_path, factory)
    assert {item.id for item in load_recipes(factory, False)} == {'a', 'b'}

    crash['on'] = False
    post_import_job.import_new_posts(tmp_path, factory)
    assert {item.id for item in load_recipes(factory, False)} == {'a', 'b', 'c'}
    engine.dispose()


def test_job_streams_result_and_imported_lines_per_post(tmp_path, monkeypatch, capsys):
    engine, factory = _job(tmp_path)
    _fake_batch(monkeypatch, [], ids_to_import=['a', 'b'], remaining=1)

    run = post_import_job.import_new_posts(tmp_path, factory, max_posts=2)
    assert (run.imported, run.remaining) == (2, 1)

    err = capsys.readouterr().err.splitlines()
    assert err == [
        'IMPORT-RESULT: a', 'IMPORT-IMPORTED: 1', 'IMPORT-RESULT: b', 'IMPORT-IMPORTED: 2',
    ]
    engine.dispose()


@pytest.mark.parametrize('remaining,stopped_early,scan_complete,expect_saved', [
    (0, False, True, True),
    (3, False, True, False),
    (0, True, True, False),
    (0, False, False, True),
])
def test_sync_point_is_saved_only_after_a_run_that_imported_everything(
    tmp_path, monkeypatch, remaining, stopped_early, scan_complete, expect_saved,
):
    engine, factory = _job(tmp_path)
    calls = []
    _fake_batch(monkeypatch, calls, ids_to_import=['a'], remaining=remaining,
                stopped_early=stopped_early, scan_complete=scan_complete, newest=300)
    now = datetime.now(UTC)
    old_scan = now - timedelta(days=1)
    if not scan_complete:
        save_sync_state(factory, 'example', 50, old_scan)

    post_import_job.import_new_posts(tmp_path, factory)

    state = load_sync_state(factory, 'example')
    if not expect_saved:
        assert state == ((50, old_scan) if not scan_complete else None)
    else:
        synced, full_scan_at = state
        assert synced == 300
        if scan_complete:
            assert now <= full_scan_at + timedelta(seconds=5)
        else:
            assert full_scan_at == old_scan
    engine.dispose()


def test_a_fresh_sync_point_is_passed_to_the_scraper_and_a_stale_one_is_not(tmp_path, monkeypatch):
    engine, factory = _job(tmp_path)
    calls = []
    _fake_batch(monkeypatch, calls)
    save_sync_state(factory, 'example', 50, datetime.now(UTC) - timedelta(days=1))
    post_import_job.import_new_posts(tmp_path, factory)
    assert calls[-1]['synced_through'] == 50

    save_sync_state(factory, 'example', 50, datetime.now(UTC) - timedelta(days=8))
    post_import_job.import_new_posts(tmp_path, factory)
    assert calls[-1]['synced_through'] is None
    engine.dispose()


def test_an_unmigrated_database_still_imports_and_reports_the_sync_failure(tmp_path, monkeypatch, capsys):
    (tmp_path / 'cookbook.toml').write_text('username = "example"\n')
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine, tables=[
        table for table in Base.metadata.sorted_tables if table.name != 'profile_import_states'
    ])
    factory = sessionmaker(bind=engine)
    calls = []
    _fake_batch(monkeypatch, calls, ids_to_import=['a'], remaining=0, newest=300)

    run = post_import_job.import_new_posts(tmp_path, factory)
    assert (run.imported, run.remaining) == (1, 0)
    err = capsys.readouterr().err
    assert post_import_job._SYNC_LOAD_FAILED in err
    assert post_import_job._SYNC_SAVE_FAILED in err
    assert calls[0]['synced_through'] is None
    engine.dispose()


def test_budget_zero_means_no_deadline_and_default_budget_sets_one(tmp_path, monkeypatch):
    engine, factory = _job(tmp_path)
    calls = []
    _fake_batch(monkeypatch, calls)
    post_import_job.import_new_posts(tmp_path, factory, time_budget_seconds=0)
    assert calls[-1]['deadline'] is None
    post_import_job.import_new_posts(tmp_path, factory)
    assert calls[-1]['deadline'] is not None
    assert calls[-1]['max_posts'] == 50
    engine.dispose()


@pytest.mark.parametrize('imported,remaining,out_of_time,expected_code', [
    (2, 0, False, 0), (2, 3, False, 0), (0, 3, False, 1), (0, 3, True, 5), (0, 0, False, 3),
])
def test_main_exit_codes_and_remaining_line(tmp_path, monkeypatch, capsys, imported, remaining,
                                            out_of_time, expected_code):
    monkeypatch.setattr(post_import_job, 'import_new_posts',
                        lambda *args, **kwargs: post_import_job.ImportRun(imported, remaining, out_of_time))
    monkeypatch.setattr(post_import_job, 'create_session_factory', lambda: None)
    monkeypatch.setattr(post_import_job, 'load_dotenv', lambda *args: None)
    monkeypatch.setattr('sys.argv', ['job', '--directory', str(tmp_path)])

    with pytest.raises(SystemExit) as exit_info:
        post_import_job.main()

    assert exit_info.value.code == expected_code
    assert f'IMPORT-REMAINING: {remaining}' in capsys.readouterr().err


def _real_job_env(monkeypatch):
    """Run the real batch under the job, with no photo downloads and no .env file."""
    monkeypatch.setenv('INSTAGRAM_USERNAME', 'user')
    monkeypatch.setenv('INSTAGRAM_PASSWORD', 'secret')
    monkeypatch.setattr(post_import_job, 'load_dotenv', lambda *args: None)
    monkeypatch.setattr(post_import_job, 'store_missing_photos', lambda factory, recipes: 0)
    monkeypatch.setattr(post_import_job, 'populate_recipe_from_caption', lambda factory, recipe_id: None)


def _seed(factory, codes):
    insert_missing_recipes(factory, [recipe(code) for code in codes])


def test_a_skipped_unavailable_post_keeps_the_sync_point_below_it(tmp_path, monkeypatch):
    engine, factory = _job(tmp_path)
    _real_job_env(monkeypatch)
    # Run 1: 'skip' is newer than b but older than a; its detail page is gone.
    feed = Feed([page(node('a', 500), node('skip', 400), node('b', 300), more=False)])
    feed.failures['skip'] = PostUnavailableError
    install(monkeypatch, tmp_path, feed)

    first = post_import_job.import_new_posts(tmp_path, factory)

    assert (first.imported, first.remaining) == (2, 0)
    assert load_sync_state(factory, 'example')[0] == 399

    # Run 2: the sync point is 399, so the scan stops there and the skipped post is tried again.
    _seed(factory, ['c', 'd', 'e'])
    feed = Feed([
        page(node('a', 500), node('skip', 400), node('b', 300), node('c', 200), node('d', 100),
             node('e', 50), more=True),
        page(more=False),
    ])
    feed.failures['skip'] = PostUnavailableError
    install(monkeypatch, tmp_path, feed)

    second = post_import_job.import_new_posts(tmp_path, factory)

    assert feed.waits == 0
    assert feed.details == [('/p/skip/', 400, True)]
    assert (second.imported, second.remaining) == (0, 0)
    assert load_sync_state(factory, 'example')[0] == 399
    engine.dispose()


def test_a_deleted_newest_post_does_not_move_the_sync_point_backwards(tmp_path, monkeypatch):
    engine, factory = _job(tmp_path)
    _real_job_env(monkeypatch)
    save_sync_state(factory, 'example', 300, datetime.now(UTC))
    _seed(factory, ['o1', 'o2', 'o3', 'o4', 'o5'])
    # The newest stored post (300) is gone; the newest visible one is 250.
    feed = Feed([page(node('o5', 250), node('o4', 240), node('o3', 230), node('o2', 220),
                      node('o1', 210), more=False)])
    install(monkeypatch, tmp_path, feed)

    run = post_import_job.import_new_posts(tmp_path, factory)

    assert (run.imported, run.remaining) == (0, 0)
    assert load_sync_state(factory, 'example')[0] == 300
    engine.dispose()


def test_a_newer_newest_post_moves_the_sync_point_forward(tmp_path, monkeypatch):
    engine, factory = _job(tmp_path)
    _real_job_env(monkeypatch)
    save_sync_state(factory, 'example', 300, datetime.now(UTC))
    _seed(factory, ['o1'])
    feed = Feed([page(node('n1', 400), node('o1', 210), more=False)])
    install(monkeypatch, tmp_path, feed)

    run = post_import_job.import_new_posts(tmp_path, factory)

    assert (run.imported, run.remaining) == (1, 0)
    assert load_sync_state(factory, 'example')[0] == 400
    engine.dispose()


def test_a_skipped_post_caps_the_sync_point_even_below_the_previous_value(tmp_path, monkeypatch):
    engine, factory = _job(tmp_path)
    _real_job_env(monkeypatch)
    save_sync_state(factory, 'example', 400, datetime.now(UTC))
    _seed(factory, ['c300', 'd200'])
    # 'skip' (350) is not known, so the sync point is not trusted and the scan is full.
    feed = Feed([page(node('a500', 500), node('skip', 350), node('c300', 300), node('d200', 200),
                      more=False)])
    feed.failures['skip'] = PostUnavailableError
    install(monkeypatch, tmp_path, feed)

    run = post_import_job.import_new_posts(tmp_path, factory)

    assert (run.imported, run.remaining) == (1, 0)
    assert load_sync_state(factory, 'example')[0] == 349
    engine.dispose()


def test_photo_storage_failure_keeps_the_post_counted_and_the_batch_going(tmp_path, monkeypatch, capsys):
    engine, factory = _job(tmp_path)
    _fake_batch(monkeypatch, [], ids_to_import=['a', 'b'])

    def photos(factory_, recipes):
        if any(item.id == 'a' for item in recipes):
            raise RuntimeError('disk full')
        return 0
    monkeypatch.setattr(post_import_job, 'store_missing_photos', photos)

    run = post_import_job.import_new_posts(tmp_path, factory)

    assert (run.imported, run.remaining) == (2, 0)
    assert {item.id for item in load_recipes(factory, False)} == {'a', 'b'}
    assert capsys.readouterr().err.splitlines() == [
        f'{RESULT_PREFIX}a', f'{IMPORTED_PREFIX}1', 'Photo storage skipped: RuntimeError',
        f'{RESULT_PREFIX}b', f'{IMPORTED_PREFIX}2',
    ]
    engine.dispose()


def _slow_scan_batch(tmp_path, monkeypatch, feed, *, deadline_seconds=0.2):
    """Run the batch where each scroll step outlasts the budget; the scan itself must still finish."""
    install(monkeypatch, tmp_path, feed)

    def slow_wait(self, milliseconds):
        end = time.monotonic() + 0.3
        while time.monotonic() < end:
            pass
        self.feed.waits += 1
        self.feed.send_next()
    monkeypatch.setattr(FakePage, 'wait_for_timeout', slow_wait)
    recipes = []
    result = scraper.import_unseen_browser(
        'example', login_user='user', login_pass='secret', session_file=str(tmp_path / 's.json'),
        seen_shortcodes=set(), max_posts=50, synced_through=None, on_recipe=recipes.append,
        detail_delay_seconds=0.0, deadline=time.monotonic() + deadline_seconds,
    )
    return result, recipes


def test_a_deadline_passed_during_the_scan_still_attempts_one_post_then_stops(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), node('b', 2), node('c', 3), more=True),
                 page(node('d', 4), more=False)])

    result, recipes = _slow_scan_batch(tmp_path, monkeypatch, feed)

    assert feed.waits == 1
    assert result.scan_complete is True
    assert feed.details == [('/p/a/', 1, True)]
    assert ids(recipes) == ['a']
    assert (result.imported, result.remaining) == (1, 3)
    assert result.stopped_early and result.stopped_for_time


def test_a_run_whose_only_attempt_was_unavailable_and_out_of_time_reports_time_budget(tmp_path, monkeypatch):
    feed = Feed([page(node('a', 1), node('b', 2), more=True), page(more=False)])
    feed.failures['a'] = PostUnavailableError

    result, recipes = _slow_scan_batch(tmp_path, monkeypatch, feed)

    assert feed.details == [('/p/a/', 1, True)]
    assert recipes == []
    assert (result.imported, result.remaining) == (0, 1)
    assert result.stopped_for_time

