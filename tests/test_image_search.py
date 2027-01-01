import asyncio
import io
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from apps.qqbot.plugins.imagesearch import PLUGIN
from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.image_search import (
    API_HOST,
    API_URL,
    DOWNLOAD_LIMIT,
    ERRORS,
    THUMBNAIL_HOST,
    ImageSearchClient,
)
from packages.core.outbound_media import MediaReply

SCOPE = ConversationScope(12345, "group", 87654321)
PROXY = f"https://{THUMBNAIL_HOST}"
SOURCE = "https://sample.example/red-panda"
KEY = "synthetic-brave-token"


def image_call(query):
    return {"tool_calls": [dict(id="image1", type="function", function=dict(
        name="search_public_image", arguments=json.dumps({"query": query}, ensure_ascii=False)
    ))]}


def configured_router(tmp_path, *responses):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="101,102", imagesearch_enabled=False, chatgpt_chat_enabled=True,
                        chat_backend="gpt", chatgpt_search_dir=tmp_path / "qa",
                        brave_image_api_key=SecretStr(KEY), refine_enabled=False)
    router = Router(settings, Database(settings.database_path))
    router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=AsyncMock(side_effect=responses))
    router.image_search.reply = AsyncMock(return_value=MediaReply(image=b"validated-by-client"))
    router.db.set_state("features", "imagesearch", True)
    return router


def offered(router):
    req = router.chat.gpt_llm.complete_message.await_args
    return {tool["function"]["name"] for tool in req.kwargs.get("tools", [])}


async def test_routing_obeys_group_membership_blacklist_and_switch(tmp_path):
    router = configured_router(tmp_path, image_call("小熊猫"), {"content": ERRORS["disabled"]})
    db = router.db
    router.blacklist.add(902, group_id=102)

    def request(text, *, user=901, group=101, addressed=False):
        return Request(800, user, "group", group, text, addressed=addressed)

    assert await router.handle(request("#搜图 小熊猫", group=999)) is None
    assert await router.handle(request("#imagesearch panda", user=902, group=102)) is None
    assert await router.handle(request("帮我找一张小熊猫的照片发来")) is None
    for text, addressed in (("#搜图 小熊猫", False), ("帮我找一张小熊猫的照片发来", True)):
        assert isinstance(await router.handle(request(text, addressed=addressed)), MediaReply)
        router.image_search.reply.assert_awaited_with(ConversationScope(800, "group", 101), "小熊猫")
    db.set_state("features", "imagesearch", False)
    assert await router.handle(request("#搜图 小熊猫")) == "该功能已关闭。"
    assert await router.handle(request("帮我找一张小熊猫的照片发来", addressed=True)) == ERRORS["disabled"]
    assert router.image_search.reply.await_count == 2
    assert router.chat.gpt_llm.complete_message.await_count == 2
    assert "search_public_image" not in offered(router)


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    def resolve(host, port, **_):
        assert host in {API_HOST, THUMBNAIL_HOST}
        assert port == 443
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


@pytest.fixture
def png():
    output = io.BytesIO()
    Image.new("RGB", (24, 16), (170, 35, 85)).save(output, format="PNG")
    return output.getvalue()


def service(handler, **overrides):
    defaults = {"imagesearch_enabled": True, "brave_image_api_key": SecretStr(KEY), "imagesearch_timeout_seconds": 12}
    return ImageSearchClient(SimpleNamespace(**(defaults | overrides)), transport=httpx.MockTransport(handler))


def result(thumb, source=SOURCE):
    return {"type": "image_result", "url": source, "title": "[CQ:at,qq=all]", "thumbnail": {"src": thumb},
            "properties": {"url": "http://127.0.0.1:9999/original"}}


def brave_response(results, **metadata):
    return httpx.Response(200, json={"results": results, **metadata})


@pytest.mark.parametrize(
    ("text", "query"),
    [("搜图 小熊猫", "小熊猫"), ("找图：长江大桥", "长江大桥"),
     ("帮我找一张小熊猫的照片发来。", "小熊猫"), ("请网上搜一张小熊猫的图片", "小熊猫"),
     ("帮我搜小熊猫的图并发给我", "小熊猫"), ("找张 NASA 的照片给我看", "NASA"),
     ("给我发一张马克杯的图可以吗？", "马克杯"), ("找图的接口坏了吗？", None),
     ("搜一下图里的商品型号", None), ("小熊猫长什么样？", None), ("这张图片发给我", None),
     ("帮我找一张截图里的商品图片", None), ("发一张刚才那张图", None),
     ("帮我看看这张图写了什么", None), ("用 LLM 写一个搜图方案", None), ("不要搜图 小熊猫", None)],
)
async def test_model_selects_public_picture_or_text_from_same_catalogue(tmp_path, text, query):
    router = configured_router(tmp_path, image_call(query) if query else {"content": "只回答。"})
    result = await router.handle(Request(800, 901, "group", 101, text, message_id=554))
    provider = router.chat.gpt_llm.complete_message
    provider.assert_awaited_once()
    assert "manage_group" not in offered(router) and "draft_quiz" not in offered(router)
    assert text in str(provider.await_args.args[0])
    if query:
        assert "search_public_image" in offered(router) and isinstance(result, MediaReply)
        router.image_search.reply.assert_awaited_once_with(ConversationScope(800, "group", 101), query)
    else:
        assert "只回答" in result
        router.image_search.reply.assert_not_awaited()


