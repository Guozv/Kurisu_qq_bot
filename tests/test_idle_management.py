import time
from unittest.mock import Mock

from packages.core.admin_management import process
from packages.core.top20_posters import tick
from test_admin_management import env
from test_cs_results import data


async def test_management_reads_idle_and_collects_expired_rows(env, monkeypatch):
    db = env.db
    writes = Mock(wraps=db.transaction)
    monkeypatch.setattr(db, "transaction", writes)
    await process(env.router)
    writes.assert_not_called()
    with db.transaction() as c:
        c.execute("INSERT INTO admin_uploads VALUES (800,'past',?,?)", (b"x", time.time()-3601))
    await process(env.router)
    with db.transaction() as c:
        assert not c.execute("SELECT 1 FROM admin_uploads").fetchone()


async def test_idle_hltv_and_poster_ticks_keep_write_lock_free(data, monkeypatch):
    cs, db, source, clock = data
    db.set_state("features", "cs", True)
    cs.subscribe(1001, "team", 101)
    await cs.tick()
    calls = list(source.calls)
    writes = Mock(wraps=db.transaction)
    monkeypatch.setattr(db, "transaction", writes)
    assert await cs.tick() == "ready"
    await tick(cs.top20, None)
    assert source.calls == calls
    writes.assert_not_called()
