"""One run at a time: the service and a manual `avn run` must not overlap, nor two backfills.

Postgres advisory locks, held by a connection of their own for as long as the run lasts.
Postgres releases one when that connection closes, so a run that dies frees it at once.
The key includes the schema, so tests (each in a throwaway schema) never meet a real run.
"""

from __future__ import annotations

import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg

from .storage.postgres import connect, fetch_one

RUN = "run"  # the daily scrape, `avn run`, `avn reclassify`
BACKFILL = "backfill"

# Non-negative, so pg_locks shows it as classid 0, objid <key>.
_KEY = "SELECT (hashtext(current_schema() || ':avn-' || %s)::bigint & 2147483647) AS key"


class RunInProgress(Exception):
    pass


async def _key(conn: psycopg.AsyncConnection, name: str) -> int:
    return (await fetch_one(conn, _KEY, (name,)))["key"]


async def _holder(conn: psycopg.AsyncConnection, key: int) -> str | None:
    row = await fetch_one(
        conn, "SELECT a.application_name AS who FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
              "WHERE l.locktype = 'advisory' AND l.granted AND l.classid = 0 AND l.objid = %s AND l.objsubid = 1",
        (key,))
    return row["who"] if row and row["who"] else None


@asynccontextmanager
async def run_lock(name: str) -> AsyncIterator[None]:
    """Exclusive and non-blocking: raises RunInProgress, naming the holder, if taken."""
    conn = await connect()
    try:
        key = await _key(conn, name)
        if not (await fetch_one(conn, "SELECT pg_try_advisory_lock(%s) AS ok", (key,)))["ok"]:
            raise RunInProgress(await _holder(conn, key) or "another run")
        # Shown to whoever finds the lock taken.
        await conn.execute("SELECT set_config('application_name', %s, false)",
                           (f"avn {name}: pid {os.getpid()} on {socket.gethostname()}"[:63],))
        yield
    finally:
        await conn.close()  # releases the lock


async def is_locked(name: str) -> bool:
    """True while another connection holds the lock (a scrape is running)."""
    conn = await connect()
    try:
        key = await _key(conn, name)
        if (await fetch_one(conn, "SELECT pg_try_advisory_lock(%s) AS ok", (key,)))["ok"]:
            await conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
            return False
        return True
    finally:
        await conn.close()
