"""Block protection in the fetcher: circuit breaker, cooldowns, Retry-After, impersonation."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx

from avn_scraper.scraper import fetch
from avn_scraper.scraper.fetch import Fetcher
from avn_scraper.scraper.state import MemoryState

SETTINGS = {"respect_robots": False, "per_host_delay": 0, "per_host_jitter": 0, "retries": 0,
            "impersonate_delay": 0, "block_threshold": 3}
CHALLENGE = b"<html><head><title>Just a moment...</title></head><body>checking</body></html>"


class _Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


def _streaming(handler):
    """Re-wrap the handler's response with an unread body, like a real network response."""
    def wrapped(request):
        r = handler(request)
        return httpx.Response(r.status_code, headers=r.headers, stream=_Stream(r.content))
    return wrapped


def _run(coro_fn, handler=None, settings=None, **kwargs):
    async def go():
        transport = httpx.MockTransport(_streaming(handler)) if handler else None
        async with Fetcher({**SETTINGS, **(settings or {})}, transport=transport, **kwargs) as f:
            return await coro_fn(f)
    return asyncio.run(go())


def _no_sleep(monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
    monkeypatch.setattr(fetch.asyncio, "sleep", fake_sleep)
    return slept


def test_breaker_stops_host_after_repeated_challenges(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=CHALLENGE)

    async def go(f):
        return [await f.get(f"https://93.184.216.34/{i}") for i in range(10)], f
    state = MemoryState()
    results, f = _run(go, handler, state=state)
    assert results == [None] * 10
    assert len(calls) == 3  # the 4th..10th requests were never sent
    assert f.failures["https://93.184.216.34/0"] == "blocked_challenge"
    assert f.failures["https://93.184.216.34/9"] == "host_blocked"
    saved = state.data["host_blocks"]
    assert "93.184.216.34" in saved and "challenge" in saved["93.184.216.34"]["reason"]


def test_cooldown_skips_host_on_next_run(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    state = MemoryState()
    _run(lambda f: f._stop_host("93.184.216.34", "test"), state=state)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=b"<html>ok</html>")

    async def go(f):
        return await f.get("https://93.184.216.34/a"), await f.get("https://1.1.1.1/b"), f.stopped_hosts()
    blocked, other, stopped = _run(go, handler, state=state)
    assert blocked is None and other is not None
    assert len(calls) == 1  # only the other host was asked
    assert "93.184.216.34" in stopped


def test_expired_cooldown_is_dropped():
    state = MemoryState({"host_blocks": {"93.184.216.34": {"until": "2020-01-01T00:00:00+00:00", "reason": "old"}}})
    cd = fetch.HostCooldowns(state)
    asyncio.run(cd.load())
    assert cd.entries == {}


def test_success_resets_strikes(monkeypatch):
    _no_sleep(monkeypatch)
    answers = iter([403, 403, 200, 403, 403, 200])

    def handler(request):
        return httpx.Response(next(answers), content=b"<html>page</html>")

    async def go(f):
        out = [await f.get(f"https://93.184.216.34/{i}") for i in range(6)]
        return out, f.stopped_hosts()
    out, stopped = _run(go, handler)
    assert out[2] is not None and out[5] is not None
    assert stopped == {}


def test_plain_403_keeps_permanent_reason(monkeypatch):
    _no_sleep(monkeypatch)

    async def go(f):
        await f.get("https://93.184.216.34/x")
        return f.failures
    failures = _run(go, lambda r: httpx.Response(403, content=b"<html>forbidden page</html>" * 3000))
    assert failures["https://93.184.216.34/x"] == "http_403"


def test_challenge_page_with_200_is_not_an_article(monkeypatch):
    _no_sleep(monkeypatch)

    async def go(f):
        return await f.get("https://93.184.216.34/x"), f.failures
    resp, failures = _run(go, lambda r: httpx.Response(200, content=b"<title>Bot Verification</title>"))
    assert resp is None and failures["https://93.184.216.34/x"] == "blocked_challenge"


def test_big_page_mentioning_challenge_is_kept(monkeypatch):
    _no_sleep(monkeypatch)
    page = b"<html><head><title>News</title></head><body>" + b"just a moment " * 5000 + b"</body></html>"

    async def go(f):
        return await f.get("https://93.184.216.34/x")
    assert _run(go, lambda r: httpx.Response(200, content=page)) is not None


def test_retry_after_is_honoured(monkeypatch):
    slept = _no_sleep(monkeypatch)
    answers = iter([httpx.Response(429, headers={"Retry-After": "30"}), httpx.Response(200, content=b"<html>ok</html>")])

    async def go(f):
        return await f.get("https://93.184.216.34/x")
    resp = _run(go, lambda r: next(answers), settings={"retries": 1})
    assert resp is not None
    assert any(s >= 29 for s in slept)  # waited out Retry-After before retrying


def test_long_retry_after_stops_host(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    async def go(f):
        return [await f.get(f"https://93.184.216.34/{i}") for i in range(3)], f.stopped_hosts()
    out, stopped = _run(go, handler, settings={"retries": 2}, state=MemoryState())
    assert len(calls) == 1 and "93.184.216.34" in stopped


# --- impersonated (curl_cffi) path, with a fake session -----------------------------------

class _FakeCurlResponse:
    def __init__(self, status, body=b"", headers=None, ip="93.184.216.34"):
        self.status_code = status
        self._body = body
        self.headers = httpx.Headers(headers or {})
        self.primary_ip = ip

    async def aiter_content(self):
        for i in range(0, len(self._body), 1000):
            yield self._body[i:i + 1000]


class _FakeCurl:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        self.calls.append((url, kwargs))
        yield self.routes[url]


def _impersonated(routes, coro_fn, settings=None):
    curl = _FakeCurl(routes)
    src = SimpleNamespace(homepage="https://www.example-paper.com/", fetch="impersonate")
    out = _run(coro_fn, lambda r: httpx.Response(599), settings=settings, sources=[src], curl_session=curl)
    return out, curl


def _public_dns(monkeypatch):
    async def fake_getaddrinfo(self, host, port):
        return [(None, None, None, None, ("10.0.0.5" if "internal" in host else "93.184.216.34", 0))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", fake_getaddrinfo)


def test_impersonated_host_goes_through_curl(monkeypatch):
    _public_dns(monkeypatch)
    url = "https://www.example-paper.com/news/1"
    (resp, curl) = _impersonated({url: _FakeCurlResponse(200, b"<html>article</html>")},
                                 lambda f: f.get(url))
    assert resp.text == "<html>article</html>"
    assert curl.calls[0][1]["allow_redirects"] is False
    assert curl.calls[0][1]["headers"]["Referer"] == "https://www.example-paper.com/"


def test_impersonated_redirect_to_private_address_blocked(monkeypatch):
    _public_dns(monkeypatch)
    url = "https://www.example-paper.com/r"
    routes = {url: _FakeCurlResponse(302, headers={"location": "http://internal.example/secret"})}

    async def go(f):
        return await f.get(url), f.failures
    (resp, failures), curl = _impersonated(routes, go)
    assert resp is None and failures[url] == "BlockedURL"
    assert len(curl.calls) == 1  # the private target was never requested


def test_impersonated_peer_address_checked(monkeypatch):
    _public_dns(monkeypatch)
    url = "https://www.example-paper.com/x"

    async def go(f):
        return await f.get(url), f.failures
    (resp, failures), _ = _impersonated({url: _FakeCurlResponse(200, b"x", ip="127.0.0.1")}, go)
    assert resp is None and failures[url] == "BlockedURL"


def test_impersonated_size_cap(monkeypatch):
    _public_dns(monkeypatch)
    url = "https://www.example-paper.com/big"

    async def go(f):
        return await f.get(url), f.failures
    (resp, failures), _ = _impersonated({url: _FakeCurlResponse(200, b"a" * 3_000_000)}, go,
                                        settings={"max_response_mb": 1})
    assert resp is None and failures[url] == "ResponseTooLarge"


def test_other_hosts_stay_on_plain_client():
    src = SimpleNamespace(homepage="https://www.example-paper.com/", fetch="impersonate")
    f = Fetcher(SETTINGS, sources=[src, SimpleNamespace(homepage="https://plain.com/", fetch="plain")])
    assert f.uses_impersonation("example-paper.com")
    assert f.uses_impersonation("bangla.example-paper.com")
    assert not f.uses_impersonation("plain.com")
    assert not f.uses_impersonation("notexample-paper.com")


# --- block log -----------------------------------------------------------------------------

def _events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_block_log_keeps_failures_not_successes(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    from avn_scraper.scraper.blocklog import BlockLog
    blog = BlockLog.for_run(tmp_path, "20261118T030000Z", "dry-run")
    answers = iter([200, 200, 403, 200, 404])

    def handler(request):
        status = next(answers)
        if status == 403:
            return httpx.Response(403, headers={"cf-mitigated": "challenge", "cf-ray": "8abc-DAC", "server": "cloudflare"},
                                  content=CHALLENGE)
        return httpx.Response(status, content=b"<html>page</html>")

    src = SimpleNamespace(id="paper", homepage="https://93.184.216.34/", fetch="plain")

    async def go(f):
        for i in range(5):
            await f.get(f"https://93.184.216.34/{i}", "article")
    _run(go, handler, sources=[src], block_log=blog)

    path = tmp_path / "2026-11-18" / "090000_dry-run.jsonl"  # 03:00 UTC = 09:00 in Dhaka
    assert blog.path == path
    events = _events(path)
    assert [e["event"] for e in events] == ["run_start", "request", "run_end"]
    block = events[1]
    assert block["outcome"] == "block" and block["block"] == "challenge"
    assert block["source"] == "paper" and block["purpose"] == "article"
    assert block["host_seq"] == 3 and block["ok_before"] == 2 and block["blocks_before"] == 0
    assert block["headers"]["cf_colo"] == "DAC" and block["title"] == "Just a moment..."
    assert block["sample_html"].startswith("<!-- https://93.184.216.34/2 | HTTP 403") and "Just a moment" in block["sample_html"]
    host = events[2]["hosts"]["93.184.216.34"]
    assert host["requests"] == 5 and host["ok"] == 3 and host["blocks"] == {"challenge": 1}
    assert host["first_block_seq"] == 3 and host["statuses"]["404"] == 1
    assert events[0]["sources"][0]["id"] == "paper"
    assert all(e["scrape_date"] == "2026-11-18" for e in events)


def test_block_log_records_stop_and_skips(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    from avn_scraper.scraper.blocklog import BlockLog
    blog = BlockLog.for_run(tmp_path, "20261118T030000Z", "run")

    async def go(f):
        for i in range(5):
            await f.get(f"https://93.184.216.34/{i}")
    _run(go, lambda r: httpx.Response(429), block_log=blog, state=MemoryState())
    events = _events(blog.path)
    kinds = [e["event"] for e in events]
    assert kinds.count("request") == 3 and kinds.count("host_stopped") == 1
    stop = next(e for e in events if e["event"] == "host_stopped")
    assert stop["strikes"] == 3 and stop["until"]
    end = events[-1]
    assert end["event"] == "run_end" and end["hosts"]["93.184.216.34"]["skipped"] == {"stopped_this_run": 2}
    assert end["totals"]["hosts_stopped"] == 1


def test_block_log_records_network_errors(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    from avn_scraper.scraper.blocklog import BlockLog
    blog = BlockLog.for_run(tmp_path, "20261118T030000Z", "run")

    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    _run(lambda f: f.get("https://93.184.216.34/x"), handler, block_log=blog)
    req = [e for e in _events(blog.path) if e["event"] == "request"]
    assert len(req) == 1 and req[0]["outcome"] == "error" and req[0]["error"].startswith("ConnectTimeout")


def test_dead_host_stopped_after_repeated_timeouts_without_cooldown(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    from avn_scraper.scraper.blocklog import BlockLog
    blog = BlockLog.for_run(tmp_path, "20261118T030000Z", "run")
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "93.184.216.34":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, content=b"<html>ok</html>")

    async def go(f):
        dead = [await f.get(f"https://93.184.216.34/{i}") for i in range(10)]
        return dead, await f.get("https://1.1.1.1/other"), f
    dead, other, f = _run(go, handler, settings={"retries": 1, "error_threshold": 5},
                          state=(state := MemoryState()), block_log=blog)
    assert dead == [None] * 10 and other is not None
    assert calls.count("93.184.216.34") == 5  # 2 pages x 2 tries, then 1 try of the 3rd page
    assert f.failures["https://93.184.216.34/9"] == "host_blocked"
    assert "ReadTimeout" in f.stopped_hosts()["93.184.216.34"]
    assert "93.184.216.34" not in state.data.get("host_blocks", {})
    stop = next(e for e in _events(blog.path) if e["event"] == "host_stopped")
    assert stop["host"] == "93.184.216.34" and stop["until"] is None


def test_an_answer_resets_the_network_error_count(monkeypatch):
    _no_sleep(monkeypatch)
    answers = iter(["timeout"] * 4 + ["ok"] + ["timeout"] * 4 + ["ok"])

    def handler(request):
        if next(answers) == "timeout":
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(200, content=b"<html>ok</html>")

    async def go(f):
        return [await f.get(f"https://93.184.216.34/{i}") for i in range(10)], f.stopped_hosts()
    out, stopped = _run(go, handler, settings={"error_threshold": 5})
    assert out[4] is not None and out[9] is not None
    assert stopped == {}


def test_block_report_reads_the_logs(tmp_path, monkeypatch, database):
    _no_sleep(monkeypatch)
    import shutil
    from pathlib import Path

    from typer.testing import CliRunner

    from avn_scraper.cli import app
    from avn_scraper.scraper.blocklog import BlockLog
    from avn_scraper.scraper.config import DEFAULT_CONFIG_DIR

    cfg_dir = tmp_path / "config"
    shutil.copytree(DEFAULT_CONFIG_DIR, cfg_dir)
    settings = (cfg_dir / "settings.yaml").read_text().replace("data_dir: data", f"data_dir: {tmp_path / 'data'}")
    (cfg_dir / "settings.yaml").write_text(settings)
    from datetime import datetime, timezone
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    blog = BlockLog.for_run(tmp_path / "data" / "logs" / "blocks", run_id, "run")
    _run(lambda f: f.get("https://93.184.216.34/x", "tab"),
         lambda r: httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=CHALLENGE), block_log=blog)
    monkeypatch.setenv("COLUMNS", "220")
    result = CliRunner().invoke(app, ["block-report", "--config", str(cfg_dir)])
    assert result.exit_code == 0, result.output
    assert "93.184.216.34" in result.output and "challenge" in result.output and "tab" in result.output
    assert not Path(blog.path).exists()  # imported into Postgres first, then deleted


def test_scrape_date_is_the_dhaka_day(tmp_path):
    from avn_scraper.scraper.blocklog import BlockLog
    late = BlockLog.for_run(tmp_path, "20261117T200000Z", "run")  # 02:00 on the 18th in Dhaka
    assert late.path == tmp_path / "2026-11-18" / "020000_run.jsonl" and late.scrape_date == "2026-11-18"


def _write_finished_log(tmp_path, monkeypatch, run_id="20261118T030000Z"):
    from avn_scraper.scraper.blocklog import BlockLog
    blog = BlockLog.for_run(tmp_path, run_id, "run")

    async def go(f):
        for i in range(4):
            await f.get(f"https://93.184.216.34/{i}", "tab")
    _run(go, lambda r: httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=CHALLENGE),
         block_log=blog, state=MemoryState())
    return blog


def test_parse_file_waits_for_a_running_scrape(tmp_path):
    from avn_scraper.scraper.blocklog import parse_file
    path = tmp_path / "2026-11-18" / "090000_run.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"event": "run_start", "run_id": "20261118T030000Z", "mode": "run",
                                "ts": "2026-11-18T03:00:00+00:00"}) + "\n")
    assert parse_file(path, tmp_path) is None  # no run_end yet and fresh


def test_block_logs_imported_into_postgres_once(tmp_path, monkeypatch, database):
    _no_sleep(monkeypatch)
    from avn_scraper.scraper.blocklog import sync_to_db
    from avn_scraper.scraper.storage import PostgresStorage
    blog = _write_finished_log(tmp_path, monkeypatch)

    async def go():
        storage = await PostgresStorage.open(tmp_path)
        try:
            first = await sync_to_db(storage, tmp_path)
            second = await sync_to_db(storage, tmp_path)
            run = (await storage.query_all("SELECT * FROM block_log_runs"))[0]
            hosts = await storage.query_all("SELECT * FROM block_log_hosts")
            events = await storage.query_all("SELECT * FROM block_log_events ORDER BY id")
            return first, second, run, hosts, events
        finally:
            await storage.close()
    first, second, run, hosts, events = asyncio.run(go())
    assert first == ["20261118T030000Z"] and second == []
    assert str(run["scrape_date"]) == "2026-11-18" and run["file_name"] == "2026-11-18/090000_run.jsonl"
    assert run["raw"][0]["event"] == "run_start" and run["raw"][-1]["event"] == "run_end"
    assert hosts[0]["blocked"] == 3 and hosts[0]["stopped"]
    assert [e["event"] for e in events] == ["request", "request", "request", "host_stopped"]
    assert events[0]["purpose"] == "tab" and events[0]["status"] == 403
    assert "Just a moment" in events[0]["sample_html"] and events[2]["sample_html"] is None  # 2 per host
    assert "sample_html" not in run["raw"][1]  # kept once, in block_log_events
    assert not blog.path.exists() and not blog.path.parent.exists()  # staging file gone once imported


def test_files_from_older_versions_are_imported_with_their_pages_and_removed(tmp_path, monkeypatch, database):
    _no_sleep(monkeypatch)
    from avn_scraper.scraper.blocklog import sync_to_db
    from avn_scraper.scraper.storage import PostgresStorage
    blog = _write_finished_log(tmp_path, monkeypatch)
    # How an older version left it: the page in blocked/, its name in `sample`, Parquet beside it.
    lines = [json.loads(line) for line in blog.path.read_text().splitlines()]
    for e in lines:
        if e.pop("sample_html", None):
            e["sample"] = "page_1_403.html"
    blog.path.write_text("\n".join(json.dumps(e) for e in lines) + "\n")
    (blog.path.with_suffix("") / "blocked").mkdir(parents=True)
    (blog.path.with_suffix("") / "blocked" / "page_1_403.html").write_text("<html>old page</html>")
    blog.path.with_name(blog.path.stem + "_events.parquet").write_bytes(b"PAR1")

    async def go():
        storage = await PostgresStorage.open(tmp_path)
        try:
            await sync_to_db(storage, tmp_path)
            return await storage.query_all("SELECT sample_html FROM block_log_events WHERE sample_html IS NOT NULL")
        finally:
            await storage.close()
    assert asyncio.run(go())[0]["sample_html"] == "<html>old page</html>"
    assert list(tmp_path.iterdir()) == []


def test_state_store_round_trip_and_postgres_down(database, monkeypatch, caplog):
    from avn_scraper.scraper.state import StateStore

    async def go():
        await StateStore().save("listing_seen", {"paper": {"1": 1.0}})
        return await StateStore().load("listing_seen")
    assert asyncio.run(go()) == {"paper": {"1": 1.0}}
    down = StateStore("postgresql://nobody@127.0.0.1:1/none")
    assert asyncio.run(down.load("listing_seen")) == {}
    asyncio.run(down.save("listing_seen", {}))  # a warning, not an error
    assert "not saved" in caplog.text


# --- hard deadline per request -------------------------------------------------------------

class _StuckCurlResponse(_FakeCurlResponse):
    """A stream that never ends and, like a curl_cffi stream on a dead connection, only
    closes once quit_now is set; a cancel alone does not stop it."""

    def __init__(self):
        super().__init__(200)
        self.quit_now = asyncio.Event()

    async def aiter_content(self):
        yield b"<html>"
        while not self.quit_now.is_set():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue  # ignores cancellation


def test_request_past_deadline_is_a_timeout(monkeypatch):
    _public_dns(monkeypatch)
    monkeypatch.setattr(fetch, "_CANCEL_GRACE_SECONDS", 0.05)
    url = "https://www.example-paper.com/slow"
    stuck = _StuckCurlResponse()
    sessions = []

    class Session(_FakeCurl):
        def __init__(self, **kwargs):
            super().__init__({url: stuck})
            self.closed = False
            sessions.append(self)

        async def close(self):  # closing the session ends its transfers
            self.closed = True
            stuck.quit_now.set()

    monkeypatch.setattr(fetch, "AsyncSession", Session)
    src = SimpleNamespace(homepage="https://www.example-paper.com/", fetch="impersonate")

    async def go(f):
        return await f.get(url), f.failures
    resp, failures = _run(go, settings={"request_deadline_seconds": 0.1}, sources=[src])
    assert resp is None and failures[url] == "network_error"
    assert len(sessions) == 2 and sessions[0].closed  # the wedged session was replaced


def test_trickling_plain_response_cut_at_deadline():
    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:  # a byte now and then: each read is well inside timeout_seconds
                yield b"a"
                await asyncio.sleep(0.01)

    async def go():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, stream=Trickle()))
        async with Fetcher({**SETTINGS, "request_deadline_seconds": 0.2}, transport=transport) as f:
            return await f.get("https://93.184.216.34/slow"), f.failures
    resp, failures = asyncio.run(go())
    assert resp is None and failures["https://93.184.216.34/slow"] == "network_error"


