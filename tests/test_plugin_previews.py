"""Structured plugin reads, using only synthetic data and the real admin job queue."""

from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from apps.qqbot.plugins import aidaily, cs, hltv, linkreader
from apps.qqbot.registry import PluginSpec, load_plugins
from packages.core.hltv_live import PlayerHit, RankedTeam
from packages.core.plugin_queries import PreviewField, PreviewSpec
from test_admin_management import client, env as env, login
from test_admin_workspace import directory, run


@pytest.fixture
def panel(env, monkeypatch):
    directory(env)
    for feature in ("cs", "hltv", "aidaily", "linkreader", "steam", "imagesearch"):
        env.db.set_state("features", feature, True)
    with env.db.transaction() as conn:
        conn.execute("INSERT INTO cs_subscriptions VALUES(101,'team',17,1)")
    forbidden = Mock(side_effect=AssertionError("A preview cannot route a QQ command or send a message"))
    monkeypatch.setattr(env.router, "handle", forbidden)
    monkeypatch.setattr("apps.qqbot.router.Request", forbidden)
    monkeypatch.setattr("packages.core.napcat.NapCatClient.call", forbidden)
    monkeypatch.setattr("packages.core.ai_daily_delivery.DailyDigest.request_detail", forbidden)
    monkeypatch.setattr("packages.core.ai_daily_delivery.DailyDigest.tick", forbidden)
    for plugin in (hltv, cs, linkreader, aidaily):
        monkeypatch.setattr(plugin, "handle", forbidden)
    yield env
    forbidden.assert_not_called()
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM outbox").fetchone()
        assert not conn.execute("SELECT 1 FROM chat_deliveries").fetchone()


def artifacts(env):
    with closing(env.db.connect()) as conn:
        return conn.execute("SELECT count(*) FROM admin_artifacts").fetchone()[0]


async def test_authenticated_catalog_is_data_only_and_new_plugin_uses_standard_form(panel, monkeypatch):
    callback = AsyncMock(return_value="扩展查询结果")
    spec = PreviewSpec("fixture_read", "自定义查询", callback, (
        PreviewField("query", "关键字", required=True, maximum=20),
        PreviewField("limit", "条数", "integer", default=5, minimum=1, maximum=10),
    ))
    plugin = PluginSpec("fixture", "本地只读测试", {}, None, previews=(spec,))
    panel.router.plugins.append(plugin)
    monkeypatch.setattr("apps.qqbot.registry.load_plugins", lambda: [*load_plugins(), plugin])
    async with client(panel) as c:
        url = "/api/workspace/queries"
        assert (await c.get(url)).status_code == 401
        await login(c)
        response = await c.get(url)
    assert response.status_code == 200 and "callback" not in response.text and "guard" not in response.text
    rows = {item["kind"]: item for item in response.json()["items"]}
    assert set(rows) == {
        "steam_price", "steam_deals", "steam_new", "read_link", "image_search", "hltv_top20",
        "hltv_news", "hltv_ranking", "hltv_player", "hltv_schedule", "hltv_results", "hltv_stats",
        "hltv_veto", "aidaily_brief", "aidaily_status", "aidaily_detail", "fixture_read",
    }
    assert rows["aidaily_detail"]["private"] and not rows["fixture_read"]["private"]
    assert all(item["enabled"] for item in rows.values())
    assert [f["label"] for f in rows["fixture_read"]["fields"]] == ["关键字", "条数"]
    assert rows["fixture_read"]["fields"][1]["maximum"] == 10
    params = {"kind": "fixture_read", "query": "  示例  "}
    assert (await run(panel, "ui.query", params))["data"]["text"] == "扩展查询结果"
    callback.assert_awaited_once_with(panel.router, {"kind": "fixture_read", "query": "示例", "limit": 5})
    panel.db.set_state("features", "fixture", False)
    assert (await run(panel, "ui.query", params, "disabled-fixture"))["state"] == "failed"
    assert callback.await_count == 1 and artifacts(panel) == 1


