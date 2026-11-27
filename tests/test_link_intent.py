"""Keep link reading scoped to intentional public webpage requests."""
import pytest

from packages.core.link_intent import LinkIntentError, LinkRequest, extract_link_request, normalize_link_url


@pytest.mark.parametrize(("text", "url", "question"), [
    ("https://example.org/", "https://example.org/", ""),
    ("<https://example.org/>", "https://example.org/", ""),
    ("【https://example.org/a】", "https://example.org/a", ""),
    ("[DOC](https://example.org/Python_(language))", "https://example.org/Python_(language)", ""),
    ("https://example.org/\n它推荐哪种方式？", "https://example.org/", "它推荐哪种方式？"),
    ("https://example.org/ 主要观点是什么？", "https://example.org/", "主要观点是什么？"),
    ("能帮我总结这个网页：https://example.org/a。", "https://example.org/a", "能帮我总结这个网页"),
    ("我想知道这个链接讲了什么 https://example.org", "https://example.org", "我想知道这个链接讲了什么"),
    ("阅读一下下面这个文档 https://example.org/d", "https://example.org/d", "阅读一下下面这个文档"),
    ("给我翻译一下https://example.org/ 只需要开头两段", "https://example.org/", "给我翻译一下\n只需要开头两段"),
    ("Summarize this page https://EXAMPLE.org:443/about#top", "https://example.org/about", "Summarize this page"),
])
def test_bare_url_or_natural_read_request(text, url, question):
    assert extract_link_request(text) == LinkRequest(url, question)


@pytest.mark.parametrize("text", [
    "有人发过 https://example.org/",
    "读者反馈看不到此处 https://example.org/",
    "分析数据显示，原帖更新了 https://example.org/",
    "https://example.org/ 昨天我发给了同事",
    "我想给链接阅读功能写篇介绍 https://example.org/",
    "不要联网，解释一下这个链接 https://example.org/",
    "https://example.org/ 不要打开，这个网址是什么？",
    "/bili https://example.org/",
    "/search 网站 https://example.org/",
    "/搜图 https://example.org/",
    "帮我找一张小狗的照片，不是旧图 https://example.org/",
])
def test_generic_mentions_negation_and_other_commands_do_not_read(text):
    assert extract_link_request(text) is None


def test_explicit_reader_forwards_question_both_before_and_after_url():
    request = extract_link_request("用中文回答 https://example.org/document\n说三点", explicit=True)
    assert request == LinkRequest("https://example.org/document", "用中文回答\n说三点")


@pytest.mark.parametrize(("text", "explicit", "error"), [
    ("请总结", True, "请发一个公开网页链接"),
    ("https://a.example https://b.example", False, "一次只能读取一个链接"),
    ("https://a.example/\n对比 https://b.example/", True, "一次只能读取一个链接"),
    ("https://a.example/ 不要打开", True, "已取消读取"),
    ("https://a.example/ " + "A" * 1001, True, "问题太长"),
    ("https://a.example/" + "a" * 2048, True, "只能读取"),
])
def test_explicit_invalid_requests_are_clear_and_do_not_echo_links(text, explicit, error):
    with pytest.raises(LinkIntentError, match=error):
        extract_link_request(text, explicit=explicit)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://10.0.0.1/", "http://169.254.169.254/", "http://100.64.0.1/",
    "http://127.1/", "http://0x7f.0.0.1/", "http://2130706433/", "http://127.0.0.1./",
    "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://[2002:7f00:1::]/", "http://[fe80::1%25eth0]/",
    "http://localhost/", "http://app.localhost/", "http://host.internal/", "http://link.home/",
    "https://127%2e0%2e0%2e1/", "https://good.example\\@foo.example/", "https://example.org\r\n/",
    "http://host.example:443/", "https://host.example:80/", "https://host.example:8443/",
    "https://host.example:/", "http://host.example..:80/", "data:text/plain,hello", "file:///etc/hosts",
])
def test_non_public_or_ambiguous_authorities_are_rejected(url):
    with pytest.raises(LinkIntentError, match="只能读取"):
        normalize_link_url(url)


@pytest.mark.parametrize("url", [
    "https://alice:password@example.org/",
    "https://example.org/?ToKeN=secret-example&ToKeN=",
    "https://example.org/download?X-Amz-Signature=signed-example",
    "https://example.org/?access%255Ftoken=hidden-example",
    "https://example.org/?q=alice%40example.org",
    "https://example.org/?q=Bearer%20abcdef",
    "https://example.org/reset-password/temporary",
    "https://example.org/path/oauth2/callback",
    "https://example.org/users/alice@example.org",
])
def test_credentials_and_personal_parameters_are_rejected_without_echoing(url):
    with pytest.raises(LinkIntentError) as error:
        normalize_link_url(url)
    assert "私人参数" in str(error.value)
    assert url not in str(error.value)


@pytest.mark.parametrize(("value", "expected"), [
    ("https://EXAMPLE.org:443/a?doc=5#heading", "https://example.org/a?doc=5"),
    ("https://例子.中国/中文?q=内容", "https://xn--fsqu00a.xn--fiqs8s/中文?q=内容"),
    ("http://8.8.8.8:80/a", "http://8.8.8.8/a"),
    ("https://[2606:4700:4700::1111]:443/", "https://[2606:4700:4700::1111]/"),
    ("https://example.org/terms?section=2&q=normal%20space+more", "https://example.org/terms?section=2&q=normal%20space+more"),
])
def test_normalization_keeps_the_public_path_and_query(value, expected):
    assert normalize_link_url(value) == expected
