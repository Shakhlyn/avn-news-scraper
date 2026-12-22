# Scraping rules

These rules say what the scraper reads, how far back it goes, and what it keeps.
Change the code only together with this file. Settings live in `config/settings.yaml`
and outlets in `config/sources.yaml`. Why each rule exists, and what went wrong without
it, is in [scraping-decisions.md](scraping-decisions.md); update both together.

## Schedule and time window

- The service (`./serve.sh`) runs the job **once a day at 23:30 Asia/Dhaka**, while it is running.
  Nothing on the PC starts it automatically.
- Each run looks back **30 hours** (`window_hours: 30`): from 17:30 the day before to now.
  The 6 hours that overlap the previous run catch stories it missed (published late, or
  listed late). Links the previous run already stored or judged (`seen_urls`) are skipped,
  so the overlap downloads nothing twice and news is not repeated across days.
- **Every run covers only this window**: the daily scrape, a catch-up after the PC was off,
  `./scrape-now.sh` and the API's "scrape now". A missed day is not filled in by the next run.
  For that, run `avn backfill` (older news is only scraped on request), or `avn run --since 54`
  by hand (24 × the days missed + 6).
- Older news (past months, years) is scraped on demand with `avn backfill` (see below).
- An article is stored once. Links that were downloaded and didn't match are remembered
  and not downloaded again.

## What is read for each outlet

Every enabled outlet in `sources.yaml` is read in this order:

1. **Homepage**: all headline links.
2. **Print edition / e-paper**: when the homepage links to an article list of the print
   paper on the outlet's own site, it is read. Examples: `/printversion`, `/print-version`,
   `/printed`, `/todays-paper`, `/epaper/<date>`, "আজকের পত্রিকা", "ছাপা সংস্করণ".
   It is found by the link's path or text.
3. **Every top-level tab** of the main menu: national, international, latest, সারাদেশ,
   politics, sports, etc. They are found from the homepage menu on every run, so new or
   renamed tabs are picked up automatically.
4. **RSS feeds and news sitemaps**, auto-discovered from the homepage and `robots.txt`.
5. Optional **search catch-all** (Bing News RSS), off by default.

### Which menu links count as tabs

A link is scanned as a tab when it:
- is in the site's main menu (`<nav>`, `<header>`, or an element whose class/id has
  "menu"/"nav"), but **not in the footer**;
- is a **top-level** menu item, not an item inside a dropdown under another tab.
  A tab whose item opens a dropdown is still top-level;
- is on the outlet's own host (`epaper.`, `en.` and other subdomains are not tabs);
- looks like a section, not an article: at most 3 path segments, no long number id,
  and a short label (at most 4 words).

These are **never** scanned: tags, topics, videos, photos/galleries, logins/registration,
search, archive, about/contact/privacy/terms, ads, subscriptions, RSS/sitemaps, authors,
podcasts, live, polls, quizzes, horoscope, converters, apps, press releases, jobs.
The full list is `_NOT_SECTION` in `src/avn_scraper/discover/sections.py`. Sections that never
carry our topics are not scanned either (see "Off-topic sections" below).

On a homepage or tab page, links to tag, topic, category, author, video, photo, search and
login pages (`/category/x`, `/category?catid=1`) and page-number links (`?page=2`,
`&pageno=3`) are not taken as articles, so they are neither downloaded nor used as date probes.

Links to the site's own tabs and pages are not taken as articles either: every link in a menu,
the header or the footer whose path is not article-shaped (short, no long number) and whose
text is a tab name (at most 4 words, 30 characters), such as `/science-and-technology`,
`/photos`, `/about-us`, `/privacy-policy`, plus the tabs being scanned and the homepage. A
link under a heading or a headline block (mega-menus and "recent posts" boxes show article
titles), or in a news ticker, is a headline and stays. Tab links are dropped from each tab page
before date probes and paging stops, and from the outlet's links before download; a run
counts them as `tab_links_skipped`.

Tabs listed under `sections:` for an outlet in `sources.yaml` are always scanned as well.
`auto_sections: false` turns auto-detection off for that outlet, so only the listed tabs
are scanned. Use this for outlets whose menu is built by JavaScript (`avn check-sources`
then shows 0 tabs).

