import pytest

from avn_scraper.scraper.lock import RunInProgress, run_lock


def test_second_run_is_refused_while_first_holds_lock(tmp_path):
    lock = tmp_path / ".run.lock"
    with run_lock(lock):
        with pytest.raises(RunInProgress):
            with run_lock(lock):
                pass
    with run_lock(lock):  # released after the first run ends
        pass
