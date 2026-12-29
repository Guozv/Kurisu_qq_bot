"""Offline relay runtime, with the real cache, settings, blind votes and outbox."""

import io
import json
import uuid
from contextlib import closing

import pytest
from PIL import Image

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.profile_memory import ProfileError
from packages.core.relay_ai import RelayAIError
from packages.core.relay_engine import RelayRuntime
from packages.core.reply_blacklist import GroupReplyBlacklist


class SyntheticModels:
    """Record which cached items reached each model. Never submit provider requests."""

    def __init__(self):
        self.available = True
        self.vision = True
        self.vision_ready = False
        self.probes = 0
        self.calls = []
        self.fail = self.hook = None
        self.score = 88

    async def probe(self):
        self.probes += 1
        self.vision_ready = self.available and self.vision
        return dict(available=self.available, vision=self.vision_ready, detail="模拟合成图探测")

    async def pick(self, model, groups, standard, vision, allowed, *, compare=None, lane="fun"):
        assert allowed()
        assert all(len(group) == 1 and group[0]["kind"] in ("forward", "image") for group in groups)
        ids = tuple(tuple(row["id"] for row in group) for group in groups)
        self.calls.append((model, ids, vision, standard))
        if compare is not None:
            key = (ids, vision, standard)
            if model == "qwen":
                compare["projection"] = key
            else:
                assert compare["projection"] == key
        if self.fail == model:
            raise RelayAIError("模拟请求失败")
        if self.hook:
            self.hook()
            assert not allowed()
        choice = ids[-1 if model == "gpt" else 0][0]
        return dict(
            ids=[choice], score=self.score, reason="反转", tokens=50 if model == "qwen" else None, ms=70
        )


class Lab:
    def __init__(self, path):
        self.now = 1_800_000_000
        self.settings = Settings(
            _env_file=None, data_dir=path, bot_qq=800, owner_qq=900, allowed_groups="202"
        )
        self.db = Database(self.settings.database_path)
        self.blacklist = GroupReplyBlacklist(self.db, 800)
        self.db.set_state(
            "admin_workspace",
            "800:groups",
            dict(at=self.now, items=[dict(id="101", name="采集群"), dict(id="202", name="目标群")]),
        )
        self.models = SyntheticModels()
        self.mid = 0
        self.restart()

    def restart(self):
        self.runtime = RelayRuntime(self, clock=lambda: self.now)
        self.runtime.ai = self.models

    def action(self, name, **params):
        return self.runtime.action(name, dict(operation_id=uuid.uuid4().hex, confirmed=True, **params))

    def source(self, *, models=True, images=True, enabled=True):
        before = self.runtime.source(101) or {}
        self.action(
            "source", gid="101", enabled=enabled, models=models, images=images, rev=before.get("rev", 0)
        )

    def rule(self, *, previous=None, **params):
        base = dict(
            name="精选",
            sources=["101"],
            targets=["202"],
            model="qwen",
            rev=0,
            delay=60,
            enabled=False,
            gpt_images=False,
            standard="喜欢冷笑话",
        )
        self.action("rule", rule={**base, **(previous or {}), **params})
        return self.runtime.view()["rules"][0]

    def live(self, **params):
        # Isolated runtime edge cases start after election. The full flow exercises all twenty votes.
        cfg = self.db.get_state("relay", self.runtime.key)
        cfg["blind"] = dict(model=params.get("model", "qwen"))
        self.db.set_state("relay", self.runtime.key, cfg)
        return self.rule(enabled=True, **params)

    def add(self, text, *, age=0, historical=False, image=False, kind=None, reply="", uid="1024"):
        self.mid += 1
        mid = str(self.mid)
        pictures = {}
        if image:
            out = io.BytesIO()
            Image.new("RGB", (24, 24), "green").save(out, "PNG")
            pictures["pic" + mid] = (out.getvalue(), "image/png", "0" * 16)
        kind = kind or (("mixed" if text else "image") if image else "forward")
        if kind == "forward":
            nodes = [
                dict(speaker=f"f:{mid}:1", text=text, images=[]),
                dict(speaker=f"f:{mid}:2", text="结局真有意思", images=list(pictures)),
            ]
        else:
            nodes = [dict(speaker=uid, text=text, images=list(pictures))]
        item = dict(
            gid="101",
            mid=mid,
            uid=uid,
            name="测试群友",
            at=self.now - age,
            reply=str(reply),
            kind=kind,
            historical=historical,
            incomplete=False,
            nodes=nodes,
        )
        assert self.runtime.cache.save(item, pictures, lambda: True) == "saved"
        if kind not in ("image", "forward"):
            # Old unsupported fixtures must be addressable for rejection tests, even when hidden in the UI.
            with self.runtime.cache._db() as c:
                return c.execute("SELECT id FROM items WHERE gid='101' AND mid=?", (mid,)).fetchone()[0]
        return next(r["id"] for r in self.runtime.items(gid="101", limit=80)["items"] if r["mid"] == mid)

    def outbox(self):
        with closing(self.db.connect()) as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT o.status,o.target_id,d.ids FROM outbox o LEFT JOIN relay_deliveries d "
                    "ON o.dedupe_key='relay:'||d.id ORDER BY o.id"
                )
            ]

    async def tick(self, seconds=0):
        self.now += seconds
        await self.runtime.tick()