@pytest.mark.parametrize("fault", ["history", "banned", "mixed", "revoked", "secret", "changed"])
async def test_model_cannot_export_unrequested_or_protected_material(tmp_path, fault):
    req = Request(800, 901, "group", 101, "小熊猫长什么样", message_id=551)
    if fault == "banned":
        req.text += "？不要联网"
    if fault == "secret":
        req.text += " token=synthetic-secret"
    router = configured_router(tmp_path)
    async def choose(*a, **kw):
        if fault == "revoked":
            router.set_feature("imagesearch", False)
        if fault == "changed":
            req.text = "换问题"
        batch = image_call("别人的昵称" if fault == "history" else "小熊猫")
        if fault == "mixed":
            batch["tool_calls"].append(image_call("小熊猫")["tool_calls"][0])
        return batch
    router.chat.gpt_llm.complete_message.side_effect = choose
    result = await router.handle(req)
    assert not isinstance(result, MediaReply)
    router.image_search.reply.assert_not_awaited()


async def test_same_words_can_produce_different_model_decisions(tmp_path):
    router = configured_router(tmp_path, {"content": "这是一句祈使句。"}, image_call("小熊猫"))
    text = "帮我找一张小熊猫的照片发来"
    first = await router.handle(Request(800, 901, "group", 101, text, message_id=41))
    assert "祈使句" in first and "search_public_image" in offered(router)
    router.image_search.reply.assert_not_awaited()
    second = await router.handle(Request(800, 901, "group", 101, text, message_id=42))
    assert isinstance(second, MediaReply)
    router.image_search.reply.assert_awaited_once()


async def test_strict_search_downloads_only_proxy_reencodes_and_attributes(png):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.host == API_HOST:
            assert str(request.url.copy_with(query=None)) == API_URL
            assert request.url.params == httpx.QueryParams(q="小熊猫", count=5, country="ALL", safesearch="strict")
            assert request.headers["X-Subscription-Token"] == KEY
            response = brave_response([result(f"{PROXY}/thumbnail")])
            response.headers["Set-Cookie"] = "willnot=leak; Domain=.search.brave.com"
            return response
        assert str(request.url) == f"{PROXY}/thumbnail"
        assert "x-subscription-token" not in request.headers
        assert "cookie" not in request.headers
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})

    reply = await service(handle).reply(SCOPE, "小熊猫")
    assert isinstance(reply, MediaReply)
    assert reply.text == f"图片来源：{SOURCE}"
    assert reply.image != png
    assert not reply.sticker
    assert Image.open(io.BytesIO(reply.image)).size == (24, 16)
    assert len(requests) == 2


@pytest.mark.parametrize("query", ["", "A" * 129, "QQ号 87654321", "０１２３４５６７８９", "a\u202eb", "foo@bar.com",
                                   "https://foo.example", "API key: leaked-xyz", "中文\n换行"])
async def test_private_or_malformed_queries_never_contact_provider(query):
    assert await service(no_request).reply(SCOPE, query) == ERRORS["invalid_query"]


def no_request(request):
    pytest.fail(f"unexpected request to {request.url.host}")


async def test_invalid_scope_and_missing_key_never_contact_provider():
    assert await service(no_request).reply(ConversationScope(0, "group", 8), "小熊猫") == ERRORS["invalid_scope"]
    assert await service(no_request, brave_image_api_key=SecretStr("")).reply(SCOPE, "小熊猫") == ERRORS["not_configured"]
    assert await service(no_request, imagesearch_enabled=False).reply(SCOPE, "小熊猫") == ERRORS["disabled"]


async def test_sources_and_off_provider_thumbnails_never_fetched(png):
    def handle(request):
        if request.url.host == API_HOST:
            return brave_response([
                result(f"{PROXY}/local", "https://127.0.0.1/admin"),
                result(f"{PROXY}/bad-source", "https://someone:password@sample.example/foo"),
                result(f"{PROXY}.sample.example/fake"),
                result(f"http://{THUMBNAIL_HOST}/insecure"),
                result(f"{PROXY}/valid"),
            ])
        assert str(request.url) == f"{PROXY}/valid"
        return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})

    assert isinstance(await service(handle).reply(SCOPE, "小熊猫"), MediaReply)


