"""Backfill of past months from archive sitemaps (avn backfill)."""

import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import pytest

from avn_scraper.scraper.backfill import BackfillOptions, Period, RunGate, parse_months, parse_periods, run_backfill
from avn_scraper.scraper.config import Config, Source
from avn_scraper.scraper.discover import Candidate
from avn_scraper.scraper.discover.archive import headline_text, learn_layout, month_window
from avn_scraper.scraper.lock import RUN, run_lock
from avn_scraper.scraper.storage import PostgresStorage

DHAKA = ZoneInfo("Asia/Dhaka")
SITE = "http://93.184.215.14"  # public IP literal: passes the SSRF guard without DNS
TODAY = date(2026, 11, 19)


# -- months ------------------------------------------------------------------

def test_parse_months_forms():
    assert parse_months(["2025-05"], TODAY) == [date(2025, 5, 1)]
    assert parse_months(["2025-07", "2025-05"], TODAY) == [date(2025, 5, 1), date(2025, 7, 1)]
    assert parse_months(["2025-11..2026-02"], TODAY) == [date(2025, 11, 1), date(2025, 12, 1),
                                                         date(2026, 1, 1), date(2026, 2, 1)]
    assert len(parse_months(["2025"], TODAY)) == 12
    assert parse_months(["2026"], TODAY)[-1] == date(2026, 11, 1)  # a year: only months so far
    assert parse_months(["2025-1,2025-03"], TODAY) == [date(2025, 1, 1), date(2025, 3, 1)]


@pytest.mark.parametrize("spec", ["2026-12", "2025-13", "May", "2025-06..2025-01", "2026-11"])
def test_parse_months_refuses(spec):
    today = date(2026, 11, 1) if spec == "2026-11" else TODAY  # nothing of a month is over on its 1st
    with pytest.raises(ValueError):
        parse_months([spec], today)


def test_month_window_stops_before_today():
    start, end = month_window(date(2025, 5, 1), DHAKA, TODAY)
    assert (start, end) == (datetime(2025, 5, 1, tzinfo=DHAKA), datetime(2025, 6, 1, tzinfo=DHAKA))
    _, end = month_window(date(2026, 11, 1), DHAKA, TODAY)
    assert end == datetime(2026, 11, 19, tzinfo=DHAKA)  # the daily run covers today


# -- layouts -----------------------------------------------------------------

def _children(*locs):
    return [(loc, None) for loc in locs]


def test_layout_daily_with_query_and_percent():
    layout = learn_layout("x", _children(
        "https://a.com/sitemap/sitemap-daily-2026-10-22.xml",
        "https://a.com/sitemap/sitemap-daily-2026-10-21.xml",
        "https://a.com/sitemap/sitemap-static-pages.xml",
        "https://a.com/sitemaps/sitemap-news-2026-11-07.xml?path=0001%2F",
    ))
    assert layout.kind == "daily"
    days = {datetime(2025, 5, 1).strftime(t) for t in layout.daily}
    assert days == {"https://a.com/sitemap/sitemap-daily-2025-05-01.xml",
                    "https://a.com/sitemaps/sitemap-news-2025-05-01.xml?path=0001%2F"}


def test_layout_monthly_yearly_and_wordpress():
    monthly = learn_layout("x", _children("https://a.com/2026-10-01.xml", "https://a.com/2026-11-01.xml",
                                          "https://a.com/page.xml"))
    assert monthly.kind == "monthly"
    assert datetime(2025, 5, 1).strftime(next(iter(monthly.monthly))) == "https://a.com/2025-05-01.xml"
    dated_dirs = learn_layout("x", _children("https://a.com/daily-sitemap/2026-11-19/sitemap.xml",
                                             "https://a.com/daily-sitemap/2026-11-18/sitemap.xml"))
    assert dated_dirs.kind == "daily"
    yearly = learn_layout("x", _children("https://a.com/sitemaps/2026/sitemap-2026-1.xml",
                                         "https://a.com/sitemaps/2025/sitemap-2025-2.xml"))
    assert yearly.yearly == {"https://a.com/sitemaps/{year}/sitemap-{year}-1.xml",
                             "https://a.com/sitemaps/{year}/sitemap-{year}-2.xml"}
    wordpress = learn_layout("x", _children("https://a.com/post-sitemap.xml", "https://a.com/post-sitemap2.xml",
                                            "https://a.com/post_tag-sitemap3.xml", "https://a.com/author-sitemap.xml"))
    assert wordpress.kind == "lastmod"
    assert [loc for loc, _ in wordpress.undated] == ["https://a.com/post-sitemap.xml", "https://a.com/post-sitemap2.xml"]
    assert learn_layout("x", []).kind == "none"


