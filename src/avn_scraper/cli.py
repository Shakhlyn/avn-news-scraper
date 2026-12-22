"""Command line: `avn run`, `avn backfill`, `avn check-sources`, `avn reclassify`, `avn stats`,
`avn migrate`, `avn import-sqlite`, `avn serve`."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Optional, TypeVar
from zoneinfo import ZoneInfo

import psycopg
import typer
from pydantic import ValidationError
from pydantic_settings import SettingsError
from rich.console import Console
from rich.table import Table

from .scraper.backfill import BackfillOptions, Period, PeriodResult, parse_periods, run_backfill
from .scraper.config import load_config
from .scraper.discover.sources import EndpointCache, ListingMemory, discover_source
from .scraper.blocklog import BlockLog, sync_to_db
from .scraper.fetch import Fetcher
from .scraper.lock import BACKFILL, RUN, RunInProgress, run_lock
from .scraper.pipeline import RunOptions, RunTooLong, reclassify, run_pipeline
from .scraper.importer import import_sqlite
from .scraper.state import StateStore
from .scraper.storage import DatabaseUnavailable, PostgresStorage, connect, migrate as apply_migrations

T = TypeVar("T")

app = typer.Typer(add_completion=False, help="Bangladesh human-rights news scraper.")
console = Console()

ConfigOpt = typer.Option(None, "--config", "-c", help="Config directory (default: ./config)")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "htmldate", "charset_normalizer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("trafilatura").setLevel(logging.ERROR)


async def _storage(cfg) -> PostgresStorage:
    try:
        return await PostgresStorage.open(cfg.data_dir)
    except DatabaseUnavailable as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1)


def _split(value: Optional[str]) -> Optional[list[str]]:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


async def _locked(name: str, work: Callable[[], Awaitable[T]]) -> T:
    """Runs `work` holding the named run lock (RunInProgress if another process has it)."""
    async with run_lock(name):
        return await work()


def _table(rows: list[dict]) -> Table:
    """Query rows as a table, one column per field."""
    table = Table(*(rows[0] if rows else []))
    for row in rows:
        table.add_row(*("" if v is None else str(v) for v in row.values()))
    return table


@app.command()
def run(
    since: Optional[float] = typer.Option(None, help="Look back this many hours (default: settings window_hours)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Do everything except saving; print matches"),
    sources: Optional[str] = typer.Option(None, help="Comma separated source ids to limit the run"),
    prefilter: Optional[bool] = typer.Option(None, "--prefilter/--no-prefilter",
                                             help="Download only links whose headline/summary/URL has a keyword "
                                                  "(default: settings prefilter, off = every article)"),
    catchall: Optional[bool] = typer.Option(None, "--catchall/--no-catchall", help="Override search_catchall.enabled"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    config: Optional[Path] = ConfigOpt,
) -> None:
    """Scrape, classify and store today's relevant news."""
    _setup_logging(verbose)
    cfg = load_config(config)
    opts = RunOptions(since_hours=since, dry_run=dry_run, prefilter=prefilter,
                      only_sources=_split(sources), catchall=catchall)
    try:
        result = asyncio.run(_locked(RUN, lambda: run_pipeline(cfg, opts)))
    except RunInProgress as exc:
        console.print(f"[yellow]A scrape is already running ({exc}); not starting another.[/]")
        raise typer.Exit(1)
    except DatabaseUnavailable as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1)
    except RunTooLong as exc:
        console.print(f"[red]Stopped: {exc}. Articles saved so far are kept; the next run looks back "
                      "to the last finished one.[/]")
        raise typer.Exit(1)
    except psycopg.errors.QueryCanceled as exc:
        console.print(f"[red]A database query ran past its time limit and was stopped ({exc}). "
                      "Check for a stuck lock, then run again.[/]")
        raise typer.Exit(1)
    except psycopg.OperationalError as exc:
        console.print(f"[red]Lost the database during the run ({exc}). Run again once it is back.[/]")
        raise typer.Exit(1)

    st = result.stats
    failed = [sid for sid, info in st.get("sources", {}).items() if not info["ok"]]
    console.print(f"[bold]Run {result.run_id}[/] in {st['duration_seconds']}s - "
                  f"{st.get('candidates', 0)} candidates, {st.get('selected_for_fetch', 0)} downloaded, "
                  f"outcome {st.get('outcome', {})}")
    if "catchall_candidates" in st:
        console.print(f"Catch-all search returned {st['catchall_candidates']} items")
    if st.get("by_category"):
        console.print("By category:", st["by_category"])
    if failed:
        console.print(f"[yellow]Sources with no results ({len(failed)}):[/] {', '.join(failed)}")
    if st.get("fetch_failed"):
        reasons = Counter(f["reason"] for f in st["fetch_failed"])
        console.print(f"Downloads that failed: {dict(reasons)} "
                      "(blocked pages are judged by headline; temporary errors retry next run)")
    for host, why in (st.get("hosts_stopped") or {}).items():
        console.print(f"[red]Not fetched: {host}: {why}[/]")
    if result.saved:
        title = "Would save (dry run)" if dry_run else "Saved to Postgres"
        table = Table("date", "source", "categories", "title", title=title, show_lines=False)
        for r in result.saved:
            table.add_row(r["published_date"], r["source_name"],
                          ", ".join(f"{c['category']}({c['score']})" for c in r["categories"]),
                          r["title"][:90])
        console.print(table)