### How far each tab is read (pagination)

Each tab (and the print edition) is read page by page, following its "next page" link
(`rel=next`, `?page=N`, `/page/N`). Reading stops at the first of:

1. **Window reached**: most dated items on the page are older than the window. Dates
   come from `<time datetime>` on the page, or else from dates in the article URLs.
   **Regional outlets** mostly show no such dates on their lists (only text like
   "২০ নভেম্বর" or "১ মাস আগে", next to the header's "today" date). For a page without dates,
   the last `sections.date_probe` (3) articles on it are downloaded and their own dates read:
   when all are older than the window, the tab stops. The bottom of the page is checked, not
   the top, because local sites often pin older stories above the newest. Links also on the
   homepage ("latest" / "most read" widgets) are not sampled. Probed articles are not
   downloaded again: an old one keeps only its date (its page is dropped at once and the link
   filtered out) and is remembered in `seen_urls` as `old`, so later runs don't download it
   again; the rest go on to classification. A run counts them as `probed_old_remembered`. Once the links are filtered, the probed
   page of every link that won't be downloaded (known, off-topic, foreign) is dropped too.
2. **Previous run reached**: at least half of the page's links were already seen by an
   earlier run (Postgres `scraper_state` row `listing_seen`), kept 4 days. Since the job runs every
   24 hours, that is where the last run stopped. Dry runs and `check-sources` never update it.
3. **All below the outlet's id floor** (`id_order` outlets only, see below): every article
   number on the page is below the floor, so the page holds only old stories. Links also on
   the homepage don't count. One number above the floor keeps paging going.
4. **No post from the window** (WordPress outlets with a trusted post list, see below): none of
   the page's links (homepage links left out) is on the post list with a date in the window.
   Such a page is judged by the list, never by date probes.
5. **No next page**, or the next page brings no new links.
6. **Safety caps**: `sections.max_pages` (20) pages per tab and `sections.max_per_source`
   (60) tabs per outlet. **Regional outlets read at most `sections.regional_max_pages` (3)
   pages per tab**: their new stories sit on a tab's first pages, and deeper pages hold old
   news (a trace on 2026-11-22 found mkantho paging 11 pages deep and ajkersylhet 15, all
   old stories).

The very first run has no memory yet, so tabs without dates are read to the page cap.

## What gets downloaded and kept

- **Off-topic sections are skipped**: sports, entertainment, lifestyle, technology,
  business/economy, jobs, religion, horoscope, literature and similar (English and Bangla
  section names, `OFF_TOPIC_SECTIONS` in `urls.py`). Their tabs are not scanned and their links
  (`/sports/...`, `/বিনোদন/...`, `/islamic-life/...`) are not downloaded, in the daily run and the
  backfill. Only the section part of the URL counts (`/national/sports-minister-...` is kept),
  and `ict` is not skipped (International Crimes Tribunal). Of 1,337 saved articles, the 7 from
  such sections were all false matches. A run counts them as `off_topic_skipped`.
- **Sections that are not news** are skipped the same way (`NOT_NEWS_SECTIONS` in `urls.py`):
  BSS's `/notice_info/` (official notices, "NOC-10066 (Mr.Md. Abdul Jabber)"). Counted as
  `off_topic_skipped` too.
- **World news only when it is about Bangladesh**: links in world-news sections
  (`international`, `world`, `foreign`, `inter-country`, regions like `asia`, `middle-east`;
  `INTERNATIONAL_SECTIONS` in `urls.py`) are downloaded only when their headline, summary or URL
  names Bangladesh, Bangladeshis, expatriates (`প্রবাসী`) or a Bangladeshi district. That keeps
  Bangladeshis executed or sentenced abroad and Bangladesh at the UN, and drops foreign news
  (62 of 87 saved world-news articles were foreign stories). `country`/`countries` (channel24's
  whole-Bangladesh section) and `probash` are not world news. World tabs are still scanned.
  A run counts the dropped links as `foreign_skipped`. The check sees only what the link
  brings (headline, and a summary from RSS/listings), not the article text.
- **Every article is read**: every new link in the window, from every page of every tab,
  the print edition, RSS and sitemaps, is downloaded once and judged on its full text, so a
  story with a plain headline or deep in the print edition is not missed. Links already
  stored or already judged (`seen_urls`) are not downloaded again.
- **Old links told by their number id** (`id_order: true` outlets only, 22 of them): some
  outlets number articles in publishing order (inqilab `/news/966343`, ntv `/health/news-1825909`).
  The outlet's **floor** is the highest number among its stored articles published
  `id_order.lookback_days` (14) to `id_order.margin_days` (2) before the window. An undated link
  numbered below it was published even earlier: it is not downloaded, and a run counts it per
  outlet as `id_too_old` (floors in `id_floors`). It is **not** written to `seen_urls`, so a wrong
  floor costs one run, never the article. A link with its own date (feed, sitemap, listing) is
  judged by that date. No article in that span = no floor = nothing skipped. The number is the
  last run of 4+ ASCII digits in the path, date parts (`/2026/11/24/`) left out.
  **Which outlets:** only those checked on our own stored articles: at least 90% of their links
  carry a number, at least 10 dated articles checked, and the rule simulated on every one of them
  skips none that was in its window. Outlets that failed (tbsnews, dailystar, bangla_dailystar,
  bangla_tribune_dt, bss, nayadiganta, purbokone) or have too few articles stay on the usual way.
  Re-run the check before adding an outlet.
- **Dates from a WordPress outlet's own post list** (`wp_list`, on by default): when the homepage
  advertises the WordPress REST API (`<link rel="https://api.w.org/">`, on the outlet's own site),
  `/wp/v2/posts?_fields=link,date_gmt` is read newest first, `wp_list.per_page` (50) posts per
  request, until a post is older than the window start (at most `wp_list.max_pages`, 4). Links
  on the list get its date (an old one is then left out before download). The list is **trusted**
  only when it reaches past the window start and at least half of its `homepage_sample` (10)
  newest posts are on the homepage. Then an undated link shaped like the outlet's posts (same
  path depth and first folder) but not on the list was not published in the window: it is not
  downloaded (`wp_unlisted_skipped`), and tab pages are judged by the list instead of date
  probes. Links of another shape (pages, other post types) are read the usual way. A refusal
  (robots.txt, 401/403/429, challenge, not a post list) on the first request means no list for
  that outlet for `wp_list.recheck_days` (30), in `scraper_state` row `wp_api`; no retries. A run
  shows `wp_list` (`trusted`, `not used`, `refused`) and `wp_dated` in each outlet's counts.
  `wp_list: false` on an outlet turns it off.
- **Keyword pre-filter (off)**: `prefilter: true` in `settings.yaml` (or `avn run --prefilter`)
  downloads only links whose headline, summary or URL contains a keyword from
  `config/keywords.yaml`. Faster, but misses stories whose headline has no keyword.
- **No per-outlet cap**: `max_articles_per_source` is empty, so every article is downloaded.
  Set a number to cap downloads per outlet per run (newest kept). Articles a cap leaves out
  are counted in the run's stats as `capped` and logged as a warning.
- **Download order and memory** (daily run and backfill): links are taken one site at a time
  in turn (site A's 1st, B's 1st, C's 1st, A's 2nd, ...) by 256 download workers, and each
  page is judged and saved as soon as it arrives, then dropped. At most 256 + 128 pages are in
  memory at once: when judging is slower than downloading, the workers wait instead of piling
  up pages. Each site's own pace (`per_host_delay`) is unchanged.
- **Classification**: the full text is scored against `keywords.yaml`. An article is kept
  only if it qualifies for a category. A strong term is required, and weak terms only add
  score.
- **Date check**: an article published before the 30-hour window is dropped, even if a
  link to it was found. The page's **headline** is found first: the `<h1>` or heading-like
  element (outside menus) whose text starts like the page's `og:title`/`<title>` (site name after
  `|`, `–`, `-`, `»` cut off), else the longest `<h1>`. Pages carry `<h1>`s for "Share", comments
  or the author; some themes have none (`h2.post-title`, `div.single-page-title`) or wrap the
  headline in a link to the page itself. The date is then read in this order:
  1. JSON-LD `datePublished` (of the article, not the web page), publication meta tags
     (`article:published_time`, `pubdate`, ...), `itemprop="datePublished"`, then a `<time>` in
     the headline's block (3 levels up), closest to the headline, never inside a news card,
     teaser, related, latest, popular or sidebar block (The Daily Star's story `<article>` also
     holds its latest-news cards). Date fields written in Bangla ("১৭:২৫, ২২ নভেম্বর ২০২৬",
     "২২-১১-২০২৬ ০৩:১৫:৫০ অপরাহ্ন") are read with their time (পূর্বাহ্ন/সকাল/ভোর/এএম = am,
     অপরাহ্ন/দুপুর/বিকাল/সন্ধ্যা/পিএম = pm, রাত from 6 = pm).
  2. A date written out by the headline, in Bangla or English digits and month names
     ("December 24, 2024", "২৪ ডিসেম্বর ২০২৪", "নভেম্বর ১১, ২০২৬", "৫ ঘণ্টা আগে"): (a) in the
     headline's block (3 levels up) or the text right after it, in an element named like a
     date/meta line or after a "published"/"uploaded" label, which may also give a numeric
     day-first or year-first date ("প্রকাশিত: ২৭/১০/২০২৬", "আপলোড সময় : ২২-১১-২০২৬",
     "আপলোড তারিখঃ ১২-০৯-২০২৬ ইং", "প্রকাশিত: ২০২৪-০২-১৬"; `ঃ` is a colon; the date may be in a child
     of the label or beside a label in its own `<b>`/`<span>`; "১১-০৬-২০২২ ... প্রকাশিত হয়েছে" with
     the label after); (b) a labelled publish line up to 6 levels up (a reporter column beside
     the headline), the closest to the headline, outside teaser cards; (c) a line that is only a
     date (weekday, time, "ইং" allowed) in the headline's block or within 300 characters after
     it, or the last part of a byline ("… / নিজস্ব প্রতিবেদক / ২২ নভেম্বর ২০২৬"); (d) only then
     an "updated" line ("আপডেট সময় : ...", "আপডেট করা হয়েছে : ০৫-১১-২০২৬").
  3. A `<time>` elsewhere in the story's `<article>`; the first `<time>` on the page only when no
     headline was found.
  4. The day in the URL (`/2026/11/11/`).
  5. trafilatura's guess, unless it is a bare "today" (the header clock) or outside the URL's
     month (`/2026/11/...` guessed as 2023): then no date, and a saved article gets the scrape
     date.
  Never used: the masthead's "today" (a date-only line with today's date above the headline,
  lines with the Bangla/Hijri date), a live clock (today's date with a time within 30 minutes
  of reading the page), modified/updated meta tags (an old story edited today does not pass),
  and a site-wide JSON-LD block (its page is the homepage, or its headline is the outlet name).
  A time without an offset is Dhaka time. A full timestamp beats a bare day. When the only
  date is a bare day (no time, or exactly 00:00:00), it is compared by day in Dhaka: a story
  dated with yesterday's day is kept, not dropped as "before 17:30".