def test_headline_text():
    def has(url, title=""):
        return headline_text(Candidate(url=url, source_id="x", title=title))
    assert has("https://a.com/business/news/3-banks-get-emergency-funds-3789026")
    assert has("https://a.com/capital/article/293350/" + quote("ঢাকায়-পুলিশ-সদস্য-হত্যা"))
    assert not has("https://www.prothomalo.com/bangladesh/uyrdgbm7hw")
    assert not has("https://www.atnnewstv.com/details/15981")
    assert has("https://www.atnnewstv.com/details/15981", title="সীমান্তে যুবক নিহত")



# -- end to end --------------------------------------------------------------

def _article(title: str, body: str, published: str) -> str:
    return (f'<html><head><meta property="article:published_time" content="{published}"></head><body><article>'
            f"<h1>{title}</h1><p>{body}</p><p>{body}</p></article></body></html>")


BORDER = "সীমান্তে বিএসএফের গুলিতে যুবক নিহত"
BORDER_BODY = "লালমনিরহাটের পাটগ্রাম সীমান্তে বিএসএফের গুলিতে এক বাংলাদেশি যুবক নিহত হয়েছেন বলে জানিয়েছে বিজিবি।"
CUSTODY = "আটকের পর পায়ে গুলি, পুলিশ হেফাজতে মৃত্যু"
CUSTODY_BODY = "পুলিশ হেফাজতে নির্যাতনে এক যুবকের মৃত্যুর অভিযোগ করেছে পরিবার। ক্রসফায়ারে নিহতের ঘটনাও তদন্তের দাবি।"
SLUG = quote("সীমান্তে-বিএসএফের-গুলিতে-যুবক-নিহত")
# A plain headline with no keyword: only the body says what happened (The Daily Star's
# "Shot, maimed and left to suffer", 2026-12-08, lost by the headline pre-filter).
PLAIN = "Shot, maimed and left to suffer"
PLAIN_BODY = ("Five or six policemen beat him with pipes and sticks for over two hours in police custody, "
              "breaking both his knees. He was then shot in the leg, a kneecapping, his family alleged.")
PLAIN_PATH = "/national/article/104/shot-maimed-and-left-to-suffer"


class _Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


def _urlset(*locs: str) -> str:
    urls = "".join(f"<url><loc>{SITE}{loc}</loc><lastmod>2025-05-03T10:00:00+06:00</lastmod></url>" for loc in locs)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'


def make_archive_site(requests: Counter):
    """The index lists only recent daily files; May 2025 is reached through the pattern."""
    pages = {
        "/robots.txt": ("text/plain", f"User-agent: *\nAllow: /\nSitemap: {SITE}/sitemap.xml\n"),
        "/sitemap.xml": ("application/xml",
                         '<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                         f"<sitemap><loc>{SITE}/sitemap/sitemap-daily-2026-11-18.xml</loc></sitemap>"
                         f"<sitemap><loc>{SITE}/sitemap/sitemap-daily-2026-11-17.xml</loc></sitemap>"
                         f"<sitemap><loc>{SITE}/sitemap/sitemap-static-pages.xml</loc></sitemap>"
                         "</sitemapindex>"),
        # headline slug with keywords | id only (no headline) | off-topic section | video |
        # plain headline slug without keywords
        "/sitemap/sitemap-daily-2025-05-03.xml": ("application/xml", _urlset(
            f"/national/article/101/{SLUG}", "/bangladesh/k3j9x2", "/sports/article/103/cricket-team-wins-series",
            "/video/hlvbbf8n0b", PLAIN_PATH)),
        PLAIN_PATH: ("text/html", _article(PLAIN, PLAIN_BODY, "2025-05-03T14:00:00+06:00")),
        f"/national/article/101/{SLUG}": ("text/html", _article(BORDER, BORDER_BODY, "2025-05-03T10:00:00+06:00")),
        "/bangladesh/k3j9x2": ("text/html", _article(CUSTODY, CUSTODY_BODY, "2025-05-03T12:00:00+06:00")),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0]
        requests[path] += 1
        if path in pages:
            kind, text = pages[path]
            return httpx.Response(200, stream=_Stream(text.encode()), headers={"Content-Type": f"{kind}; charset=utf-8"})
        return httpx.Response(404, stream=_Stream(b"no"))
    return httpx.MockTransport(handler)