@pytest.fixture
async def lab(tmp_path):
    lab = Lab(tmp_path)
    try:
        yield lab
    finally:
        await lab.runtime.capture.close()


async def test_twenty_blind_pairs_restart_vote_choose_dry_run_and_live(lab):
    lab.source()
    rule = lab.rule()
    lab.action("blind_start")
    lab.add("仅供本地试跑的历史", historical=True)
    for i in range(20):
        if i == 9:
            await lab.runtime.capture.close()
            lab.restart()
        left = lab.add(f"对话第{i}组第一段")
        right = lab.add(f"对话第{i}组第二段")
        await lab.tick(31)
        blind = lab.runtime.view()["blind"]
        assert (blind["ready"], blind["voted"], blind["results"]) == (i + 1, i, None)
        current = blind["current"]
        assert {r["id"] for r in current["items"]} == {left, right}
        for package in current["items"]:
            first_node, second_node = package["nodes"]
            assert first_node["speaker"] != second_node["speaker"]
            assert first_node["text"].startswith("对话") and second_node["text"] == "结局真有意思"
        for side in ("a", "b"):
            assert not {"model", "tokens", "score", "ms", "reason"}.intersection(current[side])
        assert {current["a"]["ids"][0], current["b"]["ids"][0]} == {left, right}
        if i == 19:
            with pytest.raises(ProfileError):
                lab.action("select_model", model="qwen")
            with pytest.raises(ProfileError):
                lab.rule(previous=rule, enabled=True)
        vote = "both" if i == 0 else "neither" if i == 1 else "a" if current["a"]["ids"] == [left] else "b"
        lab.action("vote", id=current["id"], vote=vote)
        assert not lab.outbox()
    assert [call[0] for call in lab.models.calls] == ["qwen", "gpt"] * 20
    for first, second in zip(lab.models.calls[::2], lab.models.calls[1::2], strict=True):
        assert first[1:] == second[1:]
    blind = lab.runtime.view()["blind"]
    assert blind["voted"] == 20 and not blind["running"] and not blind["model"]
    report = blind["results"]
    assert report["both"] == report["neither"] == 1 and report["same"] == 0
    assert report["qwen"]["wins"] == 18 and report["gpt"]["wins"] == 0
    assert report["qwen"]["tokens"] == 1000 and report["gpt"]["tokens"] is None
    assert report["qwen"]["calls"] == report["gpt"]["calls"] == 20
    await lab.tick(60)
    assert len(lab.models.calls) == 40 and not lab.outbox()
    lab.action("select_model", model="qwen")
    assert not lab.runtime.view()["rules"][0]["enabled"]
    lab.action("trial", id=rule["id"], rev=rule["rev"])
    await lab.tick()
    assert lab.runtime.view()["picks"][0]["status"] == "trial"
    assert len(lab.models.calls) == 41 and not lab.outbox()
    assert lab.models.calls[-1][3] == "喜欢冷笑话"
    lab.rule(previous=rule, enabled=True)
    lab.add("补拉消息仍不自动发", historical=True)
    live = lab.add("新鲜消息")
    await lab.tick(59)
    assert not lab.outbox() and len(lab.models.calls) == 41
    await lab.tick(1)
    assert lab.models.calls[-1][:2] == ("qwen", ((live,),))
    assert lab.outbox() == [dict(status="pending", target_id=202, ids=json.dumps([live]))]
    await lab.tick(60)
    assert len(lab.models.calls) == 42 and len(lab.outbox()) == 1
    lab.source(models=False, images=False, enabled=False)
    assert lab.outbox()[0]["status"] == "cancelled"
    assert not lab.runtime.view()["rules"][0]["enabled"]