def _print_period(r: PeriodResult) -> None:
    if r.skipped:
        console.print(f"[dim]{r.period.label}: already done for every outlet (--redo to repeat)[/]")
        return
    statuses = Counter(s["status"] for s in r.sources.values())
    candidates = sum(s.get("candidates", 0) for s in r.sources.values())
    selected = sum(s.get("selected", 0) for s in r.sources.values())
    console.print(f"[bold]{r.period.label}[/] in {r.duration / 60:.1f} min: {candidates} in archives, "
                  f"{selected} downloaded, saved {r.outcome.get('saved', 0)} - outlets {dict(statuses)}")
    if unread := sum(s.get("headline_skipped", 0) for s in r.sources.values()):
        console.print(f"  [dim]{unread} not read: no keyword in the headline "
                      "(--full-articles --redo reads them too)[/]")
    for sid, s in sorted(r.sources.items()):
        if s["status"] in ("failed", "partial"):
            why = s.get("error") or s.get("partial_reason") or "unknown"
            console.print(f"  [yellow]{sid}: {s['status']}[/] ({why})")
    for host, why in r.stopped.items():
        console.print(f"  [red]Not fetched: {host}: {why}[/]")


@app.command()
def backfill(
    months: Optional[list[str]] = typer.Argument(
        None, help="What to scrape: 2025-05 | 2025-05 2025-07 | 2025-01..2025-06 | 2025 (a whole year) | "
                   "2024-08-05 (one day) | 2024-08-01..2024-08-07 (days, at most 31) | "
                   "2024-08-q1 .. q4 (quarter of a month: days 1-7, 8-15, 16-23, 24-end)"),
    sources: Optional[str] = typer.Option(None, help="Comma separated source ids to limit the backfill"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Do everything except saving; print matches"),
    redo: bool = typer.Option(False, "--redo", help="Also redo outlet-periods already done"),
    untitled: Optional[str] = typer.Option(None, help="Entries with no headline: download | skip "
                                                      "(default: settings backfill.untitled)"),
    full_articles: bool = typer.Option(False, "--full-articles",
                                       help="Download every link and judge it on its full text: about 3x slower, "
                                            "misses less (default: only links whose headline has a keyword)"),
    status: bool = typer.Option(False, "--status", help="Show backfill progress and exit"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    config: Optional[Path] = ConfigOpt,
) -> None:
    """Scrape past months or days from the outlets' archive sitemaps. Resumable; waits while the daily scrape runs."""
    _setup_logging(verbose)
    cfg = load_config(config)
    today = datetime.now(ZoneInfo(cfg.timezone)).date()
    try:
        wanted = parse_periods(months, today) if months else None
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)
    if status:
        _backfill_status(cfg, wanted, _split(sources))
        return
    if not wanted:
        console.print("[red]Give months or days, e.g. `avn backfill 2025-05`, `avn backfill 2024-08-05` "
                      "or `avn backfill 2024-08-01..2024-08-07`.[/]")
        raise typer.Exit(2)
    opts = BackfillOptions(periods=wanted, only_sources=_split(sources), dry_run=dry_run, redo=redo,
                           untitled=untitled, full_articles=full_articles)
    span = wanted[0].label if len(wanted) == 1 else f"{wanted[0].label} .. {wanted[-1].label}"
    console.print(f"Backfilling {len(wanted)} period(s): {span}" + (" (dry run)" if dry_run else ""))
    try:
        results = asyncio.run(_locked(BACKFILL, lambda: run_backfill(cfg, opts, on_period=_print_period)))
    except RunInProgress as exc:
        console.print(f"[yellow]A backfill is already running ({exc}).[/]")
        raise typer.Exit(1)
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)
    except DatabaseUnavailable as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1)
    except psycopg.OperationalError as exc:
        console.print(f"[red]Lost the database during the backfill ({exc}). Run the same command again "
                      "once it is back; finished periods are kept.[/]")
        raise typer.Exit(1)
    saved = [rec for r in results for rec in r.saved]
    console.print(f"Done: {len(saved)} articles {'would be saved' if dry_run else 'saved'}. "
                  "Run the same command again to retry outlets that were partial or failed.")
    if dry_run and saved:
        table = Table("date", "source", "categories", "title", title="Would save (dry run)")
        for rec in saved[:200]:
            table.add_row(rec["published_date"], rec["source_name"],
                          ", ".join(f"{c['category']}({c['score']})" for c in rec["categories"]), rec["title"][:90])
        console.print(table)


