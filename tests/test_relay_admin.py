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


async def test_source_text_endpoint_requires_csrf_confirmation_and_matching_revision(env):
    directory(env)
    url = "/api/workspace/relay"
    async with client(env) as c:
        headers = await login(c)
        params = dict(gid="103", rev=0, enabled=True, models=True, images=False, confirmed=True,
                      operation_id=uuid.uuid4().hex)
        assert (await c.post(url + "/source", json=params, headers=headers)).status_code == 200
        src, = (await c.get(url)).json()["sources"]
        assert src["redact_text"] is False and src["text_rev"] == 0
        change = dict(gid="103", rev=src["rev"], text_rev=0, confirmed=True, redact_text=True,
                      operation_id=uuid.uuid4().hex)
        path = url + "/source_text"
        assert (await c.post(path, json=change, headers={"Origin": ORIGIN})).status_code == 403
        assert (await c.post(path, json=dict(change, confirmed=False), headers=headers)).status_code == 409
        assert (await c.post(path, json=dict(change, text_rev=1), headers=headers)).status_code == 409
        assert (await c.post(path, json=change, headers=headers)).status_code == 200
        assert (await c.get(url)).json()["sources"] == [dict(src, redact_text=True, text_rev=1)]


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


@pytest.mark.parametrize("lane", ["fun", "art"])
async def test_legacy_rule_preserves_ocr_and_explicit_settings_across_edits(lab, lane):
    lab.source()
    rule = lab.live(lane=lane, gpt_images=True)
    assert rule["image_ocr"] is True
    cfg = lab.db.get_state("relay", lab.runtime.key)
    del cfg["rules"][rule["id"]]["image_ocr"]
    lab.db.set_state("relay", lab.runtime.key, cfg)
    [legacy] = lab.runtime.view()["rules"]
    assert legacy["image_ocr"] is True and legacy["gpt_images"] is True
    with pytest.raises(ProfileError, match="GPT"):
        lab.rule(previous=legacy, image_ocr=False)
    [unchanged] = lab.runtime.view()["rules"]
    assert unchanged == legacy
    saved = lab.rule(previous=legacy, image_ocr=False, gpt_images=False)
    assert saved.pop("image_ocr") is False
    # A client that omits the setting must preserve the owner's previous choice.
    edited = lab.rule(previous=saved, name="重新命名")
    assert edited["image_ocr"] is False and not edited["gpt_images"]


@pytest.mark.parametrize("value", [None, "", 0, 1, "false", "true", [], {}])
async def test_ocr_accepts_only_json_booleans(lab, value):
    lab.source()
    with pytest.raises(ProfileError, match="OCR"):
        lab.rule(image_ocr=value)
    assert not lab.runtime.view()["rules"]


async def test_ocr_disabled_keeps_authorization_and_model_choice(lab):
    lab.source(images=False)
    with pytest.raises(ProfileError, match="GPT"):
        lab.rule(image_ocr=False, gpt_images=True)
    with pytest.raises(ProfileError, match="授权图片"):
        lab.rule(lane="art", image_ocr=False)
    rule = lab.live(image_ocr=False)
    with pytest.raises(ProfileError, match="正式模型"):
        lab.rule(previous=rule, model="gpt")
    lab.add("", image=True)
    await lab.tick(60)
    assert not lab.models.calls and not lab.outbox()
    assert lab.runtime.view()["decisions"][0]["code"] == "vision"


def test_image_ocr_rule_editor(env):
    from test_relay_ui import console

    pw = pytest.importorskip("playwright.sync_api")
    store = env.router.relay
    with console(env, 375) as (_, app, dialog, tab, click, fit):
        store.action(
            "source", operation(gid="103", rev=0, enabled=True, models=True, images=True, confirmed=True)
        )
        tab("搬屎中心")
        tab("转发规则")
        click("新建规则")
        dialog.get_by_label("规则名称").fill("插画规则")
        dialog.get_by_label("筛选模型").select_option("qwen")
        ocr = dialog.get_by_label("启用图片 OCR")
        fallback = dialog.get_by_label("Qwen 仅支持文字时")
        lane = dialog.get_by_label("精选分类")
        pw.expect(ocr).to_be_checked()
        fallback.check()
        lane.select_option("art")
        pw.expect(ocr).not_to_be_checked()
        pw.expect(fallback).not_to_be_checked()
        pw.expect(fallback).to_be_disabled()
        pw.expect(dialog).to_contain_text("最多向模型提供 5 张预览")
        pw.expect(dialog).to_contain_text("包括模型没有看到的图片")
        ocr.check()
        pw.expect(fallback).to_be_enabled()
        pw.expect(fallback).not_to_be_checked()
        lane.select_option("fun")
        lane.select_option("art")
        pw.expect(ocr).to_be_checked()
        ocr.uncheck()
        dialog.get_by_label("测试群 103").check()
        dialog.get_by_label("测试群 101").check()
        fit("ocr-disabled")
        click("保存规则", dialog)
        pw.expect(app).to_contain_text("图片 OCR 关闭")
        [rule] = store.view()["rules"]
        assert rule["image_ocr"] is False and rule["gpt_images"] is False
        assert rule["targets"] == ["101"] and rule["model"] == "qwen"
        click("编辑")
        pw.expect(ocr).not_to_be_checked()
        ocr.check()
        click("保存规则", dialog)
        pw.expect(app).to_contain_text("图片 OCR 开启")
        click("编辑")
        pw.expect(ocr).to_be_checked()