- **Blocked pages** (403, 404, robots.txt) are judged on the headline and summary we already
  have. If they match, they are saved with `body_missing = 1`, and they are not retried.
  **Temporary failures** (timeouts, 5xx) are retried on the next run.

## Politeness and safety

- `robots.txt` is respected. Requests to each site go one at a time, `per_host_delay`
  (1 s) apart plus a random 0–50% (`per_host_jitter`), with retries.
- Only public addresses are fetched, and response size is capped (`fetch.py`).
- **Dead sites:** after `error_threshold` (5) timeouts or connection errors in a row (each
  retry counts), the site gets no more requests this run, so one site that never answers
  can't hold up the whole run (each try waits up to `timeout_seconds`, 25 s). There's no
  cooldown: the next run tries it again, and its articles are retried then.
- **Hard limit per request:** one request (redirects and the whole page) gets at most
  `request_deadline_seconds` (180 s), then it counts as a timeout. `timeout_seconds` only
  limits each wait for data, so without this a site that trickles data, or a stuck
  connection, could hang the run. It is per page, not per outlet, so a slow outlet with many
  pages is never cut short.

## Blocks: never get the IP banned

A banned IP also stops every later test, so the scraper backs off before a site escalates.

- **Block answers** are 403, 429, and bot-challenge pages (Cloudflare "Just a moment",
  `cf-mitigated` header, "Bot Verification", even when sent with status 200).
