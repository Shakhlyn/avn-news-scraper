import pytest

from avn_scraper.scraper.lock import BACKFILL, RUN, RunInProgress, is_locked, run_lock


@pytest.mark.anyio
async def test_second_run_is_refused_while_first_holds_lock(database):
    async with run_lock(RUN):
        with pytest.raises(RunInProgress, match="avn run: pid"):
            async with run_lock(RUN):
                pass
        async with run_lock(BACKFILL):  # a backfill has a lock of its own
            pass
    async with run_lock(RUN):  # released after the first run ends
        pass


@pytest.mark.anyio
async def test_is_locked(database):
    assert not await is_locked(RUN)
    async with run_lock(RUN):
        assert await is_locked(RUN)
    assert not await is_locked(RUN)