def _period_label(row) -> str:
    return Period(row["month"], row["until"]).label


def _backfill_status(cfg, periods, only) -> None:
    async def go():
        storage = await _storage(cfg)
        try:
            return await storage.backfill_progress(periods)
        finally:
            await storage.close()

    rows = [r for r in asyncio.run(go()) if not only or r["source_id"] in only]
    if not rows:
        console.print("No backfill progress yet.")
        return
    if only:
        table = Table("period", "source", "status", "layout", "in archive", "downloaded", "saved", "updated")
        for r in rows:
            table.add_row(_period_label(r), r["source_id"], r["status"], r["layout"] or "-",
                          str(r["candidates"]), str(r["downloaded"]), str(r["saved"]), f"{r['updated_at']:%Y-%m-%d %H:%M}")
        console.print(table)
        return
    per: dict[tuple, dict] = {}
    for r in rows:
        p = per.setdefault((r["month"], r["until"]), {"status": Counter(), "saved": 0, "downloaded": 0, "todo": []})
        p["status"][r["status"]] += 1
        p["saved"] += r["saved"] or 0
        p["downloaded"] += r["downloaded"] or 0
        if r["status"] in ("partial", "failed"):
            p["todo"].append(r["source_id"])
    table = Table("period", "done", "no archive", "partial / failed", "downloaded", "saved", "to retry")
    for (first, last), p in sorted(per.items()):
        st = p["status"]
        table.add_row(_period_label({"month": first, "until": last}), str(st["done"]), str(st["no_archive"]), str(st["partial"] + st["failed"]),
                      str(p["downloaded"]), str(p["saved"]), ", ".join(p["todo"][:8]) + (" ..." if len(p["todo"]) > 8 else ""))
    console.print(table)


