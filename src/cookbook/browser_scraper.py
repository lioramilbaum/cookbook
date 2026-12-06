# pylint: disable=line-too-long,too-many-locals,too-many-arguments,too-many-positional-arguments,too-many-branches,too-many-statements
"""Browser-based Instagram scraper using Playwright to bypass API rate limiting."""

from __future__ import annotations

import importlib
import random
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .import_reasons import REASONS
from .models import Post, Recipe
from .profile_timeline import ProfileTimeline, sync_point_consistent, sync_point_reached


class IncompleteProfileError(RuntimeError):
    """The profile could not be scrolled to its end within the safety limit."""

    def __init__(self, code: str) -> None:
        super().__init__(REASONS[code])
        self.code = code


class PostUnavailableError(RuntimeError):
    """A post's detail page is gone or not visible to the signed-in account."""


class SessionChallengeError(RuntimeError):
    """Instagram redirected the detail browser to a login or challenge page."""


@dataclass
class BatchResult:
    """Outcome of one bounded import run over the profile timeline."""

    imported: int
    remaining: int
    scan_mode: str
    scan_complete: bool
    newest_taken_at: int | None
    stopped_early: bool
    # Smallest taken_at among posts skipped as unavailable; the sync point must stay below it.
    skipped_oldest_taken_at: int | None = None
    # True when the time budget, not a challenge or the batch cap, ended the run.
    stopped_for_time: bool = False


def _normalize_instagram_image_url(image_url: str) -> str:
    """Preserve Instagram's complete signed image URL.

    The ``stp`` transformation is part of some reel-cover signatures. Removing
    it can return Instagram's gray video-error placeholder instead of the cover.
    """

    return image_url


def _extract_highest_resolution_image(page: Any) -> str:
    """Pick the highest-resolution image URL from article image candidates."""

    image_nodes: list[dict[str, str]] = page.locator("article img").evaluate_all(
        """
        elements => elements.map((img) => ({
            src: img.getAttribute('src') || '',
            currentSrc: img.currentSrc || '',
            srcset: img.getAttribute('srcset') || ''
        }))
        """
    )

    best_url = ""
    best_width = -1

    def consider_candidate(candidate_url: str, width_hint: int) -> None:
        nonlocal best_url, best_width
        if not candidate_url:
            return
        if width_hint > best_width:
            best_url = candidate_url
            best_width = width_hint

    for node in image_nodes:
        srcset = node.get("srcset", "")
        if srcset:
            for entry in srcset.split(","):
                trimmed = entry.strip()
                if not trimmed:
                    continue
                parts = trimmed.rsplit(" ", maxsplit=1)
                url = parts[0]
                width_hint = 0
                if len(parts) == 2:
                    width_match = re.match(r"^(\d+)w$", parts[1])
                    if width_match:
                        width_hint = int(width_match.group(1))
                consider_candidate(url, width_hint)

        consider_candidate(node.get("currentSrc", ""), 0)
        consider_candidate(node.get("src", ""), 0)

    return best_url


def _load_playwright() -> Any:
    """Import playwright with a user-facing dependency error."""

    try:
        return importlib.import_module("playwright.sync_api")
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "Missing dependency 'playwright'. Install dependencies with `uv sync`."
        ) from exc


def _browser_session_path(session_file: str) -> Path:
    """Keep Playwright session state separate from Instaloader session files."""

    path = Path(session_file)
    if path.suffix == ".json":
        return path
    return path.with_name(f"{path.name}.browser.json")


def _dismiss_login_prompts(page: Any) -> None:
    """Dismiss common Instagram prompts that appear after login."""

    for label in ("Not now", "Not Now", "Save info", "Save Info"):
        button = page.get_by_role("button", name=label)
        if button.count() > 0:
            button.first.click(timeout=3000)
            time.sleep(1)


def _fill_first_available(
    page: Any, selectors: tuple[str, ...], value: str, field_name: str
) -> None:
    """Fill the first matching field from a list of candidate selectors."""

    for selector in selectors:
        locator = page.locator(selector).first
        if locator.count() > 0:
            locator.fill(value)
            return
    raise RuntimeError(f"Could not find Instagram {field_name} field.")


def _context_has_session(context: Any) -> bool:
    """Check whether the browser context currently holds an Instagram session cookie."""

    cookies = context.cookies()
    return any(cookie.get("name") == "sessionid" for cookie in cookies)


