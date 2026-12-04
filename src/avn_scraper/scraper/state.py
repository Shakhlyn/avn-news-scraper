"""Memory between runs, in the `scraper_state` table: one JSON document per kind.

    endpoints     feeds and sitemaps found per outlet (EndpointCache)
    listing_seen  article ids seen on section pages (ListingMemory)
    wp_api        outlets whose WordPress post list refused us (WpApiCache)
    host_blocks   sites on a block cooldown (fetch.HostCooldowns)

Each call opens a short connection of its own. A cooldown is saved from a download task in
the middle of a run, and on the run's connection it could land inside an article's
transaction. A store that can't reach Postgres reads as empty and skips the write, with a
warning: losing this memory costs extra requests next run, never the run itself.
"""

from __future__ import annotations

import logging
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .storage.postgres import DatabaseUnavailable, connect, fetch_one

log = logging.getLogger(__name__)


class StateStore:
    def __init__(self, url: str | None = None):
        self.url = url  # None: DATABASE_URL, read when used

    async def load(self, name: str) -> dict[str, Any]:
        try:
            conn = await connect(self.url, attempts=1)
            try:
                row = await fetch_one(conn, "SELECT data FROM scraper_state WHERE name = %s", (name,))
            finally:
                await conn.close()
        except (DatabaseUnavailable, psycopg.Error) as exc:
            log.warning("scraper state %r not read, starting empty: %s", name, exc)
            return {}
        data = row["data"] if row else None
        return data if isinstance(data, dict) else {}

    async def save(self, name: str, data: dict[str, Any]) -> None:
        try:
            conn = await connect(self.url, attempts=1)
            try:
                await conn.execute(
                    "INSERT INTO scraper_state(name, data, updated_at) VALUES (%s, %s, now()) "
                    "ON CONFLICT(name) DO UPDATE SET data = excluded.data, updated_at = now()",
                    (name, Jsonb(data)))
            finally:
                await conn.close()
        except (DatabaseUnavailable, psycopg.Error) as exc:
            log.warning("scraper state %r not saved: %s", name, exc)


class MemoryState:
    """A StateStore kept in a dict, for tests: nothing reaches Postgres."""

    def __init__(self, data: dict[str, dict[str, Any]] | None = None):
        self.data = data if data is not None else {}

    async def load(self, name: str) -> dict[str, Any]:
        return dict(self.data.get(name) or {})

    async def save(self, name: str, data: dict[str, Any]) -> None:
        self.data[name] = dict(data)
