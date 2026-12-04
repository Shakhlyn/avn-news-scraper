#!/usr/bin/env bash
# One-time setup, safe to run again: installs Python and the scraper, writes .env with a
# new database password, starts the database in Docker, and creates the tables.
# Stops with what to do if something is missing. Nothing it does needs sudo.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
fail() { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

# --- 1. tools -------------------------------------------------------------------------
say "Checking tools"
command -v git >/dev/null || fail "git is not installed. Install it, then run ./setup.sh again."
command -v uv >/dev/null || fail "uv is not installed. Install it with:
    curl -LsSf https://astral.sh/uv/install.sh | sh
then open a new terminal and run ./setup.sh again."
echo "git and uv found."

# --- 2. Python and the scraper --------------------------------------------------------
say "Installing Python 3.14.5 and the scraper (the first time takes a few minutes)"
if [ ! -x .venv/bin/python ]; then
  uv venv --python 3.14.5 .venv
fi
uv pip install --python .venv/bin/python -e ".[dev]"

# --- 3. settings file -----------------------------------------------------------------
say "Settings file (.env)"
if [ ! -f .env ]; then
  # A new random password, written everywhere .env.example says CHANGE_ME.
  .venv/bin/python - <<'EOF'
import pathlib, secrets
text = pathlib.Path(".env.example").read_text(encoding="utf-8")
pathlib.Path(".env").write_text(text.replace("CHANGE_ME", secrets.token_hex(16)), encoding="utf-8")
EOF
  chmod 600 .env
  echo "Created .env with a new database password (only you can read it)."
elif grep -q CHANGE_ME .env; then
  fail ".env still has CHANGE_ME in it. Put your database password there, or delete .env
and run ./setup.sh again to get a new one."
else
  echo ".env exists; left as it is."
fi

# --- 4. database ----------------------------------------------------------------------
if [ -n "${AVN_DB_CONTAINER+set}" ]; then
  CONTAINER=$AVN_DB_CONTAINER
elif grep -q '^AVN_DB_CONTAINER=' .env; then
  CONTAINER=$(sed -n 's/^AVN_DB_CONTAINER=//p' .env | tail -n 1 | tr -d "\"' \r")
else
  CONTAINER=avn-postgres
fi

if [ -z "$CONTAINER" ]; then
  say "Database: AVN_DB_CONTAINER is empty, so DATABASE_URL in .env is used as it is (no Docker)"
else
  say "Database: Docker container $CONTAINER"
  command -v docker >/dev/null || fail "Docker is not installed. Install Docker Desktop (Mac, Windows)
or Docker Engine (Linux): https://docs.docker.com/get-docker/ . Then run ./setup.sh again."
  if ! out=$(docker info 2>&1); then
    if printf '%s' "$out" | grep -qi "permission denied"; then
      fail "Docker is installed, but your user may not use it. Run:
    sudo usermod -aG docker \$USER
then log out and back in (or restart), and run ./setup.sh again."
    fi
    fail "Docker is not running. Start Docker (Docker Desktop, or: sudo systemctl start docker),
wait until it is ready, then run ./setup.sh again."
  fi
  docker compose version >/dev/null 2>&1 || fail "Docker Compose is missing. Install the Docker Compose plugin:
https://docs.docker.com/compose/install/ . Then run ./setup.sh again."

  if docker inspect "$CONTAINER" >/dev/null 2>&1; then
    echo "The container exists already; it is used as it is."
  else
    grep -q '^AVN_DB_PASSWORD=.' .env || fail "AVN_DB_PASSWORD is missing in .env, so the database can't be created.
Add the line from .env.example, with the same password as in DATABASE_URL."
    echo "Creating it (downloads Postgres the first time)."
    docker compose up -d db || fail "The database did not start. If the message says port 5435 is already in use,
another program has it: stop that program, then run ./setup.sh again."
  fi
  source scripts/ensure-db.sh  # starts it if stopped, waits until it is ready
  echo "The database is running."
fi

# --- 5. tables ------------------------------------------------------------------------
say "Creating the tables"
.venv/bin/avn migrate || fail "Could not reach the database. Check DATABASE_URL in .env."

say "Done"
cat <<'EOF'
Next, check that everything works:

    .venv/bin/python -m pytest -q                          # the tests, about 2 minutes
    .venv/bin/avn check-sources --sources prothomalo -v    # can we reach a news site?
    .venv/bin/avn run --dry-run --sources prothomalo       # a test scrape that saves nothing

Then start the service with ./serve.sh (see README.md, "Everyday use").
EOF
