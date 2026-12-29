from packages.core.personal_delivery import install
from test_admin_management import env as env, login, client


async def test_only_authenticated_owner_revision_can_change_management(env):
    install(env.s, env.db)
    endpoint = "/api/workspace/bot-management"
    async with client(env) as c:
        body = dict(enabled=False, revision=0)
        assert (await c.post(endpoint, json=body)).status_code == 403
        headers = await login(c)
        data = (await c.get("/api/workspace/global")).json()["bot_management"]
        assert data == dict(enabled=True, revision=0)
        assert (await c.post(endpoint, json=body)).status_code == 403
        assert (await c.post(endpoint, json=body, headers={"Origin": headers["Origin"]})).status_code == 403
        assert (await c.post(endpoint, json=body, headers=headers)).status_code == 200
        assert env.db.get_state("features", "bot_management") is False
        assert (await c.post(endpoint, json=body, headers=headers)).status_code == 409
        env.s.owner_qq = 901
        assert (
            await c.post(endpoint, json=dict(enabled=True, revision=1), headers=headers)
        ).status_code == 403
