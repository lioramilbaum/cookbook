"""Regression coverage for the profile_imports table migration."""

from __future__ import annotations

from alembic.migration import MigrationContext
from alembic.operations import Operations
from migration_helpers import load_migration
from sqlalchemy import create_engine, inspect, text

from cookbook.models import ProfileImport

_MIGRATION = "20261216_01_profile_imports.py"


def _run(engine, *, downgrade: bool = False) -> None:
    migration = load_migration(_MIGRATION)
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        (migration.downgrade if downgrade else migration.upgrade)()


def test_upgrade_creates_an_empty_table_with_the_model_columns() -> None:
    engine = create_engine("sqlite://")

    _run(engine)

    columns = {column["name"]: column["nullable"] for column in inspect(engine).get_columns("profile_imports")}
    expected = {column.name: column.nullable for column in ProfileImport.__table__.columns}
    assert columns == expected
    with engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM profile_imports")).scalar() == 0

    engine.dispose()


def test_downgrade_removes_table() -> None:
    engine = create_engine("sqlite://")

    _run(engine)
    assert "profile_imports" in inspect(engine).get_table_names()

    _run(engine, downgrade=True)
    assert "profile_imports" not in inspect(engine).get_table_names()

    engine.dispose()
