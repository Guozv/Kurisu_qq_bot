import asyncio
import copy
import json

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        return "模型答复"


@pytest.fixture
def router(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800, allowed_groups="100,200")
    db = Database(settings.database_path)
    return Router(settings, db, FakeLLM())


def request(text, *, kind="private", user=900, target=None, addressed=True, bot=800, nickname="群成员"):
    return Request(
        bot_id=bot,
        user_id=user,
        kind=kind,
        target_id=target if target is not None else user,
        text=text,
        addressed=addressed,
        nickname=nickname,
    )


@pytest.mark.parametrize("req", [
    request("secret", user=901),
    request("secret", bot=801),
    request("echo", user=800),
    request("hello", kind="group", target=999, user=901),
    request("hello", kind="group", target=100, user=901, addressed=False),
    request("hello", kind="other", target=100, user=901),
])
async def test_rejected_events_never_call_model_or_write_conversation(router, req):
    assert await router.handle(req) is None
    assert router.llm.calls == []
    with router.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


async def test_owner_private_and_two_groups_keep_distinct_history(router):
    contexts = [
        request("只属于私人会话的口令 private-secret"),
        request("只属于甲群的口令 alpha-secret", kind="group", user=901, target=100, nickname="甲用户"),
        request("只属于乙群的口令 beta-secret", kind="group", user=902, target=200, nickname="乙用户"),
    ]
    for req in contexts:
        assert await router.handle(req) == "模型答复"
    assert len(router.llm.calls) == 3
    # Every initial call contains only its own request, even though the same
    # model client and SQLite database are shared across all three contexts.
    for messages, own, other in [
        (router.llm.calls[0], "private-secret", ["alpha-secret", "beta-secret"]),
        (router.llm.calls[1], "alpha-secret", ["private-secret", "beta-secret"]),
        (router.llm.calls[2], "beta-secret", ["private-secret", "alpha-secret"]),
    ]:
        prompt = json.dumps(messages, ensure_ascii=False)
        assert own in prompt
        assert not any(secret in prompt for secret in other)
    alpha = json.loads(router.llm.calls[1][-1]["content"])
    assert alpha["speaker_id"] == 901
    assert alpha["speaker_name"] == "甲用户"
    await router.handle(request("甲群追问", kind="group", user=903, target=100))
    prompt = json.dumps(router.llm.calls[-1], ensure_ascii=False)
    assert "alpha-secret" in prompt
    assert "private-secret" not in prompt
    assert "beta-secret" not in prompt
    current = router.llm.calls[-1]
    assert [m["role"] for m in current if m["role"]!="system"] == ["user","assistant","user"]
    assert current[0]["role"]=="system" and current[-2]["role"]=="system"
    assert current[2]["content"] == "模型答复"
    context = next(m["content"] for m in current if m["role"]=="system" and "history_reply_targets" in m["content"])
    identity = json.loads(context[context.index("{"):])
    assert identity["history_reply_targets"][0]["reply_to_speaker_id"] == 901


@pytest.mark.parametrize("command", ["#status", "#feature gmail off", "#group allow 300", "#ddl list", "#steam subscribe 100"])
@pytest.mark.parametrize("user", [900, 901])
async def test_management_requires_owner_private_even_when_owner_is_in_group(router, command, user):
    result = await router.handle(request(command, kind="group", user=user, target=100))
    assert "主人" in result
    assert "私聊" in result
    assert router.groups == [100, 200]
    assert router.db.get_state("features", "gmail") is None
    assert router.steam.subscriptions() == []
    assert router.llm.calls == []


