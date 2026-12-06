# Quick start

Requires Docker Compose and Python 3.11+ with `uv`.

```sh
uv sync
make up
```

Open http://localhost:8765/. Compose starts PostgreSQL,
applies schema migrations, and serves database-backed cookbook pages.
`make down` stops the services and retains the database (stored in the local `.postgres-data/` folder). `make restart` runs `make down` then `make up`, rebuilding the image. `make backup` saves a timestamped dump to `.private-backups/`.

## Import existing data

Back up PostgreSQL and export browser-only edits before switching. See the
[README](README.md) for backup and migration details. Configure `DATABASE_URL`
in `.env` for host commands, matching the Compose database settings.

```sh
uv run cookbook-import-post-store --store lizapanelim_posts_items
# Optional separate legacy titles:
uv run cookbook-import-post-store --store lizapanelim_posts_items --titles lizapanelim_posts_titles.json
uv run cookbook-import-recipe-photos --directory lizapanelim_posts_assets
uv run cookbook-import-shopping-list --file shopping_list.json
uv run cookbook-import-recipe-state --file recipe-state.json
```

Post imports preserve existing database edits. Shopping-list and recipe-state
imports refuse initialized storage; do not reset it to force an import. Source
files are retained. Refresh open browser tabs after an application upgrade.

## Fetch new posts

Set up the Instagram API token in `.env` as described in
[INSTAGRAM_API.md](INSTAGRAM_API.md). Then, in the hosted cookbook, click
**ייבוא פוסטים חדשים** beside Add recipe and wait for the page to finish. Posts
already in the cookbook are skipped.

From a terminal, the same import runs with:

```sh
uv run cookbook --config cookbook.toml
```

New recipes and their photos are saved to the database only; no JSON or HTML files
are written. View new posts through the hosted cookbook to use shared database edits;
opening exported HTML through `file://` uses browser-only edits.

## Verify changes

```sh
uv run pytest
git diff --check
docker compose exec -T -e PYTHONPATH=/data/src app python /data/scripts/verify_postgres_migration.py
```

The PostgreSQL check uses synthetic data in a disposable schema.
