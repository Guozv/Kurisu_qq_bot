import asyncio
import copy

import pytest

from services.steam_notifier.queries import SteamResult

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.media import MediaRef
from packages.core.reply_blacklist import GroupReplyBlacklist
from packages.core.notifications import Dispatcher


class LLM:
    def __init__(self):
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        return "测试回复"


@pytest.fixture
def router(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="100,200")
    return Router(settings, Database(settings.database_path), LLM())


def private(text, user=900):
    return Request(800, user, "private", user, text)


def group(text, *, user=901, target=100, addressed=True, bot=800, attachments=()):
    return Request(bot, user, "group", target, text, addressed=addressed, attachments=attachments)


async def test_owner_private_manages_global_and_group_rules(router):
    assert "全部群" in await router.handle(private("#blacklist add 901"))
    assert "群 100" in await router.handle(private("#blacklist add 902 100"))
    listing = await router.handle(private("#blacklist list"))
    assert "901（全部群）" in listing and "902（群 100）" in listing
    assert "901" in await router.handle(private("#blacklist list 200"))
    assert "902" not in await router.handle(private("#blacklist list 200"))
    assert await router.handle(group("hello", target=100)) is None
    assert await router.handle(group("hello", target=200)) is None
    assert await router.handle(group("hello", user=902, target=100)) is None
    assert await router.handle(group("hello", user=902, target=200)) == "测试回复"
    assert "已移除" in await router.handle(private("#blacklist remove 901"))
    assert await router.handle(group("hello")) == "测试回复"


@pytest.mark.parametrize("text", ["hello", "#ping", "#help", "#reset", "#search test", "#steam", "#bili BV13x41117TL", "#pixiv 1001", "#pid 1001"])
async def test_blocked_user_never_enters_chat_or_command_handlers(router, text, monkeypatch):
    router.blacklist.add(901)

    async def unexpected(req):
        raise AssertionError("Blocked request reached processing")

    monkeypatch.setattr(router, "_handle_authorized", unexpected)
    assert await router.handle(group(text)) is None
    assert router.llm.calls == []
    with router.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


@pytest.mark.parametrize("text", ["#steam", "#bili BV13x41117TL", "#pixiv 1001", "#pid 1001"])
async def test_direct_unaddressed_commands_also_respect_blacklist(router, text):
    router.blacklist.add(901, 100)
    assert await router.handle(group(text, addressed=False)) is None


async def test_blocked_images_and_quoted_messages_are_ignored_before_resolution(router, monkeypatch):
    router.blacklist.add(901)

    async def unexpected(*args, **kwargs):
        raise AssertionError("Blocked attachment was read")

    monkeypatch.setattr(router, "prepare_request_media", unexpected)
    req = group("看这个", attachments=(MediaRef("image", "test-image"),))
    req.reply_message_id = 123
    assert await router.handle(req) is None


async def test_rules_cannot_be_managed_by_nonowner_or_from_group(router):
    assert await router.handle(private("#blacklist add 902", user=901)) is None
    assert "仅供主人" in await router.handle(group("#blacklist add 902", user=901))
    assert "仅供主人" in await router.handle(group("#blacklist add 902", user=900))
    assert router.blacklist.entries() == []
    assert "#blacklist" in await router.handle(private("#help"))
    assert "#blacklist" not in await router.handle(group("#help", user=901))


async def test_self_block_in_groups_preserves_owner_private_management(router):
    assert "屏蔽" in await router.handle(private("#blacklist add 900"))
    assert await router.handle(group("hello", user=900)) is None
    assert await router.handle(private("hello")) == "测试回复"
    assert "900" in await router.handle(private("#blacklist list"))
    assert "移除" in await router.handle(private("#blacklist remove 900"))
    assert await router.handle(group("hello", user=900)) == "测试回复"


async def test_global_rule_precedence_and_remove_all_scopes(router):
    await router.handle(private("#blacklist add 901"))
    await router.handle(private("#blacklist add 901 100"))
    assert "全群规则仍生效" in await router.handle(private("#blacklist remove 901 100"))
    assert router.blacklist.blocked(100, 901)
    await router.handle(private("#blacklist add 901 200"))
    await router.handle(private("#blacklist remove 901"))
    assert router.blacklist.entries() == []
    assert not router.blacklist.blocked(100, 901)


async def test_feature_switch_can_temporarily_disable_and_restore_rules(router):
    await router.handle(private("#blacklist add 901"))
    assert await router.handle(group("#ping")) is None
    await router.handle(private("#feature blacklist off"))
    assert await router.handle(group("hello")) == "测试回复"
    await router.handle(private("#feature blacklist on"))
    assert await router.handle(group("hello")) is None


@pytest.mark.parametrize("argument", [
    "add", "add -1", "add 0", "add 01", "add invalid", "add 9223372036854775808",
    "add 901 0", "add 901 -1", "add 901 100 extra", "remove", "list 0", "list 100 extra",
])
async def test_invalid_inputs_do_not_change_rules(router, argument):
    assert "群聊回复黑名单，由主人私聊管理" in await router.handle(private("#blacklist " + argument))
    assert router.blacklist.entries() == []


async def test_group_must_be_allowed_before_adding_scoped_rule(router):
    assert "允许名单" in await router.handle(private("#blacklist add 901 999"))
    assert router.blacklist.entries() == []


