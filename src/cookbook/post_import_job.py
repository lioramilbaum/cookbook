"""Import new posts from the configured Instagram profile through Meta's Graph API."""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .config import load_config, read_api_token, resolve_from
from .database import create_session_factory, session_scope
from .import_service import (
    IMPORTED_PREFIX,
    PROGRESS_PREFIX,
    REASON_PREFIX,
    RESULT_PREFIX,
    TOTAL_PREFIX,
    WAIT_PREFIX,
)
from .instagram_api import (
    GraphClient,
    InstagramApiError,
    MediaItem,
    ProfilePage,
    Transport,
)
from .models import Post, Recipe
from .post_repository import classify_source, insert_missing_recipes
from .profile_import_repository import is_backfill_complete, set_backfill_complete
from .recipe_photo_fetch import download_photo, store_missing_photos
from .recipe_photo_repository import replace_recipe_photo

# A post opened from a URL: the segment is the one Instagram uses on the page (reels are normalized).
_INSTAGRAM_POST_RE = re.compile(r"instagram\.com/(p|reels?|tv)/([A-Za-z0-9_-]{1,64})")
_TYPENAMES = {"IMAGE": "GraphImage", "VIDEO": "GraphVideo", "CAROUSEL_ALBUM": "GraphSidecar"}


class ImportRun(NamedTuple):
    """What one run did. ``stopped`` is a reason code from ``REASONS``, or empty."""

    imported: int
    reviewed: int
    total: int
    skipped: int
    photos_missing: int
    stopped: str


