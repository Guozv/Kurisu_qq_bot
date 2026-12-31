"""Both legacy relay model paths emit only the two current categories."""

import json

import pytest

from packages.core.relay_ai import RelayAIError, _RULES, _decode, _response_format
from packages.core.relay_review import review_request
from test_relay_ai import bundle, env as env, item
from test_relay_runtime import lab as lab


def rating(**changes):
    return dict(category="屎", description="结尾反转", score=99, review_status="",
                is_portrait=False, is_reaction=False, context_required=False) | changes


@pytest.mark.parametrize("lane,choices", [
    ("fun", {"屎", ""}), ("art", {"涩图", ""}), ("art_extended", {"涩图", ""}), ("blind", {"屎", "涩图", ""})
])
def test_selection_has_only_share_categories(lane, choices):
    schema = _response_format({1: ("p", "image", True)}, lane)["json_schema"]["schema"]
    assert set(schema["properties"]["category"]["enum"]) == choices
    assert set(schema["properties"]) == set(schema["required"]) == {"ids", *rating()}
    for marker in ("剧情", "欣赏画面", "待核", "不要求商业证明", "年龄", "公开属性", "用途"):
        assert marker in _RULES[lane]
    for marker in ("抽象梗图", "神评论", "上下文截图", "动态梗图", "category=跳过"):
        assert marker not in _RULES[lane]


@pytest.mark.parametrize("lane,fields,accepted", [
    ("fun", {}, True),
    ("fun", {"category": "涩图"}, False),
    ("fun", {"review_status": "skipped"}, False),
    ("fun", {"is_reaction": True}, False),
    ("fun", {"is_portrait": True}, False),
    ("blind", {"category": "涩图", "is_portrait": True}, False),
    ("art", {"category": "涩图", "is_portrait": True}, False),
    ("art", {"category": "涩图"}, True),
    ("art_extended", {"category": "涩图", "is_portrait": True}, True),
    ("art_extended", {"category": "涩图", "is_portrait": True, "review_status": "pending"}, False),
    ("art_extended", {"category": "涩图", "context_required": True}, False),
])
def test_selection_veto_clears_sendable_ids(lane, fields, accepted):
    raw = json.dumps(dict(ids=[1], **rating(**fields)))
    result = _decode(raw, {1: ("p", "image", True)}, lane)
    assert result["ids"] == (["p"] if accepted else [])
    assert bool(result["review_status"]) != accepted
    if not accepted:
        assert result["score"] == (99 if fields.get("is_reaction") else 0) and not result["category"]


@pytest.mark.parametrize("fields", [
    {"is_portrait": "false"}, {"is_reaction": 0}, {"context_required": 1}, {"review_status": "approved"},
    {"category": "漫画"}, {"category": ""}, {"score": False}, {"description": False}, {"rewrite": "x"}
])
def test_new_format_rejects_missing_ambiguous_and_legacy_fields(fields):
    index = {1: ("p", "image", True)}
    with pytest.raises(RelayAIError):
        _decode(json.dumps(dict(ids=[1], **rating(**fields))), index)
    for missing in ("review_status", "is_portrait", "is_reaction", "context_required"):
        verdict = rating(ids=[1], category="涩图")
        del verdict[missing]
        with pytest.raises(RelayAIError):
            _decode(json.dumps(verdict), index, "art_extended")


def test_context_is_mandatory_even_if_model_disagrees_and_text_never_authorizes_photos():
    result = _decode(json.dumps(rating(ids=[1])), {1: ("p", "image", True)}, "fun", {1})
    assert result["ids"] == ["p"] and result["context_required"]
    for lane in _RULES:
        raw = json.dumps(rating(ids=[1], category="涩图", is_portrait=True, description="公开成人写真"))
        assert not _decode(raw, {1: ("text", "forward", False)}, lane)["ids"]
    raw = json.dumps(rating(ids=[], score=0, category="", review_status="skipped"))
    assert _decode(raw, {}, diagnostics=True)["skip_code"] == "model_skip"


def test_private_review_preserves_holds_context_and_reaction_score(env):
    rows = [item(i, "", image=True, context_required=i == 3) for i in range(1, 5)]
    call, _, fmt, keys, rejected = review_request(env, env.cache, rows, image_ocr=False)
    assert not rejected and call.max_tokens == 512
    properties = fmt["json_schema"]["schema"]["properties"]
    for ordinal, schema in properties.items():
        assert set(schema["required"]) == set(schema["properties"]) == set(rating())
        assert set(schema["properties"]["category"]["enum"]) == ({"屎", ""} if ordinal == "3" else {"屎", "涩图", ""})
    scores = call.decode(json.dumps({
        "1": rating(category="涩图", is_portrait=True, review_status="pending", description="年龄存疑"),
        "2": rating(is_reaction=True, context_required=True),
        "3": rating(description="名字甲看文书"),
        "4": rating(category="", review_status="skipped"),
    }))
    held, reaction, notice, skipped = [scores[key] for key in keys.values()]
    assert held["category"] == "涩图" and held["review_status"] == "pending" and held["is_portrait"]
    assert reaction["score"] == 99 and reaction["is_reaction"] and not reaction["context_required"]
    assert notice["context_required"] and "名字甲" not in notice["reason"]
    assert reaction["review_status"] == skipped["review_status"] == "skipped"
    assert not reaction["category"] and not skipped["category"]


def test_private_review_allows_mixed_records_only_with_visible_images(env):
    rows = [item(1, "标题是公开成人写真"), bundle(2)]
    call, _, _, keys, _ = review_request(env, env.cache, rows, image_ocr=False)
    with pytest.raises(ValueError):
        call.decode(json.dumps({"1": rating(category="涩图", is_portrait=True), "2": rating()}))
    result = call.decode(json.dumps({"1": rating(), "2": rating(category="涩图", is_portrait=True)}))
    assert result[keys["2"]]["category"] == "涩图" and result[keys["2"]]["is_portrait"]


@pytest.mark.parametrize("allowed,hold,send", [(False, "", False), (True, "pending", False),
                                               (True, "skipped", False), (True, "", True)])
async def test_auto_rechecks_current_permissions_and_prior_review(lab, allowed, hold, send):
    lab.source()
    lab.live(lane="art", art_portraits=allowed, kinds=["image"])
    key = lab.add("", image=True)
    if hold:
        cache = lab.runtime.cache
        review = dict(category="涩图" if hold == "pending" else "", score=99, status="scored", at=lab.now,
                      views=1, reason="照片待核", review_status=hold, is_portrait=True,
                      is_reaction=False, context_required=False)
        assert cache.save_review(cache.get(key), review, lambda: True)
    original = lab.models.pick

    async def pick(*args, **kw):
        result = await original(*args, **kw)
        return dict(result, category="涩图", is_portrait=True, score=100)

    lab.models.pick = pick
    await lab.tick(60)
    assert bool(lab.outbox()) == send
    assert bool(lab.runtime.view()["picks"]) == send