async def test_live_hltv_and_top20_use_structured_parameters_and_existing_sources(panel):
    live = panel.router._hltv_live = SimpleNamespace(
        ranking=AsyncMock(return_value=(RankedTeam(1, "FURIA", 1000),)),
        players=AsyncMock(return_value=(PlayerHit(7, "测试选手", "https://www.hltv.org/player/7/test"),)),
    )
    panel.router._hltv_news_feed = SimpleNamespace(reply=AsyncMock(return_value="新闻摘要"))
    panel.router.cs.top20.board = AsyncMock(return_value="年度榜单")
    for kind, fields, expected in (
        ("hltv_news", {}, "新闻摘要"),
        ("hltv_ranking", {"limit": 17}, "#1 FURIA  1000"),
        ("hltv_player", {"query": "选手A"}, "测试选手"),
        ("hltv_top20", {"year": "2025"}, "年度榜单"),
    ):
        result = await run(panel, "ui.query", {"kind": kind, **fields}, "query-" + kind)
        assert result["state"] == "done" and expected in result["data"]["text"]
    live.ranking.assert_awaited_once_with(17)
    live.players.assert_awaited_once_with("选手A")
    panel.router.cs.top20.board.assert_awaited_once_with(2025)
    assert artifacts(panel) == 4


@pytest.mark.parametrize("kind,mode", [
    ("hltv_schedule", "赛程"), ("hltv_results", "赛果"), ("hltv_stats", "数据"), ("hltv_veto", "BP"),
])
async def test_group_reads_are_scoped_and_never_interpret_filter_as_a_command(panel, monkeypatch, kind, mode):
    read = Mock(return_value="本群资料")
    monkeypatch.setattr(hltv, "query_hltv", read)
    params = {"kind": kind, "group": "101", "query": "102 指定战队"}
    result = await run(panel, "ui.query", params)
    assert result["state"] == "done"
    service, scope, actual_mode, target = read.call_args.args
    assert service is panel.router.cs and scope.key == "800:group:101"
    assert actual_mode == mode and target == "102 指定战队"
    for gid in ("0", "102", "103"):
        result = await run(panel, "ui.query", {**params, "group": gid}, "not-allowed-" + gid)
        assert result["state"] == "failed"
    assert read.call_count == 1 and artifacts(panel) == 1


@pytest.mark.parametrize("change", ["group", "replace", "delete", "cs", "hltv"])
async def test_scope_and_exact_subscriptions_are_checked_again_before_publication(panel, monkeypatch, change):
    def during_read(*_):
        if change == "group":
            panel.db.set_state("access", "groups", [102])
        elif change in ("delete", "replace"):
            with panel.db.transaction() as conn:
                conn.execute("DELETE FROM cs_subscriptions WHERE group_id=101")
                if change == "replace":
                    conn.execute("INSERT INTO cs_subscriptions VALUES(101,'team',17,2)")
        else:
            panel.db.set_state("features", change, False)
        return "不应展示"

    monkeypatch.setattr(hltv, "query_hltv", during_read)
    result = await run(panel, "ui.query", {"kind": "hltv_stats", "group": "101"})
    assert result["state"] == "failed" and result["data"]["status"] in (403, 409)
    assert "不应展示" not in str(result) and not artifacts(panel)


@pytest.mark.parametrize("stage", ["reader", "model", "none"])
async def test_link_preview_rechecks_switch_before_llm_and_after_answer(panel, stage):
    def read(url):
        if stage == "reader":
            panel.db.set_state("features", "linkreader", False)
        return SimpleNamespace(url=url, title="网页标题", text="合成原文", truncated=False)

    def complete(messages, **kwargs):
        assert "合成原文" in messages[-1]["content"] and "概括要点" in messages[-1]["content"]
        if stage == "model":
            panel.db.set_state("features", "linkreader", False)
        return "文章概要"

    panel.router.link_reader.read = AsyncMock(side_effect=read)
    panel.router.llm.complete = AsyncMock(side_effect=complete)
    result = await run(panel, "ui.query", {"kind": "read_link", "query": "https://example.org/article 概括要点"})
    panel.router.link_reader.read.assert_awaited_once_with("https://example.org/article")
    assert panel.router.llm.complete.await_count == int(stage != "reader")
    if stage == "none":
        assert "文章概要" in result["data"]["text"] and artifacts(panel) == 1
    else:
        assert result["state"] == "failed" and not artifacts(panel)