def _report_line(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def populate_recipe_from_caption(
    factory: sessionmaker[Session], recipe_id: str
) -> tuple[int, dict] | None:
    """Extract metadata from a recipe's caption and populate the override."""
    from .caption_parser import parse_caption
    from .recipe_state_repository import fill_recipe_override

    with factory() as session:
        recipe = session.get(Recipe, recipe_id)
        if recipe is None:
            return None
        caption = recipe.caption

    fields = parse_caption(caption).as_override()
    if not fields:
        return None
    return fill_recipe_override(factory, recipe_id, fields)


def _recipe_from_media(item: MediaItem, page: ProfilePage) -> Recipe:
    """Map one API post onto a recipe and its post row (nothing is written here)."""

    post = Post(
        shortcode=item.shortcode,
        url=f"https://www.instagram.com/{item.segment}/{item.shortcode}/",
        typename=_TYPENAMES.get(item.media_type, "GraphImage"),
        is_video=item.is_video,
        is_recipe=True,
    )
    return Recipe(
        id=item.shortcode,
        image_url=item.picture_url,
        caption=item.caption,
        timestamp_utc=item.timestamp_utc,
        source=page.username,
        source_name=page.name,
        added_via="instagram",
        post=post,
    )


def _store_post(factory: sessionmaker[Session], recipe: Recipe) -> None:
    """Insert a post's recipe, or refresh the stored one. The title is never changed."""

    post = recipe.post
    if post is None:
        raise ValueError("A recipe to store must carry its post.")
    recipe.source = classify_source(recipe)
    with session_scope(factory) as session:
        stored_post = session.get(Post, post.shortcode)
        existing = session.get(Recipe, recipe.id)
        if existing is None:
            if stored_post is not None:
                # A hidden post keeps its row; only the recipe comes back.
                recipe.post = None
            session.add(recipe)
        else:
            existing.image_url = recipe.image_url
            existing.caption = recipe.caption
            existing.timestamp_utc = recipe.timestamp_utc
            existing.source = recipe.source
            existing.source_name = recipe.source_name
            existing.added_via = "instagram"
        if stored_post is None:
            if existing is not None:
                session.add(post)
        else:
            stored_post.url = post.url
            stored_post.typename = post.typename
            stored_post.is_video = post.is_video
            stored_post.is_recipe = True


class SearchStoppedEarly(Exception):
    """The post was not found before a page of stored posts; a full search may still find it."""


def _all_stored(page: ProfilePage, known: frozenset[str]) -> bool:
    """Whether the page has usable posts and every one of them was already stored."""

    return bool(page.items) and all(item.shortcode in known for item in page.items)


def _stored_posts(factory: sessionmaker[Session], username: str) -> tuple[frozenset[str], bool]:
    """The stored shortcodes, and whether the profile is marked complete."""

    # The snapshot is read before the flag, so a parallel import cannot leave this run
    # with a half-saved snapshot and a flag that looks valid.
    with factory() as session:
        known = frozenset(session.scalars(select(Post.shortcode)))
    return known, is_backfill_complete(factory, username)


def _find_profile_post(
    client: GraphClient, username: str, shortcode: str, stop_at: frozenset[str] | None
) -> tuple[MediaItem, ProfilePage] | None:
    """Page through the profile, newest first, until the shortcode is found.

    With ``stop_at`` set, the search raises ``SearchStoppedEarly`` after a page whose usable
    posts are all in that set. The link is checked first, so a link on that page is found.
    """

    for page in client.profile_pages(client.own_account_id(), username):
        for item in page.items:
            if item.shortcode == shortcode:
                return item, page
        if stop_at is not None and _all_stored(page, stop_at):
            raise SearchStoppedEarly
    return None


def import_new_posts(
    config_path: Path,
    factory: sessionmaker[Session],
    *,
    transport: Transport | None = None,
    sleep: Callable[[float], None] | None = None,
    report: Callable[[str], None] = _report_line,
) -> ImportRun:
    """Import every post of the configured profile that is not stored yet.

    A run stops early at the first page whose usable posts are all stored, when the
    profile is marked complete (see ``ProfileImport``). The mark is cleared before the
    first new post is saved, and set again only after a run that stopped at a known
    page or reviewed the whole reported total.
    Each post is committed on its own, so a stop loses at most the post in progress.
    Never raises ``InstagramApiError``: the reason is returned in ``stopped``.
    """

    pause = sleep if sleep is not None else time.sleep
    config = load_config(config_path)
    token = read_api_token(resolve_from(config_path.parent, config.env_file))
    client = GraphClient(
        token,
        transport=transport,
        sleep=pause,
        on_wait=lambda seconds: report(f"{WAIT_PREFIX}{seconds}"),
        report=report,
    )
    known, backfilled = _stored_posts(factory, config.username)
    marked = backfilled
    seen = set(known)
    finished = False

    imported = reviewed = skipped = photos_missing = total = downloads = reported_total = 0
    stopped = ""
    try:
        account_id = client.own_account_id()
        for page in client.profile_pages(account_id, config.username):
            total = page.total
            reported_total = max(reported_total, page.total)
            report(f"{TOTAL_PREFIX}{total}")
            for item in page.items:
                reviewed += 1
                report(f"{PROGRESS_PREFIX}{reviewed}")
                if item.shortcode in seen:
                    continue
                # Marked seen before saving, so a repeat in a later page is skipped too.
                seen.add(item.shortcode)
                if marked:
                    # Committed on its own before the first insert, so an interruption finds it off.
                    set_backfill_complete(factory, config.username, False)
                    marked = False
                recipe = _recipe_from_media(item, page)
                try:
                    if not insert_missing_recipes(factory, [recipe]):
                        continue
                except IntegrityError:
                    # A concurrent URL import stored it first.
                    continue
                imported += 1
                report(f"{IMPORTED_PREFIX}{imported}")
                report(f"{RESULT_PREFIX}{item.shortcode}")

                if recipe.image_url.startswith("http"):
                    if downloads:
                        pause(config.request_delay_seconds)
                    downloads += 1
                try:
                    stored = store_missing_photos(factory, [recipe])
                except Exception as error:  # noqa: BLE001 - a photo never fails the import.
                    report(f"Photo storage skipped: {type(error).__name__}")
                    stored = 0
                if not stored:
                    photos_missing += 1

                try:
                    populate_recipe_from_caption(factory, item.shortcode)
                except Exception as error:  # noqa: BLE001 - a caption never fails the import.
                    report(f"Caption parsing skipped: {type(error).__name__}")
            reviewed += page.skipped
            skipped += page.skipped
            # A page with only unusable posts never stops the run.
            if backfilled and _all_stored(page, known):
                finished = True
                break
        else:
            # The pages also end early when a media or cursor block is missing, so compare counts.
            # A page may lack media_count, so use the largest total any page reported; with none,
            # completeness cannot be verified and the flag stays off.
            finished = 0 < reported_total <= reviewed
    except InstagramApiError as error:
        report(f"Instagram API stopped: {error.diagnostic()}")
        stopped = error.reason
    finally:
        # Every run ends with this line, whatever the outcome.
        report(client.usage_line())
    if finished and not marked:
        set_backfill_complete(factory, config.username, True)
    return ImportRun(imported, reviewed, total, skipped, photos_missing, stopped)


def import_post_by_url(
    root: Path,
    factory: sessionmaker[Session],
    url: str,
    *,
    transport: Transport | None = None,
    full_search: bool = False,
    report: Callable[[str], None] = _report_line,
) -> tuple[str, str, str, str] | None:
    """Store one post of the configured profile, found by paging, and return its fields.

    Returns ``(shortcode, source, source_name, image_url)``, or ``None`` when the URL is
    not an Instagram post or the post is not in the configured profile. The search stops
    early (``SearchStoppedEarly``) at a page of stored posts, unless ``full_search`` is set
    or the post is already stored. Raises ``InstagramApiError`` on API failure; this runs in
    the HTTP thread, so it never waits. Never changes the profile's complete marker.
    """

    match = _INSTAGRAM_POST_RE.search(url)
    if match is None:
        return None
    shortcode = match[2]

    config = load_config(root / "cookbook.toml")
    token = read_api_token(resolve_from(root, config.env_file))
    client = GraphClient(token, transport=transport, patient=False)
    stop_at: frozenset[str] | None = None
    if not full_search:
        known, complete = _stored_posts(factory, config.username)
        with factory() as session:
            has_recipe = session.get(Recipe, shortcode) is not None
        if complete and shortcode not in known and not has_recipe:
            stop_at = known
    try:
        found = _find_profile_post(client, config.username, shortcode, stop_at)
    finally:
        # Every search ends with this line, whatever the outcome.
        report(client.usage_line())
    if found is None:
        return None
    item, page = found

    recipe = _recipe_from_media(item, page)
    # Captured before storing. The source is the one the row is stored with (classify_source),
    # which the editor keeps as the recipe's source, so it must match the row.
    source, source_name, image_url = classify_source(recipe), recipe.source_name, recipe.image_url
    _store_post(factory, recipe)
    photo = download_photo(recipe)
    if photo is not None:
        replace_recipe_photo(factory, shortcode, photo[1], photo[0])
    return shortcode, source, source_name, image_url


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    root = args.directory.resolve()
    load_dotenv(root / ".env")
    try:
        run = import_new_posts(root / "cookbook.toml", create_session_factory())
    except Exception as error:  # noqa: BLE001 - print only the type; tracebacks can show captions.
        print(f"Import job failed: {type(error).__name__}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    if run.stopped:
        print(f"{REASON_PREFIX}{run.stopped}", file=sys.stderr, flush=True)
        raise SystemExit(4)
    raise SystemExit(0 if run.imported else 3)


if __name__ == "__main__":
    main()
