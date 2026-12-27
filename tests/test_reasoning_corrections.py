"""Owner feedback outlives transport metrics without retaining the conversation."""

import time
from contextlib import closing
from types import SimpleNamespace

from packages.core.chat import ConversationScope
from packages.core.reasoning_turn import track
from services.admin_web.server import AdminConfig, create_app
from test_admin_management import HASH, ORIGIN, client, env as env, login


BASE = "/api/workspace/reasoning/"
HISTORY = BASE + "review/corrections"


def turn(e, *, group=None, intent="casual", at=None, automatic=False, legacy=None):
    scope = f"800:group:{group}" if group else "800:private:900"
    with e.db.transaction() as c:
        return c.execute(
            """INSERT INTO gpt_tier_turns
                (bot,scope,at,mode,automatic,intent,route,effort,upgraded,completed,millis,requests,attempts,correction)
                VALUES(800,?,?,'smart',?,?,'ordinary','medium',0,1,250,1,'[]',?)""",
            (scope, at or time.time(), int(automatic), intent, legacy),
        ).lastrowid


async def post(c, headers, mid, intent, audience="private"):
    return await c.post(BASE + audience + "/correction", headers=headers, json={"id": mid, "intent": intent})


async def test_feedback_permissions_metadata_and_in_place_changes(env):
    mid = turn(env)
    gid = turn(env, group=101, automatic=True)
    async with client(env) as c:
        assert (await c.get(HISTORY)).status_code == 401
        headers = await login(c)
        assert (await post(c, {}, mid, "question")).status_code == 403
        for group, result in (("default", 422), ("999", 403), ("101", 404)):
            assert (await post(c, headers, mid, "operation", group)).status_code == result
        assert (await post(c, headers, True, "question")).status_code == 422
        assert (await post(c, headers, mid, "other")).status_code == 422
        assert (await c.get(HISTORY + "?offset=-1")).status_code == 422
        result = (await c.get(HISTORY)).json()
        assert [r["id"] for r in result["recent_turns"]] == [mid]
        assert result["total"] == 0
        for _ in range(2):
            assert (await post(c, headers, mid, "question")).status_code == 200
        assert (await post(c, headers, gid, "question", "101")).status_code == 200
        both = (await c.get(HISTORY)).json()
        assert not both["recent_turns"]
        assert both["total"] == 2
        assert both["patterns"] == [{"intent": "casual", "correction": "question", "count": 2}]
        assert [(i["id"], i["audience"], i["automatic"]) for i in both["recent"]] == [
            (gid, "101", 1),
            (mid, "private", 0),
        ]
        assert set(both["recent"][0]) == {
            "id",
            "at",
            "audience",
            "automatic",
            "intent",
            "correction",
            "route",
            "effort",
        }
        assert (await post(c, headers, mid, "operation")).status_code == 200
        assert (await c.get(BASE + "private")).json()["stats"]["recent"][0]["correction"] == "operation"
        assert (await c.get(BASE + "default")).json()["stats"]["corrections"] == 1
        assert (await post(c, headers, mid, None)).status_code == 200
        assert (await c.get(BASE + "private")).json()["stats"]["corrections"] == 0
        assert (await c.get(HISTORY)).json()["total"] == 1
        with closing(env.db.connect()) as db:
            columns = {r["name"] for r in db.execute("PRAGMA table_info(gpt_tier_corrections)")}
            assert columns == {
                "bot",
                "owner",
                "scope",
                "id",
                "at",
                "automatic",
                "intent",
                "correction",
                "route",
                "effort",
            }


async def test_expired_metrics_do_not_lose_votes_and_can_undo(env):
    mid = turn(env)
    gid = turn(env, group=101)
    stale = turn(env, at=time.time() - 8 * 86400)
    async with client(env) as c:
        headers = await login(c)
        assert (await post(c, headers, stale, "question")).status_code == 404
        assert (await post(c, headers, mid, "question")).status_code == 200
        assert (await post(c, headers, gid, "operation", "101")).status_code == 200
        with env.db.transaction() as conn:
            conn.execute("UPDATE gpt_tier_turns SET at=at-8*86400")
        with track(env.s, env.db, ConversationScope(800, "private", 900)) as fresh:
            fresh.choose(
                env.s, env.db, "问候", images=False, previous=False, replying_to_bot=False, reminder=False
            )
        with closing(env.db.connect()) as db:
            assert db.execute("SELECT count(*) FROM gpt_tier_turns").fetchone()[0] == 1
        assert (await c.get(BASE + "private")).json()["stats"]["corrections"] == 0
        assert (await c.get(HISTORY)).json()["total"] == 2
        assert (await post(c, headers, mid, "operation")).status_code == 200
        assert (await post(c, headers, mid, None)).status_code == 200
        assert (await c.get(HISTORY)).json()["total"] == 1
        env.router.set_group_access(101, False)
        assert (await post(c, headers, gid, None, "101")).status_code == 403
        assert (await c.get(HISTORY)).json()["total"] == 0
        env.router.set_group_access(101, True)
        assert (await c.get(HISTORY)).json()["total"] == 0
        assert (await post(c, headers, gid, None, "101")).status_code == 404


async def test_upgrade_moves_legacy_votes_once_and_isolates_owners(env):
    mid = turn(env, legacy="question")
    gid = turn(env, group=101, legacy="operation")
    with env.db.transaction() as conn:
        conn.execute("DROP TABLE gpt_tier_corrections")

    def restart():
        backend = SimpleNamespace(db=env.db)
        env.app = create_app(env.s.data_dir, AdminConfig(ORIGIN, HASH), settings=env.s, backend=backend)

    restart()
    restart()
    async with client(env) as c:
        headers = await login(c)
        assert (await c.get(HISTORY)).json()["total"] == 2
        assert (await c.get(BASE + "private")).json()["stats"]["corrections"] == 1
        assert (await post(c, headers, mid, None)).status_code == 200
    env.s.owner_qq = 901
    restart()
    async with client(env) as c:
        headers = await login(c)
        assert (await c.get(HISTORY)).json()["total"] == 0
        assert (await c.get(BASE + "101")).json()["stats"]["corrections"] == 0
        assert (await post(c, headers, mid, "operation")).status_code == 404
        assert (await post(c, headers, gid, "question", "101")).status_code == 200
    env.s.owner_qq = 900
    restart()
    async with client(env) as c:
        await login(c)
        result = (await c.get(HISTORY)).json()
        assert result["total"] == 1
        assert result["recent"][0]["correction"] == "operation"
        env.s.bot_qq = 801
        assert (await c.get(HISTORY)).json()["total"] == 0
        env.s.bot_qq = env.s.owner_qq
        assert (await c.get(HISTORY)).status_code == 403


async def test_daily_feedback_pagination_excludes_unauthorized_scopes(env):
    for _ in range(12):
        turn(env)
    async with client(env) as c:
        headers = await login(c)
        for _ in range(41):
            mid = turn(env, group=101)
            assert (await post(c, headers, mid, "question", "101")).status_code == 200
        result = (await c.get(HISTORY)).json()
        assert result["total"] == 41 and len(result["recent"]) == 40 and len(result["recent_turns"]) == 10
        assert result["recent"][0]["id"] == mid
        assert (await c.get(HISTORY + "?offset=40")).json()["recent"][0]["id"] == mid - 40
        env.db.set_state("access", "groups", [102])
        result = (await c.get(HISTORY)).json()
        assert not result["total"] and not result["patterns"] and not result["recent"]
