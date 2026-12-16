"""Database persistence for the per-profile import state."""

from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from .database import session_scope
from .models import ProfileImport


def is_backfill_complete(factory: sessionmaker[Session], username: str) -> bool:
    with session_scope(factory) as session:
        row = session.get(ProfileImport, username.lower())
        return row.backfill_complete if row else False


def set_backfill_complete(factory: sessionmaker[Session], username: str, complete: bool) -> None:
    with session_scope(factory) as session:
        row = session.get(ProfileImport, username.lower())
        if row:
            row.backfill_complete = complete
        else:
            session.add(ProfileImport(username=username.lower(), backfill_complete=complete))
