import pytest
from apps.qqbot.help import parse_help
from apps.qqbot.router import Router, Request
from apps.qqbot.registry import PluginSpec
from packages.core.config import Settings
from packages.core.db import Database


class NoModel:
    configured = False

    async def complete(self, *args, **kwargs):
        pytest.fail("Help must not call a model")


@pytest.fixture
def setup(tmp_path):
    settings = Settings(
        _env_file=None,
        bot_qq=800,
        owner_qq=900,
        data_dir=tmp_path,
        allowed_groups="700",
        llm_api_key="synthetic-private-key",
        speech_enabled=False,
    )
    db = Database(settings.database_path)
    return Router(settings, db, llm=NoModel()), db


def request(text, qq=900, kind="private", group=700, addressed=False):
    return Request(
        bot_id=800,
        user_id=qq,
        kind=kind,
        target_id=group if kind == "group" else qq,
        text=text,
        addressed=addressed,
    )


@pytest.mark.parametrize(
    "command,argument",
    [
        ("-help", ""),
        ("#help", ""),
        ("#帮助", ""),
        ("-HELP Steam", "Steam"),
        ("-help 校园跑", "校园跑"),
        ("#HELP steam", "steam"),
    ],
)
def test_help_parser_aliases(command, argument):
    assert parse_help(command) == argument


@pytest.mark.parametrize("text", ["帮助", "help", "/help", "-helpful", "#helper", "-helpsteam", "帮助手册", "--help", "-steam 优惠"])
def test_help_parser_does_not_capture_other_messages(text):
    assert parse_help(text) is None


async def test_owner_gets_guides_without_model_or_task_side_effects(setup):
    router, db = setup
    root = await router.handle(request("-help"))
    assert "-help" in root and "#steam" in root and "#hustrun" in root and "-help 管理" in root
    campus = await router.handle(request("-help 校园跑"))
    assert "本学期" in campus and "U前缀" in campus and "#hustrun 邀请" in campus
    assert "synthetic-private-key" not in root + campus
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM hust_jobs").fetchone()[0] == 0


async def test_owner_help_aliases_and_native_feature_guides(setup):
    router, _ = setup
    root = await router.handle(request("-help"))
    assert root == await router.handle(request("#help"))
    for alias in ("#search", "#websearch", "#搜 "):
        assert alias not in root
    steam = await router.handle(request("-help Steam"))
    assert "#steam 史低" in steam and "#steam 新游" in steam
    assert "#bili 状态" in await router.handle(request("-help B站"))
    assert "语音暂未启用" in await router.handle(request("-help 图片"))


async def test_guest_help_only_opens_campus_docs_not_other_private_features(setup):
    router, _ = setup
    root = await router.handle(request("-help", 901))
    assert "#hustrun" in root and "#steam" not in root and "#ddl" not in root
    campus = await router.handle(request("-help 校园跑", 901))
    assert "#hustrun 绑定" in campus and "#hustrun 邀请" not in campus
    assert "#steam 史低" not in await router.handle(request("-help steam", 901))
    assert await router.handle(request("#steam", 901)) is None
    assert await router.handle(request("#status", 901)) is None
    assert await router.handle(request("普通聊天", 901)) is None


async def test_group_direct_help_preserves_allowlist_and_private_docs(setup):
    router, _ = setup
    root = await router.handle(request("-help", 901, "group"))
    assert "#steam" in root and "#bili" in root
    assert "#ddl" not in root and "#hustrun" not in root and "#group allow" not in root
    assert "#hustrun 上传" not in await router.handle(request("-help 校园跑", 901, "group"))
    assert await router.handle(request("-help", 901, "group", 701)) is None
    assert await router.handle(request("帮助", 901, "group")) is None


async def test_blacklist_applies_to_direct_help(setup):
    router, _ = setup
    router.blacklist.add(901, 700)
    assert await router.handle(request("-help Steam", 901, "group")) is None


async def test_disabled_feature_still_has_an_explanatory_guide(setup):
    router, db = setup
    db.set_state("features", "steam", False)
    guide = await router.handle(request("-help steam"))
    assert "已关闭" in guide and "#steam 优惠" in guide


async def test_new_plugin_automatically_joins_help_and_can_supply_its_guide(setup):
    router, _ = setup

    async def forbidden(*args):
        pytest.fail("A help request must not execute a plugin")

    router.plugins.append(
        PluginSpec("calendar", "日历查询", {"calendar": "查询日历"}, forbidden, guide="用法：#calendar 今天")
    )
    assert "#calendar" in await router.handle(request("-help"))
    assert await router.handle(request("-help calendar")) == "用法：#calendar 今天"
