from __future__ import annotations

import logging
import os
import socket
import uuid
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator

from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import DistributedLock

logger = logging.getLogger(__name__)


def make_lock_owner_id() -> str:
    """Return a unique worker/process lease owner identifier."""
    host = socket.gethostname() or "host"
    return f"{host}:{os.getpid()}:{uuid.uuid4().hex[:10]}"


def _pg_lock_id(lock_key: str) -> int:
    # Signed 32-bit integer derived deterministically from lock_key
    raw = zlib.crc32(lock_key.encode("utf-8"))
    if raw >= 2**31:
        return raw - 2**32
    return raw


def _is_postgres(db: Session) -> bool:
    try:
        bind = db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"
    except Exception:
        return False


def acquire_lease(
    db: Session,
    lock_key: str,
    *,
    owner_id: str | None = None,
    lease_seconds: int = 900,
    as_of: datetime | None = None,
) -> str | None:
    """
    Acquire a distributed lease for `lock_key`.
    - On PostgreSQL, pairs `pg_try_advisory_lock` with an atomic lease row in `distributed_locks`.
    - On SQLite / general SQL, uses atomic INSERT / expired-lease conditional UPDATE.
    Returns `owner_id` if acquired, or `None` if another live worker holds a non-expired lease.
    """
    now = as_of or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    expires_at = now + timedelta(seconds=max(1, lease_seconds))
    holder = owner_id or make_lock_owner_id()

    if _is_postgres(db):
        lock_num = _pg_lock_id(lock_key)
        got_advisory = db.execute(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": lock_num},
        ).scalar()
        if not got_advisory:
            return None

    try:
        db.execute(
            insert(DistributedLock).values(
                lock_key=lock_key,
                owner_id=holder,
                acquired_at=now,
                expires_at=expires_at,
            )
        )
        db.commit()
        return holder
    except IntegrityError:
        db.rollback()

    # Existing lease row present: take over ONLY if its lease has expired (crash recovery)
    res = db.execute(
        update(DistributedLock)
        .where(
            DistributedLock.lock_key == lock_key,
            DistributedLock.expires_at <= now,
        )
        .values(
            owner_id=holder,
            acquired_at=now,
            expires_at=expires_at,
        )
    )
    db.commit()
    if getattr(res, "rowcount", 0) == 1:
        logger.warning("Recovered expired distributed lease '%s' for new owner %s", lock_key, holder)
        return holder

    if _is_postgres(db):
        try:
            db.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": _pg_lock_id(lock_key)})
            db.commit()
        except Exception:
            db.rollback()
    return None


def release_lease(db: Session, lock_key: str, owner_id: str) -> bool:
    """Release a distributed lease held by `owner_id`."""
    res = db.execute(
        delete(DistributedLock).where(
            DistributedLock.lock_key == lock_key,
            DistributedLock.owner_id == owner_id,
        )
    )
    db.commit()
    released = getattr(res, "rowcount", 0) > 0

    if _is_postgres(db):
        try:
            db.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": _pg_lock_id(lock_key)})
            db.commit()
        except Exception:
            db.rollback()

    return released


def renew_lease(
    db: Session,
    lock_key: str,
    owner_id: str,
    *,
    lease_seconds: int = 900,
    as_of: datetime | None = None,
) -> bool:
    """Extend `expires_at` for an active lease still owned by `owner_id`."""
    now = as_of or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    res = db.execute(
        update(DistributedLock)
        .where(
            DistributedLock.lock_key == lock_key,
            DistributedLock.owner_id == owner_id,
        )
        .values(expires_at=now + timedelta(seconds=max(1, lease_seconds)))
    )
    db.commit()
    return getattr(res, "rowcount", 0) == 1


def is_lease_active(db: Session, lock_key: str, *, as_of: datetime | None = None) -> bool:
    """Return True if `lock_key` has an unexpired lease row."""
    now = as_of or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    row = db.scalar(
        select(DistributedLock).where(
            DistributedLock.lock_key == lock_key,
            DistributedLock.expires_at > now,
        )
    )
    return row is not None


@contextmanager
def distributed_lease(
    db: Session,
    lock_key: str,
    *,
    owner_id: str | None = None,
    lease_seconds: int = 900,
) -> Iterator[str | None]:
    """Context manager that acquires `lock_key` and releases it on exit if acquired."""
    holder = acquire_lease(db, lock_key, owner_id=owner_id, lease_seconds=lease_seconds)
    try:
        yield holder
    finally:
        if holder is not None:
            try:
                release_lease(db, lock_key, holder)
            except Exception as exc:
                logger.warning("Failed releasing distributed lease '%s': %s", lock_key, exc)

