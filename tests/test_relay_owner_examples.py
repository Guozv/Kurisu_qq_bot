"""Owner preference examples use only scoped, live feedback summaries."""

import pytest

from packages.core.relay_cache import TTL
from packages.core.relay_preferences import MAX_PREF_CHARS
from test_relay_v2 import lab as lab


def feedback(lab, desc, signal="like", *, gid="101", item=None, category="屎", **kwargs):
    item = item or lab.add_item("不可外发的原文", gid=gid)
    result = lab.rt.prefs.record(
        item_id=item, gid=gid, category=category, signal=signal, sample_summary=desc, **kwargs
    )
    return item, result["id"]


def test_owner_votes_and_manual_scores_are_resolved_per_item_in_write_order(lab):
    lab.add_source()
    prefs = lab.rt.prefs
    iid, _ = feedback(lab, "第一次判断", "like", manual_score=72)
    feedback(lab, "改为不喜欢", "dislike", item=iid)
    feedback(lab, "", "manual_score", item=iid, manual_score=31)
    _, score = feedback(lab, "", "manual_score", item=iid, manual_score=0, note="私密改判")
    assert prefs.retrieve_examples(gid="101") == "- 不喜欢[屎] 改为不喜欢（人工0分）"
    assert prefs.remove(score)
    assert prefs.retrieve_examples(gid="101") == "- 不喜欢[屎] 改为不喜欢"

    feedback(lab, "人工先评", "manual_score", item=iid, manual_score=61)
    _, vote = feedback(lab, "重新审阅", "top_tier", item=iid, manual_score=96)
    assert prefs.retrieve_examples(gid="101") == "- 喜欢[屎] 重新审阅（人工96分）"
    assert prefs.remove(vote)
    assert prefs.retrieve_examples(gid="101") == "- 人工61分[屎] 人工先评"


def test_numeric_scores_have_no_implicit_vote_or_extra_fields(lab):
    lab.add_source()
    prefs = lab.rt.prefs
    for value in (0, 100):
        feedback(
            lab, f"示例\n{value}", "manual_score", manual_score=value,
            tags=["私有标签"], note="私有备注", intake_score=87, outbound_score=98,
        )
    feedback(lab, "", "like", note="只有备注")
    feedback(lab, "", "manual_score", note="人工备注", manual_score=22)
    assert prefs.retrieve_examples(gid="101").splitlines() == [
        "- 人工100分[屎] 示例 100", "- 人工0分[屎] 示例 0",
    ]
    assert prefs.summary(gid="101")["totals"]["manual_scored"] == 3


@pytest.mark.parametrize("signal,old,other", [("like", 0, 91), ("not_funny", 99, 5)])
def test_related_example_and_prior_model_miss_beat_repeated_series(lab, signal, old, other):
    lab.add_source()
    feedback(lab, "另类案例", signal, intake_score=old)
    feedback(lab, "普通记录", signal, intake_score=other)
    for index in range(7):
        feedback(lab, f"同款字幕第{index}张", signal, tags=["表情", "字幕"], intake_score=other)
    prefs = lab.rt.prefs
    cold = prefs.retrieve_examples(gid="101")
    assert cold.count("同款字幕") == 1 and "另类案例" in cold
    related = prefs.retrieve_examples(gid="101", lane="fun", descriptions=["同款字幕第1张"], tags=["字幕"])
    assert "同款字幕第1张" in related and "另类案例" in related and len(related.splitlines()) == 2


def test_exclusions_corrections_and_source_scope_apply_to_all_evidence(lab):
    lab.add_source()
    lab.add_source("102")
    prefs = lab.rt.prefs
    a, _ = feedback(lab, "同群摘要", "like", category="聊天截图")
    b, _ = feedback(lab, "另一个摘要", "manual_score", manual_score=85)
    feedback(lab, "异群示例", "manual_score", gid="102", manual_score=50)
    feedback(lab, "伪造来源", "manual_score", item=lab.add_item(gid="102"), manual_score=1)
    foreign, _ = feedback(lab, "其他主人")
    with lab.rt.cache._db(write=True) as conn:
        conn.execute("UPDATE relay_feedback SET owner='foreign' WHERE item_id=?", (foreign,))
    _, correction = feedback(lab, "", "wrong_category", item=a, corrected_category="二次元插画")
    assert prefs.retrieve_examples(gid="101", lane="art") == "- 喜欢[涩图] 同群摘要"
    assert prefs.retrieve_examples(gid="101", lane="fun") == "- 人工85分[屎] 另一个摘要"
    assert prefs.retrieve_examples(gid="101", exclude_item_ids=iter([a, b])) == ""
    assert prefs.remove(correction)
    assert prefs.retrieve_examples(gid="101", lane="art") == ""
    assert prefs.retrieve_examples(gid="101", lane="fun", exclude_item_ids=(b,)) == "- 喜欢[屎] 同群摘要"