async def test_owner_can_manage_groups_only_private_and_removal_revokes_subscription(router):
    assert "允许名单" in await router.handle(request("#group allow 300"))
    assert router.groups == [100, 200, 300]
    assert "开启" in await router.handle(request("#steam subscribe 300"))
    assert router.steam.subscriptions() == [{"target_kind": "group", "target_id": 300}]
    router.db.enqueue("steam:test:300", "group", 300, "pending group notification")
    assert "允许名单" in await router.handle(request("#group remove 300"))
    assert router.groups == [100, 200]
    assert router.steam.subscriptions() == []
    with router.db.transaction() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "cancelled"
    assert await router.handle(request("@bot hello", kind="group", user=901, target=300)) is None


async def test_feature_switches_apply_to_chat_and_plugins(router):
    assert "关闭" in await router.handle(request("#feature chat off"))
    assert "关闭" in await router.handle(request("hello"))
    assert router.llm.calls == []
    assert "关闭" in await router.handle(request("#feature steam off"))
    assert "关闭" in await router.handle(request("#steam"))
    assert "开启" in await router.handle(request("#feature chat on"))
    assert await router.handle(request("hello")) == "模型答复"


async def test_group_help_hides_private_ddl_and_management_commands(router):
    text = await router.handle(request("#help", kind="group", user=901, target=100))
    assert "#steam" in text
    assert "#ddl" not in text
    assert "#status" not in text
    assert "#feature" not in text
    assert "#group" not in text
    private_text = await router.handle(request("#help"))
    assert all(command in private_text for command in ["#ddl", "#status", "#feature", "#group"])


async def test_reset_affects_only_current_scope(router):
    await router.handle(request("private-secret"))
    await router.handle(request("alpha-secret", kind="group", user=901, target=100))
    await router.handle(request("beta-secret", kind="group", user=902, target=200))
    assert "清空" in await router.handle(request("#reset", kind="group", user=901, target=100))
    await router.handle(request("fresh-alpha", kind="group", user=901, target=100))
    assert "alpha-secret" not in json.dumps(router.llm.calls[-1])
    await router.handle(request("private-follow-up"))
    assert "private-secret" in json.dumps(router.llm.calls[-1])
    await router.handle(request("beta-follow-up", kind="group", user=902, target=200))
    assert "beta-secret" in json.dumps(router.llm.calls[-1])


async def test_same_scope_serializes_model_calls_and_reset_waits_for_inflight_reply(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    db = Database(settings.database_path)
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowLLM(FakeLLM):
        async def complete(self, messages, **kwargs):
            self.calls.append(copy.deepcopy(messages))
            if len(self.calls) == 1:
                started.set()
                await release.wait()
            return f"answer-{len(self.calls)}"

    llm = SlowLLM()
    service = ChatService(settings, db, llm)
    scope = ConversationScope(800, "private", 900)
    first = asyncio.create_task(service.reply(scope, 900, "", "first"))
    await started.wait()
    second = asyncio.create_task(service.reply(scope, 900, "", "second"))
    await asyncio.sleep(0)
    assert len(llm.calls) == 1  # second request waits before reading history
    release.set()
    assert await asyncio.gather(first, second) == ["answer-1", "answer-2"]
    assert [message["content"] for message in llm.calls[1] if message["role"]!="system"] == ["first", "answer-1", "second"]
    # An arriving reset waits for an in-flight generation, then removes its
    # persisted answer too: no completed response resurrects cleared history.
    started.clear()
    release.clear()
    llm.calls.clear()
    third = asyncio.create_task(service.reply(scope, 900, "", "third"))
    await started.wait()
    reset = asyncio.create_task(service.clear(scope))
    await asyncio.sleep(0)
    assert not reset.done()
    release.set()
    await asyncio.gather(third, reset)
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations WHERE scope=?", (scope.key,)).fetchone()[0] == 0


async def test_conversation_scope_includes_bot_identity(router):
    service = router.chat
    await service.reply(ConversationScope(800, "group", 100), 901, "", "first-bot-secret")
    await service.reply(ConversationScope(801, "group", 100), 901, "", "second-bot-input")
    assert "first-bot-secret" not in json.dumps(router.llm.calls[-1])
