"""Regression coverage for the profile_import_states table migration."""

from __future__ import annotations

from alembic.migration import MigrationContext
from alembic.operations import Operations
from migration_helpers import load_migration
from sqlalchemy import create_engine, inspect, text

_MIGRATION = "20261206_01_profile_import_state.py"


def _run(engine, *, downgrade: bool = False) -> None:
    migration = load_migration(_MIGRATION)
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        (migration.downgrade if downgrade else migration.upgrade)()


def test_revision_follows_the_current_head():
    migration = load_migration(_MIGRATION)
    assert migration.revision == "20261206_01"
    assert migration.down_revision == "20261019_01"


def test_upgrade_creates_the_sync_point_table_with_required_columns():
    engine = create_engine("sqlite://")

    _run(engine)

    columns = {column["name"]: column for column in inspect(engine).get_columns("profile_import_states")}
    assert set(columns) == {"username", "synced_through_taken_at", "full_scan_at"}
    assert all(not column["nullable"] for column in columns.values())
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO profile_import_states (username, synced_through_taken_at, full_scan_at) "
            "VALUES ('example', 1700000000, '2026-12-01 00:00:00')"
        ))
    engine.dispose()


def test_downgrade_removes_the_table():
    engine = create_engine("sqlite://")

    _run(engine)
    assert "profile_import_states" in inspect(engine).get_table_names()

    _run(engine, downgrade=True)
    assert "profile_import_states" not in inspect(engine).get_table_names()
    engine.dispose()
