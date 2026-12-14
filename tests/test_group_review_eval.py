import json
import random
from unittest.mock import AsyncMock

from packages.core.chat import ChatService
from packages.core.config import Settings
from packages.core.db import Database
from scripts.eval_group_review import CASES, blind, compare, valid


def test_blinding_collapses_identical_drafts_and_keeps_method_names_out_of_judge_prompt():
    versions = {"draft": "甲", "correct": "甲", "rewrite": "乙"}
    packet, key = blind(CASES[0], versions, random.Random(5))
    assert len(packet["answers"]) == 2
    assert key["draft"] == key["correct"] != key["rewrite"]
    assert not any(m in json.dumps(packet) for m in versions)
    assert all(packet["answers"][key[m]] == value for m, value in versions.items())


def test_judge_must_score_exactly_every_blinded_answer_with_typed_ratings():
    ratings = dict(fact=2, focus=1, natural=2, question=False, tail=True, advice=False)
    assert valid({"A": ratings}, {"A": "甲"})
    assert not valid({"B": ratings}, {"A": "甲"})
    assert not valid({"A": ratings}, {"A": "甲", "B": "乙"})
    for k, value in [("fact", True), ("focus", -1), ("natural", 3), ("tail", "no")]:
        assert not valid({"A": {**ratings, k: value}}, {"A": "甲"})


async def test_review_pair_exercises_both_real_editors_and_a_clean_judge_session(tmp_path):
    s = Settings(_env_file=None, bot_qq=800, allowed_groups="100", data_dir=tmp_path,
                 group_chat_persona="kurisu", refine_enabled=True)
    model = AsyncMock()
    model.complete.side_effect = ['{"answer":"嗯，我在。"}', '{"answer":"我在呢。"}']
    score = dict(fact=2, focus=2, natural=2, question=False, tail=False, advice=False)
    model.complete_message.return_value = {"content": json.dumps({"A": score, "B": score})}
    chat = ChatService(s, Database(s.database_path), model)
    result = await compare(chat, CASES[0])
    assert result["scores"] == {"A": score, "B": score}
    inputs = [c.args[0] for c in model.complete.await_args_list]
    assert len(inputs) == 2 and inputs[0][-1] == inputs[1][-1]
    assert inputs[0][0] != inputs[1][0]
    judge, = model.complete_message.await_args_list
    assert not any(word in str(judge.args) for word in ("revision_draft", "correct", "rewrite"))
    with chat.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
