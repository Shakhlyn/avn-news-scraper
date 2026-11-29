"""Old links of id_order outlets told by their number id, without downloading them (ticket-043)."""

from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from avn_scraper.scraper.config import Config, Source
from avn_scraper.scraper.discover import Candidate
from avn_scraper.scraper.idorder import below_floor, id_floors, number_id, page_below_floor
from avn_scraper.scraper.pipeline import RunOptions, run_pipeline
from avn_scraper.scraper.storage import PostgresStorage

SITE = "http://93.184.215.14"
NOW = datetime.now(timezone.utc)


def test_number_id_reads_the_article_number_not_dates_or_bangla_digits():
    assert number_id("https://dailyinqilab.com/bangladesh/news/966343") == 966343
    assert number_id("https://www.ntvbd.com/health/news-1825909") == 1825909
    assert number_id("https://www.thedailystar.net/news/bangladesh/crime/3-banks-get-funds-3789026") == 3789026
    assert number_id("https://x.com/2026/11/24/some-story") is None  # a date, not an id
    assert number_id("https://x.com/2026/11/24/some-story-12345") == 12345
    assert number_id("https://x.com/news/%E0%A7%A7%E0%A7%A8%E0%A7%A9%E0%A7%AA%E0%A7%AB") is None  # Bangla digits
    assert number_id("https://x.com/news/997") is None  # too short to trust


def test_floor_is_the_highest_id_per_outlet():
    rows = [("a", f"{SITE}/news/100300"), ("a", f"{SITE}/news/100200"), ("b", f"{SITE}/story/slug")]
    assert id_floors(rows) == {"a": 100300}


def test_only_undated_links_below_the_floor_are_old():
    old = Candidate(url=f"{SITE}/news/100100", source_id="a")
    new = Candidate(url=f"{SITE}/news/100500", source_id="a")
    dated = Candidate(url=f"{SITE}/news/100100", source_id="a", published_at=NOW)  # its own date decides
    slug = Candidate(url=f"{SITE}/news/a-story", source_id="a")
    assert below_floor(old, 100300)
    assert not below_floor(new, 100300) and not below_floor(dated, 100300) and not below_floor(slug, 100300)
    assert not below_floor(old, None)  # no floor, nothing skipped


def test_a_page_is_old_only_when_every_id_is_below_the_floor():
    old = [f"{SITE}/news/{n}" for n in (100100, 100150, 100200)]
    assert page_below_floor(old, 100300)
    assert not page_below_floor(old + [f"{SITE}/news/100400"], 100300)  # one new story keeps paging
    assert not page_below_floor([f"{SITE}/a", f"{SITE}/b", f"{SITE}/news/100100"], 100300)  # mostly no ids
    assert not page_below_floor(old, None)


HOME = f"""<html><body><nav><a href="/national">জাতীয়</a></nav>
<a href="/news/100500">সীমান্তে বিএসএফের গুলিতে যুবক নিহত</a></body></html>"""
TAB_1 = """<html><body><div>
<a href="/news/100110">পুরোনো খবরের শিরোনাম নম্বর এক</a>
<a href="/news/100120">পুরোনো খবরের শিরোনাম নম্বর দুই</a>
<a href="/news/100130">পুরোনো খবরের শিরোনাম নম্বর তিন</a>
</div><a rel="next" href="/national?page=2">পরের পাতা</a></body></html>"""
TAB_2 = """<html><body><div><a href="/news/100010">আরও পুরোনো খবরের শিরোনাম</a></div></body></html>"""
ARTICLE = f"""<html><head><meta property="article:published_time" content="{NOW.isoformat()}"></head><body><article>
<h1>সীমান্তে বিএসএফের গুলিতে যুবক নিহত</h1>
<p>লালমনিরহাটের পাটগ্রাম সীমান্তে বিএসএফের গুলিতে এক বাংলাদেশি যুবক নিহত হয়েছেন বলে জানিয়েছে বিজিবি।</p>
<p>নিহতের পরিবার এ ঘটনার বিচার দাবি করেছে। স্থানীয়রা জানান, ভোরে এ ঘটনা ঘটে।</p>
</article></body></html>"""


