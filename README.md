# AVN News Scraper

Every night at 23:30 (Bangladesh time) this tool reads about 210 Bangladeshi newspapers,
TV news sites and local papers, in Bangla and English, and keeps only the stories about:

| Category key | Topic |
|---|---|
| `extrajudicial_killing` | Extrajudicial killing (crossfire / "gunfight") |
| `border_killing` | Border killing (BSF) |
| `enforced_disappearance` | Enforced disappearance (গুম, Aynaghar) |
| `custodial_torture_death` | Custodial torture and death |
| `kneecapping` | Kneecapping (shooting in the leg) |
| `death_penalty` | Death penalty |
| `digital_security_act` | Digital Security Act / Cyber Security Act and Ordinance / ICT Act |
| `july_uprising` | July uprising ("July 36") |

Matching stories are saved to a Postgres database with their full text. A small web
service serves them to the AVN website's `/dashboard`.

## Setup (once)

You need a Linux or macOS computer (on Windows, install
[WSL](https://learn.microsoft.com/windows/wsl/install) and do everything inside its
Ubuntu terminal). You type the commands below into a terminal.

**1. Install Docker.** It runs the database for you; you don't need to learn it.

- Mac or Windows: install [Docker Desktop](https://docs.docker.com/get-docker/) and open
  it once. Wait until it says it is running.
- Linux (Ubuntu): install [Docker Engine](https://docs.docker.com/engine/install/ubuntu/),
  then let your user run it without sudo, and log out and back in:

  ```bash
  sudo usermod -aG docker $USER
  ```

Check it: `docker run --rm hello-world` should print "Hello from Docker!".

**2. Install uv** (it installs the right Python for you), then open a new terminal:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

**3. Get the code.** Ask the owner for access to the GitHub repository first.

```bash
git clone git@github.com:Shakhlyn/avn-news-scraper.git
cd avn-news-scraper
```

**4. Run the setup:**

```bash
./setup.sh
```

It takes a few minutes the first time, and you can run it again at any time: it only does
what is still missing. It:

1. installs Python 3.14.5 and the scraper into `.venv/`;
2. writes your settings file `.env` with a new random database password (keep `.env` to
   yourself; it is never put in git);
3. creates the database in Docker (container `avn-postgres`, on this PC only, port 5435;
   the data is kept in the Docker volume `avn_pgdata`, so it survives restarts);
4. creates the tables.

If something is missing (Docker not running, no permission, port taken), it stops and
says what to do. Fix that and run `./setup.sh` again.

**5. Check that it works:**

```bash
.venv/bin/python -m pytest -q                          # the tests, about 2 minutes; all should pass
.venv/bin/avn check-sources --sources prothomalo -v    # can we reach a news site?
.venv/bin/avn run --dry-run --sources prothomalo       # a test scrape that saves nothing
```

Tip: run `source .venv/bin/activate` in each new terminal, and you can type `avn` instead
of `.venv/bin/avn`.

**The settings file.** Everything the scraper needs to know about your PC is in `.env`;
nothing is written in the code. `.env.example` explains each line. The ones that matter:

| Setting | What it is |
|---|---|
| `DATABASE_URL` | Where the database is, with user and password |
| `TEST_DATABASE_URL` | The database the tests use (always your own, never a shared one) |
| `AVN_DB_PASSWORD` | The password the Docker database was created with (the same as in the URLs) |
| `AVN_DB_CONTAINER` | The Docker container `./serve.sh` and `./scrape-now.sh` start if it is stopped |

**Using a hosted database instead of Docker.** Put the URL your provider gives you in
`DATABASE_URL` (add `?sslmode=require` if it asks for SSL), set `AVN_DB_CONTAINER=` (empty),
and run `./setup.sh`: it then skips Docker and only creates the tables. Keep
`TEST_DATABASE_URL` on a database of your own.

## Everyday use

**Start the service** (and leave the terminal open):

```bash
./serve.sh
```

It starts Docker's database if it is stopped (Docker itself must be running), then runs the web API on `http://127.0.0.1:8100` and
scrapes every night at 23:30. Each scrape looks back 30 hours. The 6 hours that overlap
the previous night catch late stories, and anything already saved is skipped. If the PC
was off at 23:30, it scrapes as soon as you start it, still looking back 30 hours: days the
PC was off are not filled in. Older news is only scraped with `avn backfill`.

Nothing starts it for you: no cron, no system service. You start it yourself.

**Scrape right now**, without the service:

```bash
./scrape-now.sh                        # looks back 30 hours, like the daily scrape
avn run --dry-run                      # try it: shows what would be saved, saves nothing
```

Only one scrape runs at a time. If the service is already scraping, these say so and
stop. A full scrape of all outlets can take up to an hour.

**Scrape older news (backfill).** The daily scrape never goes further back than 30 hours.
To get past days, months or years, use `avn backfill`. It reads each outlet's archive
sitemaps, not homepages or feeds:

```bash
avn backfill 2024-08-05                # one day
avn backfill 2024-08-01..2024-08-07    # a range of days (at most 31)
avn backfill 2024-08-q1                # a quarter of a month: q1 = days 1-7, q2 = 8-15,
                                       #   q3 = 16-23, q4 = 24 to the end
avn backfill 2025-05                   # one month
avn backfill 2025-05 2025-08           # several months
avn backfill 2025-01..2025-06          # a range of months
avn backfill 2025                      # a whole year (this year: up to yesterday)
avn backfill 2025-05 --sources prothomalo,samakal --dry-run
avn backfill --status                  # what is done, partial, or left to retry
```

- **Start small.** A day takes minutes, a month hours. Days and quarters send far fewer
  requests to each site than whole months, so prefer them. Run with `--dry-run` first: it
  shows what would be saved and saves nothing.
- **It resumes.** Progress is kept per outlet and period. If a backfill stops, run the same
  command again: finished outlets are skipped, the rest retried, and nothing is downloaded
  twice. `--redo` repeats periods that are already done. Asking for the same days as a
  range or as a quarter counts as the same period, but a finished day doesn't mark its
  whole month as done.
- **By default it filters on headlines.** Only links whose headline (or the words in the URL)
  has a keyword are downloaded. A month takes about 3-5 hours, but a story with a plain
  headline is missed. The summary shows how many links were not read.
- **`--full-articles` reads everything.** Every new link in the period is downloaded and its
  full text checked; only articles that match are saved. A month takes about 10-12 hours (a
  quarter-month about 3).
- **To recover missed stories in a finished period,** add `--redo`. Links already saved or
  checked are skipped, so only the ones left out before are downloaded:

  ```bash
  avn backfill 2026-10-q1 --full-articles          # a new period
  avn backfill 2026-10-q1 --full-articles --redo   # a period already backfilled
  ```
- **It's slower and politer than the daily scrape** (2 seconds between requests to a site),
  because it runs for hours. Only one backfill runs at a time, and it pauses while the
  daily scrape runs.
- **Stories with no headline in the sitemap** have to be downloaded to be judged. That's
  the default; `--untitled skip` leaves them out (faster, but misses some).
- **Some outlets can't be backfilled:** those with no sitemap, or with sitemaps that carry no
  dates (many local papers). `--status` shows them as `no_archive`.

Backfill runs are listed with the other runs in the `runs` table, with `stats.backfill`
naming the period. The full rules are in
[docs/scraping-rules.md](docs/scraping-rules.md#backfill-past-months-or-days-avn-backfill).

## Where the results are

Everything is in Postgres; there are no CSV or Excel files. Start with the view `v_matches`
(one row per article and category).

```sql
-- how many stories per day and topic
SELECT published_date, category, count(DISTINCT article_id) FROM v_matches GROUP BY 1, 2;

-- search (Bangla or English)
SELECT published_date, source_name, title FROM articles WHERE title ILIKE '%আয়নাঘর%' OR body ILIKE '%আয়নাঘর%';

-- mark a wrong match
INSERT INTO review(article_id, verified, notes) VALUES ('<id>', 0, 'not relevant')
ON CONFLICT (article_id) DO UPDATE SET verified = excluded.verified, notes = excluded.notes;
```

To connect with a database tool (DBeaver, psql, ...): host `localhost`, port `5435`,
database `avndb`, user `avn`, and the password in `.env` (`AVN_DB_PASSWORD`).

## Commands

| Command | Does |
|---|---|
| `avn run` | Scrape now (`--dry-run` to save nothing, `--since 72` to look back 72 h, `--sources a,b` for some outlets only) |
| `avn backfill 2025-05` | Scrape a past month (also `2025-01..2025-06` or `2025`), or days: `2024-08-05`, `2024-08-01..2024-08-07` (at most 31), `2024-08-q1` (a quarter of a month). A month takes hours, a day minutes; try `--dry-run` first. `--status` shows progress |
| `avn check-sources` | Which outlets work, and how we read them (`--refresh` to look for feeds again) |
| `avn reclassify` | Re-apply the keywords to stored articles (no internet needed) |
| `avn stats` | Counts per category and outlet |
| `avn block-report` | Which sites block us, and how |
| `avn migrate` | Create or update the database tables |
| `avn serve` | The service (`./serve.sh` does this, after starting the database) |

## Common tasks

**Add a news site.** Add a line to `config/sources.yaml` with an `id`, `name`,
`language`, `type` and `homepage` (copy a line next to it). Feeds and section pages are
found by themselves. Then check it: `avn check-sources --sources <id> -v`.

**Fix wrong or missed matches.** Edit `config/keywords.yaml`, then run `avn reclassify`.
Each category has:

- **strong** terms: one is enough to match
- **weak** terms: they add to the score but never match alone ("নিখোঁজ" is in many
  drowning stories, so it only counts next to a strong term like "গুম")
- **exclude** terms: they veto the category

Write a term once. Bangla digits, joiners and spellings are evened out, and suffixes are
matched (গুলি also finds গুলিতে). Start a term with `re:` for a regular expression.
`reclassify` only re-labels stored articles. To find articles a new keyword would have
caught, run `avn run --since 72`. Add a sample sentence to `tests/test_classify.py` for
every fix.

**Change the time or the look-back.** `daily_at` and `window_hours` in
`config/settings.yaml`. Restart `./serve.sh` afterwards.

## When something goes wrong

| You see | Do this |
|---|---|
| `Docker is not running` | Start Docker (open Docker Desktop, or `sudo systemctl start docker` on Linux), then try again. |
| `permission denied` from Docker | Run `sudo usermod -aG docker $USER`, log out and back in, then run `./setup.sh` again. |
| `No avn-postgres container` | Run `./setup.sh`. |
| `port is already allocated` (5435) | Another program uses port 5435. Stop it, then run `./setup.sh` again. |
| `password authentication failed` | The password in `DATABASE_URL` is not the one the database was created with. Put the old one back in `.env` (the database keeps the password it was created with). |
| The service won't start and names `CORS_ORIGINS`, `ALLOWED_HOSTS` or `DB_POOL_MAX` | Your `.env` is missing that line. Copy it from `.env.example`. |
| `... keeps refusing us ... none for 12 h` | That site blocked us, so it's left alone for 12 hours to protect our IP. This is normal. To retry sooner, delete its entry: `UPDATE scraper_state SET data = data - '<host>' WHERE name = 'host_blocks'`. |
| `... is not answering ...` | The site timed out 5 times in a row and is skipped for this scrape only. |
| Tests fail with `set TEST_DATABASE_URL` | Add it to `.env` (copy the line from `.env.example`), with the database running. |
| A story you expected is missing | Check the outlet with `avn check-sources --sources <id> -v`, then the keywords. |

Each scrape's record is in the `runs` table, and every block in `block_log_events` (`avn block-report` sums them up).

## How it works

1. **Find links.** For each outlet in `config/sources.yaml`: homepage, section tabs, print
   edition, RSS feeds and news sitemaps, each read back to 30 hours ago.
2. **Download.** Every new link is downloaded once. Each site gets one request at a time,
   1 to 1.5 seconds apart, and `robots.txt` is respected. A site that starts blocking us
   is stopped for 12 hours. Sites behind Cloudflare (`fetch: impersonate` in
   `sources.yaml`) are fetched looking like Chrome.
3. **Read.** The article text, date and author are pulled out of the page.
4. **Match.** The text is scored against `config/keywords.yaml`.
5. **Save.** Matches go to Postgres, and the original page to `data/raw/` (gzipped). The
   same story from different outlets gets the same `story_cluster_id`, and the district is
   guessed from the text.

Links checked once are remembered, so they're never downloaded twice. If a page can't be
downloaded, a permanent refusal (403, 404) is judged on its headline alone. A temporary
one (timeout, server error) is tried again next scrape.

The exact rules (what's read, where paging stops, how blocks are handled) are in
[docs/scraping-rules.md](docs/scraping-rules.md).

## The web service

The AVN site's `/dashboard` (run with `npm run dev` in the avn repo) reads this service.
Interactive API docs are at `http://127.0.0.1:8100/docs`.

| Route | Does |
|---|---|
| `GET /api/v1/news` | Stories (`from`, `to`, `source`, `topic`, `q`, `page`, `limit`) |
| `GET /api/v1/accepted` | Stories the team accepted |
| `POST /api/v1/accepted` | Accept a story: `{"id": "<story id>"}` |
| `DELETE /api/v1/accepted/<id>` | Withdraw a story |
| `POST /api/v1/scrape` / `GET /api/v1/scrape` | Start a scrape / see how it's going |
| `GET /api/v1/runs` | Recent scrapes |
| `GET /api/v1/health` | Is the service and database OK |

The settings in `.env`:

- **`AVN_REVIEW=on`:** all news, accepting, and manual scrapes (like staging). Leave it
  empty for read-only, accepted stories only (like production).
- **`CORS_ORIGINS`:** the websites allowed to call the API.
- **`ALLOWED_HOSTS`:** the names the service answers to.
- **`DB_POOL_MAX`:** the most database connections the API holds at once.

The service only listens on localhost. Writes need a same-site `Origin` header, and
requests are rate-limited. To start a scrape through the API:

```bash
curl -X POST -H 'Origin: http://127.0.0.1:8100' http://127.0.0.1:8100/api/v1/scrape
```

## Running in Docker or the cloud

The `Dockerfile` builds an image that runs one scrape and exits. It needs a reachable
Postgres, and a volume for `data/`:

```bash
docker network create avnnet          # once
docker network connect avnnet avn-postgres
docker build -t avn-news-scraper .
docker run --rm --network avnnet -v "$PWD/data:/app/data" \
  -e DATABASE_URL=postgresql://avn:<password>@avn-postgres:5432/avndb avn-news-scraper run
```

From another container, the database port is 5432, not 5435. The same image works on
Cloudflare Containers (with a Cron Trigger `30 17 * * *`, which is 23:30 in Dhaka),
GitHub Actions or any VPS. Plain Cloudflare Workers can't run it.

## Project layout

```
setup.sh           one-time setup (./setup.sh)
compose.yaml       the database in Docker
serve.sh           start the service; scrape-now.sh: scrape once
config/            settings.yaml, sources.yaml (outlets), keywords.yaml
data/              raw pages, block-log staging files until imported (not in git)
docs/              scraping-rules.md
src/avn_scraper/
  cli.py           the `avn` command
  main.py          the web service (FastAPI)
  api/             routes, under /api/v1
  core/            settings, database pool, rate limits, security
  repositories/    SQL
  services/        scrape manager, nightly scheduler
  scraper/         the scraping engine: discover/, fetch.py, extract.py, classify.py, pipeline.py, ...
  migrations/      the database tables (`avn migrate`)
tests/
```