@pytest.mark.parametrize("vision,consent", [(True, True), (False, True), (True, False)])
async def test_blind_uses_same_authorized_modality(lab, vision, consent):
    lab.models.vision = vision
    lab.source(images=consent)
    lab.action("blind_start")
    pic = lab.add("", image=True)
    plain = lab.add("文字合并转发")
    await lab.tick(31)
    assert lab.models.probes == 1
    assert len(lab.models.calls) == 2
    for _, groups, mode, _ in lab.models.calls:
        assert mode == (vision and consent)
        assert {key for group in groups for key in group} == ({pic, plain} if mode else {plain})
    assert lab.runtime.view()["blind"]["ready"] == 1 and not lab.outbox()


@pytest.mark.parametrize("failed", ["gpt", "qwen"])
async def test_failed_pair_does_not_count_and_is_replaced(lab, failed):
    lab.source()
    lab.action("blind_start")
    lab.models.fail = failed
    old = lab.add("失败的候选")
    await lab.tick(35)
    assert lab.runtime.view()["blind"]["ready"] == 0
    assert len(lab.models.calls) == (2 if failed == "gpt" else 1)
    lab.models.fail = None
    fresh = lab.add("补测的候选")
    await lab.tick(65)
    blind = lab.runtime.view()["blind"]
    assert blind["ready"] == 1 and [r["id"] for r in blind["current"]["items"]] == [fresh]
    assert old != fresh and not lab.outbox()
    lab.runtime.cache.delete(fresh)
    lab.add("本次补测已删除后的替补")
    await lab.tick(65)
    current = lab.runtime.view()["blind"]["current"]
    assert current and fresh not in str(current) and not lab.outbox()


async def test_revoked_during_pick_discards_stale_output(lab):
    lab.source()
    lab.live()
    lab.add("禁止继续发送")
    lab.models.hook = lambda: lab.source(models=False, images=False)
    await lab.tick(60)
    assert not lab.outbox() and not lab.runtime.view()["picks"]
    assert len(lab.models.calls) == 1


async def test_pre_election_dry_run_is_local_and_history_never_auto(lab):
    lab.source(models=False, images=False)
    rule = lab.rule()
    uid = lab.add("历史记录", historical=True)
    lab.action("trial", id=rule["id"], rev=rule["rev"])
    await lab.tick()
    assert lab.runtime.view()["picks"][0]["ids"] == [uid]
    assert not lab.models.calls and not lab.outbox()
    lab.source()
    lab.action("blind_start")
    await lab.tick(60)
    assert not lab.models.calls and not lab.outbox()


@pytest.mark.parametrize("available,opt_in", [(False, True), (True, False), (True, True)])
async def test_image_channel_only_for_confirmed_text_only_qwen(lab, available, opt_in):
    lab.source()
    lab.models.available = available
    lab.models.vision = False
    lab.live(gpt_images=opt_in)
    key = lab.add("", image=True)
    await lab.tick(61)
    if available and opt_in:
        assert lab.models.calls == [("gpt", ((key,),), True, "喜欢冷笑话")]
        assert len(lab.outbox()) == 1
    else:
        assert not lab.models.calls and not lab.outbox()


@pytest.mark.parametrize("condition", ["keywords", "repeats"])
@pytest.mark.parametrize("met", [False, True])
async def test_trigger_must_match_a_whole_package(lab, condition, met):
    lab.source()
    lab.live(**{condition: ["笑话"] if condition == "keywords" else 2})
    first = lab.add("笑话开头" if met else "故事开头")
    lab.add("第二份独立记录", reply=1)
    if condition == "repeats" and met:
        lab.add("笑话开头", uid="2024")
    await lab.tick(60)
    if met:
        assert lab.models.calls[0][1] == ((first,),)
        assert json.loads(lab.outbox()[0]["ids"]) == [first]
    else:
        assert not lab.models.calls and not lab.outbox()


async def test_strict_author_and_kind_filters_and_below_threshold(lab):
    lab.source()
    lab.live(include=["1024"], kinds=["forward"], threshold=90)
    approved = lab.add("仅允许打包记录")
    lab.add("禁止其他作者", uid="2024")
    lab.add("", image=True)
    await lab.tick(60)
    assert lab.models.calls[0][1] == ((approved,),)
    assert not lab.outbox() and lab.runtime.view()["stats"]["today_skipped"] == 1


async def test_gpt_standalone_uses_only_its_own_vision_authorization(lab):
    lab.source()
    lab.live(model="gpt")
    pic = lab.add("", image=True)
    await lab.tick(60)
    assert lab.models.probes == 0
    assert lab.models.calls == [("gpt", ((pic,),), True, "喜欢冷笑话")]
    assert len(lab.outbox()) == 1