def _profile_requires_login(page: Any) -> bool:
    """Detect whether Instagram is still showing an unauthenticated surface."""

    current_url = page.url.lower()
    if "/accounts/login" in current_url or "/challenge/" in current_url:
        return True

    body_text = page.locator("body").inner_text(timeout=5000).lower()
    return any(
        marker in body_text
        for marker in ("log in", "login", "sign up", "challenge_required")
    )


def _open_profile(page: Any, username: str, timeout_seconds: int) -> None:
    """Navigate to the requested Instagram profile."""

    profile_url = f"https://www.instagram.com/{username}/"
    page.goto(profile_url, wait_until="domcontentloaded", timeout=timeout_seconds * 1000)
    time.sleep(3)


def _verify_profile_access(page: Any, username: str, timeout_seconds: int) -> bool:
    """Confirm the current context can access the target profile while authenticated."""

    _open_profile(page, username, timeout_seconds)
    return not _profile_requires_login(page)


def _login_instagram(page: Any, username: str, password: str, timeout_seconds: int) -> None:
    """Log in to Instagram using the web UI."""

    print(f"Attempting to login as {username}...")
    page.goto(
        "https://www.instagram.com/accounts/login/",
        wait_until="domcontentloaded",
        timeout=timeout_seconds * 1000,
    )
    time.sleep(3)

    _fill_first_available(
        page,
        (
            'input[name="username"]',
            'input[name="email"]',
            'input[aria-label="Phone number, username, or email"]',
            'input[autocomplete*="username"]',
        ),
        username,
        "username",
    )
    _fill_first_available(
        page,
        (
            'input[name="password"]',
            'input[name="pass"]',
            'input[aria-label="Password"]',
            'input[autocomplete="current-password"]',
        ),
        password,
        "password",
    )

    page.locator('input[name="password"], input[name="pass"]').first.press("Enter")

    page.wait_for_load_state("domcontentloaded", timeout=timeout_seconds * 1000)
    time.sleep(5)
    _dismiss_login_prompts(page)


def _extract_media_paths(page: Any, username: str) -> list[str]:
    """Extract unique post and reel paths for the requested profile."""

    hrefs: list[str] = page.locator('a[href*="/p/"], a[href*="/reel/"]').evaluate_all(
        "elements => elements.map((element) => element.getAttribute('href') || '')"
    )

    media_paths: list[str] = []
    seen: set[str] = set()
    patterns = (
        rf"^/{re.escape(username)}/(p|reel)/([^/]+)/",
        r"^/(p|reel)/([^/]+)/",
    )
    for href in hrefs:
        normalized = ""
        for pattern in patterns:
            match = re.search(pattern, href)
            if not match:
                continue
            if len(match.groups()) == 2:
                normalized = f"/{match.group(1)}/{match.group(2)}/"
            else:
                normalized = f"/{match.group(2)}/{match.group(3)}/"
            break
        if not normalized or normalized in seen:
            continue

        seen.add(normalized)
        media_paths.append(normalized)

    return media_paths


def _merge_media_paths(
    all_media_paths: list[str], current_media_paths: list[str], seen: set[str]
) -> int:
    """Merge newly discovered media into the accumulated crawl result."""

    new_items = 0
    for media_path in current_media_paths:
        if media_path in seen:
            continue

        seen.add(media_path)
        all_media_paths.append(media_path)
        new_items += 1

    return new_items


def _select_unseen_media_paths(
    media_paths: list[str],
    seen_shortcodes: set[str],
    feed_position_from_end: int,
) -> list[str]:
    """Select unseen media, optionally by one-based position from the end."""

    unseen_paths = [
        media_path
        for media_path in media_paths
        if _shortcode_from_media_path(media_path) not in seen_shortcodes
    ]
    if feed_position_from_end <= 0:
        return unseen_paths

    position = len(unseen_paths) - feed_position_from_end
    return [unseen_paths[position]] if position >= 0 else []


