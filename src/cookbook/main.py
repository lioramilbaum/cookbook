"""Import new posts of the configured Instagram profile into the database (command line)."""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

from .config import load_config, parse_args, resolve_from
from .database import create_session_factory
from .import_reasons import REASONS
from .post_import_job import import_new_posts


def main() -> None:
    """Program entrypoint: ``cookbook --config cookbook.toml``."""

    args = parse_args()
    config_path = Path(args.config)
    config = load_config(config_path)
    load_dotenv(resolve_from(config_path.parent.resolve(), config.env_file))

    run = import_new_posts(config_path, create_session_factory())
    if run.stopped:
        print(REASONS[run.stopped])
        raise SystemExit(4)
    print(
        f"Reviewed {run.reviewed} of {run.total} posts; imported {run.imported}; "
        f"skipped {run.skipped}; without a photo {run.photos_missing}."
    )
    print("Post source of truth: PostgreSQL. Run the server to view the cookbook.")


if __name__ == "__main__":
    main()
