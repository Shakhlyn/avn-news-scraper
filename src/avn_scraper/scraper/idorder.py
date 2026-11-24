"""Old links told by their number id, without downloading them (ticket-043).

Some outlets number their articles in publishing order (inqilab `/news/966343`, ntv
`/health/news-1825909`). For an outlet marked `id_order: true` in sources.yaml, the floor is the
highest id among its stored articles published well before the window: any link numbered below
it was published even earlier, so it is old. Only outlets whose ids were checked to rise with
the publish date are marked; every other outlet is read the usual way.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import unquote, urlsplit

from .discover import Candidate

# Date parts of a path (/2026/11/24/) are not ids.
_DATE_PATH = re.compile(r"/(?:19|20)\d\d/\d{1,2}(?:/\d{1,2})?(?=/|$)")
# ASCII digits only: Bangla digits in a slug are words, not ids.
_NUMBER = re.compile(r"(?<![0-9])[0-9]{4,}(?![0-9])")


def number_id(url: str) -> int | None:
    """The article's number: the last run of 4+ digits in the path, dates left out."""
    path = _DATE_PATH.sub("/", unquote(urlsplit(url).path))
    found = _NUMBER.findall(path)
    return int(found[-1]) if found else None


def id_floors(rows: Iterable[tuple[str, str]]) -> dict[str, int]:
    """{source_id: highest id} from (source_id, url) of articles published before the window."""
    floors: dict[str, int] = {}
    for source_id, url in rows:
        n = number_id(url)
        if n is not None and n > floors.get(source_id, -1):
            floors[source_id] = n
    return floors


def below_floor(c: Candidate, floor: int | None) -> bool:
    """True for an undated link numbered below the floor. A link with a date (feed, sitemap,
    listing) is judged by that date instead."""
    if floor is None or c.published_at is not None:
        return False
    n = number_id(c.url)
    return n is not None and n < floor


def page_below_floor(urls: list[str], floor: int | None) -> bool:
    """True when a tab page is all old: most of its links carry an id and every id is below the
    floor. One link above the floor (a new story) keeps paging going."""
    if floor is None or not urls:
        return False
    ids = [n for u in urls if (n := number_id(u)) is not None]
    return len(ids) * 2 >= len(urls) and all(n < floor for n in ids)