@pytest.mark.parametrize("target", ["https://sample.example/image", "http://127.0.0.1:443/admin", "//localhost/",
                                      f"https://{THUMBNAIL_HOST}:444/admin", f"https://person@{THUMBNAIL_HOST}/admin"])
async def test_cross_host_insecure_and_credentialed_redirects_are_blocked(target):
    calls = []

    def handle(request):
        calls.append(str(request.url))
        if request.url.host == API_HOST:
            return brave_response([result(f"{PROXY}/redirect")])
        assert str(request.url) == f"{PROXY}/redirect"
        return httpx.Response(302, headers={"Location": target})

    assert await service(handle).reply(SCOPE, "小熊猫") == ERRORS["no_image"]
    assert len(calls) == 2


async def test_same_proxy_redirect_is_bounded_and_revalidated(monkeypatch, png):
    calls = []

    def resolve(host, port, **_):
        calls.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)

    def handle(request):
        if request.url.host == API_HOST:
            return brave_response([result(f"{PROXY}/redirect")])
        if request.url.path == "/redirect":
            return httpx.Response(307, headers={"Location": "correct"})
        assert request.url.path == "/correct"
        return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})

    assert isinstance(await service(handle).reply(SCOPE, "小熊猫"), MediaReply)
    assert calls == [(API_HOST, 443), (THUMBNAIL_HOST, 443), (THUMBNAIL_HOST, 443)]


async def test_redirect_loop_ends():
    calls = []

    def handle(request):
        if request.url.host == API_HOST:
            return brave_response([result(f"{PROXY}/redirect")])
        calls.append(request.url.path)
        return httpx.Response(302, headers={"Location": "/redirect"})

    assert await service(handle).reply(SCOPE, "小熊猫") == ERRORS["no_image"]
    assert calls == ["/redirect"] * 3


async def test_private_destination_for_allowlisted_proxy_is_rejected(monkeypatch):
    def resolve(host, port, **_):
        addresses = ["8.8.8.8"] if host == API_HOST else ["8.8.8.8", "127.0.0.1"]
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port)) for address in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)

    def handle(request):
        assert request.url.host == API_HOST
        return brave_response([result(f"{PROXY}/image")])

    assert await service(handle).reply(SCOPE, "小熊猫") == ERRORS["no_image"]


@pytest.mark.parametrize("meta", [{"query": {"show_strict_warning": True}}, {"extra": {"might_be_offensive": True}}])
async def test_unsafe_provider_result_suppressed(meta):
    def handle(request):
        assert request.url.host == API_HOST
        return brave_response([result(f"{PROXY}/image")], **meta)

    assert await service(handle).reply(SCOPE, "小熊猫") == ERRORS["no_results"]


async def test_invalid_images_fall_back_with_candidate_count_cap(monkeypatch, png):
    monkeypatch.setattr("packages.core.image_search.MAX_IMAGE_BYTES", len(png) + 1)
    calls = []

    def handle(request):
        if request.url.host == API_HOST:
            return brave_response([result(f"{PROXY}/result-{index}") for index in range(5)])
        calls.append(request.url.path)
        if request.url.path == "/result-0":
            return httpx.Response(200, content=png, headers={"Content-Type": "image/jpeg"})
        if request.url.path == "/result-1":
            return httpx.Response(200, content=png + b"ab", headers={"Content-Type": "image/png"})
        return httpx.Response(200, content=b"<html>", headers={"Content-Type": "text/html"})

    assert await service(handle).reply(SCOPE, "小熊猫") == ERRORS["no_image"]
    assert calls == [f"/result-{index}" for index in range(DOWNLOAD_LIMIT)]


@pytest.mark.parametrize(("status", "reason"), [(401, "unauthorized"), (403, "unauthorized"), (402, "balance"),
                                                (429, "busy"), (500, "unavailable"), (301, "unavailable")])
async def test_provider_status_handled_once_without_echoing_raw_body(status, reason):
    def handle(request):
        assert request.url.host == API_HOST
        return httpx.Response(status, text=KEY, headers={"Location": f"{PROXY}/leak"})

    assert await service(handle).reply(SCOPE, "小熊猫") == ERRORS[reason]


async def test_budget_applies_to_provider_response_body_and_requests():
    async def slow(request):
        await asyncio.sleep(1)
        return brave_response([])

    assert await service(slow, imagesearch_timeout_seconds=0.01).reply(SCOPE, "小熊猫") == ERRORS["timeout"]


async def test_plugin_preserves_current_conversation_scope():
    image_search = SimpleNamespace(reply=AsyncMock(return_value="returned"))
    ctx = SimpleNamespace(router=SimpleNamespace(image_search=image_search),
                          request=SimpleNamespace(bot_id=SCOPE.bot_id, kind=SCOPE.kind, target_id=SCOPE.target_id))
    assert await PLUGIN.handler(ctx, "搜图", "小熊猫") == "returned"
    image_search.reply.assert_awaited_once_with(SCOPE, "小熊猫")
