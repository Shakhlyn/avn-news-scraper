"""Postgres storage. The database holds everything but the raw pages (and the block-log
staging files, deleted once imported: see blocklog.py):

data/raw/YYYY/MM/DD/<source>/<id>.html.gz   (.json.gz for sites read through an API adapter)

The connection comes from DATABASE_URL, set in the environment or in .env.
"""

from __future__ import annotations

import asyncio
import gzip
import os
import re
from collections.abc import AsyncIterator, Iterable
from datetime import date, datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from typing import Any

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ...core.database import fetch_all, fetch_one
from ..classify import Match
from ..config import PROJECT_ROOT, Source
from .base import Storage

_ARTICLE_COLUMNS = (
    "id", "url", "canonical_url", "source_id", "source_name", "source_type", "language",
    "title", "summary", "body", "author", "image", "published_at", "published_date",
    "scraped_at", "discovered_via", "district", "districts_mentioned", "story_cluster_id",
    "body_missing", "raw_path", "run_id",
)


class DatabaseUnavailable(Exception):
    """Postgres cannot be used; the message says what to do."""


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)


def clean(value: Any) -> Any:
    """Postgres text cannot hold NUL characters, and scraped pages sometimes do."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def database_url() -> str:
    load_dotenv(PROJECT_ROOT / ".env")
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise DatabaseUnavailable("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
    return url


# Longest one query may run (waiting on a lock included) before Postgres cancels it, so a
# stuck lock fails the run with an error instead of hanging it. Exports are the slowest
# queries and take seconds.
STATEMENT_TIMEOUT_MS = 10 * 60 * 1000


async def connect(url: str | None = None, attempts: int = 3, delay: float = 2.0) -> psycopg.AsyncConnection:
    url = url or database_url()
    for attempt in range(1, attempts + 1):
        try:
            conn = await psycopg.AsyncConnection.connect(url, autocommit=True, row_factory=dict_row, connect_timeout=5)
            # SET, not the `options` connect argument, which would replace options in DATABASE_URL.
            await conn.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            return conn
        except psycopg.OperationalError as exc:
            if attempt == attempts:
                raise DatabaseUnavailable(
                    f"Cannot reach Postgres after {attempts} tries. "
                    "Start it with ./scrape-now.sh or `docker start avn-postgres`.") from exc
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def migrate(conn: psycopg.AsyncConnection) -> list[str]:
    """Apply the migrations not applied yet, each in one transaction. Returns their names."""
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                       "(filename TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    done = {r["filename"] for r in await fetch_all(conn, "SELECT filename FROM schema_migrations")}
    folder = resources.files("avn_scraper") / "migrations"
    files = sorted((f for f in folder.iterdir() if f.name.endswith(".sql")), key=lambda f: f.name)
    applied = []
    for file in files:
        if file.name in done:
            continue
        async with conn.transaction():
            await conn.execute(file.read_text(encoding="utf-8").encode("utf-8"))
            await conn.execute("INSERT INTO schema_migrations(filename) VALUES (%s)", (file.name,))
        applied.append(file.name)
    return applied


def _or_none(value: Any) -> Any:
    """Empty strings from the log become NULL (timestamps and numbers would reject them)."""
    return None if value == "" else value


class PostgresStorage(Storage):
    def __init__(self, data_dir: Path, conn: psycopg.AsyncConnection):
        self.root = data_dir
        self.conn = conn

    @classmethod
    async def open(cls, data_dir: Path, conn: psycopg.AsyncConnection | None = None) -> PostgresStorage:
        conn = conn or await connect()
        row = await fetch_one(conn, "SELECT to_regclass('articles') IS NOT NULL AS ready")
        if not row["ready"]:
            await conn.close()
            raise DatabaseUnavailable("The tables do not exist yet. Run `avn migrate` first.")
        return cls(data_dir, conn)

    async def close(self) -> None:
        await self.conn.close()

    async def upsert_sources(self, sources: Iterable[Source]) -> None:
        async with self.conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO sources(id, name, language, type, district, homepage) VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, language=excluded.language, "
                "type=excluded.type, district=excluded.district, homepage=excluded.homepage",
                [(s.id, s.name, s.language, s.type, s.district, s.homepage) for s in sources],
            )

    async def known_ids(self, ids: Iterable[str], *, include_old: bool = True) -> set[str]:
        ids = list(ids)
        old = "" if include_old else " AND status <> 'old'"
        rows = await fetch_all(
            self.conn,
            "SELECT id FROM articles WHERE id = ANY(%(ids)s) "
            f"UNION SELECT id FROM seen_urls WHERE id = ANY(%(ids)s){old}",
            {"ids": ids})
        return {r["id"] for r in rows}

    async def titles_published(self, start: datetime, end: datetime) -> list[tuple[str, str, str]]:
        rows = await fetch_all(
            self.conn, "SELECT id, story_cluster_id, title FROM articles WHERE published_at >= %s "
                       "AND published_at < %s", (start, end))
        return [(r["id"], r["story_cluster_id"], r["title"]) for r in rows]

    async def article_urls_published(self, source_ids: Iterable[str], start: datetime,
                                     end: datetime) -> list[tuple[str, str]]:
        rows = await fetch_all(
            self.conn, "SELECT source_id, url FROM articles WHERE source_id = ANY(%s) "
                       "AND published_at >= %s AND published_at < %s", (list(source_ids), start, end))
        return [(r["source_id"], r["url"]) for r in rows]

    async def backfill_progress(self, periods: Iterable[Any] | None = None,
                                exact: bool = False) -> list[dict[str, Any]]:
        if periods is None:
            return await fetch_all(self.conn, "SELECT * FROM backfill_progress ORDER BY month, until, source_id")
        periods = list(periods)
        starts, ends = [p.start for p in periods], [p.end for p in periods]
        match = "(b.month = p.s AND b.until = p.e)" if exact else "(b.month <= p.e AND b.until >= p.s)"
        return await fetch_all(
            self.conn, "SELECT DISTINCT b.* FROM backfill_progress b, unnest(%s::date[], %s::date[]) AS p(s, e) "
                       f"WHERE {match} ORDER BY b.month, b.until, b.source_id", (starts, ends))

    async def save_backfill_progress(self, row: dict[str, Any]) -> None:
        cols = ("source_id", "month", "until", "status", "layout", "candidates", "downloaded", "saved", "stats", "run_id")
        values = [Jsonb(row.get(c)) if c == "stats" else row.get(c) for c in cols]
        updates = ",".join(f"{c}=excluded.{c}" for c in cols[3:])
        await self.conn.execute(
            f"INSERT INTO backfill_progress({','.join(cols)}, updated_at) VALUES ({','.join(['%s'] * len(cols))}, now()) "
            f"ON CONFLICT(source_id, month, until) DO UPDATE SET {updates}, updated_at=now()", values)

    async def mark_seen(self, rows: Iterable[tuple[str, str, str]]) -> None:
        now = datetime.now(timezone.utc)
        async with self.conn.transaction(), self.conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO seen_urls(id, url, status, first_seen) VALUES (%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING",
                [(i, clean(u), clean(s), now) for i, u, s in rows],
            )

    async def recent_titles(self, days: int) -> list[tuple[str, str, str]]:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        rows = await fetch_all(
            self.conn, "SELECT id, story_cluster_id, title FROM articles WHERE scraped_at >= %s", (since,))
        return [(r["id"], r["story_cluster_id"], r["title"]) for r in rows]

    def _write_raw(self, record: dict[str, Any], raw_html: str | None) -> str | None:
        if not raw_html:
            return None
        y, m, d = record["published_date"].split("-")
        ext = "json" if raw_html.lstrip().startswith(("{", "[")) else "html"
        rel = Path("raw") / y / m / d / _safe(record["source_id"]) / f"{record['id']}.{ext}.gz"
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(self.root / rel, "wt", encoding="utf-8") as fh:
            fh.write(raw_html)
        return str(rel)

    async def save_article(self, record: dict[str, Any], raw_html: str | None) -> None:
        row = {c: clean(record.get(c)) for c in _ARTICLE_COLUMNS}
        row["raw_path"] = await asyncio.to_thread(self._write_raw, record, raw_html)
        row["districts_mentioned"] = row["districts_mentioned"] or []
        row["body_missing"] = bool(row["body_missing"])
        cols = ",".join(_ARTICLE_COLUMNS)
        marks = ",".join(f"%({c})s" for c in _ARTICLE_COLUMNS)
        updates = ",".join(f"{c}=excluded.{c}" for c in _ARTICLE_COLUMNS if c != "id")
        async with self.conn.transaction():
            await self.conn.execute(f"INSERT INTO articles({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}", row)
            await self._write_categories(record["id"], record.get("categories", []))

    async def _write_categories(self, article_id: str, categories: list[dict[str, Any]]) -> None:
        await self.conn.execute("DELETE FROM article_categories WHERE article_id = %s", (article_id,))
        async with self.conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO article_categories(article_id, category, score, matched_terms) VALUES (%s,%s,%s,%s)",
                [(article_id, c["category"], c["score"], Jsonb(clean(c["matched_terms"]))) for c in categories],
            )

    async def replace_categories(self, article_id: str, matches: list[Match]) -> None:
        categories = [{"category": m.category, "score": m.score, "matched_terms": m.matched_terms}
                      for m in matches]
        async with self.conn.transaction():
            await self._write_categories(article_id, categories)

    async def iter_articles(self) -> AsyncIterator[dict[str, Any]]:
        for row in await fetch_all(self.conn, "SELECT * FROM articles"):
            yield row

    async def save_run(self, run_id: str, started_at: str, finished_at: str, stats: dict[str, Any]) -> None:
        await self.conn.execute(
            "INSERT INTO runs(run_id, started_at, finished_at, stats) VALUES (%s,%s,%s,%s) "
            "ON CONFLICT(run_id) DO UPDATE SET started_at=excluded.started_at, "
            "finished_at=excluded.finished_at, stats=excluded.stats",
            (run_id, started_at, finished_at, Jsonb(stats)))

    async def last_full_run(self) -> datetime | None:
        """When the last finished run over all outlets started."""
        row = await fetch_one(self.conn, "SELECT max(started_at) AS at FROM runs WHERE finished_at IS NOT NULL "
                                         "AND stats->'only_sources' IS NULL AND stats->'backfill' IS NULL")
        return row["at"]

    async def known_block_logs(self) -> set[str]:
        return {r["run_id"] for r in await fetch_all(self.conn, "SELECT run_id FROM block_log_runs")}

    async def save_block_log(self, parsed: dict[str, Any]) -> None:
        run = parsed["run"]
        async with self.conn.transaction():
            await self.conn.execute(
                "INSERT INTO block_log_runs(run_id, mode, scrape_date, started_at, finished_at, window_from, "
                "window_to, machine, git_commit, file_name, totals, raw) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(run_id) DO NOTHING",
                (run["run_id"], run["mode"], run["scrape_date"], run["started_at"], run["finished_at"],
                 run["window_from"], run["window_to"], run["machine"], run["git_commit"], run["file_name"],
                 Jsonb(run["totals"]), Jsonb(parsed["raw"])))
            async with self.conn.cursor() as cur:
                if parsed["hosts"]:
                    await cur.executemany(
                        "INSERT INTO block_log_hosts(run_id, host, source, client, requests, ok, blocked, errors, "
                        "skipped, blocks, statuses, first_block_seq, stopped) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        [(run["run_id"], h["host"], h["source"], h["client"], h["requests"], h["ok"], h["blocked"],
                          h["errors"], h["skipped"], Jsonb(h["blocks"]), Jsonb(h["statuses"]),
                          h["first_block_seq"], h["stopped"]) for h in parsed["hosts"]])
                if parsed["events"]:
                    cols = list(parsed["events"][0])
                    await cur.executemany(
                        f"INSERT INTO block_log_events({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                        [tuple(_or_none(e[c]) for c in cols) for e in parsed["events"]])

    async def save_block_samples(self, run_id: str, samples: dict[str, str]) -> None:
        async with self.conn.cursor() as cur:
            await cur.executemany(
                "UPDATE block_log_events SET sample_html = %s WHERE run_id = %s AND sample = %s AND sample_html IS NULL",
                [(html, run_id, name) for name, html in samples.items()])

    async def block_log_lines(self, since: date) -> list[dict[str, Any]]:
        rows = await fetch_all(self.conn, "SELECT raw FROM block_log_runs WHERE scrape_date >= %s "
                                          "ORDER BY started_at", (since,))
        return [line for r in rows for line in r["raw"]]

    async def query_all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        async with self.conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params or None)
            return await cur.fetchall()