class _Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


def _site(requests: Counter):
    pages = {"/": HOME, "/national": TAB_1, "/national?page=2": TAB_2, "/news/100500": ARTICLE}

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.url.raw_path.decode()
        requests[key] += 1
        html = pages.get(key, ARTICLE.replace(NOW.isoformat(), "2026-01-05T10:00:00+06:00"))
        return httpx.Response(200, stream=_Stream(html.encode()), headers={"Content-Type": "text/html"})
    return httpx.MockTransport(handler)


def _config(tmp_path, keywords, id_order: bool) -> Config:
    settings = {"timezone": "Asia/Dhaka", "data_dir": str(tmp_path), "window_hours": 30,
                "http": {"per_host_delay": 0, "retries": 0, "respect_robots": False}}
    source = Source(id="fake", name="Fake", language="bn", type="national", homepage=SITE + "/", id_order=id_order)
    return Config(settings=settings, sources=[source], keywords=keywords, config_dir=tmp_path)


async def _store_older_article(tmp_path, number: int, days_ago: float):
    storage = await PostgresStorage.open(tmp_path)
    published = NOW - timedelta(days=days_ago)
    await storage.conn.execute(
        "INSERT INTO articles(id, url, source_id, published_at, published_date, scraped_at) "
        "VALUES (%s, %s, 'fake', %s, %s, %s)", (f"old{number}", f"{SITE}/news/{number}", published,
                                                published.date(), published))
    await storage.close()


@pytest.mark.anyio
async def test_id_order_outlet_skips_old_links_and_stops_paging(tmp_path, cfg, database):
    config = _config(tmp_path, cfg.keywords, id_order=True)
    await _store_older_article(tmp_path, 100300, days_ago=5)  # sets the floor
    requests: Counter = Counter()

    result = await run_pipeline(config, RunOptions(), transport=_site(requests))

    assert result.stats["id_floors"] == {"fake": 100300}
    assert requests["/national?page=2"] == 0  # tab page 1 is all below the floor
    assert not any(requests[f"/news/{n}"] for n in (100110, 100120, 100130))  # never downloaded
    assert requests["/news/100500"] == 1 and {r["url"] for r in result.saved} == {SITE + "/news/100500"}
    assert result.stats["id_too_old"] == {"fake": 3}

    storage = await PostgresStorage.open(tmp_path)
    seen = await storage.query_all("SELECT url FROM seen_urls")
    await storage.close()
    assert seen == []  # skipped by id, not remembered: a wrong floor costs one run only


@pytest.mark.anyio
async def test_other_outlets_and_outlets_without_a_floor_are_read_the_usual_way(tmp_path, cfg, database):
    await _store_older_article(tmp_path, 100300, days_ago=5)
    requests: Counter = Counter()
    result = await run_pipeline(_config(tmp_path, cfg.keywords, id_order=False), RunOptions(), transport=_site(requests))
    assert "id_floors" not in result.stats and "id_too_old" not in result.stats
    assert all(requests[f"/news/{n}"] == 1 for n in (100110, 100120, 100130))
    assert requests["/national?page=2"] == 1


@pytest.mark.anyio
async def test_an_article_inside_the_margin_sets_no_floor(tmp_path, cfg, database):
    """Only articles published margin_days before the window count, so a story from the window
    itself (or just before it) never makes its neighbours look old."""
    await _store_older_article(tmp_path, 100300, days_ago=1.5)  # within 30 h + 2 days
    requests: Counter = Counter()
    result = await run_pipeline(_config(tmp_path, cfg.keywords, id_order=True), RunOptions(), transport=_site(requests))
    assert "id_floors" not in result.stats
    assert all(requests[f"/news/{n}"] == 1 for n in (100110, 100120, 100130))
