"""Database persistence for the profile import sync point."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session, sessionmaker

from .database import session_scope
from .models import ProfileImportState


def load_sync_state(
    factory: sessionmaker[Session], username: str
) -> tuple[int, datetime] | None:
    """Return ``(synced_through_taken_at, full_scan_at)``, with the scan time in UTC."""
    with session_scope(factory) as session:
        row = session.get(ProfileImportState, username)
        if row is None:
            return None
        full_scan_at = row.full_scan_at
        if full_scan_at.tzinfo is None:
            # SQLite drops the zone; the job always writes UTC.
            full_scan_at = full_scan_at.replace(tzinfo=UTC)
        return row.synced_through_taken_at, full_scan_at


def save_sync_state(
    factory: sessionmaker[Session], username: str, synced_through: int, full_scan_at: datetime
) -> None:
    with session_scope(factory) as session:
        row = session.get(ProfileImportState, username)
        if row is None:
            session.add(ProfileImportState(
                username=username,
                synced_through_taken_at=synced_through,
                full_scan_at=full_scan_at,
            ))
        else:
            row.synced_through_taken_at = synced_through
            row.full_scan_at = full_scan_at