def test_expired_excluded_and_recalled_feedback_never_leaks_via_statistics(lab):
    lab.add_source()
    a, _ = feedback(lab, "将过期", "manual_score", manual_score=75)
    b, _ = feedback(lab, "已排除", "dislike")
    c, _ = feedback(lab, "已撤回", "like")
    cache = lab.rt.cache
    assert cache.exclude(b, True)
    cache.recall("101", cache.get(c)["mid"])
    lab.now = cache.get(a)["at"] + TTL - 1
    assert lab.rt.prefs.retrieve_examples(gid="101") == "- 人工75分[屎] 将过期"
    lab.now += 1
    assert lab.rt.prefs.retrieve_examples(gid="101") == ""
    assert lab.rt.prefs.summary(gid="101")["total"] == 3


def test_examples_are_bounded_and_distinct_within_each_feedback_type(lab):
    lab.add_source()
    for signal in ("like", "dislike", "manual_score"):
        for index in (1, 2, 3, 3):
            feedback(lab, f"{signal}{index}" + "长" * 120, signal, manual_score=index)
    text = lab.rt.prefs.retrieve_examples(gid="101")
    assert len(text) <= MAX_PREF_CHARS
    assert len(set(text.splitlines())) == len(text.splitlines()) == 4
    for label in ("喜欢", "不喜欢", "人工"):
        assert 1 <= text.count("- " + label) <= 2


def test_candidate_limit_cannot_separate_an_early_score_from_a_new_vote(lab):
    lab.add_source()
    item, _ = feedback(lab, "历史分", "manual_score", manual_score=57)
    for i in range(200):
        feedback(lab, f"其他记录{i}", "dislike")
    feedback(lab, "较晚评价", item=item)
    result = lab.rt.prefs.retrieve_examples(gid="101")
    assert "- 喜欢[屎] 较晚评价（人工57分）" in result
    assert "- 人工" not in result


def test_previous_stage_scores_are_local_ranking_hints_only(lab):
    lab.add_source()
    feedback(lab, "初评误判", "dislike", intake_score=98, outbound_score=7)
    feedback(lab, "复评误判", "dislike", intake_score=9, outbound_score=95)
    feedback(lab, "更相关", "dislike")
    retrieve = lab.rt.prefs.retrieve_examples
    assert retrieve(gid="101") == "- 不喜欢[屎] 更相关\n- 不喜欢[屎] 初评误判"
    assert retrieve(gid="101", lane="fun") == "- 不喜欢[屎] 更相关\n- 不喜欢[屎] 复评误判"


def test_preference_senders_rechecked_at_selection_and_before_use(lab):
    lab.add_source()
    lab.add_source("102")
    prefs = lab.rt.prefs
    a, _ = feedback(lab, "甲的反馈", item=lab.add_item(uid="1111"))
    b, _ = feedback(lab, "乙的反馈", "manual_score", item=lab.add_item(uid="2222"), manual_score=0)
    feedback(lab, "机器人自身", "dislike", item=lab.add_item(uid="800"))
    feedback(lab, "甲在其他群", gid="102", item=lab.add_item(gid="102", uid="1111"))
    selected = []
    prompt = prefs.retrieve_examples(gid="101", selected_item_ids=selected)
    assert selected == [a, b] and a not in prompt and b not in prompt and "机器人自身" not in prompt
    assert prefs.examples_allowed("101", selected)
    assert not prefs.examples_allowed("102", selected)
    lab.blacklist.add(1111, 101)
    assert not prefs.examples_allowed("101", selected)
    assert prefs.retrieve_examples(gid="101", selected_item_ids=selected) == "- 人工0分[屎] 乙的反馈"
    assert selected == [b] and prefs.examples_allowed("101", selected)
    assert "甲在其他群" in prefs.retrieve_examples(gid="102")
    lab.blacklist.add(2222)
    assert not prefs.examples_allowed("101", selected)
    assert prefs.retrieve_examples(gid="101", selected_item_ids=selected) == ""
    assert selected == [] and prefs.examples_allowed("101", selected)
    lab.db.set_state("features", "blacklist", False)
    assert prefs.examples_allowed("101", [a, b])


