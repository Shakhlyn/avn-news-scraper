"""WordPress outlets: dates from the site's own post list instead of downloads (ticket-044)."""

import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from avn_scraper.scraper.config import Source
from avn_scraper.scraper.discover.sources import EndpointCache, discover_source
from avn_scraper.scraper.discover.wplist import WpApiCache, _parse, api_root, link_key, posts_url
from avn_scraper.scraper.fetch import Fetcher

SITE = "http://93.184.215.14"
NOW = datetime.now(timezone.utc)
CUTOFF = NOW - timedelta(hours=30)


class _Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


def _resp(status: int, body: bytes, kind: str = "text/html") -> httpx.Response:
    return httpx.Response(status, stream=_Stream(body), headers={"Content-Type": kind})


def _gmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def test_api_root_only_from_the_outlets_own_site():
    page = '<html><head><link rel="https://api.w.org/" href="{}"></head></html>'
    assert api_root(page.format(SITE + "/wp-json/"), SITE + "/") == SITE + "/wp-json/"
    assert api_root(page.format("https://elsewhere.example/wp-json/"), SITE + "/") is None
    assert api_root("<html></html>", SITE + "/") is None


def test_posts_url_with_and_without_pretty_permalinks():
    assert posts_url(SITE + "/wp-json/", 50, 2) == SITE + "/wp-json/wp/v2/posts?per_page=50&page=2&_fields=link,date_gmt"
    assert posts_url(SITE + "/?rest_route=/", 50, 1) == SITE + "/?rest_route=/wp/v2/posts&per_page=50&page=1&_fields=link,date_gmt"


def test_link_key_matches_raw_and_encoded_bangla_slugs():
    raw = SITE + "/জেলা-খবর/"
    assert link_key(raw) == link_key(SITE + "/" + quote("জেলা-খবর") + "/")


def test_parse_reads_utc_dates_and_rejects_what_is_not_a_post_list():
    posts = _parse(json.dumps([{"link": SITE + "/a/", "date_gmt": "2026-11-24T03:00:00"}]))
    assert posts == [(SITE + "/a/", datetime(2026, 11, 24, 3, tzinfo=timezone.utc))]
    assert _parse("<html>not json</html>") is None
    assert _parse(json.dumps({"code": "rest_no_route"})) is None


def _article(dt: datetime) -> str:
    return (f'<html><head><meta property="article:published_time" content="{dt.isoformat()}"></head>'
            f'<body><article><h1>শিরোনাম এখানে</h1><p>{"খবর। " * 40}</p></article></body></html>')


def _site(requests: Counter, *, api_status: int = 200, homepage_shows_newest: bool = True):
    fresh = [f"/fresh-{i}/" for i in range(3)]  # posts inside the window
    old_listed = "/old-listed/"  # on the list, older than the window
    old_tab = [f"/old-tab-{i}/" for i in range(4)]  # on the tab only: older than the whole list
    home_links = fresh if homepage_shows_newest else ["/something-else-entirely/"]
    home = (f'<html><head><link rel="https://api.w.org/" href="{SITE}/wp-json/"></head><body>'
            '<nav class="menu"><a href="/local/">স্থানীয়</a></nav>'
            + "".join(f'<a href="{u}">শিরোনাম লিংক নম্বর {i} এখানে</a>' for i, u in enumerate(home_links))
            + "</body></html>")
    tab = ("<html><body><div>" + "".join(f'<a href="{u}">পুরোনো খবরের শিরোনাম {i} এখানে</a>'
                                          for i, u in enumerate([old_listed] + old_tab))
           + '</div><a rel="next" href="/local/page/2/">পরের পাতা</a></body></html>')
    posts = [{"link": SITE + u, "date_gmt": _gmt(NOW - timedelta(hours=2 + i))} for i, u in enumerate(fresh)]
    posts.append({"link": SITE + old_listed, "date_gmt": _gmt(NOW - timedelta(days=3))})
    pages = {"/": home, "/local/": tab, "/local/page/2/": tab.replace("old-tab", "older-tab")}
    pages |= {u: _article(NOW - timedelta(hours=2)) for u in fresh}
    pages |= {u: _article(NOW - timedelta(days=9)) for u in [old_listed] + old_tab}

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.url.raw_path.decode()
        requests[key.split("?")[0]] += 1
        if key.startswith("/wp-json/wp/v2/posts"):
            if api_status != 200:
                return _resp(api_status, b"forbidden")
            return _resp(200, json.dumps(posts).encode(), "application/json")
        html = pages.get(key)
        if html is None:
            return _resp(404, b"no")
        return _resp(200, html.encode())
    return httpx.MockTransport(handler)


def _discover(tmp_path, transport):
    source = Source(id="wp", name="WP", language="bn", type="regional", homepage=SITE + "/")
    wp_cache = WpApiCache(tmp_path / "wp_api.json")

    async def go():
        async with Fetcher({"respect_robots": False, "per_host_delay": 0, "retries": 0}, transport=transport) as f:
            return await discover_source(f, source, CUTOFF, EndpointCache(tmp_path / "e.json", 7),
                                         {"date_probe": 3}, None, None, wp_cache, {})
    return asyncio.run(go()), wp_cache


def test_trusted_list_drops_unlisted_old_links_without_downloads_or_probes(tmp_path):
    requests: Counter = Counter()
    result, _ = _discover(tmp_path, _site(requests))
    assert result.counts["wp_list"] == "trusted"
    assert requests["/local/page/2/"] == 0  # the tab page has no post from the window
    assert not any(requests[f"/old-tab-{i}/"] for i in range(4)) and requests["/old-listed/"] == 0  # no probes
    urls = {c.url.removeprefix(SITE): c for c in result.candidates}
    assert not any(u.startswith("/old-tab-") for u in urls)  # unlisted: older than the list, dropped
    assert result.counts["wp_unlisted_skipped"] == 4
    assert urls["/old-listed/"].published_at < CUTOFF  # dated from the list: left out before download
    assert all(urls[f"/fresh-{i}/"].published_at >= CUTOFF for i in range(3))  # still downloaded and judged


def test_list_whose_newest_posts_are_not_on_the_homepage_is_not_trusted(tmp_path):
    requests: Counter = Counter()
    result, _ = _discover(tmp_path, _site(requests, homepage_shows_newest=False))
    assert result.counts["wp_list"] == "not used"
    assert "wp_unlisted_skipped" not in result.counts
    assert any(requests[f"/old-tab-{i}/"] for i in range(4))  # the usual date probes


def test_refused_list_is_not_asked_again_and_the_outlet_is_read_the_usual_way(tmp_path):
    requests: Counter = Counter()
    result, cache = _discover(tmp_path, _site(requests, api_status=401))
    assert result.counts["wp_list"] == "refused" and cache.refused("wp")
    assert requests["/wp-json/wp/v2/posts"] == 1  # no retries around a refusal
    assert any(requests[f"/old-tab-{i}/"] for i in range(4))

    requests.clear()
    cache.save()
    source = Source(id="wp", name="WP", language="bn", type="regional", homepage=SITE + "/")

    async def again():
        async with Fetcher({"respect_robots": False, "per_host_delay": 0, "retries": 0},
                           transport=_site(requests)) as f:
            return await discover_source(f, source, CUTOFF, EndpointCache(tmp_path / "e.json", 7),
                                         {"date_probe": 3}, None, None, WpApiCache(tmp_path / "wp_api.json"), {})
    asyncio.run(again())
    assert requests["/wp-json/wp/v2/posts"] == 0  # remembered for recheck_days