@pytest.mark.parametrize("params", [
    {"kind": "read_link", "query": "https://example.org/a?token=private-marker"},
    {"kind": "read_link", "query": "http://localhost/"},
    {"kind": "hltv_stats", "group": 101, "query": "https://example.org/unsafe"},
    {"kind": "hltv_ranking", "limit": True},
    {"kind": "hltv_ranking", "limit": 31},
    {"kind": "hltv_top20", "year": "2012"},
    {"kind": "hltv_top20", "year": "2020 2021"},
    {"kind": "hltv_player", "query": " "},
    {"kind": "aidaily_detail", "group": 101},
    {"kind": "aidaily_detail", "query": "#AI日报 详细"},
    {"kind": "aidaily_resend"},
])
async def test_invalid_query_cannot_reach_a_service_or_publish_an_artifact(panel, params, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("input validation must precede reads"))
    monkeypatch.setattr(hltv, "query_hltv", forbidden)
    monkeypatch.setattr(hltv, "_live", forbidden)
    monkeypatch.setattr(panel.router.link_reader, "read", forbidden)
    monkeypatch.setattr(panel.router.cs.top20, "board", forbidden)
    result = await run(panel, "ui.query", params)
    assert result["state"] == "failed" and "private-marker" not in str(result)
    forbidden.assert_not_called()
    assert artifacts(panel) == 0


async def test_ai_daily_reads_owner_cache_only_and_never_offers_a_shareable_artifact(panel):
    issue = {"day": "2026-01-01", "key": "aidaily:fixture", "brief": "今日速览",
             "forward": {"title": "日报标题", "nodes": ["完整内容一", "完整内容二"]}}
    panel.db.set_state("aidaily", "800:900", issue)
    panel.db.set_state("aidaily", "800:901", {**issue, "brief": "其他账号"})
    for suffix, expected in (("brief", "今日速览"), ("detail", "日报标题\n\n完整内容一\n\n完整内容二"), ("status", "最近一期")):
        result = await run(panel, "ui.query", {"kind": "aidaily_" + suffix}, "read-daily-" + suffix)
        assert result["state"] == "done" and expected in result["data"]["text"]
        assert "其他账号" not in str(result) and "artifact_id" not in result["data"]
    panel.db.set_state("features", "aidaily", False)
    assert (await run(panel, "ui.query", {"kind": "aidaily_detail"}, "disable-daily"))["state"] == "failed"
    assert not artifacts(panel)


async def test_resend_remains_a_separate_confirmed_owner_operation(env):
    from packages.core.profile_memory import ProfileError

    env.db.set_state("features", "aidaily", True)
    env.db.set_state("aidaily", "800:900", {"key": "aidaily:fixture", "forward": {"title": "日报", "nodes": ["正文"]}})
    with pytest.raises(ProfileError):
        env.store.submit("missing-confirmation", "ui.daily.resend", {})
    assert (await run(env, "ui.daily.resend", {}, confirmed=True))["state"] == "done"
    with closing(env.db.connect()) as conn:
        rows = conn.execute("SELECT target_kind,target_id,message_format FROM outbox").fetchall()
        assert [tuple(r) for r in rows] == [("private", 900, "forward")]