def make_config(tmp_path, keywords, untitled="download") -> Config:
    settings = {
        "timezone": "Asia/Dhaka", "data_dir": str(tmp_path),
        "http": {"per_host_delay": 0, "per_host_jitter": 0, "retries": 0, "respect_robots": True},
        "backfill": {"per_host_delay": 0, "untitled": untitled},
    }
    source = Source(id="fake", name="Fake Daily", language="bn", type="national", homepage=SITE + "/")
    return Config(settings=settings, sources=[source], keywords=keywords, config_dir=tmp_path)


@pytest.mark.anyio
async def test_backfill_month_end_to_end(tmp_path, cfg, database):
    config = make_config(tmp_path, cfg.keywords)
    requests: Counter = Counter()
    gate = RunGate()
    opts = BackfillOptions(periods=[Period(date(2025, 5, 1), date(2025, 5, 31))])

    # A daily run once skipped the custody article as too old; the backfill must still take it.
    storage = await PostgresStorage.open(tmp_path)
    from avn_scraper.scraper.urls import article_id
    await storage.mark_seen([(article_id(f"{SITE}/bangladesh/k3j9x2"), f"{SITE}/bangladesh/k3j9x2", "old")])
    await storage.close()

    [result] = await run_backfill(config, opts, transport=make_archive_site(requests), gate=gate)
    assert {r["title"] for r in result.saved} == {BORDER, CUSTODY}
    assert {r["published_date"] for r in result.saved} == {"2025-05-03"}
    assert requests[PLAIN_PATH] == 0  # no keyword in its headline
    assert requests["/sports/article/103/cricket-team-wins-series"] == 0  # off-topic section
    assert requests["/video/hlvbbf8n0b"] == 0  # untitled, but a video: nothing to read
    assert sum(requests[f"/sitemap/sitemap-daily-2025-05-{d:02d}.xml"] for d in range(1, 32)) == 31
    src = result.sources["fake"]
    assert (src["status"], src["layout"], src["candidates"], src["untitled"], src["saved"]) == \
        ("done", "daily", 5, 2, 2)
    assert src["headline_skipped"] == 1

    storage = await PostgresStorage.open(tmp_path)
    try:
        [row] = await storage.backfill_progress([Period(date(2025, 5, 1), date(2025, 5, 31))])
        assert (row["status"], row["saved"]) == ("done", 2)
        assert await storage.last_full_run() is None  # a backfill is not the daily run
        runs = await storage.query_all("SELECT stats->'backfill'->>'month' AS month FROM runs")
        assert [r["month"] for r in runs] == ["2025-05"]
    finally:
        await storage.close()

    # Run again: the month is done, nothing is requested.
    requests.clear()
    [again] = await run_backfill(config, opts, transport=make_archive_site(requests), gate=gate)
    assert again.skipped and not requests


@pytest.mark.anyio
async def test_backfill_untitled_skip_and_dry_run(tmp_path, cfg, database, caplog):
    config = make_config(tmp_path, cfg.keywords, untitled="skip")
    requests: Counter = Counter()
    opts = BackfillOptions(periods=[Period(date(2025, 5, 1), date(2025, 5, 31))], dry_run=True)
    with caplog.at_level(logging.INFO, logger="avn_scraper.scraper.backfill"):
        [result] = await run_backfill(config, opts, transport=make_archive_site(requests),
                                      gate=RunGate())
    assert [r["title"] for r in result.saved] == [BORDER]
    # The terminal gets the daily run's progress line, with what is saved and left.
    [done] = [r.message for r in caplog.records if r.message.startswith("download done:")]
    assert done.startswith("download done: 2025-05 articles downloaded: national 1/1 (")
    assert "; 1 saved; " in done and "most left" not in done
    assert requests["/bangladesh/k3j9x2"] == 0
    storage = await PostgresStorage.open(tmp_path)
    try:
        assert await storage.backfill_progress() == []  # a dry run records nothing
        assert (await storage.query_all("SELECT count(*) AS n FROM articles"))[0]["n"] == 0
    finally:
        await storage.close()


