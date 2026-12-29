"""Synthetic owner console, opt-in history and silent selection checks."""

import uuid
from contextlib import closing

import pytest

from packages.core.agent_metrics import Metrics, PREVIEW
from packages.core.profile_memory import ProfileError
from test_admin_management import ORIGIN, client, login
from test_admin_management import env as env
from test_admin_workspace import directory
from test_relay_runtime import lab as lab


def operation(**values):
    return {"operation_id": uuid.uuid4().hex, **values}


async def test_owner_and_directory_required(env):
    directory(env)
    url = "/api/workspace/relay"
    async with client(env) as c:
        for route in ["", "/items", "/image/101/opaque"]:
            assert (await c.get(url + route)).status_code == 401
        headers = await login(c)
        data = operation(gid="103", rev=0, enabled=True, models=False, images=False, confirmed=True)
        path = url + "/source"
        assert (await c.post(path, json=data, headers={"Origin": ORIGIN})).status_code == 403
        assert (await c.post(path, json=dict(data, confirmed=False), headers=headers)).status_code == 409
        assert (await c.post(path, json=dict(data, gid="888"), headers=headers)).status_code == 403
        assert (await c.post(path, json=dict(data, images=True), headers=headers)).status_code == 422
        assert (await c.post(path, json=data, headers=headers)).status_code == 200
        assert (await c.post(path, json=data, headers=headers)).status_code == 200
        assert (await c.post(path, json=dict(data, models=True), headers=headers)).status_code == 409
        view = (await c.get(url)).json()
        assert len(view["sources"]) == 1 and not view["sources"][0]["models"]
        assert 103 not in env.router.groups and not view["rules"] and not view["deliveries"]
        assert (await c.post(url + "/blind_start", json=operation(), headers=headers)).status_code == 409
        assert (await c.get(url + "/items?gid=101")).status_code == 403
        assert (await c.get(url + "/items?gid=103")).json()["items"] == []


async def test_blind_history_never_sends_even_when_quota_warns(lab):
    lab.source()
    cache_id = lab.add("只有主动确认才可用于已有素材的盲测", historical=True)
    with pytest.raises(ProfileError):
        lab.runtime.action("blind_start", operation(history_source="101", confirmed=False))
    lab.action("blind_start", history_source="101")
    met = Metrics(lab.settings, lab.db)
    lab.db.set_state("agent_limits", met.key, {"warn": 1})
    inner = lab.models.pick

    async def counted(model, *a, **kw):
        assert PREVIEW.get() is True
        if model == "gpt":
            met.reserve()
        return await inner(model, *a, **kw)

    lab.models.pick = counted
    await lab.tick(60)
    assert not PREVIEW.get()
    assert lab.runtime.view()["blind"]["current"]["items"][0]["id"] == cache_id
    assert not lab.outbox()
    with closing(lab.db.connect()) as c:
        assert c.execute("SELECT sum(requests) FROM agent_usage").fetchone()[0] == 1
    with pytest.raises(ProfileError):
        lab.action("preview", ids=[cache_id], targets=["202"])


async def test_cycle_and_revoked_target(lab):
    lab.source()
    data = lab.db.get_state("admin_workspace", "800:groups")
    lab.db.set_state("access", "groups", [101, 202])
    lab.action("source", gid="202", rev=0, enabled=True, models=True, images=True)
    rule = lab.live()
    with pytest.raises(ProfileError, match="循环"):
        lab.rule(sources=["202"], targets=["101"], enabled=True)
    with pytest.raises(ProfileError):
        lab.rule(sources=["101"], targets=["101"], enabled=True)
    data["items"].pop()
    lab.db.set_state("admin_workspace", "800:groups", data)
    lab.add("群聊中的一个段子")
    await lab.tick(65)
    assert not lab.outbox() and not lab.models.calls
    lab.action("remove", id=rule["id"], rev=rule["rev"])
    assert lab.runtime.view()["rules"] == []


async def test_hidden_during_revoke_and_blocked_selection(lab):
    lab.source()
    lab.live()
    key = lab.add("准备删除的素材")
    preview = lab.action("preview", ids=[key], targets=["202"])
    lab.action("exclude", ids=[key], excluded=True)
    with pytest.raises(ProfileError):
        lab.action("send", token=preview["token"])
    lab.action("exclude", ids=[key], excluded=False)
    new = lab.action("preview", ids=[key], targets=["202"])
    lab.action("send", token=new["token"])
    lab.action("exclude", ids=[key], excluded=True)
    lab.action("exclude", ids=[key], excluded=False)
    assert lab.outbox()[0]["status"] == "cancelled"
    lab.action("clear", gid="101", rev=lab.runtime.source(101)["rev"])
    assert not lab.runtime.configured(101) and lab.runtime.cache.get(key) is None
    assert not lab.runtime.view()["rules"][0]["enabled"]


async def test_unavailable_mixed_media_does_not_starve_text(lab):
    lab.source()
    lab.models.vision = False
    lab.live(gpt_images=True)
    for i in range(5):
        lab.add(f"不允许的图文 {i}", image=True)
    key = lab.add("合格的转发消息")
    await lab.tick(61)
    assert lab.models.calls == [("qwen", ((key,),), False, "喜欢冷笑话")]
    assert len(lab.outbox()) == 1


async def test_preview_accepts_exactly_one_complete_bundle(lab):
    lab.source()
    lab.live()
    one = lab.add("原生记录一")
    two = lab.add("原生记录二")
    raw = lab.add("普通聊天不能成为候选", kind="text")
    for selection in ([one, two], [raw]):
        with pytest.raises(ProfileError):
            lab.action("preview", ids=selection, targets=["202"])
    assert lab.action("preview", ids=[two], targets=["202"])["items"][0]["kind"] == "forward"
    assert not lab.outbox()
