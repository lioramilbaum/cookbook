"""Round trip and upsert of the profile import sync point."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cookbook.database import Base
from cookbook.import_state_repository import load_sync_state, save_sync_state


def _factory():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine)


def test_missing_state_loads_as_none():
    engine, factory = _factory()
    assert load_sync_state(factory, "example") is None
    engine.dispose()


def test_round_trip_keeps_the_sync_point_and_scan_time():
    engine, factory = _factory()
    scanned = datetime(2026, 12, 1, 10, 30, 15, 123456, tzinfo=UTC)

    save_sync_state(factory, "example", 1_700_000_000, scanned)

    assert load_sync_state(factory, "example") == (1_700_000_000, scanned)
    engine.dispose()


def test_saving_again_updates_the_same_row():
    engine, factory = _factory()
    first = datetime(2026, 12, 1, tzinfo=UTC)
    second = datetime(2026, 12, 5, tzinfo=UTC)

    save_sync_state(factory, "example", 10, first)
    save_sync_state(factory, "example", 20, second)

    assert load_sync_state(factory, "example") == (20, second)
    save_sync_state(factory, "other", 30, first)
    assert load_sync_state(factory, "example") == (20, second)
    assert load_sync_state(factory, "other") == (30, first)
    engine.dispose()


def test_naive_scan_time_from_sqlite_is_read_back_as_utc():
    engine, factory = _factory()
    # SQLite drops the zone, so the stored value comes back naive and must be read as UTC.
    save_sync_state(factory, "example", 5, datetime(2026, 12, 1, 12, 0))

    synced, full_scan_at = load_sync_state(factory, "example")

    assert synced == 5
    assert full_scan_at == datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert full_scan_at.utcoffset() == timedelta(0)
    engine.dispose()
