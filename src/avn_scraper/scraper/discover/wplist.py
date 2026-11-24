"""Dates of a WordPress outlet's newest posts from its own post list (ticket-044).

WordPress sites advertise their REST API on every page (`<link rel="https://api.w.org/">`).
`/wp/v2/posts?_fields=link,date_gmt` lists the newest posts with their publish dates, 50 per
request. Read back past the window start, that list holds every post published inside the
window, so a tab link that isn't on it is older and needs no download to tell. Regional tabs
show no dates, so without it each link (and every date probe) is a full article download.

Used only when it can be trusted: the API answers with a list, the list reaches past the window
start, and most of its newest posts are on the homepage (the list is the same posts the tabs
show, not a different post type). Otherwise the outlet is read the usual way. A refusal (robots,
401/403/429, challenge, not JSON) means no list for that outlet for `recheck_days`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from ..fetch import Fetcher
from ..urls import canonicalize, same_site
from .sitemap import parse_dt

log = logging.getLogger(__name__)

_API_REL = "https://api.w.org/"


def link_key(url: str) -> str:
    """One key per post whatever the link's form: Bangla slugs come raw or percent-encoded."""
    return canonicalize(unquote(url))


def api_root(homepage_html: str, homepage: str) -> str | None:
    """The REST API root the homepage advertises, when it is on the outlet's own site."""
    if not homepage_html or _API_REL not in homepage_html:
        return None
    for link in HTMLParser(homepage_html).css("link[rel]"):
        if (link.attributes.get("rel") or "").strip() == _API_REL and link.attributes.get("href"):
            root = urljoin(homepage, link.attributes["href"].strip())
            return root if same_site(root, homepage) else None
    return None


def posts_url(root: str, per_page: int, page: int) -> str:
    query = f"per_page={per_page}&page={page}&_fields=link,date_gmt"
    if "rest_route=" in root:  # sites without pretty permalinks: /?rest_route=/
        return f"{root.rstrip('/')}/wp/v2/posts&{query}"
    return f"{root.rstrip('/')}/wp/v2/posts?{query}"


@dataclass
class WpList:
    dates: dict[str, datetime] = field(default_factory=dict)  # link_key -> publish date (UTC)
    complete: bool = False  # reaches back past the window start
    trusted: bool = False  # complete, and its newest posts are the ones the homepage shows
    requests: int = 0

    def in_window(self, url: str, cutoff: datetime) -> bool:
        published = self.dates.get(link_key(url))
        return published is not None and published >= cutoff


class WpApiCache:
    """Outlets whose post list was refused, so it isn't asked again for `recheck_days`."""

    def __init__(self, path: Path, recheck_days: float = 30):
        self.path = path
        self.recheck = timedelta(days=recheck_days)
        try:
            self.data: dict[str, dict] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def refused(self, source_id: str) -> bool:
        entry = self.data.get(source_id)
        if not entry:
            return False
        return datetime.now(timezone.utc) - datetime.fromisoformat(entry["checked"]) < self.recheck

    def refuse(self, source_id: str, why: str) -> None:
        self.data[source_id] = {"why": why, "checked": datetime.now(timezone.utc).isoformat()}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")


def _parse(text: str) -> list[tuple[str, datetime]] | None:
    try:
        posts = json.loads(text)
    except ValueError:
        return None
    if not isinstance(posts, list):
        return None
    out = []
    for p in posts:
        if not isinstance(p, dict) or not isinstance(p.get("link"), str):
            return None
        published = parse_dt(p.get("date_gmt"))  # date_gmt has no offset: it is UTC
        if published is not None:
            out.append((p["link"], published.replace(tzinfo=timezone.utc)))
    return out


async def read_post_list(fetcher: Fetcher, source_id: str, root: str, homepage_links: set[str],
                         cutoff: datetime, settings: dict, cache: WpApiCache) -> WpList | None:
    """The outlet's newest posts back to the window start, or None (no usable list)."""
    if cache.refused(source_id):
        return None
    per_page = int(settings.get("per_page", 50))
    max_pages = int(settings.get("max_pages", 4))
    result = WpList()
    newest: list[str] = []
    for page in range(1, max_pages + 1):
        resp = await fetcher.get(posts_url(root, per_page, page), "wp_list")
        result.requests += 1
        posts = await asyncio.to_thread(_parse, resp.text) if resp is not None else None
        if posts is None:
            if page == 1:  # refused or not a post list: don't ask again for a while
                cache.refuse(source_id, fetcher.failures.get(posts_url(root, per_page, page), "not a post list"))
                return None
            break  # a later page failed: what was read stays, but it isn't complete
        for link, published in posts:
            result.dates.setdefault(link_key(link), published)
            newest.append(link_key(link))
        if not posts or min(p for _, p in posts) < cutoff:
            result.complete = bool(posts) or page > 1
            break
        if len(posts) < per_page:  # the site has no more posts
            result.complete = True
            break
    sample = newest[: int(settings.get("homepage_sample", 10))]
    on_home = sum(1 for k in sample if k in homepage_links)
    result.trusted = result.complete and bool(sample) and on_home * 2 >= len(sample)
    if not result.trusted:
        log.info("%s: WordPress post list not used (complete=%s, %d of %d newest posts on the homepage)",
                 source_id, result.complete, on_home, len(sample))
    return result