def test_revoking_images_blocks_visual_and_mixed_summaries_but_keeps_text(lab):
    lab.add_source()
    prefs = lab.rt.prefs
    image, _ = feedback(lab, "图片摘要", item=lab.add_item(kind="image"))
    mixed, _ = feedback(lab, "图文摘要", "dislike")
    text, _ = feedback(lab, "文字摘要", "manual_score", manual_score=59)
    # Mixed forwards can retain an image reference even after the blob is gone.
    with lab.rt.cache._db(write=True) as conn:
        conn.execute(
            "UPDATE items SET payload=json_set(payload,'$.nodes[0].images',json_array('img_ref')) WHERE id=?",
            (mixed,),
        )
    selected = []
    prefs.retrieve_examples(gid="101", selected_item_ids=selected)
    assert selected == [image, mixed, text]
    lab.add_source(images=False)
    assert not prefs.examples_allowed("101", selected)
    assert not prefs.examples_allowed("101", [image])
    assert not prefs.examples_allowed("101", [mixed])
    assert prefs.examples_allowed("101", [text])
    assert prefs.retrieve_examples(gid="101", selected_item_ids=selected) == "- 人工59分[屎] 文字摘要"
    assert selected == [text]
    lab.add_source(models=False, images=False)
    assert not prefs.examples_allowed("101", selected)
    assert prefs.retrieve_examples(gid="101") == ""


def test_request_recheck_rejects_removed_feedback_and_lost_group_access(lab):
    lab.add_source()
    prefs = lab.rt.prefs
    first, fid = feedback(lab, "被移除的反馈")
    second, _ = feedback(lab, "正常反馈")
    assert prefs.examples_allowed("101", [first, second])
    assert prefs.remove(fid)
    assert not prefs.examples_allowed("101", [first, second])
    assert prefs.examples_allowed("101", [second])
    lab.db.set_state("admin_workspace", "800:groups", {"items": []})
    assert not prefs.examples_allowed("101", [second])
    assert prefs.retrieve_examples(gid="101") == ""


def test_preference_selection_uses_one_bot_db_connection_and_no_partial_runtime(lab, monkeypatch):
    from unittest.mock import Mock

    from packages.core.relay_preferences import RelayPreferences

    lab.add_source()
    item, _ = feedback(lab, "保留")
    feedback(lab, "另一个", "dislike")
    connect = Mock(wraps=lab.db.connect)
    monkeypatch.setattr(lab.db, "connect", connect)
    assert lab.rt.prefs.retrieve_examples(gid="101")
    connect.assert_called_once_with()
    incomplete = RelayPreferences(lab.rt.cache, clock=lambda: lab.now, db=lab.db)
    assert incomplete.retrieve_examples(gid="101") == ""
    assert not incomplete.examples_allowed("101", [item])


@pytest.mark.parametrize("history", [False, True])
async def test_request_guard_rechecks_a_different_sender_after_prompt_assembly(lab, history):
    from packages.core.relay_reassessment import start_recent_review
    from packages.core.relay_stages.reassessment import step_reassessment

    lab.add_source()
    lab.enable_v2()
    feedback(lab, "仅作参考", item=lab.add_item(uid="1111"))
    lab.add_rule(outbound_model="qwen")
    current = lab.advance_new_item(uid="2222")

    def check_guard(evaluate):
        async def guarded(model, rows, allowed, **kwargs):
            assert [r["id"] for r in rows] == [current]
            assert "仅作参考" in kwargs["preferences"] and allowed()
            lab.blacklist.add(1111, 101)
            assert not allowed()
            lab.blacklist.remove(1111, 101)
            return await evaluate(model, rows, allowed, **kwargs)

        return guarded

    lab.ai.evaluate_intake = check_guard(lab.ai.evaluate_intake)
    lab.ai.evaluate_outbound = check_guard(lab.ai.evaluate_outbound)
    if history:
        assert start_recent_review(lab.rt, "sender-permissions", limit=1)
        assert await step_reassessment(lab.rt.v2)
        assert await step_reassessment(lab.rt.v2)
    else:
        lab.rt.cache.enqueue_job(current, "101", "intake", model="qwen")
        assert await lab.rt.v2.step_intake(seed=False)
        assert await lab.rt.v2.step_outbound()
    assert len(lab.ai.intake_calls) == len(lab.ai.outbound_calls) == 1