@pytest.mark.anyio
async def test_full_articles_downloads_every_link_and_keeps_only_matches(tmp_path, cfg, database):
    """With --full-articles a plain headline is downloaded and kept on its body text; an
    article with no keyword anywhere is downloaded but not saved."""
    config = make_config(tmp_path, cfg.keywords)
    requests: Counter = Counter()
    site = make_archive_site(requests)
    dull = "/national/article/105/new-library-opens-in-town"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sitemap/sitemap-daily-2025-05-04.xml":
            return httpx.Response(200, headers={"Content-Type": "application/xml; charset=utf-8"},
                                  stream=_Stream(_urlset(dull).encode()))
        if request.url.path == dull:
            requests[dull] += 1
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, stream=_Stream(_article(
                "New library opens in town", "The library has two reading rooms and opens every morning. " * 5,
                "2025-05-04T10:00:00+06:00").encode()))
        return site.handler(request)

    opts = BackfillOptions(periods=[Period(date(2025, 5, 1), date(2025, 5, 31))], dry_run=True, full_articles=True)
    [result] = await run_backfill(config, opts, transport=httpx.MockTransport(handler), gate=RunGate())
    assert {r["title"] for r in result.saved} == {BORDER, CUSTODY, PLAIN}
    assert (requests[PLAIN_PATH], requests[dull]) == (1, 1)
    assert requests["/sports/article/103/cricket-team-wins-series"] == 0  # off-topic section
    assert "headline_skipped" not in result.sources["fake"]


@pytest.mark.anyio
async def test_full_articles_redo_downloads_only_what_the_headline_filter_left_out(tmp_path, cfg, database):
    config = make_config(tmp_path, cfg.keywords)
    periods = [Period(date(2025, 5, 1), date(2025, 5, 31))]
    await run_backfill(config, BackfillOptions(periods=periods), transport=make_archive_site(Counter()),
                       gate=RunGate())
    requests: Counter = Counter()
    [again] = await run_backfill(config, BackfillOptions(periods=periods, redo=True, full_articles=True),
                                 transport=make_archive_site(requests), gate=RunGate())
    assert [r["title"] for r in again.saved] == [PLAIN]
    assert requests[f"/national/article/101/{SLUG}"] == requests["/bangladesh/k3j9x2"] == 0


@pytest.mark.anyio
async def test_a_slow_outlet_does_not_hold_back_another_outlets_downloads(tmp_path, cfg, database, caplog):
    """ticket-034: azadi's 154 sitemap files held every download for 31 minutes. Now an outlet's
    downloads start as soon as its own sitemaps are read."""
    import asyncio
    import time
    fast_site = make_archive_site(Counter())
    events: list[tuple[float, str]] = []
    slow_done = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "93.184.215.15":
            events.append((time.monotonic(), f"slow {request.url.path} asked"))
            if request.url.path == "/robots.txt":
                await asyncio.sleep(1.0)  # a site that takes long to answer its sitemaps
                slow_done.set()
            events.append((time.monotonic(), f"slow {request.url.path} answered"))
            return httpx.Response(404, stream=_Stream(b"no"))
        events.append((time.monotonic(), f"fast {request.url.raw_path.decode()}"))
        return await fast_site.handle_async_request(request)

    config = make_config(tmp_path, cfg.keywords)
    config.sources.append(Source(id="slow", name="Slow Daily", language="bn", type="regional",
                                 homepage="http://93.184.215.15/"))  # another public IP literal
    opts = BackfillOptions(periods=[Period(date(2025, 5, 1), date(2025, 5, 31))])
    with caplog.at_level(logging.INFO, logger="avn_scraper.scraper.backfill"):
        [result] = await run_backfill(config, opts, transport=httpx.MockTransport(handler),
                                      gate=RunGate())

    assert {r["title"] for r in result.saved} == {BORDER, CUSTODY}
    article_at = min(t for t, e in events if e == f"fast /national/article/101/{SLUG}")
    slow_answered = max(t for t, e in events if e == "slow /robots.txt answered")
    assert article_at < slow_answered  # downloaded while the slow outlet was still reading
    assert result.sources["slow"]["status"] == "failed"  # no sitemap: retried next time
    assert result.sources["fake"]["status"] == "done"
    assert any("backfill 2025-05: 5 candidates, 0 known, 2 to download" in r.message for r in caplog.records)