async def _sync_block_logs(cfg, quiet: bool = False) -> list[str]:
    """Import finished block-log files not yet in Postgres. quiet: skip silently when it is down."""
    try:
        storage = await PostgresStorage.open(cfg.data_dir)
    except DatabaseUnavailable as exc:
        if not quiet:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(1)
        console.print("[yellow]Postgres not reachable; block logs stay in their staging files and are imported next time.[/]")
        return []
    try:
        return await sync_to_db(storage, cfg.block_log_dir)
    finally:
        await storage.close()


@app.command("sync-block-logs")
def sync_block_logs(config: Optional[Path] = ConfigOpt) -> None:
    """Import block-log staging files (data/logs/blocks) left behind when Postgres was down, then
    delete them. Scrapes do this at the end."""
    cfg = load_config(config)
    imported = asyncio.run(_sync_block_logs(cfg))
    console.print(f"Imported {len(imported)} block log(s)" + (f": {', '.join(imported)}" if imported else ""))


@app.command("block-report")
def block_report(
    days: int = typer.Option(30, help="Look at runs from the last N days"),
    host: Optional[str] = typer.Option(None, help="Only this host (e.g. www.kalbela.com)"),
    config: Optional[Path] = ConfigOpt,
) -> None:
    """Summarise the block logs in Postgres: who blocks us, how, and after how many requests."""
    cfg = load_config(config)
    since = (datetime.now(ZoneInfo(cfg.timezone)) - timedelta(days=days)).date()

    async def lines() -> list[dict]:
        await _sync_block_logs(cfg, quiet=True)  # a staging file left behind counts too
        storage = await _storage(cfg)
        try:
            return await storage.block_log_lines(since)
        finally:
            await storage.close()

    events = asyncio.run(lines())
    if host:
        events = [e for e in events if e.get("host") == host or e.get("event") in ("run_start", "run_end")]
    runs = [e for e in events if e["event"] == "run_end"]
    if not runs:
        console.print(f"No block logs in Postgres for the last {days} days.")
        return
    per: dict[str, dict] = {}
    for run in runs:
        for h, t in run["hosts"].items():
            if host and h != host:
                continue
            p = per.setdefault(h, {"source": t["source"], "client": t["client"], "runs": 0, "requests": 0, "ok": 0,
                                   "blocks": Counter(), "errors": 0, "stopped": 0, "first": []})
            p["runs"] += 1
            p["requests"] += t["requests"]
            p["ok"] += t["ok"]
            p["blocks"].update(t["blocks"])
            p["errors"] += t["errors"]
            p["stopped"] += bool(t["stopped"])
            if t["first_block_seq"]:
                p["first"].append(t["first_block_seq"])
    modes = Counter(r["mode"] for r in runs)
    console.print(f"{len(runs)} runs in the last {days} days: {dict(modes)}")
    table = Table("host", "source", "client", "runs", "requests", "blocked", "block %", "errors", "stopped",
                  "1st block at req #", title="Per host (hosts with blocks or errors)")
    troubled = {h: p for h, p in per.items() if p["blocks"] or p["errors"] or p["stopped"]}
    for h, p in sorted(troubled.items(), key=lambda kv: -sum(kv[1]["blocks"].values())):
        blocked = sum(p["blocks"].values())
        first = sorted(p["first"])
        table.add_row(h, p["source"] or "-", p["client"], str(p["runs"]), str(p["requests"]),
                      ", ".join(f"{k} {v}" for k, v in p["blocks"].items()) or "0",
                      f"{100 * blocked / max(p['requests'], 1):.1f}", str(p["errors"]), str(p["stopped"]),
                      f"median {first[len(first) // 2]}, min {first[0]}" if first else "-")
    console.print(table if troubled else "No blocks or errors.")
    fails = [e for e in events if e["event"] == "request"]
    if fails:
        groups = Counter((e["host"], e.get("purpose"), e["outcome"], e.get("block") or e.get("error", "")[:30],
                          str(e.get("status", "-")), (e.get("title") or "")[:30]) for e in fails)
        table = Table("count", "host", "purpose", "outcome", "kind / error", "status", "page title",
                      title="Failed requests by kind")
        for key, n in groups.most_common(25):
            table.add_row(str(n), *key)
        console.print(table)
        tz = ZoneInfo(cfg.timezone)
        hours = Counter(datetime.fromisoformat(e["ts"]).astimezone(tz).hour for e in fails if e["outcome"] == "block")
        if hours:
            console.print("Blocks by hour (" + cfg.timezone + "): "
                          + "  ".join(f"{h:02d}h:{n}" for h, n in sorted(hours.items())))
    stops = [e for e in events if e["event"] == "host_stopped"]
    for e in stops[-10:]:
        console.print(f"[red]{e['ts'][:16]} stopped {e['host']}[/] after {e['requests_so_far']} requests "
                      f"({e['ok_so_far']} ok): {e['reason']}")


