# Browser-Based Instagram Scraper

This project now includes two scraping methods:

## 1. Browser-Based Scraper (Playwright)

**File**: `src/cookbook/browser_scraper.py`

### Features

- Uses Playwright to load the Instagram profile page with a real browser
- Automatically logs in using credentials from `.env` or config
- Extracts post data from the rendered page without using Instagram's API
- Bypasses Instagram's API rate limiting
- More resilient to Instagram's anti-scraping measures

### Configuration

Set `use_browser = true` in `cookbook.toml`:

```toml
username = "lizapanelim"
use_browser = true
```

### Requirements

- Playwright (installed via `uv sync`)
- Chromium browser (installed via `uv run playwright install chromium`)
- Valid Instagram credentials in `.env` (recommended but not strictly required for public profiles)

### How It Works

1. Launches a headless Chromium browser
2. Attempts to login using credentials from `INSTAGRAM_USERNAME` and `INSTAGRAM_PASSWORD`
3. Navigates to the target profile
4. Scrolls down to trigger post loading
5. Extracts post shortcuts from page HTML
6. Visits each post individually to extract engagement metrics and timestamps
7. Returns the collected posts

### Advantages

- Avoids Instagram API rate limiting completely
- Works with heavily automated detection protection
- Can scrape public profiles without authentication

### Browser Limitations

- Slower than API-based approach (requires full page loads)
- Instagram's login detection may block automation attempts
- Requires browser resources
- May require periodic updates to handle Instagram page structure changes

### Troubleshooting

#### No Posts Found on Profile

- The profile might be private or posts disabled
- Instagram might be blocking the automated browser
- Try clearing the browser cache: `rm -rf ~/.ms-playwright`

#### Login Fails

- Instagram's login page structure changes frequently
- The account might have 2FA enabled
- Try disabling 2FA on the test account

## 2. API-Based Scraper (Instaloader)

**File**: `src/cookbook/main.py` (when `use_browser = false`)

### API Configuration

Set `use_browser = false` in `cookbook.toml`:

```toml
username = "lizapanelim"
use_browser = false
```

### API Features

- Uses the `instaloader` library
- Interacts with Instagram's official endpoints
- Supports session management to reduce login frequency
- Built-in retry logic with exponential backoff

### API Limitations

- Subject to Instagram's aggressive rate limiting
- Requires valid authentication
- May be blocked after a few requests

## Switching Between Methods

### Use the Browser Scraper

```toml
use_browser = true
```

### Use the API Scraper

```toml
use_browser = false
```

## Performance Comparison

| Method | Speed | Rate Limit | Reliability | Resources |
| --- | --- | --- | --- | --- |
| Browser | Slow (5-30s per post) | No | Medium | High (browser process) |
| API | Fast (1-2s per post) | Yes | High* | Low |

*Reliability depends on rate limiting status

## Future Improvements

- [ ] Implement cookie-based login persistence for browser scraper
- [ ] Add proxy support for distributed scraping
- [ ] Implement cache for extracted posts
- [ ] Add selective field extraction to speed up browser scraper
- [ ] Implement retry logic for browser scraper
- [ ] Add support for Stories and Reels

## Selecting the oldest unseen post

For imports from the feed end, the scraper observes the profile timeline's
GraphQL responses in the existing browser session. It stores only post codes,
publication timestamps, and post/reel paths for selection. It ignores other
connections, including the separate feed loaded alongside the profile, and sorts
by publication timestamp rather than DOM link order or pinned-post position.

Instagram must explicitly report `has_next_page = false` for the profile
connection. Individual timeline entries without a valid code or publication
timestamp are skipped; GraphQL errors, malformed pagination data, stalled
pagination, or a scroll-limit timeout still abort selection without importing
a candidate from an incomplete scan. The 3,000-item cutoff is removed. Ordinary
bulk imports retain their grid collection path; the strict timeline selection
applies when `feed_position_from_end > 0`.

## Importing all new posts

The application's **Import new posts** button runs a bounded batch over the same
timeline. Up to 50 unseen posts are imported per run (`--max-posts`), oldest first,
and each is committed as soon as it is fetched. Posts that are not imported in the
run are reported as remaining.

Scanning stops early only when a saved sync point proves the rest of the timeline is
already known:

- **Stop rule.** The latest accepted timeline page must hold more than three posts
  with `taken_at` at or before the sync point, and its last valid entry must be one of
  them. Instagram pins at most three posts to the top of page 1. Pinned posts are old
  and out of order, so they never reach the sync point by themselves.
- **Consistency guard.** Every observed post at or before the sync point must already
  be in the seen set, which includes hidden posts. If one is missing, the stop rule is
  disabled for the run and the scan continues to `has_next_page: false`. The run
  then imports that post as a normal full scan.
- **Weekly full scan.** A full scan is forced when the last complete scan is more than
  7 days old.
- **Only live posts.** Only posts seen in the current run are fetched.

The sync point is saved only after a run that imported every unseen post it found.
A run that hit the cap, a time budget, or a session challenge saves nothing. A stalled
scan, or one that hits the step limit, raises as before and imports nothing.

A skipped post (see below) is not imported, so the saved sync point stays strictly
below the oldest skipped post. Later runs then still see it as new and try it again.
The sync point never moves backwards when the newest post is deleted, except when a
skipped post requires the lower cap.

Each post is opened with a strict check. HTTP 404 or another error status skips that
post; it is not imported and is not counted as remaining. A redirect to a login or
challenge page stops the batch, and the posts already imported are kept. A photo that
cannot be stored is reported without any post identifier, and the batch continues.
Detail pages are visited with a jittered pause of about `request_delay_seconds` between
posts, and never after the last one.

The time budget (25 minutes by default, no limit with `--time-budget-seconds 0`)
covers the whole run, including the profile scan. The scan is never cut short, since a
partial scan must not count as complete. Every run attempts at least one post, even when
the scan has used up the budget, so each click makes progress. After that first attempt,
the budget is checked before each post. A run that stops with posts remaining does not
save the sync point.

When the batch finishes, the job prints one summary line to stdout:

```
Batch: scan=<full|sync_point|inconsistent> pages=<n> timeline_posts=<n> unseen=<n> imported=<n> remaining=<n> scan_s=<x> detail_s=<y>
```

The job's exit status is 0 when it imported something, 3 when nothing is left to
import, 5 when the time budget ran out before anything was imported and posts remain
(for example, the only attempted post was unavailable; shown as "time limit ran out" in
the page), 1 for any other run that imported nothing
but left posts (for example a session challenge), and 4 when the scan was incomplete.