@pytest.mark.parametrize("width", [375, 1360])
def test_new_plugin_form_and_private_preview_in_browser(env, monkeypatch, width):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    from fastapi.testclient import TestClient
    from packages.core.admin_management import process
    from test_admin_management import ORIGIN, PASSWORD

    pw = pytest.importorskip("playwright.sync_api")
    directory(env)
    callback = AsyncMock(return_value="扩展已响应")
    plugin = PluginSpec("extra", "插件示例", {}, None, previews=(
        PreviewSpec("custom_catalog", "新插件演示", callback, (
            PreviewField("query", "检索词", required=True, maximum=80),
            PreviewField("limit", "结果数", "integer", default=8, minimum=1, maximum=20),
            PreviewField("group", "目标授权群", "group", required=True),
        )),))
    env.router.plugins.append(plugin)
    monkeypatch.setattr("apps.qqbot.registry.load_plugins", lambda: [*load_plugins(), plugin])
    transport = AsyncMock(side_effect=AssertionError("No QQ messages"))
    monkeypatch.setattr("packages.core.napcat.NapCatClient.call", transport)
    env.db.set_state("features", "aidaily", True)
    env.db.set_state("features", "cs", False)
    env.db.set_state("aidaily", "800:900", {"brief": "预览主人速览"})
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as c, ThreadPoolExecutor(1) as pool, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 860})
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))

        def intercept(route):
            req = route.request
            assert req.url.startswith(ORIGIN + "/")
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            res = c.request(req.method, req.url, headers=headers, content=req.post_data_buffer)
            if req.method == "POST" and req.url == ORIGIN + "/api/management/jobs" and res.status_code == 200:
                pool.submit(lambda: asyncio.run(process(env.router))).result(timeout=5)
            route.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", intercept)
        page.goto(ORIGIN + "/#global/tools")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        select = page.get_by_label("要查询的内容", exact=True)
        select.select_option("hltv_schedule")
        query = page.get_by_role("button", name="在网页查询", exact=True)
        assert query.is_disabled()
        select.select_option("custom_catalog")
        page.get_by_label("检索词", exact=True).fill("自定义")
        limit = page.get_by_label("结果数", exact=True)
        assert limit.input_value() == "8" and limit.get_attribute("max") == "20"
        limit.fill("12")
        groups = page.get_by_label("目标授权群", exact=True)
        assert groups.locator('option[value="103"]').count() == 0
        groups.select_option("102")
        query.click()
        preview = page.locator(".workspace-preview")
        pw.expect(preview).to_contain_text("扩展已响应")
        callback.assert_awaited_once_with(env.router, {
            "kind": "custom_catalog", "group": 102, "query": "自定义", "limit": 12,
        })
        assert preview.get_by_role("button").count() == 1
        limit.fill("9")
        assert preview.count() == 0
        select.select_option("aidaily_brief")
        assert preview.count() == 0
        query.click()
        pw.expect(preview).to_contain_text("预览主人速览")
        assert preview.get_by_role("button").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        transport.assert_not_awaited()
        assert not errors
        browser.close()


@pytest.mark.parametrize("alias,expected", [("RPG", "3"), ("action", "1"), ("Strategy", "2")])
async def test_steam_query_discovery_and_selector_aliases_remain_compatible(panel, monkeypatch, alias, expected):
    from apps.qqbot.plugins import steam

    assert dict(steam.PLUGIN.previews)["steam_deals"] is steam.preview
    read = Mock(return_value="国区榜单")
    monkeypatch.setattr("services.steam_notifier.operations.Board.respond", read)
    result = await run(panel, "ui.query", {"kind": "steam_deals", "genre": alias})
    assert result["state"] == "done" and read.call_args.args[0].filters.genre == expected
    invalid = await run(panel, "ui.query", {"kind": "steam_deals", "genre": "unsupported"}, "invalid-genre")
    assert invalid["state"] == "failed" and read.call_count == 1


@pytest.mark.parametrize("change", ["access", "switch", "subscriptions"])
async def test_saved_preview_rechecks_authorization_before_explicit_send(panel, monkeypatch, change):
    monkeypatch.setattr(hltv, "query_hltv", Mock(return_value="群内战绩"))
    job = await run(panel, "ui.query", {"kind": "hltv_stats", "group": "101"})
    artifact = job["data"]["artifact_id"]
    if change == "access":
        panel.db.set_state("access", "groups", [102])
    elif change == "switch":
        panel.db.set_state("features", "hltv", False)
    else:
        with panel.db.transaction() as c:
            c.execute("UPDATE cs_subscriptions SET created_at=2")
    result = await run(panel, "ui.artifact.send", {"artifact": artifact, "group": "102"}, "send-preview", True)
    assert result["state"] == "failed" and result["data"]["status"] in (403, 409)


def test_legacy_preview_declaration_uses_standard_text_field():
    callback = AsyncMock()
    spec, = PluginSpec("other", "测试", {}, None, previews=(("other_read", callback),)).previews
    assert dict([spec]) == {"other_read": callback}
    assert spec.parse({"kind": "other_read", "query": "文本"})["query"] == "文本"


async def test_legacy_steam_preview_does_not_use_private_send(panel, monkeypatch):
    from packages.core.outbound_media import MediaReply
    lookup = AsyncMock(return_value=MediaReply("网页内容", b"preview"))
    monkeypatch.setattr("services.steam_notifier.operations.read", lookup)
    result = await run(panel, "steam.price", {"query": "Test Game"})
    assert result["state"] == "done" and result["result"] == "网页内容"
    assert lookup.await_args.kwargs["remember"] is False
