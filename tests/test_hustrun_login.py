import base64
import json

import pytest
import requests
from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA

from packages.core.config import Settings
from packages.core.db import Database
from services.hustrun.login_errors import classify, details
from services.hustrun.server import Worker, Login
import hustrun.cas_login as cas


def response(url, text, content_type="text/html"):
    result = requests.Response()
    result.status_code = 200
    result.url = url
    result._content = text.encode() if isinstance(text, str) else text
    result.headers["Content-Type"] = content_type
    result.encoding = "utf-8"
    result.history = []
    return result


@pytest.mark.parametrize("dynamic", [False, True])
def test_official_order_preserves_password_and_handles_enterprise_wechat(monkeypatch, dynamic):
    key = RSA.generate(1024)
    events = []
    forms = []
    page = '<form id="loginForm" action="/cas/login"><input name="lt" value="synthetic-nonce"><input name="execution" value="e1s1"></form><img id="codeImage" src="/cas/code">'
    callback = '<script>getUserName("synthetic-user","a.b.c.synthetic-secret.exp");</script>'

    class Session:
        headers = {}

        def get(self, url, **kwargs):
            if url.endswith("/cas/code"):
                events.append("image")
                return response(url, b"\x89PNG\r\n\x1a\n", "image/png")
            events.append("entry")
            return response("https://pass.hust.edu.cn/cas/login", page)

        def post(self, url, **kwargs):
            if url.endswith("/rsa"):
                events.append("rsa")
                return response(
                    url, json.dumps({"publicKey": key.public_key().export_key().decode()}), "application/json"
                )
            events.append("submit")
            forms.append(kwargs["data"])
            if dynamic and len(forms) == 1:
                return response(
                    url,
                    '<form id="loginForm" action="/cas/login"><input name="execution" value="e1s2"></form><div id="errormsg">验证码已发送到企业微信</div>',
                )
            return response(url, callback)

    monkeypatch.setattr(cas, "RestrictedSession", Session)

    def captcha(image, suffix):
        events.append("human_captcha")
        return "1234"

    def otp(message):
        events.append("human_dynamic")
        return "5678"

    result = cas.cas_login(
        "https://petzjk.hust.edu.cn/cgapp-server", "123456", "  synthetic-password  ", captcha, otp
    )
    assert result.success
    assert events[:5] == ["entry", "image", "human_captcha", "rsa", "submit"]
    assert PKCS1_v1_5.new(key).decrypt(base64.b64decode(forms[0]["pl"]), b"bad") == b"  synthetic-password  "
    if dynamic:
        assert events[-3:] == ["human_dynamic", "rsa", "submit"]
        assert forms[1]["phoneCode"] == "5678"
        assert forms[1]["execution"] == "e1s2"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("CAS: 验证码错误", "captcha_rejected"),
        ("CAS: 动态验证码错误", "dynamic_rejected"),
        ("CAS: 用户名或密码错误", "credentials_rejected"),
        ("CAS: 账号已锁定", "account_locked"),
        ("CAS 登录页返回 HTTP 403", "access_denied"),
        ("CAS 表单提交失败: network", "network"),
        ("CAS 页面中未找到 loginForm", "login_form_changed"),
        ("CAS 未返回登录凭证", "login_callback_missing"),
        ("登录凭证格式异常：收到 3 段", "token_format"),
        ("unknown secret-response", "cas_rejected"),
    ],
)
def test_login_errors_are_categorized_without_reflecting_raw_text(text, expected):
    assert classify(text) == expected
    safe = json.dumps(details(text + " ticket=synthetic-ticket password=synthetic-password"))
    assert "synthetic-ticket" not in safe and "synthetic-password" not in safe


def test_worker_records_only_allowlisted_failure_diagnostics(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    worker = Worker(settings, db)
    entry = Login(900, 1)
    entry.phase = "captcha"
    monkeypatch.setattr(
        cas,
        "cas_login",
        lambda *args, **kwargs: cas.LoginResult(False, error="CAS: 验证码错误 password=synthetic-password"),
    )
    worker.login(entry, "123456", "synthetic-password")
    record = db.get_state("hustrun_login", "800:900")
    assert record["code"] == "captcha_rejected" and record["phase"] == "captcha"
    assert entry.public()["code"] == "captcha_rejected"
    assert "synthetic-password" not in json.dumps(record) + json.dumps(entry.public())


def test_school_message_redacts_chinese_password_names_and_all_opaque_values():
    from services.hustrun.login_errors import school_message

    error = "CAS: 该帐号不存在：123456 姓名测试姓名 password=中文秘密 user=secretUser ticket=ST-AbC999 https://example.test/callback?token=synthetic-token"
    message = school_message(error, ("123456", "中文秘密", "测试姓名"))
    assert "该帐号不存在" in message
    for value in (
        "123456",
        "中文秘密",
        "测试姓名",
        "secretUser",
        "ST-AbC999",
        "synthetic-token",
        "example.test",
    ):
        assert value not in message
    assert classify("CAS: 该帐号不存在") == "credentials_rejected"


def test_missing_sports_account_is_distinguished_from_cas_credentials():
    assert classify("登录接口 code=400: 帐号不存在", "petzjk.hust.edu.cn") == "campus_account_missing"
    assert classify("CAS: 帐号不存在", "pass.hust.edu.cn") == "credentials_rejected"