def _scroll_profile_timeline(
    page: Any, timeline: ProfileTimeline, stop: Callable[[], bool] | None = None
) -> list[str]:
    """Wait for profile pagination completion; unrelated feeds cannot advance it.

    ``stop`` ends the wait early once the caller has proof that the rest of the
    timeline is already known. It never turns a stalled scan into a complete one.
    """
    idle = 0
    for _ in range(4000):
        if timeline.complete or (stop is not None and stop()):
            return timeline.paths()
        previous_count = len(timeline.posts)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(900)
        if len(timeline.posts) > previous_count:
            idle = 0
        else:
            idle += 1
        if idle and idle % 10 == 0:
            page.evaluate("window.scrollBy(0, -1200)")
            page.wait_for_timeout(1000)
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(1500)
            if len(timeline.posts) > previous_count:
                idle = 0
        if idle >= 30 and not timeline.complete:
            if stop is not None and stop():
                return timeline.paths()
            raise IncompleteProfileError("pagination_unconfirmed")
    raise IncompleteProfileError("scroll_limit")


def _scroll_profile_until_complete(
    page: Any, username: str, timeline: ProfileTimeline | None = None, *,
    stop: Callable[[], bool] | None = None,
) -> list[str]:
    """Scroll a confirmed timeline, or collect grid paths for legacy bulk imports."""

    if timeline is not None:
        return _scroll_profile_timeline(page, timeline, stop)

    max_scrolls = 4000
    checkpoint_size = 3000
    idle_scroll_limit = 18

    all_media_paths: list[str] = []
    seen: set[str] = set()
    idle_scrolls = 0
    next_checkpoint = checkpoint_size
    slow_recheck_done = False

    initial_paths = _extract_media_paths(page, username)
    _merge_media_paths(all_media_paths, initial_paths, seen)

    for scroll_index in range(max_scrolls):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(0.12)
        page.evaluate("window.scrollBy(0, 2600)")
        time.sleep(0.08)

        current_paths = _extract_media_paths(page, username)
        new_items = _merge_media_paths(all_media_paths, current_paths, seen)
        if new_items == 0:
            # Fallback to a slower pass before counting idle, to allow lazy loads.
            page.evaluate("window.scrollBy(0, 1800)")
            time.sleep(0.35)
            retry_paths = _extract_media_paths(page, username)
            new_items = _merge_media_paths(all_media_paths, retry_paths, seen)
        print(
            f"  Scrolled {scroll_index + 1} time(s)... "
            f"{len(all_media_paths)} total media items"
        )

        while len(all_media_paths) >= next_checkpoint:
            print(f"  Reached {next_checkpoint} media items")
            next_checkpoint += checkpoint_size

        if new_items == 0:
            idle_scrolls += 1
        else:
            idle_scrolls = 0

        if idle_scrolls >= idle_scroll_limit:
            if slow_recheck_done:
                return all_media_paths

            # One slow verification cycle avoids false "end reached" at high speed.
            slow_recheck_done = True
            recovered = 0
            for _ in range(8):
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                time.sleep(0.45)
                page.evaluate("window.scrollBy(0, 1200)")
                time.sleep(0.25)
                recovered += _merge_media_paths(
                    all_media_paths,
                    _extract_media_paths(page, username),
                    seen,
                )

            if recovered > 0:
                print(f"  Slow recheck recovered {recovered} media items")
                idle_scrolls = 0
                slow_recheck_done = False

    raise IncompleteProfileError("feed_end_not_found")


def _shortcode_from_media_path(media_path: str) -> str:
    """Extract the stable post shortcode from a profile media path."""

    shortcode_match = re.search(r"^/(?:p|reel)/([^/]+)/$", media_path)
    return shortcode_match.group(1) if shortcode_match else media_path.strip("/")


_PROFILE_HREF_RE = re.compile(r"^/([A-Za-z0-9._]+)/$")
_INSTAGRAM_PATH_PREFIXES = frozenset({
    "p", "reel", "stories", "explore", "reels", "tv", "ar", "accounts", "direct",
})


def _extract_poster_username(page: Any) -> str:
    """Extract the post author's Instagram username from the post page.

    Tries the og:url meta tag first — Instagram sets it to
    /username/p/shortcode/ even when the direct URL omits the username, making
    it the most reliable source.  Falls back to article-scoped links (never the
    full page, to avoid picking up the logged-in user's nav-bar avatar).
    """

    try:
        og_url: str = page.evaluate(
            'document.querySelector(\'meta[property="og:url"]\')?.content || ""'
        ) or ""
        m = re.search(r"instagram\.com/([A-Za-z0-9._]+)/(p|reel)/", og_url)
        if m and m.group(1) not in _INSTAGRAM_PATH_PREFIXES:
            return m.group(1)
    except Exception:
        pass

    for scope in ('article header a[href^="/"]', 'article a[href^="/"]'):
        hrefs: list[str] = page.locator(scope).evaluate_all(
            'elements => elements.map(e => e.getAttribute("href") || "")'
        )
        usernames = [
            m.group(1) for href in hrefs
            if (m := _PROFILE_HREF_RE.match(href)) and m.group(1) not in _INSTAGRAM_PATH_PREFIXES
        ]
        if usernames:
            return Counter(usernames).most_common(1)[0][0]
    return ""