async def test_qwen_call_failure_never_changes_the_selected_model(lab):
    lab.source()
    lab.live(gpt_images=True)
    lab.models.fail = "qwen"
    pic = lab.add("", image=True)
    await lab.tick(60)
    assert lab.models.calls == [("qwen", ((pic,),), True, "喜欢冷笑话")]
    assert not lab.outbox()


async def test_revoking_blind_pair_between_providers(lab):
    lab.source()
    lab.action("blind_start")
    lab.add("从本场盲测撤回")
    lab.models.hook = lambda: lab.source(models=False, images=False)
    await lab.tick(35)
    assert [c[0] for c in lab.models.calls] == ["qwen"]
    assert lab.runtime.view()["blind"]["ready"] == 0 and not lab.outbox()


async def test_reposts_cannot_fill_multiple_blind_slots(lab):
    lab.source()
    lab.action("blind_start")
    for uid in ("2024", "3024", "4024"):
        lab.add("同一条转发", uid=uid)
    for _ in range(3):
        await lab.tick(31)
    assert lab.runtime.view()["blind"]["ready"] == 1
    assert len(lab.models.calls) == 2 and not lab.outbox()


async def test_blind_probe_outage_does_not_consume_candidates(lab):
    lab.source()
    lab.models.available = False
    lab.action("blind_start")
    saved = lab.add("连接恢复后评选")
    await lab.tick(60)
    assert not lab.models.calls and lab.runtime.view()["blind"]["ready"] == 0
    lab.models.available = True
    await lab.tick(61)
    assert [call[0] for call in lab.models.calls] == ["qwen", "gpt"]
    assert lab.runtime.view()["blind"]["current"]["items"][0]["id"] == saved
    assert not lab.outbox()


async def test_destination_removed_while_model_running(lab):
    lab.source()
    lab.live()
    lab.add("权限更改前的候选")
    lab.models.hook = lambda: lab.db.set_state("access", "groups", [])
    await lab.tick(60)
    await lab.tick(60)
    assert len(lab.models.calls) == 1
    assert not lab.outbox() and not lab.runtime.view()["picks"]


async def test_each_bundle_has_its_own_delay_even_if_it_is_a_reply(lab):
    lab.source()
    lab.live(kinds=["forward"])
    first = lab.add("第一份打包对话")
    await lab.tick(45)
    second = lab.add("另一份打包对话", uid="2024", reply=1)
    await lab.tick(15)
    assert lab.models.calls[0][1] == ((first,),)
    await lab.tick(45)
    assert lab.models.calls[1][1] == ((second,),)
    assert [json.loads(row["ids"]) for row in lab.outbox()] == [[first], [second]]


async def test_ocr_rejection_does_not_create_or_repeat_a_blind_pair(lab):
    lab.source()
    lab.action("blind_start")
    lab.add("", image=True)
    pick = lab.models.pick

    async def rejected(*args, **kwargs):
        await pick(*args, **kwargs)
        return dict(ids=[], score=0, reason="没有可安全筛选的材料", tokens=0, ms=0)

    lab.models.pick = rejected
    await lab.tick(35)
    await lab.tick(35)
    assert [c[0] for c in lab.models.calls] == ["qwen"]
    assert lab.runtime.view()["blind"]["ready"] == 0 and not lab.outbox()


async def test_text_only_qwen_opt_in_does_not_send_mixed_chat_to_gpt(lab):
    lab.source()
    lab.models.vision = False
    lab.live(gpt_images=True)
    lab.add("图中有材料", image=True)
    text = lab.add("另一份纯文字打包记录")
    await lab.tick(60)
    assert lab.models.calls == [("qwen", ((text,),), False, "喜欢冷笑话")]
    assert json.loads(lab.outbox()[0]["ids"]) == [text]


async def test_legacy_chat_ignored_even_with_vision(lab):
    lab.source()
    lab.live()
    for kind in ("text", "mixed", "link", "card", "sticker"):
        lab.add(f"不会送往模型的{kind}", kind=kind, image=kind in ("mixed", "sticker"))
    await lab.tick(60)
    assert not lab.models.calls and not lab.outbox()
    assert lab.runtime.items() == {"items": [], "total": 0}


@pytest.mark.parametrize("blind", [True, False])
async def test_forward_with_embedded_picture_can_only_be_judged_without_vision_during_blind(lab, blind):
    lab.source()
    lab.models.vision = False
    if blind:
        lab.action("blind_start")
    else:
        lab.live()
    packed = lab.add("文字足够独立理解", image=True, kind="forward")
    await lab.tick(60)
    if blind:
        assert [c[:3] for c in lab.models.calls] == [(m, ((packed,),), False) for m in ("qwen", "gpt")]
    else:
        assert not lab.models.calls
    assert not lab.outbox()