@pytest.mark.parametrize("signal,label,miss", [("like", "喜欢", 0), ("dislike", "不喜欢", 100)])
def test_intake_balances_distinct_categories_per_vote_without_changing_lane(lab, signal, label, miss):
    lab.add_source()
    feedback(lab, "远处灯塔", signal, category="二次元插画")
    feedback(lab, "另一条同类误判", signal, intake_score=miss)
    feedback(lab, "相关通知", signal, tags=["通知"])
    retrieve = lab.rt.prefs.retrieve_examples
    expected = [f"- {label}[屎] 相关通知", f"- {label}[涩图] 远处灯塔"]
    assert retrieve(gid="101").splitlines() == expected
    assert retrieve(gid="101", tags=["通知"]).splitlines() == expected
    assert retrieve(gid="101", lane="fun").splitlines() == [
        expected[0], f"- {label}[屎] 另一条同类误判",
    ]
    assert retrieve(gid="101", lane="art") == expected[1]


def test_intake_spare_slot_covers_the_other_lane_and_keeps_unclassified_negative(lab):
    lab.add_source()
    feedback(lab, "插画正例", category="涩图")
    feedback(lab, "通知正例")
    feedback(lab, "回话贴纸", "dislike", category="反应表情")
    feedback(lab, "同类误推", "dislike", intake_score=100)
    feedback(lab, "旧人工分", "manual_score", manual_score=100, intake_score=0)
    feedback(lab, "新人工分", "manual_score", manual_score=88)
    prefs = lab.rt.prefs
    selected = []
    prompt = prefs.retrieve_examples(gid="101", selected_item_ids=selected)
    assert len(selected) == len(prompt.splitlines()) == 4
    assert "- 喜欢[涩图] 插画正例" in prompt and "- 喜欢[屎] 通知正例" in prompt
    assert "- 人工88分[屎] 新人工分" in prompt and "- 不喜欢[屎] 同类误推" in prompt
    feedback(lab, "回话负例", "dislike", category="")
    assert "- 不喜欢 回话负例" in prefs.retrieve_examples(gid="101")
    assert "回话负例" not in prefs.retrieve_examples(gid="101", lane="fun")


def test_unclassified_reaction_does_not_replace_a_distinct_lane_or_gain_a_label(lab):
    lab.add_source()
    art, _ = feedback(lab, "画面负例", "dislike", category="涩图")
    feedback(lab, "标题负例", "dislike")
    feedback(lab, "回话贴纸", "dislike", category="反应表情")
    retrieve = lab.rt.prefs.retrieve_examples
    assert set(retrieve(gid="101").splitlines()) == {"- 不喜欢[涩图] 画面负例", "- 不喜欢[屎] 标题负例"}
    assert set(retrieve(gid="101", exclude_item_ids=[art]).splitlines()) == {
        "- 不喜欢 回话贴纸", "- 不喜欢[屎] 标题负例",
    }


def test_intake_balance_uses_only_authorized_distinct_examples_and_corrected_categories(lab):
    lab.add_source()
    prefs = lab.rt.prefs
    corrected, _ = feedback(lab, "改判示例")
    feedback(lab, "", "wrong_category", item=corrected, corrected_category="涩图")
    feedback(lab, "被屏蔽", category="涩图", item=lab.add_item(uid="1111"))
    lab.blacklist.add(1111, 101)
    feedback(lab, "同样内容", category="涩图")
    feedback(lab, "其他内容", intake_score=0)
    feedback(lab, "同样内容")
    assert prefs.retrieve_examples(gid="101").splitlines() == [
        "- 喜欢[屎] 同样内容", "- 喜欢[涩图] 改判示例",
    ]
    assert prefs.retrieve_examples(gid="101", exclude_item_ids=[corrected]).splitlines() == [
        "- 喜欢[屎] 同样内容", "- 喜欢[屎] 其他内容",
    ]