@app.command("check-sources")
def check_sources(
    sources: Optional[str] = typer.Option(None, help="Comma separated source ids"),
    refresh: bool = typer.Option(False, help="Ignore cached auto-discovered feeds/sitemaps"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    config: Optional[Path] = ConfigOpt,
) -> None:
    """Show, per outlet, how many recent items each discovery method finds."""
    _setup_logging(verbose)
    cfg = load_config(config)
    only = _split(sources)
    selected = [s for s in cfg.sources if s.enabled and (not only or s.id in only)]
    cutoff = datetime.now(timezone.utc) - timedelta(hours=float(cfg.settings.get("window_hours", 30)))
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    block_log = BlockLog.for_run(cfg.block_log_dir, run_id, "check-sources", cfg.timezone)
    state = StateStore()

    async def go():
        cache = EndpointCache(await state.load(EndpointCache.STATE_NAME),
                              int(cfg.settings.get("endpoint_cache_days", 7)))
        if refresh:
            for s in selected:
                cache.clear(s.id)
        memory = ListingMemory(await state.load(ListingMemory.STATE_NAME))  # read only: never saved here
        async with Fetcher(cfg.settings.get("http") or {}, sources=cfg.sources,
                           state=state, block_log=block_log) as fetcher:
            found = await asyncio.gather(*(discover_source(fetcher, s, cutoff, cache, cfg.settings.get("sections"), memory)
                                           for s in selected))
        await state.save(EndpointCache.STATE_NAME, cache.data)
        return found, fetcher.stopped_hosts(), dict(fetcher.stats)

    results, stopped, http_stats = asyncio.run(go())
    table = Table("source", "listing", "tabs", "section", "rss", "sitemap", "feeds / sitemaps used", "status")
    for r in sorted(results, key=lambda r: (r.ok, r.source_id)):
        eps = r.endpoints or {}
        used = "\n".join((eps.get("feeds") or []) + (eps.get("sitemaps") or [])) or "-"
        status = "[green]ok[/]" if r.ok else f"[red]{r.error or 'nothing found'}[/]"
        tabs = f"{len(eps.get('sections') or [])} / {r.counts.get('section_pages', 0)} pages"
        table.add_row(r.source_id, str(r.counts.get("listing", 0)), tabs, str(r.counts.get("section", 0)),
                      str(r.counts.get("rss", 0)), str(r.counts.get("sitemap", 0)), used, status)
    console.print(table)
    if verbose:
        for r in sorted(results, key=lambda r: r.source_id):
            console.print(f"[bold]{r.source_id}[/] tabs: {' '.join((r.endpoints or {}).get('sections') or []) or '-'}")
    console.print(f"{sum(r.ok for r in results)}/{len(results)} sources returned items")
    blocks = {k: v for k, v in http_stats.items() if k.startswith("block_") or k == "host_blocked"}
    if blocks:
        console.print(f"[yellow]Block answers: {blocks}[/]")
    for host, why in stopped.items():
        console.print(f"[red]Not fetched: {host}: {why}[/]")
    imported = asyncio.run(_sync_block_logs(cfg, quiet=True))
    if imported:
        console.print(f"Block logs imported into Postgres: {', '.join(imported)}")
    else:
        console.print(f"Block log not imported yet; it waits in {block_log.path}")


@app.command("reclassify")
def reclassify_cmd(config: Optional[Path] = ConfigOpt) -> None:
    """Re-apply keywords.yaml to stored articles."""
    cfg = load_config(config)
    try:
        counts = asyncio.run(_locked(RUN, lambda: reclassify(cfg)))
    except RunInProgress as exc:
        console.print(f"[yellow]A scrape is running ({exc}); try again when it finishes.[/]")
        raise typer.Exit(1)
    console.print(dict(counts))


@app.command()
def stats(config: Optional[Path] = ConfigOpt) -> None:
    """Article counts per category and per source."""
    cfg = load_config(config)

    async def go():
        storage = await _storage(cfg)
        try:
            if (await storage.query_all("SELECT COUNT(*) AS n FROM articles"))[0]["n"] == 0:
                console.print("No articles saved yet. Run `avn run` first.")
                return
            console.print(_table(await storage.query_all(
                "SELECT category, COUNT(*) AS articles, MIN(published_date) AS first, MAX(published_date) AS last "
                "FROM v_matches GROUP BY category ORDER BY articles DESC")))
            console.print(_table(await storage.query_all(
                "SELECT source_name, COUNT(DISTINCT article_id) AS articles FROM v_matches "
                "GROUP BY source_name ORDER BY articles DESC LIMIT 30")))
        finally:
            await storage.close()

    asyncio.run(go())


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Address to listen on"),
    port: int = typer.Option(8100, help="Port to listen on"),
    no_schedule: bool = typer.Option(False, "--no-schedule", help="Serve the API without the daily scrape"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the service: news API, review desk API, and the daily scrape."""
    import uvicorn  # only the service needs it

    from .main import create_app

    _setup_logging(verbose)
    try:
        api = create_app(schedule=not no_schedule)
    except ValidationError as exc:
        names = ", ".join(sorted({str(e["loc"][0]).upper() for e in exc.errors()}))
        console.print(f"[red]Missing or invalid in .env: {names}. See .env.example.[/]")
        raise typer.Exit(1)
    except SettingsError as exc:
        console.print(f"[red]{exc}. See .env.example.[/]")
        raise typer.Exit(1)
    uvicorn.run(api, host=host, port=port, log_level="info")


@app.command()
def migrate() -> None:
    """Create or update the database tables."""

    async def go() -> list[str]:
        conn = await connect()
        try:
            return await apply_migrations(conn)
        finally:
            await conn.close()

    try:
        applied = asyncio.run(go())
    except DatabaseUnavailable as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1)
    console.print(f"Applied: {', '.join(applied)}" if applied else "Nothing to apply.")


@app.command("import-sqlite")
def import_sqlite_cmd(
    sqlite: Optional[Path] = typer.Option(None, help="Old database (default: data/db/news.sqlite)"),
    accepted: Optional[Path] = typer.Option(None, help="The site's accepted.json, if any"),
    config: Optional[Path] = ConfigOpt,
) -> None:
    """Once: copy the old SQLite data and accepted stories into Postgres."""
    cfg = load_config(config)
    path = sqlite or cfg.data_dir / "db" / "news.sqlite"
    if not path.exists():
        console.print(f"[red]{path} does not exist.[/]")
        raise typer.Exit(1)

    async def go():
        storage = await _storage(cfg)
        try:
            return await import_sqlite(storage, path, accepted)
        finally:
            await storage.close()

    counts = asyncio.run(go())
    console.print(f"New rows: {counts}")


if __name__ == "__main__":
    app()