def _extract_poster_display_name(page: Any, username: str = "") -> str:
    """Extract the post author's display name from the article header.

    Reads the visible rendered text rather than meta tags to get the exact
    spelling shown on the page.  Falls back to og:title parsing.
    """

    if username:
        try:
            name: str = page.evaluate(
                """(handle) => {
                    const header = document.querySelector('article header');
                    if (!header) return '';
                    for (const el of header.querySelectorAll('span, div')) {
                        const text = (el.textContent || '').trim();
                        if (text && text !== handle && el.childElementCount === 0
                                && text.length > 1 && !text.includes('\\n')) {
                            return text;
                        }
                    }
                    return '';
                }""",
                username,
            ) or ""
            if name:
                return name.strip()
        except Exception:
            pass

    try:
        og_title: str = page.evaluate(
            'document.querySelector(\'meta[property="og:title"]\')?.content || ""'
        ) or ""
        m = re.match(r"^(.+?)\s+on Instagram\b", og_title, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return ""


def _extract_caption(page: Any) -> str:
    """Extract a caption from the article, with metadata fallback."""

    article = page.locator("article").first
    if article.count() > 0:
        caption = article.inner_text(timeout=5000).strip()
        if caption:
            return caption

    for selector in ('meta[property="og:description"]', 'meta[name="description"]'):
        metadata = page.locator(selector).first
        if metadata.count() > 0:
            caption = (metadata.get_attribute("content") or "").strip()
            if caption:
                return caption
    return ""


def _fetch_post_details(
    page: Any, media_path: str, timeout_seconds: int, taken_at: int | None = None,
    strict: bool = False,
) -> Recipe:
    """Fetch details for a single post or reel by navigating to its page.

    ``strict`` raises for a missing post or a session challenge instead of
    returning whatever the error page happens to contain.
    """

    post_url = f"https://www.instagram.com{media_path}"
    response = page.goto(post_url, wait_until="domcontentloaded", timeout=timeout_seconds * 1000)
    time.sleep(2)
    if strict:
        if response is not None and response.status >= 400:
            raise PostUnavailableError(f"Post page returned HTTP {response.status}")
        current_url = page.url.lower()
        if "/accounts/login" in current_url or "/challenge/" in current_url:
            raise SessionChallengeError("Instagram redirected to a login or challenge page")

    if taken_at is not None:
        # The profile timeline already confirmed this publication time; the
        # detail page's <time> element is unreliable for Reels and must not
        # override it with a DOM-scrape fallback of "now".
        timestamp_utc = datetime.fromtimestamp(taken_at, UTC).isoformat()
    else:
        timestamp_utc = datetime.now(UTC).isoformat()
        time_locator = page.locator("time").first
        if time_locator.count() > 0:
            timestamp_raw = time_locator.get_attribute("datetime")
            if timestamp_raw is not None:
                try:
                    timestamp_utc = datetime.fromisoformat(timestamp_raw).astimezone(UTC).isoformat()
                except ValueError:
                    pass

    caption = _extract_caption(page)

    image_url = _extract_highest_resolution_image(page)
    if not image_url:
        image_meta = page.locator('meta[property="og:image"]').first
        if image_meta.count() > 0:
            image_url = image_meta.get_attribute("content") or ""
    image_url = _normalize_instagram_image_url(image_url)

    shortcode = _shortcode_from_media_path(media_path)
    is_video = media_path.startswith("/reel/")

    recipe = Recipe(
        id=shortcode,
        image_url=image_url,
        caption=caption,
        timestamp_utc=timestamp_utc,
    )
    recipe.post = Post(
        shortcode=shortcode,
        url=post_url,
        typename="GraphVideo" if is_video else "GraphImage",
        is_video=is_video,
    )
    username = _extract_poster_username(page)
    if username:
        recipe._instagram_username = username
        display_name = _extract_poster_display_name(page, username)
        if display_name:
            recipe._instagram_display_name = display_name
    if is_video and image_url.startswith("http"):
        try:
            response = page.request.get(image_url)
            if response.ok:
                body = response.body()
                if body:
                    suffix = Path(urlsplit(image_url).path).suffix.lower()
                    ct = response.headers.get("content-type", "").split(";")[0].strip()
                    recipe._photo_bytes = body
                    recipe._photo_content_type = ct or (
                        "image/jpeg" if suffix in {".jpg", ".jpeg"} else
                        "image/png" if suffix == ".png" else
                        "image/webp" if suffix == ".webp" else
                        "image/jpeg"
                    )
        except Exception:  # noqa: BLE001
            pass
    return recipe


def _new_context(browser: Any, session_state: Path | None, block_media: bool = False) -> Any:
    """Create a Playwright browser context with stable defaults."""

    context_options: dict[str, Any] = {
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "viewport": {"width": 1440, "height": 1200},
    }
    if session_state is not None and session_state.exists():
        context_options["storage_state"] = str(session_state)

    context = browser.new_context(**context_options)
    if block_media:
        def _route_handler(route: Any) -> None:
            if route.request.resource_type in {"image", "media", "font"}:
                route.abort()
                return
            route.continue_()

        context.route("**/*", _route_handler)
    return context


def fetch_post_by_url_browser(
    media_path: str,
    headless: bool = True,
    timeout_seconds: int = 30,
    session_file: str = ".instagram.session",
) -> Recipe | None:
    """Scrape a single post or reel using the saved browser session.

    Returns None when the session file is missing, the post cannot be reached,
    or any other error occurs during scraping.  For reels, tries a video-element
    screenshot when the CDN blocks the cover-image URL.
    """

    playwright = _load_playwright()
    browser_session = _browser_session_path(session_file)
    if not browser_session.exists():
        return None

    with playwright.sync_playwright() as playwright_driver:
        browser = playwright_driver.chromium.launch(headless=headless)
        context = _new_context(browser, browser_session, block_media=False)
        page = context.new_page()
        try:
            recipe = _fetch_post_details(page, media_path, timeout_seconds)
            if (
                recipe.post is not None
                and recipe.post.is_video
                and not getattr(recipe, "_photo_bytes", None)
            ):
                try:
                    video_el = page.locator("video").first
                    if video_el.count() > 0:
                        video_el.scroll_into_view_if_needed(timeout=3000)
                        body = video_el.screenshot()
                        if body:
                            recipe._photo_bytes = body
                            recipe._photo_content_type = "image/png"
                except Exception:  # noqa: BLE001
                    pass
            return recipe
        except Exception:  # noqa: BLE001
            return None
        finally:
            context.close()
            browser.close()


def _observe_timeline(
    page: Any, timeline: ProfileTimeline, progress: Callable[[int], None] | None
) -> None:
    """Feed every response from ``page`` to the timeline before any navigation happens."""

    def observe(response: Any) -> None:
        timeline.observe(response)
        if progress is not None:
            progress(len(timeline.posts))

    page.on("response", observe)


def _authenticated_profile_page(
    browser: Any,
    username: str,
    login_user: str,
    login_pass: str,
    browser_session: Path,
    timeout_seconds: int,
    timeline: ProfileTimeline | None,
    progress: Callable[[int], None] | None,
) -> tuple[Any, Any, ProfileTimeline | None]:
    """Sign in if needed and leave one page on the target profile.

    The observer is attached before the first navigation, so the page that verifies
    access also delivers the first timeline page. A re-login starts a new page and a
    new timeline, so responses from the stale, unauthenticated page never count.
    """

    crawl_context = _new_context(browser, browser_session, block_media=True)
    page = crawl_context.new_page()
    if timeline is not None:
        _observe_timeline(page, timeline, progress)

    authenticated = False
    if browser_session.exists() and _context_has_session(crawl_context):
        authenticated = _verify_profile_access(page, username, timeout_seconds)
        if authenticated:
            print(f"Reused browser session from {browser_session}")

    if not authenticated:
        crawl_context.close()
        crawl_context = _new_context(browser, None, block_media=True)
        page = crawl_context.new_page()
        if timeline is not None:
            timeline = ProfileTimeline()
            _observe_timeline(page, timeline, progress)
        _login_instagram(page, login_user, login_pass, timeout_seconds)
        authenticated = _context_has_session(crawl_context) and _verify_profile_access(
            page, username, timeout_seconds
        )
        if not authenticated:
            raise RuntimeError(
                "Instagram browser login failed. Credentials may be rejected or a verification challenge is required."
            )
        browser_session.parent.mkdir(parents=True, exist_ok=True)
        crawl_context.storage_state(path=str(browser_session))
        print(f"Saved browser session to {browser_session}")
    return crawl_context, page, timeline


def fetch_posts_browser(
    username: str,
    limit: int = 0,
    headless: bool = True,
    timeout_seconds: int = 30,
    login_user: str = "",
    login_pass: str = "",
    reverse: bool = False,
    session_file: str = ".instagram.session",
    seen_shortcodes: set[str] | None = None,
    feed_position_from_end: int = 0,
    progress: Callable[[int], None] | None = None,
) -> list[Recipe]:
    """Fetch Instagram posts using a headless browser with required authentication."""

    if not login_user:
        raise ValueError("Browser scraping requires INSTAGRAM_USERNAME or login_user.")
    if not login_pass:
        raise ValueError("Browser scraping requires INSTAGRAM_PASSWORD.")

    if progress is not None:
        progress(0)
    playwright = _load_playwright()
    browser_session = _browser_session_path(session_file)
    seen_shortcodes = seen_shortcodes or set()

    with playwright.sync_playwright() as playwright_driver:
        browser = playwright_driver.chromium.launch(headless=headless)
        crawl_context: Any | None = None
        detail_context: Any | None = None
        try:
            timeline = ProfileTimeline() if feed_position_from_end > 0 else None
            crawl_context, page, timeline = _authenticated_profile_page(
                browser, username, login_user, login_pass, browser_session,
                timeout_seconds, timeline, progress,
            )

            print("Scrolling to load posts...")
            media_paths = _scroll_profile_until_complete(page, username, timeline)
            if progress is not None and timeline is not None:
                progress(len(timeline.posts))
            print(f"Collected {len(media_paths)} media items from the profile grid")
            if timeline is not None and timeline.skipped_edges:
                print(f"Skipped {timeline.skipped_edges} malformed timeline entr{'y' if timeline.skipped_edges == 1 else 'ies'}")

            if not media_paths:
                raise RuntimeError(
                    f"No posts found on profile {username}. The profile may be private or Instagram changed the page structure."
                )

            media_paths = _select_unseen_media_paths(
                media_paths, seen_shortcodes, feed_position_from_end
            )

            # The requested position is always relative to Instagram's native
            # feed order.  ``reverse`` affects only the report's display order.
            if reverse:
                media_paths.reverse()

            if limit > 0:
                media_paths = media_paths[:limit]

            if not media_paths:
                print(f"No unseen posts found for profile {username}")
                return []

            known_timestamps = (
                {path: taken_at for taken_at, path in timeline.posts.values()}
                if timeline is not None
                else {}
            )

            print(f"Fetching details for {len(media_paths)} media items...")
            crawl_context.storage_state(path=str(browser_session))
            crawl_context.close()

            detail_context = _new_context(browser, browser_session, block_media=False)
            detail_page = detail_context.new_page()

            recipes: list[Recipe] = []
            for index, media_path in enumerate(media_paths, start=1):
                recipes.append(
                    _fetch_post_details(
                        detail_page, media_path, timeout_seconds, known_timestamps.get(media_path)
                    )
                )
                print(f"  [{index}] Fetched media {media_path}")
                if index < len(media_paths):
                    time.sleep(0.6)

            if not recipes:
                raise RuntimeError(f"Failed to extract post details from profile {username}.")

            print(f"Successfully extracted {len(recipes)} posts")
            return recipes
        finally:
            if detail_context is not None:
                detail_context.close()
            if crawl_context is not None:
                crawl_context.close()
            browser.close()


def import_unseen_browser(
    username: str,
    *,
    login_user: str,
    login_pass: str,
    session_file: str,
    seen_shortcodes: set[str],
    max_posts: int,
    synced_through: int | None,
    on_recipe: Callable[[Recipe], None],
    detail_delay_seconds: float,
    deadline: float | None,
    progress: Callable[[int], None] | None = None,
    headless: bool = True,
    timeout_seconds: int = 30,
) -> BatchResult:
    """Import up to ``max_posts`` unseen posts, oldest first, as each one is fetched.

    The profile scan stops early only when ``synced_through`` proves that the rest of
    the timeline is already known. Otherwise it runs to the end of the profile.
    """

    if not login_user:
        raise ValueError("Browser scraping requires INSTAGRAM_USERNAME or login_user.")
    if not login_pass:
        raise ValueError("Browser scraping requires INSTAGRAM_PASSWORD.")
    if max_posts < 1:
        raise ValueError("max_posts must be at least 1.")

    if progress is not None:
        progress(0)
    playwright = _load_playwright()
    browser_session = _browser_session_path(session_file)

    with playwright.sync_playwright() as playwright_driver:
        browser = playwright_driver.chromium.launch(headless=headless)
        crawl_context: Any | None = None
        detail_context: Any | None = None
        try:
            crawl_context, page, scanned = _authenticated_profile_page(
                browser, username, login_user, login_pass, browser_session,
                timeout_seconds, ProfileTimeline(), progress,
            )
            # The helper returns the timeline it was given, which is never None here.
            assert scanned is not None
            timeline = scanned

            def reached_sync_point() -> bool:
                return (
                    synced_through is not None
                    and sync_point_consistent(timeline, synced_through, seen_shortcodes)
                    and sync_point_reached(timeline, synced_through)
                )

            scan_started = time.monotonic()
            _scroll_profile_until_complete(
                page, username, timeline,
                stop=reached_sync_point if synced_through is not None else None,
            )
            scan_s = time.monotonic() - scan_started
            if progress is not None:
                progress(len(timeline.posts))

            scan_complete = timeline.complete
            if synced_through is None:
                scan_mode = "full"
            elif not scan_complete:
                scan_mode = "sync_point"
            elif sync_point_consistent(timeline, synced_through, seen_shortcodes):
                scan_mode = "full"
            else:
                scan_mode = "inconsistent"

            # Oldest first: the timeline is newest-first, so reverse it.
            unseen = [
                media_path for media_path in reversed(timeline.paths())
                if _shortcode_from_media_path(media_path) not in seen_shortcodes
            ]
            batch = unseen[:max_posts]
            known_timestamps = {path: taken_at for taken_at, path in timeline.posts.values()}
            newest = max((taken_at for taken_at, _ in timeline.posts.values()), default=None)

            crawl_context.storage_state(path=str(browser_session))
            crawl_context.close()

            imported = 0
            skipped = 0
            skipped_oldest: int | None = None
            stopped_early = False
            stopped_for_time = False
            detail_started = time.monotonic()
            if batch:
                detail_context = _new_context(browser, browser_session, block_media=False)
                detail_page = detail_context.new_page()
                for position, media_path in enumerate(batch):
                    # The budget covers the scan too, but every run attempts at least one post,
                    # so a slow scan still makes progress. Later posts wait for the budget.
                    attempted = imported + skipped
                    if deadline is not None and attempted > 0 and time.monotonic() >= deadline:
                        stopped_early = True
                        stopped_for_time = True
                        break
                    taken_at = known_timestamps.get(media_path)
                    try:
                        recipe = _fetch_post_details(
                            detail_page, media_path, timeout_seconds, taken_at, strict=True,
                        )
                    except PostUnavailableError:
                        skipped += 1
                        if taken_at is not None:
                            skipped_oldest = (
                                taken_at if skipped_oldest is None else min(skipped_oldest, taken_at)
                            )
                    except SessionChallengeError:
                        stopped_early = True
                        break
                    else:
                        on_recipe(recipe)
                        imported += 1
                    if position + 1 < len(batch):
                        time.sleep(detail_delay_seconds * random.uniform(0.7, 1.3))
            detail_s = time.monotonic() - detail_started

            remaining = len(unseen) - imported - skipped
            print(
                f"Batch: scan={scan_mode} pages={timeline.pages} "
                f"timeline_posts={len(timeline.posts)} unseen={len(unseen)} "
                f"imported={imported} remaining={remaining} "
                f"scan_s={scan_s:.1f} detail_s={detail_s:.1f}"
            )
            return BatchResult(
                imported=imported,
                remaining=remaining,
                scan_mode=scan_mode,
                scan_complete=scan_complete,
                newest_taken_at=newest,
                stopped_early=stopped_early,
                skipped_oldest_taken_at=skipped_oldest,
                stopped_for_time=stopped_for_time,
            )
        finally:
            if detail_context is not None:
                detail_context.close()
            if crawl_context is not None:
                crawl_context.close()
            browser.close()
