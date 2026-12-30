"""Gemini mail remains available after the retired browser was removed."""
from pathlib import Path

from test_admin_management import client, env as env, login


async def test_only_gemini_mail_is_exposed(env):
    async with client(env) as c:
        await login(c)
        assert (await c.get("/api/gemini-mail")).status_code == 200
        assert (await c.get("/api/gemini-login/screen")).status_code == 404
        assert (await c.get("/static/gemini-login.js")).status_code == 404
    assert not Path("services/gemini_relay/login.py").exists()