async def test_same_qq_in_other_groups_and_other_qqs_are_independent(router):
    await router.handle(private("#blacklist add 901 100"))
    assert await router.handle(group("hello", target=100, user=901)) is None
    assert await router.handle(group("hello", target=100, user=902)) == "测试回复"
    assert await router.handle(group("hello", target=200, user=901)) == "测试回复"
    assert await router.handle(group("hello", target=999, user=902)) is None
    assert await router.handle(group("hello", target=100, user=902, bot=801)) is None


async def test_rule_changes_while_request_is_queued_are_rechecked(router):
    scope = "800:group:100"
    lock = router.request_locks.setdefault(scope, asyncio.Lock())
    await lock.acquire()
    task = asyncio.create_task(router.handle(group("hello")))
    await asyncio.sleep(0)
    await router.handle(private("#blacklist add 901"))
    lock.release()
    assert await task is None and router.llm.calls == []


async def test_rule_added_during_slow_generation_suppresses_late_reply(router):
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return "较慢的测试回复"

    router.llm.complete = slow
    task = asyncio.create_task(router.handle(group("hello")))
    await asyncio.wait_for(entered.wait(), 1)
    await router.handle(private("#blacklist add 901 100"))
    release.set()
    assert await task is None


async def test_restart_preserves_rules_and_separates_robot_accounts(router):
    await router.handle(private("#blacklist add 901 100"))
    restarted = Router(router.settings, Database(router.db.path), LLM())
    assert await restarted.handle(group("hello")) is None
    other = GroupReplyBlacklist(router.db, 801)
    assert not other.blocked(100, 901)
    other.add(901, 200)
    router.blacklist.remove(901)
    assert other.blocked(200, 901)


async def test_concurrent_updates_keep_every_user_and_duplicate_add_is_idempotent(router):
    await asyncio.gather(*(asyncio.to_thread(router.blacklist.add, user, 100) for user in range(1000, 1020)))
    assert len(router.blacklist.entries()) == 20
    assert router.blacklist.add(1000, 100) is False
    assert len(router.blacklist.entries()) == 20


async def test_pending_steam_query_is_suppressed_but_scheduled_broadcast_is_allowed(router):
    store = router.blacklist
    store.remember_notification("steam:query:test", 100, 901)
    store.add(901)
    assert not store.notification_allowed("steam:query:test:group:100", 100)
    assert store.notification_allowed("steam:daily:2026-11-04:group:100", 100)
    assert store.notification_allowed("steam:query:legacy:group:100", 100)


@pytest.mark.parametrize("feature", ["bili", "pixiv"])
async def test_pending_download_notification_checks_original_requester(router, feature):
    service = getattr(router, feature)
    req = group("unused")
    argument = "BV13x41117TL" if feature == "bili" else "1001"
    identifier = service.submit(req, argument)
    router.blacklist.add(901, 100)
    assert not router.blacklist.notification_allowed(f"{feature}:{identifier}:result:test", 100)
    assert not router.blacklist.notification_allowed(f"{feature}:{identifier}:error", 100)
    assert not router.blacklist.notification_allowed(f"{feature}:{identifier}:result:test", 200)
    assert router.blacklist.notification_allowed(f"{feature}:999999999999999999:result:test", 100)


async def test_blocklist_added_during_steam_preparation_prevents_enqueue(router, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_query(*args):
        entered.set()
        await release.wait()
        return SteamResult("test", [{"title": "test"}])

    monkeypatch.setattr("apps.qqbot.plugins.steam.cold_lookup", slow_query)
    task = asyncio.create_task(router.handle(group("#steam 101")))
    await asyncio.wait_for(entered.wait(), 1)
    await router.handle(private("#blacklist add 901"))
    release.set()
    assert await task is None
    with router.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


async def test_dispatcher_cancels_already_queued_reply_for_blocked_user(router):
    class Client:
        sent = []

        async def ready(self):
            return True

        async def send_group_forward(self, *args):
            self.sent.append(args)

    router.blacklist.remember_notification("steam:query:queued", 100, 901)
    router.db.enqueue("steam:query:queued:group:100", "group", 100, "queued reply")
    router.blacklist.add(901)
    client = Client()
    await Dispatcher(router.settings, router.db, client).tick()
    assert client.sent == []
    with router.db.transaction() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "cancelled"


def test_reply_access_and_backend_use_fresh_single_snapshots(router, monkeypatch):
    req = group("核对一下")
    router.blacklist.add(req.user_id, req.target_id)
    backend = router.chat.backends
    backend.set_default("gpt")
    original = router.db.connect
    calls = []

    def connect():
        calls.append(True)
        return original()

    monkeypatch.setattr(router.db, "connect", connect)
    assert router.blacklist.blocked(req.target_id, req.user_id)
    assert backend.resolve(req) == "gpt"
    assert len(calls) == 2
    router.db.set_state("features", "blacklist", False)
    backend.set_group(req.target_id, "deepseek")
    calls.clear()
    assert not router.blacklist.blocked(req.target_id, req.user_id)
    assert router.blacklist.blocked(req.target_id, req.user_id, respect_feature=False)
    assert backend.resolve(req) == "deepseek"
    assert backend.resolve(private("核对一下")) == "gpt"
    assert len(calls) == 4
