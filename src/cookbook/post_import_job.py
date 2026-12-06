"""Import new unseen posts from the profile, directly through the scraper."""
from __future__ import annotations

import argparse
import os
import re as _re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from .browser_scraper import (
    IncompleteProfileError,
    fetch_post_by_url_browser,
    import_unseen_browser,
)
from .config import load_config, resolve_from

_INSTAGRAM_MEDIA_RE = _re.compile(r"instagram\.com(/(?:p|reels?)/[A-Za-z0-9_-]+)")
from .database import create_session_factory, session_scope
from .import_service import (
    IMPORTED_PREFIX,
    PROGRESS_PREFIX,
    REASON_PREFIX,
    REMAINING_PREFIX,
    RESULT_PREFIX,
)
from .import_state_repository import load_sync_state, save_sync_state
from .models import Post, Recipe
from .post_repository import insert_missing_recipes
from .profile_timeline import FULL_RESCAN_AFTER
from .recipe_photo_fetch import download_photo, store_missing_photos
from .recipe_photo_repository import replace_recipe_photo

_SYNC_LOAD_FAILED = "Sync point could not be read; scanning the full profile."
_SYNC_SAVE_FAILED = "Sync point could not be saved; the next run will scan again."
_PHOTO_FAILED = "Photo storage skipped: {error}"


class ImportRun(NamedTuple):
    """Outcome of one import run: what was stored, what is left, and whether time ran out."""

    imported: int
    remaining: int
    out_of_time: bool


def _promote_instagram_attrs(recipe: Recipe) -> None:
    """Copy transient scraper attrs to the persistent source/source_name columns."""
    source = getattr(recipe, "_instagram_username", "")
    source_name = getattr(recipe, "_instagram_display_name", "")
    if source:
        recipe.source = source
    if source_name:
        recipe.source_name = source_name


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


def _load_sync_state(
    factory: sessionmaker[Session], username: str
) -> tuple[int, datetime] | None:
    try:
        return load_sync_state(factory, username)
    except SQLAlchemyError:
        print(_SYNC_LOAD_FAILED, file=sys.stderr, flush=True)
        return None


def _save_sync_state(
    factory: sessionmaker[Session], username: str, synced_through: int, full_scan_at: datetime
) -> None:
    try:
        save_sync_state(factory, username, synced_through, full_scan_at)
    except SQLAlchemyError:
        print(_SYNC_SAVE_FAILED, file=sys.stderr, flush=True)


def import_new_posts(
    root: Path,
    factory: sessionmaker[Session],
    max_posts: int = 50,
    time_budget_seconds: int = 1500,
) -> ImportRun:
    """Import up to ``max_posts`` unseen posts, oldest first.

    Each post is committed as soon as it is fetched, so an interrupted run keeps the
    posts it finished and the next run continues from the first one not yet stored.
    Skips every stored post, including hidden posts. The time budget covers the scan too.
    """
    config = load_config(root / "cookbook.toml")
    load_dotenv(resolve_from(root, config.env_file))
    with factory() as session:
        seen = set(session.scalars(select(Post.shortcode)))

    now = datetime.now(UTC)
    state = _load_sync_state(factory, config.username)
    synced_through = state[0] if state is not None and now - state[1] < FULL_RESCAN_AFTER else None
    deadline = time.monotonic() + time_budget_seconds if time_budget_seconds > 0 else None
    imported_count = 0

    def store(recipe: Recipe) -> None:
        nonlocal imported_count
        # Capture the ID before session operations expire mapped attrs.
        recipe_id = recipe.id
        _promote_instagram_attrs(recipe)
        inserted = insert_missing_recipes(factory, [recipe])
        if inserted > 0:
            # The post is committed; count it before any optional step can fail.
            imported_count += inserted
            if _re.fullmatch(r"[A-Za-z0-9_-]{1,64}", recipe_id):
                print(f"{RESULT_PREFIX}{recipe_id}", file=sys.stderr, flush=True)
            print(f"{IMPORTED_PREFIX}{imported_count}", file=sys.stderr, flush=True)
        try:
            store_missing_photos(factory, [recipe])
        except Exception as error:  # noqa: BLE001 - a photo must never abort the batch.
            # Fixed message: no post identifier, only the error type.
            print(_PHOTO_FAILED.format(error=type(error).__name__), file=sys.stderr)
        if inserted > 0:
            try:
                populate_recipe_from_caption(factory, recipe_id)
            except Exception as error:
                print(
                    f"Caption parsing skipped for {recipe_id}: {type(error).__name__}",
                    file=sys.stderr,
                )

    result = import_unseen_browser(
        config.username,
        login_user=config.login_user or os.getenv("INSTAGRAM_USERNAME", "").strip(),
        login_pass=os.getenv("INSTAGRAM_PASSWORD", "").strip(),
        session_file=str(resolve_from(root, config.session_file)),
        seen_shortcodes=seen,
        max_posts=max_posts,
        synced_through=synced_through,
        on_recipe=store,
        detail_delay_seconds=config.request_delay_seconds,
        deadline=deadline,
        headless=True,
        progress=lambda count: print(f"{PROGRESS_PREFIX}{count}", file=sys.stderr, flush=True),
    )

    # Only a run that imported everything it saw may move the sync point forward.
    if result.remaining == 0 and not result.stopped_early and result.newest_taken_at is not None:
        if result.scan_complete or state is None:
            full_scan_at = now
        else:
            full_scan_at = state[1]
        candidate = result.newest_taken_at
        if result.skipped_oldest_taken_at is not None:
            # A skipped post must stay unseen-but-above the sync point so later runs fetch it again.
            candidate = min(candidate, result.skipped_oldest_taken_at - 1)
        elif synced_through is not None:
            # A deleted newest post must not move the sync point backwards.
            candidate = max(synced_through, candidate)
        _save_sync_state(factory, config.username, candidate, full_scan_at)
    return ImportRun(result.imported, result.remaining, result.stopped_for_time)


