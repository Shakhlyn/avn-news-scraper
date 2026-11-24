"""The daily run: discover -> pre-filter -> fetch & extract -> classify -> store -> export."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import Any, TypeVar
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import psycopg

from .adapters import find_adapter
from .classify import Classifier
from .config import Config, Source
from .dedupe import find_cluster
from .discover import Candidate
from .discover.catchall import discover_catchall
from .discover.sources import EndpointCache, ListingMemory, discover_source
from .discover.wplist import WpApiCache
from .export import export_all
from .extract import Extracted, extract
from .blocklog import BlockLog, sync_to_db
from .fetch import Fetcher
from .geo import about_bangladesh, detect_districts
from .idorder import below_floor, id_floors
from .normalize import detect_language
from .storage import PostgresStorage, Storage
from .urls import article_id, host_of, international_section, off_topic_section, same_site, slug_text

log = logging.getLogger(__name__)
T = TypeVar("T")


class RunTooLong(Exception):
    """The run went past max_run_minutes, a last safety net against a hang."""


def outlet_group(source: Source | None) -> str:
    """'regional' for local/district papers, 'national' for the rest (national, online, TV, agency)."""
    return "regional" if source is not None and source.type == "regional" else "national"


class Progress:
    """Logs a progress line every `every` seconds while a run works, national and regional apart.

    A run spends most of its time waiting between paced requests (near 0% CPU), and the block
    log only records failures, so without this a slow run looks the same as a stuck one.
    """

    GROUPS = ("national", "regional")

    def __init__(self, fetcher: Fetcher, every: float, by_id: dict[str, Source] | None = None,
                 most_left: int = 0):
        self.fetcher = fetcher
        self.every = every
        self.by_id = by_id or {}
        self.most_left = most_left  # name this many outlets with the most items left (0: none)
        self.started = time.monotonic()
        self.phase = "starting"
        self.done: Counter[str] = Counter()
        self.total: Counter[str] = Counter()
        self.left: Counter[str] = Counter()  # items left per outlet
        self.saved: int | None = None  # articles saved so far, when the caller counts them
        self.note = ""  # shown after the counts, e.g. how many outlets' sitemaps are read
        self._task: asyncio.Task | None = None

    def group(self, source_id: str | None) -> str:
        return outlet_group(self.by_id.get(source_id or ""))

    def start_phase(self, phase: str, source_ids: list[str | None]) -> None:
        """Begin counting `phase`, one item per entry of source_ids (an outlet or an article's outlet)."""
        self.phase = phase
        self.done = Counter()
        self.total = Counter(self.group(sid) for sid in source_ids)
        self.left = Counter(sid for sid in source_ids if sid)

    def extend(self, source_ids: list[str | None]) -> None:
        """More items for the current phase, found while it runs (the backfill's downloads)."""
        self.total.update(self.group(sid) for sid in source_ids)
        self.left.update(sid for sid in source_ids if sid)

    async def counted(self, coro, source_id: str | None):
        """Await coro and count it as one finished item of the current phase."""
        try:
            return await coro
        finally:
            self.done[self.group(source_id)] += 1
            if source_id:
                self.left[source_id] -= 1

    def _requests(self) -> Counter[str]:
        f = self.fetcher
        out: Counter[str] = Counter()
        for host, n in f.requests_by_host().items():
            out[self.group(f.source_for(host.split(":")[0]))] += n
        return out

    def line(self) -> str:
        elapsed = int(time.monotonic() - self.started)
        f = self.fetcher
        requests = self._requests()
        groups = [f"{g} {self.done[g]}/{self.total[g]} ({requests[g]:,} requests)"
                  for g in self.GROUPS if self.total[g] or requests[g]]
        parts = [f"{self.phase}: " + ", ".join(groups or ["nothing yet"])]
        if self.note:
            parts.append(self.note)
        if self.saved is not None:
            parts.append(f"{self.saved:,} saved")
        if self.most_left and (top := [(sid, n) for sid, n in self.left.most_common(self.most_left) if n > 0]):
            parts.append("most left: " + ", ".join(f"{sid} {n:,}" for sid, n in top))
        if f.requests_failed:
            parts.append(f"{f.requests_failed:,} failed")
        if f.stopped_hosts():
            parts.append(f"{len(f.stopped_hosts())} sites stopped")
        return f"progress: {'; '.join(parts)}; {elapsed // 60}m{elapsed % 60:02d}s"

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.every)
            log.info("%s", self.line())

    async def __aenter__(self) -> Progress:
        if self.every > 0:
            self._task = asyncio.create_task(self._loop())
        return self

    async def __aexit__(self, *exc) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


