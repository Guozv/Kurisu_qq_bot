import base64
import io

import httpx
import pytest
from PIL import Image

from packages.core.cs_artwork import decode_cs_art, fetch_cs_artwork, official_team_logo_url


LOGO = "https://img-cdn.hltv.org/teamlogo/Os71GAOy8KDuQFc0M8HE6O.png?ixlib=java-2.1.0&s=" + "a" * 32 + "&w=50"
FLAG = "https://www.hltv.org/img/static/flags/30x20/TR.gif"


def art(format: str, size=(48, 32)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, "#f01080").save(buffer, format)
    return buffer.getvalue()


@pytest.mark.parametrize("value", [
    None, "http://img-cdn.hltv.org/teamlogo/a.png", "https://evil.test/teamlogo/a.png",
    "https://img-cdn.hltv.org.evil.test/teamlogo/a.png", "https://user@img-cdn.hltv.org/teamlogo/a.png",
    "https://img-cdn.hltv.org:443/teamlogo/a.png", "https://img-cdn.hltv.org/gallerypicture/a.png",
    "https://img-cdn.hltv.org/teamlogo/%2e%2e/a.png", "https://img-cdn.hltv.org/teamlogo/a.svg",
    "https://img-cdn.hltv.org/teamlogo/a.png?blend=https%3A%2F%2Fevil.test/a.png", LOGO + "&w=70",
    LOGO + "#fragment", LOGO + "\r\n",
])
def test_team_logo_url_is_strict(value):
    assert official_team_logo_url(LOGO) == LOGO
    assert official_team_logo_url(value) is None


@pytest.mark.asyncio
async def test_fetch_hltv_raster_formats_into_deduplicated_stored_pngs():
    requested = []

    def send(request):
        requested.append(str(request.url))
        assert request.method == "GET"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        if str(request.url) == LOGO:
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=art("PNG"))
        assert str(request.url) == FLAG
        return httpx.Response(200, headers={"Content-Type": "image/gif"}, content=art("GIF", (30, 20)))

    result = await fetch_cs_artwork([LOGO, LOGO], ["tr", "TR", "U/S", "//evil.test"], transport=httpx.MockTransport(send))
    assert sorted(requested) == sorted([LOGO, FLAG])
    assert set(result["flags"]) == {"TR"}
    assert result["logos"][0] == result["logos"][1]
    logo = decode_cs_art(result["logos"][0], (18, 18))
    flag = decode_cs_art(result["flags"]["TR"], 14)
    assert logo is not None and logo.mode == "RGBA" and logo.size == (18, 12)
    assert flag is not None and flag.mode == "RGBA" and flag.size == (14, 9)


@pytest.mark.asyncio
async def test_never_follows_redirect_or_uses_error_challenge_html():
    requested = []

    def send(request):
        requested.append(str(request.url))
        if str(request.url) == LOGO:
            return httpx.Response(302, headers={"Location": "https://outside.test/evil.png"})
        return httpx.Response(403, headers={"Content-Type": "text/html"}, content=b"<html>Verify</html>")

    result = await fetch_cs_artwork([LOGO], ["tr"], transport=httpx.MockTransport(send))
    assert sorted(requested) == sorted([LOGO, FLAG])
    assert result == {"logos": [None, None], "flags": {}}


@pytest.mark.asyncio
@pytest.mark.parametrize(("mime", "body"), [
    ("image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>") ,
    ("image/gif", art("PNG")),
    ("image/png", art("PNG", (550, 550))),
    ("image/png", b"\x89PNG\r\n\x1a\n" + b"\0" * (192 * 1024 + 10)),
])
async def test_malformed_mislabeled_or_oversized_art_is_optional(mime, body):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, headers={"Content-Type": mime}, content=body))
    assert await fetch_cs_artwork([LOGO], [], transport=transport) == {"logos": [None, None], "flags": {}}


def test_pure_decoder_rejects_untrusted_binary_and_nonstandard_base64():
    assert decode_cs_art("data:image/png;base64," + base64.b64encode(art("PNG")).decode(), 20) is None
    assert decode_cs_art(base64.b64encode(art("GIF")).decode(), 20) is None
    assert decode_cs_art(base64.b64encode(art("PNG")).decode(), (10, 0)) is None
