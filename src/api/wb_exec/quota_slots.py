"""Shared credential slots and cooldowns for external executors."""
from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterator

from . import quota_state

LEASE_SECONDS = 120
SHORT_WAIT_SECONDS = 60
REVIEW_REQUIRED = float("inf")


@dataclass(frozen=True)
class Credential:
    alias: str
    identity: str
    bucket: str


@dataclass(frozen=True)
class Lease:
    executor: str
    credential: Credential
    model: str
    token: str


def credentials(aliases, groups=None) -> tuple[Credential, ...]:
    """Resolve populated aliases. Identical secrets are one credential."""
    out = []
    seen = set()
    for alias in aliases:
        secret = os.environ.get(alias, "")
        if not secret or secret in seen:
            continue
        seen.add(secret)
        identity = hashlib.sha256(secret.encode()).hexdigest()
        group = (groups or {}).get(alias)
        bucket = f"group:{group}" if group else f"key:{identity}"
        out.append(Credential(alias, identity, bucket))
    return tuple(out)


@lru_cache(maxsize=16)
def _initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS quota_slots (
                executor TEXT NOT NULL, bucket TEXT NOT NULL,
                token TEXT NOT NULL, lease_until REAL NOT NULL,
                last_used REAL NOT NULL, PRIMARY KEY (executor, bucket)
            )""")
        db.execute("""CREATE TABLE IF NOT EXISTS quota_cooldowns (
                executor TEXT NOT NULL, subject TEXT NOT NULL,
                model TEXT NOT NULL, reason TEXT NOT NULL,
                retry_at REAL NOT NULL, failures INTEGER NOT NULL,
                PRIMARY KEY (executor, subject, model)
            )""")


@contextmanager
def _transaction(*, write=True) -> Iterator[sqlite3.Connection]:
    path = quota_state.STATE_PATH.with_suffix(".sqlite3")
    if not path.is_file():
        _initialize.cache_clear()
    _initialize(path)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def _choices(db, executor, available, model, excluded, now):
    slots = {bucket: (lease_until, last_used) for bucket, lease_until, last_used in
             db.execute("SELECT bucket, lease_until, last_used FROM quota_slots WHERE executor=?", (executor,))}
    cooldowns = {(subject, scope): retry_at for subject, scope, retry_at in db.execute(
        "SELECT subject, model, retry_at FROM quota_cooldowns WHERE executor=? AND model IN (?, '')",
        (executor, model))}
    ready = []
    waiting = False
    cooling = False
    for key in available:
        if key.identity in excluded:
            continue
        retry_at = max(cooldowns.get((key.bucket, model), 0),
                       cooldowns.get((key.bucket, ""), 0),
                       cooldowns.get((f"auth:{key.identity}", ""), 0))
        if retry_at == REVIEW_REQUIRED:
            continue
        if retry_at > now:
            if retry_at - now <= SHORT_WAIT_SECONDS:
                waiting = True
            else:
                cooling = True
            continue
        lease_until, last_used = slots.get(key.bucket, (0, 0))
        if lease_until > now:
            waiting = True
        else:
            ready.append((last_used, key))
    ready.sort(key=lambda row: row[0])
    return ready, waiting, cooling


def availability(executor: str, available: tuple[Credential, ...], model: str) -> str:
    if not available:
        return "unavailable"
    with _transaction(write=False) as db:
        ready, waiting, cooling = _choices(db, executor, available, model, (), time.time())
    if ready:
        return "ready"
    if waiting:
        return "waiting"
    return "cooldown" if cooling else "unavailable"


def claim(executor: str, available: tuple[Credential, ...], model: str,
          excluded: set[str]) -> tuple[Lease | None, bool]:
    if not available:
        return None, False
    now = time.time()
    with _transaction() as db:
        ready, waiting, _ = _choices(db, executor, available, model, excluded, now)
        if not ready:
            return None, waiting
        key = ready[0][1]
        token = uuid.uuid4().hex
        db.execute("""INSERT INTO quota_slots VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(executor, bucket) DO UPDATE SET
            token=excluded.token, lease_until=excluded.lease_until, last_used=excluded.last_used""",
                   (executor, key.bucket, token, now + LEASE_SECONDS, now))
        return Lease(executor, key, model, token), False


def report(lease: Lease, reason: str, retry_at: float | None = None, *, account_wide=False) -> None:
    """Record provider evidence; a later eligible real request is the recovery check."""
    key = lease.credential
    subject = f"auth:{key.identity}" if reason == "auth" else key.bucket
    scope = "" if reason == "auth" or account_wide else lease.model
    now = time.time()
    with _transaction() as db:
        if not _owns(db, lease):
            return
        row = db.execute(
            "SELECT failures FROM quota_cooldowns WHERE executor=? AND subject=? AND model=?",
            (lease.executor, subject, scope)).fetchone()
        failures = (row[0] if row else 0) + 1
        base = {"rate_limit": 15, "auth": 300}.get(reason, 300)
        delay = min(3600, base * 2 ** min(failures - 1, 8))
        until = retry_at if retry_at is not None and retry_at > now else now + delay
        if reason == "unexpected_charge":
            until = REVIEW_REQUIRED
        db.execute("""INSERT INTO quota_cooldowns VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(executor, subject, model) DO UPDATE SET
            reason=excluded.reason, retry_at=excluded.retry_at, failures=excluded.failures""",
                   (lease.executor, subject, scope, reason, until, failures))


def confirm(lease: Lease) -> None:
    key = lease.credential
    with _transaction() as db:
        if not _owns(db, lease):
            return
        db.execute("""DELETE FROM quota_cooldowns WHERE executor=? AND
            ((subject=? AND model IN (?, '')) OR (subject=? AND model=''))""",
                   (lease.executor, key.bucket, lease.model, f"auth:{key.identity}"))


def _owns(db: sqlite3.Connection, lease: Lease) -> bool:
    return db.execute("SELECT 1 FROM quota_slots WHERE executor=? AND bucket=? AND token=?",
                      (lease.executor, lease.credential.bucket, lease.token)).fetchone() is not None


def _set_lease(lease: Lease, until: float) -> None:
    with _transaction() as db:
        db.execute("""UPDATE quota_slots SET lease_until=?
            WHERE executor=? AND bucket=? AND token=?""",
                   (until, lease.executor, lease.credential.bucket, lease.token))


async def acquire(executor: str, available: tuple[Credential, ...], model: str,
                  excluded: set[str]) -> tuple[Lease | None, bool]:
    operation = asyncio.create_task(asyncio.to_thread(claim, executor, available, model, excluded))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        lease, _ = await operation
        if lease:
            await asyncio.to_thread(_set_lease, lease, 0)
        raise


@asynccontextmanager
async def hold(lease: Lease):
    async def renew():
        while True:
            await asyncio.sleep(LEASE_SECONDS / 3)
            await asyncio.to_thread(_set_lease, lease, time.time() + LEASE_SECONDS)

    renewal = asyncio.create_task(renew())
    try:
        yield lease
    finally:
        renewal.cancel()
        try:
            await renewal
        except asyncio.CancelledError:
            pass
        finally:
            await asyncio.to_thread(_set_lease, lease, 0)