@pytest.mark.anyio
async def test_an_outlet_whose_sitemap_index_raises_is_failed_not_a_crash(tmp_path, cfg, database, monkeypatch):
    """An exception while reading one outlet's sitemap index left its info unset, and the
    backfill then crashed with a KeyError for every outlet."""
    from avn_scraper.scraper import backfill as bf
    real = bf.discover_layout

    async def flaky(fetcher, source):
        if source.id == "broken":
            raise RuntimeError("index parser blew up")
        return await real(fetcher, source)

    monkeypatch.setattr(bf, "discover_layout", flaky)
    config = make_config(tmp_path, cfg.keywords)
    config.sources.append(Source(id="broken", name="Broken Daily", language="bn", type="regional",
                                 homepage="http://93.184.215.16/"))
    opts = BackfillOptions(periods=[Period(date(2025, 5, 1), date(2025, 5, 31))])
    [result] = await run_backfill(config, opts, transport=make_archive_site(Counter()),
                                  gate=RunGate())

    assert {r["title"] for r in result.saved} == {BORDER, CUSTODY}
    broken = result.sources["broken"]
    assert (broken["status"], broken["layout"]) == ("failed", "none")
    assert "index parser blew up" in broken["error"]
    assert result.sources["fake"]["status"] == "done"
    storage = await PostgresStorage.open(tmp_path)
    try:  # retried next time: failed, not done
        rows = {r["source_id"]: r["status"] for r in await storage.backfill_progress()}
        assert rows == {"fake": "done", "broken": "failed"}
    finally:
        await storage.close()


@pytest.mark.anyio
async def test_a_partial_outlet_says_why(tmp_path, cfg, database):
    """kalbela was stopped by blocks on a 2025-01-20 dry run but reported "period not over":
    the reason was guessed from download failures, and it had none."""
    site = make_archive_site(Counter())

    async def handler(request: httpx.Request) -> httpx.Response:
        if "sitemap" not in request.url.path and request.url.path != "/robots.txt":
            return httpx.Response(403, stream=_Stream(b"forbidden"))  # every article refused
        return await site.handle_async_request(request)

    config = make_config(tmp_path, cfg.keywords)
    opts = BackfillOptions(periods=[Period(date(2025, 5, 1), date(2025, 5, 31))])
    [result] = await run_backfill(config, opts, transport=httpx.MockTransport(handler),
                                  gate=RunGate())
    fake = result.sources["fake"]
    assert (fake["status"], fake["partial_reason"]) == ("partial", "site stopped: blocks, cooldown or not answering")


@pytest.mark.anyio
async def test_gate_waits_for_the_daily_run(database):
    import asyncio
    gate = RunGate(poll_seconds=0.05)
    async with run_lock(RUN):
        waiter = asyncio.create_task(gate.wait())
        await asyncio.sleep(0.2)
        assert not waiter.done()  # paused while the scrape holds the lock
    await asyncio.wait_for(waiter, 1)


