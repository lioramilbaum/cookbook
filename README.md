# Cookbook

Python tools for importing recipes and serving a personal cookbook.
See [QUICK_START.md](QUICK_START.md) to run it, and [INSTAGRAM_API.md](INSTAGRAM_API.md) for the API token.

## Import new posts

Click **ייבוא פוסטים חדשים** (Import new posts) beside Add recipe in the cookbook
header. The importer reads your profile through Meta's official Instagram Graph API
(Business Discovery). It does not use a browser or log in to Instagram. Setup is in
[INSTAGRAM_API.md](INSTAGRAM_API.md).

- Posts of the configured profile that are not in the cookbook are imported, newest
  first. Posts already stored are skipped. Once every older post is stored, a run stops
  at the first page of posts it already has, so a run with nothing new is quick.
- Hidden posts count as already stored and are never imported again.
- Each post is saved as soon as it is read, so a stop keeps the posts already imported.
- The page shows "Posts reviewed: n of total" and "Imported: n". After an early stop,
  reviewed is lower than the total; that is normal. When Instagram asks
  the importer to slow down, the page counts down the wait.
- The server log gets numbers-only lines: `Instagram API waiting: ...` when a wait starts,
  and `Instagram API usage: ...` at the end of every run and after every import by URL. See
  [INSTAGRAM_API.md](INSTAGRAM_API.md#log-lines).
- A run stops after 6 hours at most. The next click imports whatever is still missing;
  after a stop that saved a new post, it walks the whole profile once more.
- After a run that finishes without a stop and imports exactly one post, the page opens
  that recipe once, after the refresh. Otherwise the cookbook simply refreshes.
- Pasting an Instagram link into a recipe fills in a blank title and the photo only when the
  post belongs to the configured profile. Other links are saved as manual recipes with their link.
- The recipe's Instagram caption is shown as written in the recipe form and can be edited there.
  Refresh updates the original caption but keeps your edit. Clearing the caption field and
  saving shows the original again.
- A manual recipe is replaced by its Instagram import only once everything is saved. If saving
  fails, the manual recipe stays as it was; the imported recipe may appear next to it until you
  save again.
- That search stops early at a page of already-stored posts, so a link to a post that is not
  among the newest posts can be reported as not found. The editor then offers "Search the
  whole profile". That full search can take a few minutes and use up Instagram's hourly
  request limit, so it runs only when you click the button.

The button is available only on the hosted cookbook. Opening a page never starts an import.

### Observed on one profile, December 2026

Measurements from one live run. They are not Meta's documented limits.

- The API reported 1,730 posts for the profile, but returned 1,735 items across its pages.
  The reason is unexplained; no duplicate was stored.
- The first run imported 1,689 posts in 6,643 seconds (about 1 h 51 min). About 3,600
  seconds of that was one rate-limit wait, which began after 31 page requests made over
  47 minutes. The run resumed by itself and finished.
- A repeat run right after imported nothing: 128 seconds, 36 requests, no wait.
- Right after those runs, a URL import returned `rate_limited` in under 2 seconds.
- Recipe photos took about 270 MB in PostgreSQL for about 1,740 photos. Two imported
  posts had no photo.

### Known limitations

- A run that walks the whole profile uses most of the hourly allowance. For up to about
  an hour afterwards, a URL import or "Refresh Instagram source" can fail with the
  rate-limit message, and another run may pause.
- A run with nothing new reads one page once the early stop applies: about 2 requests.
  A run that walks the whole profile (after an upgrade, or after an interrupted run that
  saved a new post) makes about 36 requests; on one profile of 1,735 posts with nothing
  new, it took about 2 minutes.
- A post that reappears deep in the profile, for example one that was unarchived, is not
  found by later runs. Import by URL finds it only through the whole-profile search; the
  normal URL search stops early.
- Import by URL saves only that one post. It still searches the profile page by page.
- Meta does not document the allowance per endpoint. It was only observed.

## Browsing recipes

The home page shows the recipes as a grid of square photos, three in a row. Click a photo to
open its recipe. The title and rating appear over the photo when you hover over it or reach it
with the keyboard; on touch screens they are always shown. A recipe without a photo shows its
title instead.

## Recipes I made

Track which recipes you have prepared. Click **הכנתי היום** (Made today) in a
recipe's popup to record today's date in your browser's local timezone in one click;
clicking again on the same day keeps one entry. Use **Other date** to pick any past
or future date instead. Removing a date takes a second confirming click.
Use the dropdown filter in the recipe search bar to view only recipes you've made,
only recipes you haven't made yet, or all recipes. The filter is available only on the hosted cookbook. Filter
selection is not saved; it resets to "All" when you reload the page.

## Rating recipes

Give a recipe a thumbs up or down from its popup on the hosted cookbook. Clicking the
active thumb again clears the rating. A small thumb icon appears with the title on the recipe's
tile to show its rating.

## Interface language

The generated pages are Hebrew (`<html lang="he" dir="rtl">`). All interface
text lives in `src/cookbook/i18n.py`, with Hebrew and English tables that must
define the same keys; the `render_*` functions in `site_pages.py` take a
`locale` argument (default `he`; `en` renders left to right). To add a
language, add a table and a `LOCALES` entry—`tests/test_i18n.py` checks that
every key and placeholder is present.

Only interface text is translated. Recipe titles, ingredients, instructions,
notes, and shopping items are stored and shown exactly as written, and each
one picks its own text direction, so English recipes read correctly on the
Hebrew page. The default recipe type `לא ידוע` is stored data, so it is the
same in every locale. Recipe-type names, Trello board and card names, and
server API messages are not part of the translated interface.

## Local application environment

Install Make and Docker with the Docker Compose plugin and start the Docker engine
(for example, Docker Desktop). Run the commands below from this directory.
Compose runs both the Python web application and PostgreSQL.

Build and start the application and PostgreSQL, waiting for both health checks:

```sh
make up
docker compose ps
```

Open [the cookbook](http://localhost:8765/).
Set `APP_PORT` in `.env` to change the web port. `make up` rebuilds the
application image so Python code changes take effect.

The application mounts this checkout at `/data`, preserving imported recipes,
and generated pages on the host. Shopping-list changes are stored in the
PostgreSQL. The server generates pages from database posts on startup;
Compose enables `--reload`, which polls for database and renderer changes every
second. Recipe order follows `reverse` in the served directory’s `cookbook.toml`:
`true` displays oldest first and `false` displays newest first (also the default
when no configuration file exists). Reload mode also picks up ordering changes.
Without `--reload`, restart the server to regenerate pages. An empty
database produces an empty cookbook. Recipe card photos are stored in the
database (`recipe_photos`) and served from `/recipes/photos/<recipe id>`; cards
prefer them over the expiring Instagram image URLs. The old
`/<name>_posts_assets/<id>.jpg` URLs saved inside recipe edits keep working and
are answered from the same table. Legacy post JSON files and cached image files
are never read or modified by the server; import them before switching to
database-backed pages. The server also caches missing card photos in the
background. This covers recipes whose photo could not be downloaded at import
time and manually added recipes with an external image URL. Failed downloads
are retried with increasing delays. Changing a recipe's image URL triggers an
immediate re-download. Existing `.env` settings remain available to the
server. This is a local development setup; the web server serves this directory.

Compose defaults to database `cookbook`, user `cookbook`, password
`cookbook_dev`, and host port `5432`. These credentials are for local
development. The port is bound only to `127.0.0.1`.

To customize these values, copy `.env.example` to `.env` if you do not already
have one. Otherwise, add the PostgreSQL settings to your existing `.env`,
preserving your other credentials. Compose reads `.env` automatically and
passes only the three PostgreSQL initialization variables to the container.
If port `5432` is occupied, set `POSTGRES_PORT` to another port, such as `5433`.

The matching connection URL for a host application is:

```text
postgresql://cookbook:cookbook_dev@127.0.0.1:5432/cookbook
```

Keep `DATABASE_URL` in sync when changing the user, password, port, or database;
URL-encode special characters in credentials. The application uses SQLAlchemy
with the psycopg driver, so host URLs should use the
`postgresql+psycopg://` scheme. The Compose application receives an equivalent
URL that connects to `postgres:5432` inside the Compose network.

Schema changes are version-controlled with Alembic. The app applies pending
migrations before starting; the initial migration only establishes Alembic's
version record and does not create recipe tables or touch the file-backed data.
For a host-run migration, load the environment and run:

```sh
uv run alembic -c pyproject.toml upgrade head
```

After that, import the existing durable per-post JSON store once. The command
is idempotent: it adds missing shortcodes and never overwrites existing rows.
After this one-time import, normal `cookbook` runs use PostgreSQL as the post
source of truth. They store new recipes and their photos in the database and no
longer write JSON or HTML report files; the server renders the pages. The
`output` key in `cookbook.toml` is no longer used and is ignored if present.

Photos cached in an earlier `*_posts_assets/` directory are imported once, keeping
the files:

```sh
uv run cookbook-import-recipe-photos --directory lizapanelim_posts_assets
```

The command adds missing photos and never replaces existing ones.

The schema also includes `ingredients` (one row per ingredient) and
`shopping_list_items` (one row per item, referencing an ingredient, with optional
quantity and checked status). Shopping items are displayed alphabetically;
there is no stored position. A separate revision record protects list updates. The shopping-list API now
reads and writes PostgreSQL. Before starting the updated server, apply migrations
and import your existing list once (load `DATABASE_URL` from your environment):

```sh
uv run alembic -c pyproject.toml upgrade head
uv run cookbook-import-shopping-list --file shopping_list.json
```

The import retains the JSON file and refuses to run once list storage is initialized,
including after an empty import or after the shopping list has been cleared. Normal server operation
never reads or writes that legacy file. An empty database returns an empty list;
browser-only lists should be backed up before switching to the database server.
Database save failures are shown in the UI, with a browser-local backup retained.
Hosted shopping pages preserve the original browser list and save recovery copies
under `cookbook-shopping-list-backup-<timestamp>`. They disable editing if the
initial database read fails. Saves are queued, and a stale tab receives a conflict
instead of overwriting a newer list. Reload after an error before saving again.
The shopping API returns `{ "items": [...], "revision": N }`; PUT requires the
same shape and returns the next revision. Old pages must be refreshed after upgrade.

If legacy titles exist separately, import them explicitly:

```sh
uv run cookbook-import-post-store --store lizapanelim_posts_items --titles lizapanelim_posts_titles.json
```

Titles are applied to new posts and fill blank titles on existing posts; existing
nonblank database titles and recipe overrides remain authoritative. The source
files are retained. Normal imports no longer use legacy file-storage helpers.


Recipe edits, custom recipes, ingredients entered in recipes, preparation links,
and notes now share database storage through `/api/recipe-state`. This migration
retains the existing browser state format in a versioned JSON record, separate
from scraped posts. Apply pending migrations before starting the updated server.
On the first visit, an unused database imports recipe changes from that browser's
`cookbook-recipe-changes-v1` local storage. Open the cookbook first in the browser
containing the edits you want to migrate. Once initialized, the database is the
source of truth, including after custom recipes are deleted. Other browsers'
legacy copies are retained but are not automatically merged.

To import a saved browser copy explicitly before opening the hosted cookbook,
save the JSON value of `cookbook-recipe-changes-v1` (or one of its backup keys)
from the browser's developer tools under Application/Storage → Local Storage
to a UTF-8 file. The file must contain the state object with `overrides`,
`custom`, and optional `order`, without an extra wrapper or surrounding quotes.
Then run:

```sh
uv run cookbook-import-recipe-state --file recipe-state.json
```

The command loads `.env`, validates the entire file before writing, retains
the source file, and refuses to overwrite any initialized recipe state—even
an intentionally empty state. Apply pending migrations first. This also lets
you migrate edits from a `file://` cookbook by exporting its local storage.
Keep exports and backups local; they contain your recipe edits and notes.

Both cookbook and notes pages save to the database. Save feedback appears beside
the edited field or form; success clears after two seconds and errors remain
visible. Opening the cookbook does not save unchanged recipe state. Concurrent edits from a
stale tab are rejected: reload before editing again. Save failures are displayed
on the page; unsaved changes are retained in browser storage under
`cookbook-recipe-changes-v1-backup-<timestamp>`. The original browser copy is
never overwritten by hosted pages. Opening exported pages through `file://`
continues to use browser-only storage. Database snapshots cover the entire
recipe editing state, so concurrent edits to different recipes also conflict.

Import recipe posts separately:

```sh
uv run cookbook-import-post-store --store lizapanelim_posts_items
```

Verify a SQL connection or open an interactive shell:

```sh
docker compose exec postgres sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT current_database(), current_user;"'
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

Inspect logs, stop the environment, or restart it (stop, then rebuild and start;
the database is retained):

```sh
docker compose logs postgres
make down
make restart
```

The database files live in the local `.postgres-data/` folder (git-ignored),
not in a Docker volume, so pruning or resetting Docker storage does not delete
them. They persist when containers are stopped or removed with `make down`; run
`make up` to start again with the same data. To intentionally reset the
development database, stop the services and delete `.postgres-data/`. Include
this folder in your own backups.

Initialization settings apply only to an empty data folder. Changing credentials
in `.env` does not update an existing database's credentials.

The image is pinned to PostgreSQL version 18.6. Its data folder is mounted at
`/var/lib/postgresql`, following the [official image's storage layout](https://hub.docker.com/_/postgres).
Major-version upgrades require a database migration, not just changing the tag.

## Migration verification and backups

Before updating an existing installation, retain a PostgreSQL backup and browser
exports. Keep the original post JSON, title files, and cached images until you
have verified your data. `make up` applies pending migrations automatically.

```sh
make backup
uv run pytest
# Exercise migrations, concurrency, and reconnect persistence in a disposable schema:
docker compose exec -T -e PYTHONPATH=/data/src app python /data/scripts/verify_postgres_migration.py
```

`make backup` writes a timestamped dump (`.private-backups/cookbook-YYYYmmdd-HHMMSS.dump`,
readable only by you, git-ignored) and keeps the newest 30; change that with
`make backup KEEP=10`. Recipe photos are stored in PostgreSQL: on one profile, about
1,740 photos took about 270 MB, so each dump grows by about the same amount. Run
`make backup` before upgrades and before anything destructive,
and copy the folder somewhere off this machine now and then. To restore, load a
dump into a separate database first:

```sh
docker compose exec -T postgres createdb -U cookbook cookbook_restore
docker compose exec -T postgres pg_restore -U cookbook -d cookbook_restore --no-owner < .private-backups/cookbook-<timestamp>.dump
```

The verification script requires permission to create a schema and drops only its
own randomly named test schema. Browser tests require Chromium:
`uv run playwright install chromium`. Test saves never modify the live cookbook.
To inspect a backup without restoring it, run `pg_restore --list` against it.
Restore backups into a separate database first, verify the data, then intentionally
switch `DATABASE_URL`; never restore over the working database as a routine check.

The local web server serves only cookbook pages, the favicon, and cached images.
Credentials, source JSON, and private backups are not served over HTTP.