- **Slow down:** each block answer pushes that site's next request back (10 s, then 20 s).
  A 429 waits out its `Retry-After`.
- **Stop:** after `block_threshold` (3) block answers in a row, the site gets no more
  requests this run. A 429 asking to wait more than `max_retry_after` (120 s) stops it at once.
- **Cooldown:** a stopped site is saved in Postgres (`scraper_state` row `host_blocks`) and left
  alone for `block_cooldown_hours` (12). `avn run`, dry runs and `check-sources` all skip it and
  print "Not fetched". Delete its entry to retry sooner, but only after fixing the cause:
  `UPDATE scraper_state SET data = data - '<host>' WHERE name = 'host_blocks'`.
- A challenge or 429 is temporary (the site refused us, not the page), so those articles
  retry next run. A plain 403 stays a permanent failure for that page.
- **Chrome fingerprint:** Cloudflare challenges Python HTTP clients by their TLS fingerprint
  whatever the User-Agent. Outlets with `fetch: impersonate` in `sources.yaml` are fetched
  through curl_cffi with a Chrome fingerprint and browser headers (Referer = the homepage),
  at least `impersonate_delay` (3 s) apart. The same address, redirect and size checks
  apply, and `robots.txt` is still read as `AVNNewsScraper`.
- Outlets whose blocks a fingerprint doesn't fix are `enabled: false`, with the reason as
  a comment in `sources.yaml`.