def test_backfill_cli_status_and_bad_month(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from avn_scraper.cli import app
    result = CliRunner().invoke(app, ["backfill", "2099-01"])
    assert result.exit_code == 2 and "future" in result.output
    result = CliRunner().invoke(app, ["backfill"])
    assert result.exit_code == 2


def test_utc_window_is_dhaka_month():
    start, _ = month_window(date(2025, 5, 1), DHAKA, TODAY)
    assert start.astimezone(timezone.utc) == datetime(2025, 4, 30, 18, tzinfo=timezone.utc)


class _FakeFetcher:
    def __init__(self, files: dict[str, str]):
        self.files = files
        self.asked: list[str] = []

    async def get(self, url, purpose="page"):
        self.asked.append(url)
        if url not in self.files:
            return None
        return type("R", (), {"content": self.files[url].encode()})()


def _wp_urlset(*items: tuple[str, str]) -> str:
    urls = "".join(f"<url><loc>https://a.com/{slug}/</loc><lastmod>{when}</lastmod></url>" for slug, when in items)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'


@pytest.mark.anyio
async def test_wordpress_sitemaps_read_newest_first_and_stop():
    from avn_scraper.scraper.discover.archive import ArchiveReader
    files = {
        "https://a.com/post-sitemap3.xml": _wp_urlset(("may-news", "2025-05-10T10:00:00+06:00"),
                                                      ("june-news", "2025-06-20T10:00:00+06:00")),
        "https://a.com/post-sitemap2.xml": _wp_urlset(("april-news", "2025-04-10T10:00:00+06:00")),
        "https://a.com/post-sitemap.xml": _wp_urlset(("old-news", "2020-01-01T10:00:00+06:00")),
    }
    layout = learn_layout("x", _children("https://a.com/post-sitemap.xml", "https://a.com/post-sitemap2.xml",
                                         "https://a.com/post-sitemap3.xml"))
    fetcher = _FakeFetcher(files)
    start, end = month_window(date(2025, 5, 1), DHAKA, TODAY)
    source = Source(id="x", name="X", language="bn", type="national", homepage="https://a.com/")
    result = await ArchiveReader(fetcher).month(source, layout, start, end)
    # June is kept as a maybe (lastmod is an edit time); the article's own date decides later.
    assert sorted(c.url for c in result.candidates) == ["https://a.com/june-news/", "https://a.com/may-news/"]
    assert "https://a.com/post-sitemap.xml" not in fetcher.asked  # stopped at the April file
    assert not result.undated


@pytest.mark.anyio
async def test_undated_sitemaps_are_skipped_after_one_file():
    """A local site whose sitemap entries have no lastmod: no month can be picked, so the
    series is not read further and the outlet is marked no_archive."""
    from avn_scraper.scraper.discover.archive import ArchiveReader

    def plain(*slugs):
        urls = "".join(f"<url><loc>https://a.com/{s}/</loc></url>" for s in slugs)
        return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'

    files = {f"https://a.com/post-sitemap{n}.xml": plain(f"story-{n}") for n in ("", "2", "3")}
    layout = learn_layout("x", _children(*files))
    fetcher = _FakeFetcher(files)
    start, end = month_window(date(2025, 5, 1), DHAKA, TODAY)
    source = Source(id="x", name="X", language="bn", type="regional", homepage="https://a.com/")
    result = await ArchiveReader(fetcher).month(source, layout, start, end)
    assert result.undated and result.candidates == []
    assert len(fetcher.asked) == 1  # the binary search's first probe finds it undated


def _long_wp_series(n: int, first: date, days_per_file: int) -> dict[str, str]:
    """n WordPress files numbered oldest first, each holding `days_per_file` days of posts."""
    files = {}
    for k in range(1, n + 1):
        days = [first + timedelta(days=(k - 1) * days_per_file + i) for i in range(days_per_file)]
        name = "post-sitemap.xml" if k == 1 else f"post-sitemap{k}.xml"
        files[f"https://a.com/{name}"] = _wp_urlset(*((f"post-{d}", f"{d}T10:00:00+06:00") for d in days))
    return files


def _walk_newest_first(files: dict[str, str], start: datetime, too_new: datetime) -> set[str]:
    """What reading every file newest first keeps: entries in [start, too_new)."""
    import re as _re
    kept = set()
    for text in files.values():
        for slug, when in _re.findall(r"<loc>https://a.com/([^<]+)</loc><lastmod>([^<]+)</lastmod>", text):
            if start <= datetime.fromisoformat(when) < too_new:
                kept.add(f"https://a.com/{slug}")
    return kept


@pytest.mark.anyio
async def test_wordpress_series_found_by_binary_search():
    """azadi had 154 files: a 2024 month read all files newer than it, ~10 s each. The binary
    search reads about log2(n) files plus the ones holding the month, with the same links."""
    from avn_scraper.scraper.discover.archive import ArchiveReader
    files = _long_wp_series(100, date(2023, 1, 1), 10)  # 2023-01-01 .. 2025-09-27
    layout = learn_layout("x", _children(*files))
    fetcher = _FakeFetcher(files)
    start, end = month_window(date(2024, 6, 1), DHAKA, TODAY)
    source = Source(id="x", name="X", language="bn", type="regional", homepage="https://a.com/")
    result = await ArchiveReader(fetcher).month(source, layout, start, end)

    assert {c.url for c in result.candidates} == _walk_newest_first(files, start, end + timedelta(days=30))
    assert len(fetcher.asked) <= 15  # the walk read 49 (files 100 .. 52)
    assert result.files == len(set(fetcher.asked))
    assert not result.undated


@pytest.mark.anyio
async def test_wordpress_binary_search_falls_back_when_a_probe_fails():
    from avn_scraper.scraper.discover.archive import ArchiveReader
    files = _long_wp_series(20, date(2024, 1, 1), 10)
    layout = learn_layout("x", _children(*files))
    del files["https://a.com/post-sitemap10.xml"]  # the first probe: 404
    fetcher = _FakeFetcher(files)
    start, end = month_window(date(2024, 3, 1), DHAKA, TODAY)
    source = Source(id="x", name="X", language="bn", type="regional", homepage="https://a.com/")
    result = await ArchiveReader(fetcher).month(source, layout, start, end)

    assert {c.url for c in result.candidates} == _walk_newest_first(files, start, end + timedelta(days=31))
    assert fetcher.asked[0] == "https://a.com/post-sitemap10.xml"
    assert fetcher.asked[1] == "https://a.com/post-sitemap20.xml"  # then the walk from the newest


# -- days ----------------------------------------------------------------------

def test_parse_periods_days_and_months():
    assert parse_periods(["2024-08-05"], TODAY) == [Period(date(2024, 8, 5), date(2024, 8, 5))]
    assert parse_periods(["2024-08-01..2024-08-07"], TODAY) == [Period(date(2024, 8, 1), date(2024, 8, 7))]
    # months stay whole months, days and months can be mixed
    assert parse_periods(["2025-05", "2024-08-05"], TODAY) == [Period(date(2024, 8, 5), date(2024, 8, 5)),
                                                               Period(date(2025, 5, 1), date(2025, 5, 31))]
    assert Period(date(2024, 8, 5), date(2024, 8, 5)).label == "2024-08-05"
    assert Period(date(2024, 8, 2), date(2024, 8, 9)).label == "2024-08-02..2024-08-09"
    assert Period(date(2025, 2, 1), date(2025, 2, 28)).label == "2025-02"


@pytest.mark.parametrize("spec", ["2024-08-32", "2024-08-07..2024-08-01", "2024-07-01..2024-08-15",
                                  f"{TODAY}", f"{TODAY - timedelta(days=1)}..{TODAY}"])
def test_parse_periods_refuses_bad_days(spec):
    with pytest.raises(ValueError):
        parse_periods([spec], TODAY)


@pytest.mark.anyio
async def test_backfill_one_day_reads_only_that_day(tmp_path, cfg, database):
    config = make_config(tmp_path, cfg.keywords)
    requests: Counter = Counter()
    gate = RunGate()
    day = Period(date(2025, 5, 3), date(2025, 5, 3))
    [result] = await run_backfill(config, BackfillOptions(periods=[day]), transport=make_archive_site(requests),
                                  gate=gate)
    assert {r["title"] for r in result.saved} == {BORDER, CUSTODY}
    daily = [p for p in requests if p.startswith("/sitemap/sitemap-daily-2025-05")]
    assert daily == ["/sitemap/sitemap-daily-2025-05-03.xml"]  # not the other 30 days
    assert result.sources["fake"]["status"] == "done"

    storage = await PostgresStorage.open(tmp_path)
    try:
        [row] = await storage.backfill_progress([day], exact=True)
        assert (row["month"], row["until"], row["status"]) == (date(2025, 5, 3), date(2025, 5, 3), "done")
        # the day is its own period: the month is not marked done by it
        assert await storage.backfill_progress([Period(date(2025, 5, 1), date(2025, 5, 31))], exact=True) == []
        runs = await storage.query_all("SELECT stats->'backfill'->>'period' AS period FROM runs")
        assert [r["period"] for r in runs] == ["2025-05-03"]
    finally:
        await storage.close()

    requests.clear()  # the same day again: done, nothing requested
    [again] = await run_backfill(config, BackfillOptions(periods=[day]), transport=make_archive_site(requests),
                                 gate=gate)
    assert again.skipped and not requests


@pytest.mark.anyio
async def test_monthly_and_wordpress_files_filtered_to_the_days():
    from avn_scraper.scraper.discover.archive import ArchiveReader, period_window
    files = {"https://a.com/post-sitemap.xml": _wp_urlset(("may-3", "2025-05-03T10:00:00+06:00"),
                                                          ("may-4-edit", "2025-05-04T22:00:00+06:00"),
                                                          ("may-20", "2025-05-20T10:00:00+06:00"),
                                                          ("may-1", "2025-05-01T10:00:00+06:00"))}
    layout = learn_layout("x", _children("https://a.com/post-sitemap.xml"))
    start, end = period_window(Period(date(2025, 5, 3), date(2025, 5, 3)), DHAKA, TODAY)
    source = Source(id="x", name="X", language="bn", type="national", homepage="https://a.com/")
    result = await ArchiveReader(_FakeFetcher(files)).month(source, layout, start, end)
    # the day itself, and an edit within 2 days of it (the article's own date decides later)
    assert sorted(c.url for c in result.candidates) == ["https://a.com/may-3/", "https://a.com/may-4-edit/"]


def test_parse_quarters_of_a_month():
    q = lambda spec: [(p.start, p.end, p.label) for p in parse_periods([spec], TODAY)]
    assert q("2024-08-q1") == [(date(2024, 8, 1), date(2024, 8, 7), "2024-08-q1")]
    assert q("2024-08-q2") == [(date(2024, 8, 8), date(2024, 8, 15), "2024-08-q2")]
    assert q("2024-08-q3") == [(date(2024, 8, 16), date(2024, 8, 23), "2024-08-q3")]
    assert q("2024-08-q4") == [(date(2024, 8, 24), date(2024, 8, 31), "2024-08-q4")]
    assert q("2024-02-q4") == [(date(2024, 2, 24), date(2024, 2, 29), "2024-02-q4")]  # leap year
    assert q("2024-08-Q1..2024-08-q2") == [(date(2024, 8, 1), date(2024, 8, 15), "2024-08-01..2024-08-15")]
    # the same days typed out are the same period (shared progress)
    assert parse_periods(["2024-08-01..2024-08-07"], TODAY) == parse_periods(["2024-08-q1"], TODAY)


@pytest.mark.parametrize("spec", ["2024-08-q5", "2024-08-q0", "2024-13-q1", "2024-08-q3..2024-08-q1",
                                  f"{TODAY:%Y-%m}-q4"])
def test_parse_quarters_refuses(spec):
    with pytest.raises(ValueError):
        parse_periods([spec], TODAY)


def test_backfill_http_settings_fast_sites_and_strict_breaker():
    from avn_scraper.scraper.backfill import _http_settings

    def src(sid, homepage, fetch="plain"):
        return Source(id=sid, name=sid, language="bn", type="national", homepage=homepage, fetch=fetch)
    sources = [src("big", "https://www.big.example/"), src("cf", "https://cf.example/", "impersonate"),
               src("other", "https://other.example/")]
    settings = {"http": {"per_host_delay": 1.0, "block_threshold": 3},
                "backfill": {"per_host_delay": 2.0, "fast_delay": 0.5, "block_threshold": 2,
                             "fast_sources": ["big", "cf", "missing"]}}
    http = _http_settings(settings, sources)
    assert http["per_host_delay"] == 2.0
    # never below the daily run's 1 s; impersonate and unknown outlets are not fast
    assert http["host_delays"] == {"www.big.example": 1.0}
    assert http["block_threshold"] == 2 and http["block_strikes_reset"] is False


def test_backfill_http_settings_without_fast_sources_keeps_everyone_slow():
    from avn_scraper.scraper.backfill import _http_settings
    http = _http_settings({"http": {"per_host_delay": 1.0}, "backfill": {}}, [])
    assert http["per_host_delay"] == 2.0 and http["host_delays"] == {} and http["block_threshold"] == 2