def test_leaving_a_curl_stream_early_tells_curl_to_stop(monkeypatch):
    _public_dns(monkeypatch)
    url = "https://www.example-paper.com/r"
    first = _FakeCurlResponse(302, headers={"location": "https://www.example-paper.com/final"})
    first.quit_now = asyncio.Event()
    routes = {url: first, "https://www.example-paper.com/final": _FakeCurlResponse(200, b"<html>ok</html>")}
    (resp, _) = _impersonated(routes, lambda f: f.get(url))
    assert resp.text == "<html>ok</html>" and first.quit_now.is_set()


def test_host_delay_overrides_the_default_for_that_site_only(monkeypatch):
    slept = _no_sleep(monkeypatch)

    async def go(f):
        for host in ("93.184.216.34", "1.1.1.1"):
            for path in ("a", "b"):
                await f.get(f"https://{host}/{path}")
    _run(go, lambda r: httpx.Response(200, content=b"<html>ok</html>"),
         settings={"per_host_delay": 2, "host_delays": {"93.184.216.34": 1}})
    assert sorted(round(s, 1) for s in slept if s > 0) == [1.0, 2.0]


def test_impersonated_site_never_below_impersonate_delay(monkeypatch):
    _public_dns(monkeypatch)
    slept = _no_sleep(monkeypatch)
    urls = ["https://www.example-paper.com/a", "https://www.example-paper.com/b"]

    async def go(f):
        for url in urls:
            await f.get(url)
    _impersonated({u: _FakeCurlResponse(200, b"<html>article</html>") for u in urls}, go,
                  settings={"per_host_delay": 2, "impersonate_delay": 3,
                            "host_delays": {"example-paper.com": 1}})
    assert [round(s, 1) for s in slept if s > 0] == [3.0]


def test_run_wide_strikes_stop_a_site_whose_blocks_are_not_in_a_row(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    answers = iter([403, 200, 403, 200, 200])
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(next(answers), content=b"<html>page</html>")

    async def go(f):
        return [await f.get(f"https://93.184.216.34/{i}") for i in range(5)], f.stopped_hosts()
    out, stopped = _run(go, handler, settings={"block_threshold": 2, "block_strikes_reset": False},
                        state=MemoryState())
    assert len(calls) == 3  # stopped at the 2nd block although an answer came between
    assert "this run" in stopped["93.184.216.34"]