@dataclass
class RunOptions:
    since_hours: float | None = None
    dry_run: bool = False
    prefilter: bool | None = None  # None = settings.yaml `prefilter`
    only_sources: list[str] | None = None
    catchall: bool | None = None  # None = use settings.yaml
    export: bool = True


@dataclass
class RunResult:
    run_id: str
    stats: dict[str, Any]
    saved: list[dict[str, Any]] = field(default_factory=list)


def _merge(candidates: list[Candidate]) -> dict[str, Candidate]:
    """One candidate per article id, keeping the richest title/summary/date."""
    merged: dict[str, Candidate] = {}
    for c in candidates:
        key = article_id(c.url)
        if key not in merged:
            merged[key] = c
            continue
        m = merged[key]
        if len(c.title) > len(m.title):
            m.title = c.title
        if len(c.summary) > len(m.summary):
            m.summary = c.summary
        m.published_at = m.published_at or c.published_at
        m.prefetched = m.prefetched or c.prefetched
        m.probed_old = m.probed_old or c.probed_old
        if m.source_id.startswith("web:") and not c.source_id.startswith("web:"):
            m.source_id = c.source_id
    return merged


def _probed_old_rows(merged: dict[str, Candidate], fresh: dict[str, Candidate]) -> list[tuple[str, str, str]]:
    """seen_urls rows for links left out as too old whose date the probe read from the article
    itself. A date from a listing, feed or sitemap is not proof enough to skip a link forever."""
    return [(k, c.url, "old") for k, c in merged.items() if c.probed_old and k not in fresh]


async def _id_floors(storage: Storage, sources: list[Source], cutoff: datetime,
                     settings: dict[str, Any]) -> dict[str, int]:
    """{source_id: floor} for `id_order` outlets: the highest id among their articles published
    between lookback_days and margin_days before the window. An outlet with no such article gets
    no floor, so nothing of it is skipped."""
    ids = [src.id for src in sources if src.id_order]
    if not ids or settings.get("enabled", True) is False:
        return {}
    margin = timedelta(days=float(settings.get("margin_days", 2)))
    lookback = timedelta(days=float(settings.get("lookback_days", 14)))
    rows = await storage.article_urls_published(ids, cutoff - lookback, cutoff - margin)
    return await asyncio.to_thread(id_floors, rows)


def _drop_unused_pages(candidates: list[Candidate], selected: list[Candidate]) -> None:
    """Forget the probed pages of links that won't be downloaded (known, off-topic, foreign,
    capped, or a duplicate merged into another). They would otherwise stay in memory, held
    by the discovery results, until the run ends."""
    chosen = {id(c) for c in selected}
    for c in candidates:
        if id(c) not in chosen:
            c.prefetched = None


def _assign_sources(candidates: list[Candidate], sources: list[Source]) -> None:
    """Catch-all results that belong to a configured outlet get that outlet's id."""
    for c in candidates:
        if c.source_id.startswith("web:"):
            owner = next((s for s in sources if same_site(c.url, s.homepage)), None)
            if owner:
                c.source_id = owner.id


# Failures that will not go away by retrying tomorrow (vs. timeouts, 5xx, 429).
_PERMANENT_FAILURES = {"http_401", "http_403", "http_404", "http_410", "http_451", "robots_blocked",
                       "BlockedURL", "UnsupportedEncoding", "ResponseTooLarge", "not_html",
                       "extract_error", "adapter_error"}


