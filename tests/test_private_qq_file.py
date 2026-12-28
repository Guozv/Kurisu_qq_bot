"""Synthetic private QQ documents. The CDN, OneBot action and DB are all offline."""

from contextlib import closing
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest
from PIL import Image

from apps.qqbot.personal import PersonalAgent
from apps.qqbot.router import Request
from packages.core.media import MediaService, MediaUnavailable
from test_admin_management import env as env

IP = "8.8.8.8"
PATH = "/asn.com/qqdownloadftnv5"
QUERY = "ver=2&openid=800&rkeycodec=base62&rkey=synthetic&fileType=4001&isthumb=0"
URL = f"http://{IP}:80{PATH}?{QUERY}"


def service(handler):
    settings = SimpleNamespace(
        bot_qq=800, qq_protocol_backend="neronet", network_fake_ip_ranges="198.18.0.0/15"
    )
    return MediaService(settings, napcat=object(), transport=httpx.MockTransport(handler))


async def test_private_qq_file_pins_https_origin_and_preserves_signature():
    body = b"%PDF-1.7\n" + b"x" * 80_000

    def cdn(request):
        assert request.method == "GET"
        assert str(request.url) == f"https://{IP}{PATH}?{QUERY}"
        assert request.extensions["sni_hostname"] in ("multimedia.qfile.qq.com", b"multimedia.qfile.qq.com")
        assert "authorization" not in request.headers
        return httpx.Response(200, content=body, headers={"Content-Type": "application/pdf"})

    assert await service(cdn).private_file(URL, len(body)) == (body, "application/pdf")


@pytest.mark.parametrize(
    "url",
    [
        URL.replace(IP, "127.0.0.1"),
        URL.replace(IP, "169.254.169.254"),
        URL.replace(IP, "10.1.2.3"),
        URL.replace(IP, "198.18.1.2"),
        URL.replace(IP, "192.0.2.1"),
        URL.replace(IP, "224.0.0.1"),
        URL.replace(IP, "8.8.8.8.example.invalid"),
        URL.replace(IP, "8.8.8.8@8.8.8.8"),
        URL.replace(":80/", ":8080/"),
        URL.replace(PATH, "/other"),
        URL.replace(PATH, PATH + "/extra"),
        URL.replace("rkey=synthetic&", ""),
        URL.replace("rkey=synthetic", "rkey="),
        URL.replace("openid=800&", ""),
        URL.replace("openid=800", "openid=900"),
        URL + "&openid=900",
        URL + "&rkey=other",
    ],
)
async def test_private_qq_file_rejects_invalid_endpoint_before_request(url):
    def unexpected(request):
        pytest.fail("invalid private file URL reached the transport")

    with pytest.raises(MediaUnavailable) as error:
        await service(unexpected).private_file(url, 1024)
    assert "synthetic" not in str(error.value)


async def test_private_qq_file_never_follows_ip_endpoint_redirect():
    calls = []

    def cdn(request):
        calls.append(request.url)
        return httpx.Response(
            302,
            headers={"Location": URL.replace(IP, "8.8.4.4").replace("http:", "https:").replace(":80/", "/")},
        )

    with pytest.raises(MediaUnavailable):
        await service(cdn).private_file(URL, 1024)
    assert len(calls) == 1


@pytest.mark.parametrize("declared", [True, False])
async def test_private_qq_file_bounds_declared_and_streamed_sizes(declared):
    def cdn(request):
        headers = {"Content-Length": "11"} if declared else {}
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(b"a" if declared else b"a" * 11))

    with pytest.raises(MediaUnavailable):
        await service(cdn).private_file(URL, 10)


async def test_private_qq_file_decodes_display_name_and_imports_message_once(env, monkeypatch):
    stream = BytesIO()
    Image.new("RGB", (40, 30), "white").save(stream, format="PDF")
    payload = stream.getvalue()
    name = "2024级课程说明 (1).pdf"
    router = env.router
    app = PersonalAgent(router)
    router.personal = router.chat.personal = app
    media = router.chat.media
    monkeypatch.setattr(media.settings, "qq_protocol_backend", "neronet")
    lookup = AsyncMock(return_value={"url": URL})
    monkeypatch.setattr(media.napcat, "call", lookup)
    monkeypatch.setattr(
        media,
        "transport",
        httpx.MockTransport(
            lambda request: httpx.Response(200, content=payload, headers={"Content-Type": "application/pdf"})
        ),
    )
    for _ in range(2):
        item = {"name": quote(name), "file_id": "test-file", "file_size": str(len(payload))}
        req = Request(
            800, 900, "private", 900, "", message_id=84, document_files=(item,), has_nonchat_segments=True
        )
        response = await router.handle(req)
        assert "临时保留" in response and name in response
        assert "synthetic" not in response
    assert lookup.await_args.args[0] == "get_private_file_url"
    with closing(env.db.connect()) as c:
        rows = c.execute("SELECT name,body,reply,expires-uploaded FROM private_documents").fetchall()
        assert [tuple(row) for row in rows] == [(name, payload, "84", 86400)]
        assert c.execute("SELECT count(*) FROM private_imports").fetchone()[0] == 1


def paged_pdf(total):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    for i in range(total):
        page = writer.add_blank_page(width=200, height=200)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 10 100 Td (Page{1 + i}) Tj ET".encode())
        page[NameObject("/Contents")] = stream
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


async def test_long_private_pdf_last_page_and_upper_bound():
    from packages.core.document_text import ExtractionError, parse

    result = await parse("pdf", paged_pdf(500))
    assert not result["truncated"]
    assert result["chunks"][375] == ["第 376 页", "Page376"]
    assert result["chunks"][-1] == ["第 500 页", "Page500"]
    with pytest.raises(ExtractionError, match="超过 500 页"):
        await parse("pdf", paged_pdf(501))


@pytest.mark.parametrize("bad", ["..%2Fsecret.pdf", "a%5Cb.pdf", "x%00.pdf", "a%3Ab.pdf"])
async def test_decoded_filename_still_checked(env, monkeypatch, bad):
    router = env.router
    router.personal = router.chat.personal = PersonalAgent(router)
    action = AsyncMock()
    monkeypatch.setattr(router.chat.media.napcat, "call", action)
    item = {"name": bad, "file_id": "test-file"}
    message = Request(800, 900, "private", 900, "", message_id=84, document_files=(item,))
    assert "请检查文件名" in await router.handle(message)
    action.assert_not_awaited()
