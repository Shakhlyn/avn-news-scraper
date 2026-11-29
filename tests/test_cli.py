import psycopg
import pytest
from typer.testing import CliRunner

from avn_scraper.cli import app

runner = CliRunner()


@pytest.fixture
def env(database, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")


def test_migrate_has_nothing_to_do_on_a_current_database(env):
    result = runner.invoke(app, ["migrate"])
    assert result.exit_code == 0 and "Nothing to apply" in result.output


def test_stats_on_an_empty_database(env):
    result = runner.invoke(app, ["stats"])
    assert result.exit_code == 0 and "No articles saved yet" in result.output


def test_stats_lists_categories_and_sources(env, database):
    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute("INSERT INTO articles (id, url, source_name, published_date, scraped_at) "
                     "VALUES ('a', 'https://x.test/a', 'Prothom Alo', '2026-11-20', now())")
        conn.execute("INSERT INTO article_categories (article_id, category, score) VALUES ('a', 'border_killing', 5)")
    result = runner.invoke(app, ["stats"])
    assert result.exit_code == 0, result.output
    assert "border_killing" in result.output and "2026-11-20" in result.output
    assert "Prothom Alo" in result.output


def test_reclassify_on_an_empty_database(env):
    assert runner.invoke(app, ["reclassify"]).exit_code == 0


def test_export_is_gone(env):
    assert runner.invoke(app, ["export"]).exit_code != 0


def test_a_missing_database_is_a_plain_message(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

    async def no_wait(_):
        pass

    monkeypatch.setattr("avn_scraper.scraper.storage.postgres.asyncio.sleep", no_wait)
    result = runner.invoke(app, ["stats"])
    assert result.exit_code == 1 and "Cannot reach Postgres" in result.output


@pytest.mark.parametrize("value", ['["*"]', "avnbd.org"])
def test_serve_names_a_bad_setting(monkeypatch, value):
    monkeypatch.setenv("ALLOWED_HOSTS", value)
    result = runner.invoke(app, ["serve"])
    assert result.exit_code == 1 and "allowed_hosts" in result.output.lower()