def _cap_per_source(candidates: list[Candidate], cap: Any, now: datetime) -> tuple[list[Candidate], dict[str, int]]:
    """Newest first, at most `cap` per outlet. No cap (None or 0) keeps every one.
    Returns the selection and, per outlet, how many were left out."""
    if not cap:
        return candidates, {}
    per_source: Counter[str] = Counter()
    selected: list[Candidate] = []
    left_out: Counter[str] = Counter()
    for c in sorted(candidates, key=lambda c: c.published_at or now, reverse=True):
        if per_source[c.source_id] < int(cap):
            per_source[c.source_id] += 1
            selected.append(c)
        else:
            left_out[c.source_id] += 1
    return selected, dict(left_out)


def _foreign_news(candidates: dict[str, Candidate]) -> list[str]:
    """Keys of world-news links whose headline, summary and URL don't mention Bangladesh."""
    return [k for k, c in candidates.items() if international_section(c.url)
            and not about_bangladesh(f"{c.title} {c.summary} {slug_text(c.url)}")]


def _keyword_hits(classifier: Classifier, candidates: dict[str, Candidate]) -> dict[str, Candidate]:
    return {k: c for k, c in candidates.items() if classifier.prefilter(c.title, c.summary, slug_text(c.url))}


async def _fetch_one(fetcher: Fetcher, c: Candidate) -> tuple[Candidate, str | None, Extracted | None]:
    """Download and extract one article. On failure the reason is in fetcher.failures[c.url]."""
    if c.prefetched is not None:  # downloaded by the listing date probe
        html, ex = c.prefetched
        return c, html, ex
    adapter = find_adapter(c.url)
    if adapter is not None:
        site, api_url = adapter
        resp = await fetcher.get(api_url, "api")
        if resp is None:
            fetcher.failures[c.url] = fetcher.failures.get(api_url, "network_error")
            return c, None, None
        try:
            return c, resp.text, await asyncio.to_thread(site.parse, resp.content)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            log.warning("%s adapter could not parse %s: %r", site.name, api_url, exc)
            fetcher.failures[c.url] = "adapter_error"
            return c, None, None

    resp = await fetcher.get(c.url, "article")
    if resp is None:
        return c, None, None
    if "html" not in resp.headers.get("content-type", "html"):
        fetcher.failures[c.url] = "not_html"
        return c, None, None
    html = resp.text
    try:
        ex = await asyncio.to_thread(extract, html, str(resp.url))
    except Exception as exc:
        log.warning("extraction failed for %s: %r", c.url, exc)
        fetcher.failures[c.url] = "extract_error"
        return c, html, None
    return c, html, ex


@dataclass
class Verdict:
    """What to do with one downloaded (or failed) candidate."""
    outcome: str  # saved | fetch_failed | too_old | too_new | no_match | duplicate
    record: dict[str, Any] | None = None
    html: str | None = None
    seen: list[tuple[str, str, str]] = field(default_factory=list)  # rows for seen_urls
    failed: dict[str, str] | None = None


def by_host_turns(candidates: list[Candidate]) -> list[Candidate]:
    """The same links, one site at a time in turn (a1 b1 c1 a2 b2 a3 ...), so a limited number of
    download workers is spread over many sites instead of waiting in line on one site's delay."""
    queues: dict[str, list[Candidate]] = {}
    for c in candidates:
        queues.setdefault(host_of(c.url), []).append(c)
    lines = [iter(q) for q in queues.values()]
    out: list[Candidate] = []
    while lines:
        still = []
        for it in lines:
            c = next(it, None)
            if c is not None:
                out.append(c)
                still.append(it)
        lines = still
    return out