- **Time limits, so nothing hangs:** each request `request_deadline_seconds` (180 s); each
  **regional** paper's tab paging `sections.regional_budget_minutes` (5 min; then no new tab
  page, what was found is kept and its feeds, sitemaps and articles are still read). National
  papers (and online, TV, agency) have no budget and always finish, short of errors or blocks; the whole run
  `max_run_minutes` (180 min; then it stops, saved articles stay, no run record, so the next run
  looks back further). Postgres cancels a scrape query after 10 min and an API query after
  30 s (a stuck lock fails with an error instead of hanging).
- **Progress:** a run (and the service's daily scrape) logs a line every `progress_seconds`
  (60 s), national and regional apart: outlets scanned or articles downloaded so far out of
  the total and requests sent, then failed attempts, sites stopped, and time taken. A full run takes about 40 min at near 0% CPU, and
  the block log only records failures, so this line is how to tell slow from stuck.
- **Block log (permanent, in Postgres):** successful requests are only counted. Each scrape
  (run, dry run, `check-sources`, backfill) appends to a staging file named after the scrape's
  day and start time in Asia/Dhaka, `data/logs/blocks/2026-11-18/085935_run.jsonl`. It holds
  `run_start` (window, machine, git commit, settings), one `request` line per block,
  timeout/connection error or 5xx (the first 2 block pages per host in `sample_html`),
  `host_stopped` when the breaker trips, and a `run_end` per-host summary. Every line also
  has `scrape_date` and `run_id` (UTC start). Nothing is written to Postgres during a scrape.
  At its end, every finished file not yet imported goes in, in one transaction, and is then
  deleted: `block_log_runs` gets every line in `raw`, `block_log_hosts` the per-host summary,
  and `block_log_events` one row per failure with its block page (the table to analyse). If
  Postgres is down the file stays, and the next scrape or `avn sync-block-logs` imports it.
  `avn block-report [--days N] [--host H]` summarises what is in Postgres.
- **Run record:** each run's stats go to the `runs` table only (no JSON file).
- **Caches between runs** live in Postgres, table `scraper_state`, one row each: `endpoints`
  (feeds and sitemaps found per outlet), `listing_seen`, `wp_api`, `host_blocks`. Each read
  or write uses a short connection of its own; if Postgres can't be reached the run starts
  with an empty cache and skips the save, with a warning (costs extra requests, never the
  run).
- To diagnose a site, probe it with a handful of spaced requests, never a crawl: a 403 with
  `cf-mitigated: challenge` means try `fetch: impersonate`; a challenge even then needs a
  real browser (not built); a timeout or 403 only from one machine means an IP block.

## Backfill: past months or days (`avn backfill`)

The daily run only looks back 30 hours. Past months or days are scraped on demand:

```
avn backfill 2024-08-05               # one day
avn backfill 2024-08-01..2024-08-07   # a range of days (one period, at most 31 days)
avn backfill 2024-08-q1               # a quarter of a month: q1 = days 1-7, q2 = 8-15,
                                      # q3 = 16-23, q4 = 24 to the end (q1..q2 = days 1-15)
avn backfill 2025-05                  # one month
avn backfill 2025-05 2025-08          # several months
avn backfill 2025-01..2025-06         # a range
avn backfill 2025                     # a whole year (this year: up to yesterday)
avn backfill 2024-11..2026-10 --sources prothomalo,samakal --dry-run
avn backfill --status                 # what is done, partial, left to retry
```

- **Days instead of months** send far fewer requests: outlets with one sitemap file per day
  have only those days' files read, and from monthly, yearly or WordPress files only entries
  dated in the period are taken (an entry's `lastmod` may be up to 2 days after a single day,
  or up to the period's length, because edits move it later). Days must be before today.
  A day range is one period: progress, the run record and the log are for the whole range.
- **Where old articles come from:** each outlet's archive sitemaps, found from `robots.txt`
  (or `/sitemap.xml`). Outlets split them by date: one file per day
  (`sitemap-daily-2025-05-01.xml`, `daily-sitemap/2025-05-01/sitemap.xml`), per month
  (`2025-05-01.xml`, `archive_2025-05-01.xml`) or per year (`sitemaps/2025/sitemap-2025-1.xml`).
  The index usually lists only recent files, so the URL pattern is learned from those and
  filled in for the month asked for (`discover/archive.py`). WordPress-style numbered files
  (`post-sitemap12.xml`, numbered oldest first) are found by binary search: a file whose
  earliest entry is at or after the period's end plus the `lastmod` slack holds nothing for
  it, so the newest file that can is found in about log2(n) reads. From there files are read
  backwards, stopping at the first one older than the period. If a probed file fails or is
  empty, the series is read from the newest file instead. Homepages, tabs and RSS are not used: they only show recent news.
- **Which entries:** entries of a file named after the month all belong to it. In yearly and
  WordPress files, an entry is kept when its `lastmod` is in the month or up to 31 days after
  (an article edited much later can be missed). The article's own date then decides: one
  published more than a day outside the month is not saved.
- **Headline pre-filter (default):** only links whose sitemap headline (`news:title`) or headline
  slug in the URL (`.../3-banks-get-emergency-funds-3789026`, Bangla slugs too) has a keyword are
  downloaded. Faster, but it loses stories with plain headlines (The Daily Star's "Shot, maimed
  and left to suffer", 2026-12-08, about kneecapping); each run counts the links it left out per
  outlet as `headline_skipped`. Entries with neither (URL ends in an id, like Prothom Alo's
  `/uyrdgbm7hw`) are downloaded with `backfill.untitled: download` (default) or left out with
  `skip` (`--untitled`).
- **`--full-articles`** turns the pre-filter off for that run: every new link is downloaded and
  judged on its full text, like the daily run. Only matching articles are saved.
- **Never downloaded, in either mode:** links already stored or judged, off-topic sections, world
  news not about Bangladesh, and untitled links in video, photo, gallery, live, podcast and
  horoscope sections.
- **Same rules as the daily run** after that: classification, aliases, districts, story
  clusters (against articles published within 3 days), raw page storage. No per-outlet cap.
  Links an earlier daily run skipped only for being too old are not skipped here, and the
  backfill never marks a link as too old.
- **Politeness:** one site at a time is read `backfill.per_host_delay` (2 s, plus jitter)
  apart, slower than the daily run because a backfill runs for hours. Outlets in
  `backfill.fast_sources` (nayadiganta, prothomalo, dhakapost, bonikbarta: zero blocks in the
  block log) are read `backfill.fast_delay` (1 s, plus jitter) apart instead: their homepage
  host only, never below `http.per_host_delay`, never a `fetch: impersonate` outlet (those stay
  at 3 s). Take a site off the list at its first block.
- **Stricter breaker:** a backfill stops a site after `backfill.block_threshold` (2) block
  answers **in the run**, not only in a row (an answer in between doesn't reset the count),
  then the usual 12-hour cooldown. Slow-down on each block, `Retry-After` and the Chrome
  fingerprint apply as in the daily run. Each period is one run in the block log
  (`<time>_backfill.jsonl`).
- **Downloads start per outlet:** an outlet's links are selected and queued for download as
  soon as its own sitemaps are read, not after every outlet's (one slow WordPress series held
  all downloads for 31 minutes). Pace per site is unchanged. Periods still run one after
  another. A link listed by two outlets is downloaded for the one whose sitemaps finished first.
- **Progress:** a backfill logs the daily run's progress line every
  `backfill.progress_seconds` (300 s): `2024-06 articles downloaded`, done out of the total so
  far per group (the total grows while sitemaps are read) with requests sent,
  `sitemaps read: k/n outlets` until all are read, articles saved, failed attempts, sites
  stopped, the 3 outlets with the most left and time taken. The `N candidates, K known, M to
  download` line comes when the last outlet's sitemaps are read. Each period ends with a
  `download done:` line. `--status` shows a period only once it ends.
- **Next to the daily run:** a backfill has its own lock (Postgres advisory lock `backfill`,
  one at a time). While the daily scrape or `avn run` holds the run lock it pauses, so the two never hit a
  site together. Backfill runs are saved in `runs` with `stats.backfill`, and never count as
  the daily run (the scheduler ignores them).
- **Outlets without dates are skipped:** many local outlets' sitemaps list articles with no
  `lastmod` and no date in the file name, so no month can be picked. After the first such
  file the rest of the series is not read, and the outlet is `no_archive` (layout `undated`).
  The daily run still reads them.
- **Resuming:** progress is kept per outlet and period (`month` = first day, `until` = last day)
  in `backfill_progress`: `done`,
  `no_archive` (no dated sitemaps found, or entries without dates: nothing to do), `partial` (the site was stopped or
  on cooldown, downloads failed temporarily, or the month isn't over) or `failed` (sitemap
  not reachable). Articles are saved one by one. Run the same command again: `done` and
  `no_archive` are skipped, the rest retried, known links not downloaded again. `--redo`
  repeats done periods.
- **Not possible from sitemaps (2026-11 probe):** janakantha, ntv, observerbd, unb, rtv and
  ekhontv have no sitemap; jamunatv and dailysun daily sitemaps list `#` instead of links;
  gramerkagoj's article sitemaps carry no dates.
- **Cost:** a big outlet has 100-300 articles a day. By default only headline hits and untitled
  links are downloaded: a month takes about 3-5 hours. With `--full-articles` every one is (about
  3,000-12,000 a month per outlet at 2 s each, all outlets in parallel): about 10-12 hours a month,
  set by the busiest outlet (tbsnews, ~3.5-4 s a request with download time); a quarter-month
  about 3, with about 3,000 requests per site, within what sites have already taken from us in one
  run without blocking (up to ~4,500). Try one period with `--dry-run` before a long range.
- **Recovering what the pre-filter left out:** a finished period counts as done in either mode, so
  use `avn backfill <periods> --full-articles --redo`. Links already saved or judged are known and
  skipped. After an interrupted `--full-articles` run, repeat it with the flag: without it, the
  outlets left are done on headlines only.

## Known limits

- **Image-only e-papers** (`epaper.*` sites showing scanned page images, e.g. Samakal,
  Ittefaq, Janakantha) are not read: there is no text to match without OCR. Most print
  articles are also published on the website, where the tabs and sitemaps find them.
- E-papers blocked by `robots.txt` (Prothom Alo, New Age) or that need JavaScript
  (Dhaka Tribune) are not read.
- "Load more" buttons driven by JavaScript are not followed. Only real next-page links are.
- Some menus put sub-tabs at the top level, so a few sub-tabs get scanned. That costs only
  extra page requests.
- A headline without any keyword, from a site that gives no summary, can be missed by
  the headline pre-filter: on by default in a backfill (`--full-articles` turns it off), off by
  default in the daily run (`prefilter` setting).

## Checking

- `avn check-sources [--sources a,b] -v` shows per outlet: homepage links, tabs/pages
  scanned, links from tabs, RSS, sitemap, and the tab list.
- `avn run --dry-run` does everything except saving.