def import_next_post(root: Path, factory: sessionmaker[Session]) -> int:
    """Import a single unseen post; kept for callers that want one post per run."""
    return import_new_posts(root, factory, max_posts=1).imported


def import_post_by_url(
    root: Path, factory: sessionmaker[Session], url: str
) -> tuple[str, str, str, str] | None:
    """Scrape a specific Instagram post URL and store it in the database.

    Returns ``(shortcode, instagram_username, display_name, image_url)`` on success, or
    None if the URL is not a recognised Instagram post/reel path, the browser
    session is missing, or scraping fails.  Both ``instagram_username`` and
    ``display_name`` are empty strings when they could not be extracted.
    """

    match = _INSTAGRAM_MEDIA_RE.search(url)
    if not match:
        return None
    media_path = match.group(1).replace("/reels/", "/reel/").rstrip("/") + "/"

    config = load_config(root / "cookbook.toml")
    load_dotenv(resolve_from(root, config.env_file))
    session_file = str(resolve_from(root, config.session_file))

    recipe = fetch_post_by_url_browser(media_path, session_file=session_file)
    if recipe is None:
        return None

    # Capture before session operations expire mapped attrs.
    _promote_instagram_attrs(recipe)
    shortcode = recipe.id
    source = recipe.source if getattr(recipe, "_instagram_username", "") else ""
    source_name = recipe.source_name if getattr(recipe, "_instagram_display_name", "") else ""
    image_url = recipe.image_url
    inserted = insert_missing_recipes(factory, [recipe])
    if inserted:
        store_missing_photos(factory, [recipe])
    else:
        with session_scope(factory) as session:
            existing = session.get(Recipe, shortcode)
            if existing is not None:
                existing.image_url = recipe.image_url
                existing.caption = recipe.caption
                existing.timestamp_utc = recipe.timestamp_utc
                existing.source = recipe.source
                existing.source_name = recipe.source_name
                existing.added_via = "instagram"
                if existing.post is not None and recipe.post is not None:
                    existing.post.url = recipe.post.url
                    existing.post.typename = recipe.post.typename
                    existing.post.is_video = recipe.post.is_video
                    existing.post.is_recipe = True

        photo_bytes = getattr(recipe, "_photo_bytes", None)
        photo_content_type = getattr(recipe, "_photo_content_type", "image/jpeg")
        if photo_bytes is None:
            photo = download_photo(recipe)
            if photo is not None:
                photo_bytes, photo_content_type = photo
        if photo_bytes is not None:
            replace_recipe_photo(factory, shortcode, photo_content_type, photo_bytes)
    return shortcode, source, source_name, image_url


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--max-posts", type=int, default=50)
    parser.add_argument(
        "--time-budget-seconds", type=int, default=1500, help="0 means no time limit."
    )
    args = parser.parse_args()
    if args.max_posts < 1:
        parser.error("--max-posts must be at least 1")
    if args.time_budget_seconds < 0:
        parser.error("--time-budget-seconds must be 0 or more")
    root = args.directory.resolve()
    load_dotenv(root / ".env")
    try:
        run = import_new_posts(
            root, create_session_factory(),
            max_posts=args.max_posts, time_budget_seconds=args.time_budget_seconds,
        )
    except IncompleteProfileError as error:
        print(f"{REASON_PREFIX}{error.code}", file=sys.stderr)
        raise SystemExit(4) from None
    print(f"{REMAINING_PREFIX}{run.remaining}", file=sys.stderr, flush=True)
    if run.imported:
        raise SystemExit(0)
    if run.remaining == 0:
        raise SystemExit(3)
    # 5: the time budget ended the run before anything was stored; 1: other interruptions.
    raise SystemExit(5 if run.out_of_time else 1)


if __name__ == "__main__":
    main()