class HostTurns:
    """Links handed out one site at a time in turn, like by_host_turns, while more are still
    being added: the backfill adds each outlet's links as soon as its sitemaps are read, so its
    downloads start without waiting for the slowest outlet. `take` waits while nothing is ready
    and returns None once close() was called and every link was handed out."""

    def __init__(self, make: Callable[[Candidate], Awaitable[T]]):
        self._make = make
        self._queues: dict[str, deque[Candidate]] = {}
        self._turns: deque[str] = deque()  # hosts with links waiting, in turn order
        self._closed = False
        self._changed = asyncio.Event()

    def add(self, candidates: Iterable[Candidate]) -> None:
        for c in candidates:
            host = host_of(c.url)
            queue = self._queues.setdefault(host, deque())
            if not queue:
                self._turns.append(host)
            queue.append(c)
        self._changed.set()

    def close(self) -> None:
        """No more links will be added."""
        self._closed = True
        self._changed.set()

    async def take(self) -> Awaitable[T] | None:
        while True:
            if self._turns:
                host = self._turns.popleft()
                queue = self._queues[host]
                c = queue.popleft()
                if queue:
                    self._turns.append(host)
                return self._make(c)
            if self._closed:
                return None
            self._changed.clear()
            await self._changed.wait()


async def as_downloaded(fetches: list[Awaitable[T]] | HostTurns, buffer: int = 128,
                        workers: int = 256) -> AsyncIterator[T]:
    """Results of `fetches` in the order they finish, with at most `workers + buffer` of them
    in memory at once.

    `workers` tasks take the fetches in list order (order the list with by_host_turns) and hand
    each result to a bounded queue. A worker whose result doesn't fit waits, so when judging is
    slower than downloading, downloads wait instead of piling up. (One task per fetch, all started
    at once, didn't bound memory: a task that finished while the queue was full held its page
    until there was room. A full run of 42,894 downloads reached 12 GB that way.) A result lives
    only until the caller is done with it.

    `fetches` can also be a HostTurns that is still being filled: the workers wait for more
    links until it is closed.
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=buffer)
    turns = fetches if isinstance(fetches, HostTurns) else None
    todo = iter(()) if turns else iter(fetches)
    del fetches

    async def next_fetch() -> Awaitable[T] | None:
        return await turns.take() if turns else next(todo, None)

    async def worker() -> None:
        while (fetch := await next_fetch()) is not None:
            try:
                item: Any = await fetch
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # the caller re-raises it, as as_completed would
                item = _Failed(exc)
            await queue.put(item)
            del item

    tasks = [asyncio.create_task(worker()) for _ in range(max(1, workers))]
    done = asyncio.gather(*tasks)
    try:
        while True:
            getter = asyncio.ensure_future(queue.get())
            finished, _ = await asyncio.wait({getter, done}, return_when=asyncio.FIRST_COMPLETED)
            if getter not in finished:  # every worker is done; whatever is left is queued
                getter.cancel()
                break
            item = getter.result()
            del getter
            if isinstance(item, _Failed):
                raise item.exc
            yield item
            del item
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, _Failed):
                raise item.exc
            yield item
            del item
        done.result()  # a worker that crashed outside a fetch
    finally:
        for t in tasks:
            t.cancel()
        done.cancel()
        with contextlib.suppress(BaseException):
            await done
        for fetch in todo:  # never started (the caller stopped early): close, no "never awaited"
            close = getattr(fetch, "close", None)
            if close:
                close()


@dataclass
class _Failed:
    exc: BaseException


@dataclass
class Judge:
    """Turns a download into an article record: date window, classification, aliases,
    districts and story cluster. Shared by the daily run and the backfill."""
    classifier: Classifier
    storage: Storage
    tz: ZoneInfo
    run_id: str
    by_id: dict[str, Source]
    recent: list[tuple[str, str, str]]  # (id, cluster, title) to cluster against
    window_from: datetime
    window_to: datetime | None = None  # backfill only: articles from later are skipped
    mark_old: bool = True  # daily run: remember too-old links; a backfill must not
    saved_ids: set[str] = field(default_factory=set)
    scraped_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    async def article(self, c: Candidate, html: str | None, ex: Extracted | None, reason: str) -> Verdict:
        cid = article_id(c.url)
        fetch_ok = ex is not None
        reason = None if fetch_ok else reason
        # Permanently blocked pages (403, robots.txt, ...) are judged on the headline we
        # already have and not retried; temporary failures are retried tomorrow unless
        # the feed gave us a summary to judge by.
        permanent = reason in _PERMANENT_FAILURES
        failed = None if fetch_ok else {"url": c.url, "reason": reason}
        if not fetch_ok and (not c.title or not (permanent or c.summary)):
            return Verdict("fetch_failed", seen=[(cid, c.url, reason)] if permanent else [], failed=failed)
        ex = ex or Extracted(c.title, "", c.summary, "", None, None, None)
        date_only = ex.date_only and ex.published_at is not None
        if date_only and c.published_at:  # the feed's full timestamp beats a bare day
            date_only = False
            published = c.published_at
        else:
            published = ex.published_at or c.published_at
        if date_only:
            # A bare day: the story is in the window when its day (in Dhaka) is not before
            # the window's first day. Midnight would drop yesterday's afternoon stories.
            published = datetime.combine(published.date(), datetime.min.time(), self.tz)
            too_old = published.date() < self.window_from.astimezone(self.tz).date()
        else:
            if published and published > self.scraped_at + timedelta(minutes=15):
                # Some sites label Dhaka wall-clock time as UTC; read it as local time.
                published = published.replace(tzinfo=self.tz)
            too_old = bool(published and published < self.window_from)
        if published:
            published = published.astimezone(timezone.utc)
        if too_old:
            return Verdict("too_old", seen=[(cid, c.url, "old")] if self.mark_old else [], failed=failed)
        if published and self.window_to and published >= self.window_to:
            return Verdict("too_new", failed=failed)

        title = ex.title or c.title
        summary = ex.summary or c.summary
        matches = await asyncio.to_thread(self.classifier.classify, title, ex.body, summary)
        if not matches:
            if fetch_ok or permanent:
                return Verdict("no_match", seen=[(cid, c.url, "no_match" if fetch_ok else f"no_match ({reason})")],
                               failed=failed)
            return Verdict("fetch_failed", failed=failed)  # retried next run with the full text

        seen: list[tuple[str, str, str]] = []
        canonical = ex.canonical_url if ex.canonical_url and same_site(ex.canonical_url, c.url) else c.url
        aid = article_id(canonical)
        if aid != cid:
            seen.append((cid, c.url, f"alias:{aid}"))
            if aid in self.saved_ids or aid in await self.storage.known_ids([aid]):
                return Verdict("duplicate", seen=seen, failed=failed)

        src = self.by_id.get(c.source_id)
        district, mentioned = await asyncio.to_thread(detect_districts, title, ex.body or summary)
        cluster = await asyncio.to_thread(find_cluster, title, self.recent) or aid
        self.recent.append((aid, cluster, title))
        record = {
            "id": aid,
            "url": c.url,
            "canonical_url": canonical,
            "source_id": c.source_id,
            "source_name": src.name if src else host_of(c.url),
            "source_type": src.type if src else "web",
            "language": src.language if src else detect_language(f"{title} {ex.body}"),
            "title": title,
            "summary": summary,
            "body": ex.body,
            "author": ex.author,
            "image": ex.image,
            "published_at": published.isoformat() if published else None,
            "published_date": (published or self.scraped_at).astimezone(self.tz).date().isoformat(),
            "scraped_at": self.scraped_at.isoformat(timespec="seconds"),
            "discovered_via": c.via,
            "district": district or (src.district if src else None),
            "districts_mentioned": mentioned,
            "story_cluster_id": cluster,
            "body_missing": not ex.body,
            "categories": [asdict(m) for m in matches],
            "run_id": self.run_id,
        }
        return Verdict("saved", record=record, html=html, seen=seen, failed=failed)


async def _save(storage: Storage, verdict: Verdict, dry_run: bool, outcome: Counter[str]) -> bool:
    """Store a matched article (not on a dry run). False if the database refused it."""
    if not dry_run:
        try:
            await storage.save_article(verdict.record, verdict.html)
        except psycopg.OperationalError:
            raise  # the database went away: stop, the next run covers these articles
        except psycopg.Error as exc:
            log.error("could not save %s: %r", verdict.record["url"], exc)
            outcome["db_failed"] += 1
            return False
    outcome["saved"] += 1
    if verdict.record["body_missing"]:
        outcome["saved_headline_only"] += 1
    return True


async def run_pipeline(cfg: Config, opts: RunOptions,
                       transport: httpx.AsyncBaseTransport | None = None) -> RunResult:
    """Fails before any web request if the database cannot be used."""
    storage = await PostgresStorage.open(cfg.data_dir)
    limit = float(cfg.settings.get("max_run_minutes") or 0)
    deadline = asyncio.timeout(limit * 60 if limit > 0 else None)
    try:
        async with deadline:
            return await _run(cfg, opts, storage, transport)
    except TimeoutError:
        if not deadline.expired():
            raise
        # Articles saved so far stay. No run record is written.
        raise RunTooLong(f"the scrape ran past max_run_minutes ({limit:g} min) and was stopped") from None
    finally:
        await storage.close()


async def _run(cfg: Config, opts: RunOptions, storage: Storage,
               transport: httpx.AsyncBaseTransport | None) -> RunResult:
    s = cfg.settings
    tz = ZoneInfo(cfg.timezone)
    started = datetime.now(timezone.utc)
    run_id = started.strftime("%Y%m%dT%H%M%SZ")
    # Always the day's window (or --since): older news only through `avn backfill`.
    hours = opts.since_hours or float(s.get("window_hours", 30))
    cutoff = started - timedelta(hours=hours)
    classifier = await asyncio.to_thread(Classifier, cfg.keywords)
    if not opts.dry_run:
        await storage.upsert_sources(cfg.sources)
    stats: dict[str, Any] = {"run_id": run_id, "started_at": started.isoformat(timespec="seconds"),
                             "cutoff": cutoff.isoformat(timespec="seconds"), "dry_run": opts.dry_run}
    if opts.only_sources:  # a partial run must not count as the last full run
        stats["only_sources"] = opts.only_sources

    sources = [src for src in cfg.sources if src.enabled and (not opts.only_sources or src.id in opts.only_sources)]
    # Disabled outlets still name their catch-all results.
    by_id = {src.id: src for src in cfg.sources}
    catchall_cfg = s.get("search_catchall") or {}
    use_catchall = catchall_cfg.get("enabled", False) if opts.catchall is None else opts.catchall
    cache = await asyncio.to_thread(EndpointCache, cfg.data_dir / "cache" / "endpoints.json",
                                    int(s.get("endpoint_cache_days", 7)))
    memory = await asyncio.to_thread(ListingMemory, cfg.data_dir / "cache" / "listing_seen.json")
    wp_settings = s.get("wp_list") or {}
    wp_cache = await asyncio.to_thread(WpApiCache, cfg.data_dir / "cache" / "wp_api.json",
                                       float(wp_settings.get("recheck_days", 30))) \
        if wp_settings.get("enabled", True) else None
    floors = await _id_floors(storage, sources, cutoff, s.get("id_order") or {})
    if floors:
        stats["id_floors"] = floors

    block_log = BlockLog.for_run(cfg.block_log_dir, run_id, "dry-run" if opts.dry_run else "run", cfg.timezone)
    block_log.window = (cutoff, started)
    stats["block_log"] = str(block_log.path)
    async with Fetcher(s.get("http") or {}, transport=transport, sources=cfg.sources,
                       cooldown_path=cfg.host_blocks_path, block_log=block_log) as fetcher, \
            Progress(fetcher, float(s.get("progress_seconds", 60)), by_id) as progress:
        # 1. discover
        progress.start_phase("outlets scanned", [src.id for src in sources])
        results = await asyncio.gather(*(progress.counted(
            discover_source(fetcher, src, cutoff, cache, s.get("sections"), memory, floors.get(src.id),
                            wp_cache, wp_settings), src.id)
            for src in sources))
        await asyncio.to_thread(cache.save)
        if wp_cache is not None:
            await asyncio.to_thread(wp_cache.save)
        stats["sources"] = {r.source_id: {"ok": r.ok, "counts": r.counts, "endpoints": r.endpoints, "error": r.error}
                            for r in results}
        candidates = [c for r in results for c in r.candidates]
        stats["tab_links_skipped"] = sum(r.counts.get("tab_links_skipped", 0) for r in results)
        if use_catchall:
            extra = await discover_catchall(fetcher, cfg.keywords.get("catchall_queries") or [])
            stats["catchall_candidates"] = len(extra)
            _assign_sources(extra, cfg.sources)
            if opts.only_sources:  # keep only results from the requested outlets
                extra = [c for c in extra if c.source_id in opts.only_sources]
            candidates += extra

        # 2. filter: fresh, unseen, keyword pre-filter, per-outlet cap
        merged = _merge(candidates)
        stats["candidates"] = len(merged)
        # Sports, entertainment, business, ... never carry our topics: not downloaded.
        off_topic = [k for k, c in merged.items() if off_topic_section(c.url)]
        for k in off_topic:
            del merged[k]
        stats["off_topic_skipped"] = len(off_topic)
        # World news only when the headline is about Bangladesh (Bangladeshis executed abroad, ...).
        foreign = await asyncio.to_thread(_foreign_news, merged)
        for k in foreign:
            del merged[k]
        stats["foreign_skipped"] = len(foreign)
        fresh = {k: c for k, c in merged.items() if not c.published_at or c.published_at >= cutoff}
        # Links the date probe already downloaded and found old: remembered like a downloaded
        # too-old article, or the next run collects and downloads them once more.
        probed_old = _probed_old_rows(merged, fresh)
        stats["probed_old_remembered"] = len(probed_old)
        known = await storage.known_ids(fresh.keys())
        new = {k: c for k, c in fresh.items() if k not in known}
        # id_order outlets: links numbered below the outlet's floor are old, no download needed.
        # Not written to seen_urls: a wrong floor costs one run, not the article for good.
        id_old = Counter(c.source_id for k, c in new.items() if below_floor(c, floors.get(c.source_id)))
        if id_old:
            new = {k: c for k, c in new.items() if not below_floor(c, floors.get(c.source_id))}
            stats["id_too_old"] = dict(id_old)
        stats["new_candidates"] = len(new)
        prefilter = bool(s.get("prefilter", False)) if opts.prefilter is None else opts.prefilter
        if prefilter:
            new = await asyncio.to_thread(_keyword_hits, classifier, new)
        selected, capped = _cap_per_source(list(new.values()), s.get("max_articles_per_source"), started)
        _drop_unused_pages(candidates, selected)
        stats["selected_for_fetch"] = len(selected)
        if capped:
            stats["capped"] = capped
            log.warning("Per-outlet cap left out %d articles: %s", sum(capped.values()), capped)
        log.info("%d candidates, %d new, %d selected for download", len(merged), stats["new_candidates"], len(selected))

        # 3-4. fetch, extract, classify, store. Each article is judged and saved as soon as it is
        # downloaded and its page then dropped, so memory stays flat however many articles a run
        # has (keeping every page until the end took 20 GB on a 57,000-article run). Downloads run
        # in parallel; judging and saving go one at a time on the single database connection.
        judge = Judge(classifier=classifier, storage=storage, tz=tz, run_id=run_id, by_id=by_id,
                      recent=await storage.recent_titles(days=3), window_from=cutoff)
        saved: list[dict[str, Any]] = []
        seen_rows: list[tuple[str, str, str]] = probed_old
        outcome: Counter[str] = Counter()
        failed: list[dict[str, str]] = []
        by_category: Counter[str] = Counter()

        progress.start_phase("articles downloaded", [c.source_id for c in selected])
        downloads = as_downloaded([progress.counted(_fetch_one(fetcher, c), c.source_id)
                                   for c in by_host_turns(selected)])
        try:
            async for c, html, ex in downloads:
                verdict = await judge.article(c, html, ex, fetcher.failures.get(c.url, "network_error"))
                c.prefetched = None  # a probed page: no longer needed
                del html, ex
                seen_rows += verdict.seen
                if verdict.failed:
                    failed.append(verdict.failed)
                if verdict.record is None:
                    outcome[verdict.outcome] += 1
                elif await _save(storage, verdict, opts.dry_run, outcome):
                    judge.saved_ids.add(verdict.record["id"])
                    saved.append(verdict.record)
                    by_category.update(m["category"] for m in verdict.record["categories"])
                if len(seen_rows) >= 200 and not opts.dry_run:  # kept if the run is stopped
                    await storage.mark_seen(seen_rows)
                    seen_rows = []
        finally:
            await downloads.aclose()
        stats["http"] = dict(fetcher.stats)
        log.info("%s", progress.line().replace("progress:", "download done:"))
        if fetcher.stopped_hosts():
            stats["hosts_stopped"] = fetcher.stopped_hosts()
        # Hosts that refused or failed us, kept in the run record (JSON file and Postgres).
        troubled = {h: t for h, t in block_log.summary().items() if t["blocks"] or t["errors"] or t["stopped"]}
        if troubled:
            stats["blocks"] = troubled

    if not opts.dry_run:
        await storage.mark_seen(seen_rows)
        # Saved only once the articles are stored: the next run's paging stops at these links.
        await asyncio.to_thread(memory.save)
    stats["outcome"] = dict(outcome)
    stats["fetch_failed"] = failed[:100]
    stats["by_category"] = dict(by_category)

    # 5. export + run log
    if not opts.dry_run and opts.export:
        stats["export"] = await export_all(storage, cfg.data_dir / "exports", classifier.labels, cfg.timezone,
                                           day=started.astimezone(tz).date())
    finished = datetime.now(timezone.utc)
    stats["finished_at"] = finished.isoformat(timespec="seconds")
    stats["duration_seconds"] = round((finished - started).total_seconds(), 1)
    # Block logs (this run's file and any earlier one not imported yet) go to Postgres,
    # dry runs included: they are a record of how sites treated us, not scraped data.
    imported = await sync_to_db(storage, cfg.block_log_dir)
    if imported:
        log.info("block logs imported into Postgres: %s", ", ".join(imported))
    if not opts.dry_run:
        await storage.save_run(run_id, stats["started_at"], stats["finished_at"], stats)
        log_name = f"{started.astimezone(tz):%Y-%m-%d_%H%M%S}.json"
        await asyncio.to_thread(_write_run_log, cfg.data_dir / "logs" / "runs" / log_name, stats)
    return RunResult(run_id, stats, saved)


def _write_run_log(path: Path, stats: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")


async def reclassify(cfg: Config) -> Counter[str]:
    """Re-apply keywords.yaml to every stored article (no network)."""
    classifier = Classifier(cfg.keywords)
    storage = await PostgresStorage.open(cfg.data_dir)
    counts: Counter[str] = Counter()
    try:
        async for art in storage.iter_articles():
            matches = classifier.classify(art["title"] or "", art["body"] or "", art["summary"] or "")
            await storage.replace_categories(art["id"], matches)
            counts["articles"] += 1
            counts["unmatched_now" if not matches else "matched"] += 1
            counts.update(f"cat:{m.category}" for m in matches)
    finally:
        await storage.close()
    return counts
