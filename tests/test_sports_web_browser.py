"""Real mobile Chromium + actual local APIs; campus endpoints are entirely mocked."""
import json
import re
import ctypes
import socket
import threading
import time
from urllib.parse import urlsplit

import httpx
import pytest
import requests
import uvicorn

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore
from packages.core.hustrun_web import SportsWebAuth
from services.admin_web.auth import password_hash
from services.admin_web.server import AdminConfig, create_app


def test_offline_qq_mobile_portal_and_admin_grants(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    try:
        for name in ("libnspr4.so", "libnss3.so", "libasound.so.2"):
            ctypes.CDLL(name)
    except OSError:
        pytest.skip("Optional Chromium system libraries are unavailable")
    origin = "https://admin.example"
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", bot_qq=800, owner_qq=900, hustrun_public_url=origin)
    db = Database(settings.database_path)
    store = HustStore(settings, db)
    secret = tmp_path / "secrets/hustrun/service-token"
    secret.parent.mkdir(parents=True)
    secret.write_text("synthetic-service-token")
    phase = ["captcha"]
    campus_calls = []

    class Backend:
        def __init__(self):
            self.db = db

        async def status(self):
            return {"ready": False, "status": "reauth_required", "reason": "session_invalidated", "bot_qq": 800,
                    "updated_at": time.time(), "supervisor": {"status": "reauth_required"}, "incidents": [], "features": {}}

    def campus(request):
        data = json.loads(request.content)
        user = store.session(data["session"])["qq"]
        campus_calls.append(request.url.path)
        if request.url.path == "/login":
            assert user == 900 and data["username"] == "USYNTHETIC"
            assert data["password"] == "synthetic-school-password"
            return httpx.Response(200, json={"id": "synthetic-flow"})
        if request.url.path == "/login/state":
            if "answer" in data:
                phase[0] = "dynamic" if phase[0] == "captcha" else "ok"
                if phase[0] == "ok":
                    store.login_saved(900, store.user(900)["revision"], "synthetic-account", "U***01", time.time() + 3600)
            image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=" if phase[0] == "captcha" else ""
            return httpx.Response(200, json={"status": phase[0], "image": image, "message": ""})
        if request.url.path == "/availability":
            return httpx.Response(200, json={"ok": True, "available": True, "record_day": data["record_day"]})
        if request.url.path == "/check":
            return httpx.Response(200, json={"ok": True, "message": "只读自检通过。"})
        if request.url.path == "/reviews":
            with db.transaction() as c:
                jobs = c.execute("SELECT j.* FROM hust_jobs j LEFT JOIN hust_job_reviews r ON r.job_id=j.id "
                                 "WHERE j.qq=? AND j.state='accepted' AND r.job_id IS NULL", (user,)).fetchall()
                for job in jobs:
                    c.execute("INSERT INTO hust_job_reviews VALUES(?,?,?,?,?,'valid','有效','',?)",
                              (job['id'], job['bot'], user, job['revision'], job['account'], time.time()))
            return httpx.Response(200, json={"ok": True, "pending": len(jobs), "updated": len(jobs),
                "unmatched": 0, "checked_at": time.time() if jobs else None})
        if request.url.path == "/records":
            return httpx.Response(200, json={"page": 1, "pages": 1, "total": 1, "checked_at": time.time(), "cached": False,
                "term": {"name": "测试学期", "start": "2026-09-01", "end": "2027-02-01"}, "summary": None,
                "records": [{"begin_time": "2026-11-01 10:00", "end_time": "2026-11-01 10:15", "distance_km": "2.05", "valid_distance_km": "2.05", "duration": "15分钟", "status_label": "有效", "reason": "<img src=x onerror=alert(1)>"}]})
        raise AssertionError("Unexpected campus endpoint")

    original = httpx.AsyncClient
    def client(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = httpx.MockTransport(campus)
        return original(*args, **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    app = create_app(tmp_path, AdminConfig(origin, password_hash("synthetic-admin-password")), settings=settings, backend=Backend())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(.03)
        assert server.started
        with playwright.sync_playwright() as p:
            if not __import__("pathlib").Path(p.chromium.executable_path).exists():
                pytest.skip("Chromium is not installed")
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            errors = []
            def intercept(route):
                request = route.request
                parsed = urlsplit(request.url)
                if parsed.hostname != "admin.example":
                    route.abort()
                    return
                headers = {k: v for k, v in request.headers.items() if k.lower() not in {"host", "content-length"}}
                headers["Host"] = "admin.example"
                session = requests.Session()
                session.trust_env = False
                response = session.request(request.method, "http://127.0.0.1:" + str(port) + parsed.path + ("?" + parsed.query if parsed.query else ""),
                                           headers=headers, data=request.post_data_buffer, timeout=15)
                route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

            context = browser.new_context(viewport={"width": 390, "height": 844})
            context.route("**/*", intercept)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(origin + "/")
            page.locator("#password").fill("synthetic-admin-password")
            page.locator("#login-form button").click()
            page.locator("#dashboard").wait_for(state="visible")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.get_by_role("link", name="系统设置", exact=True).click()
            page.get_by_label("全局管理项目", exact=True).select_option("accounts")
            page.get_by_role("button", name="使用主人账号", exact=True).click()
            assert page.locator("#sports-qq").input_value() == "900"
            page.locator("#sports-invite-form button").click()
            playwright.expect(page.locator("#sports-setup-link")).to_have_value(re.compile(r"#setup="))
            link = page.locator("#sports-setup-link").input_value()
            page.goto(link)
            page.locator("#setup-panel").wait_for(state="visible")
            assert page.url == origin + "/sports/"
            page.locator("#setup-form [name=password]").fill("synthetic-web-password")
            page.locator("#setup-form [name=repeat]").fill("synthetic-web-password")
            page.locator("#setup-form button").click()
            page.locator("#panel").wait_for(state="visible")
            assert "QQ 900" in page.locator("#summary").inner_text()
            page.locator("#profile [name=name]").fill("测试用户")
            page.locator("#profile [name=distance]").fill("2050")
            page.locator("#profile [name=route]").select_option("hand")
            page.locator("#profile button").click()
            playwright.expect(page.locator("#status")).to_contain_text("个人参数已保存")
            playwright.expect(page.locator('#route-info')).to_contain_text('西操手绘路线')
            page.locator('#route-enlarge').click()
            page.locator('#route-large').wait_for(state='visible')
            assert page.locator('#route-large').evaluate('(img)=>img.naturalWidth') == 1200
            assert page.locator('#route-large').bounding_box()['width'] <= 390
            page.locator('#route-close').click()
            page.locator("#login [name=username]").fill("USYNTHETIC")
            page.locator("#login [name=password]").fill("synthetic-school-password")
            page.locator("#login button").click()
            for answer, word in (("1234", "图片验证码"), ("5678", "动态验证码")):
                playwright.expect(page.locator("#prompt")).to_contain_text(word)
                page.locator("#challenge [name=answer]").fill(answer)
                page.locator("#challenge button").click()
            playwright.expect(page.locator("#check")).to_be_enabled()
            page.locator("#check").click()
            playwright.expect(page.locator("#status")).to_contain_text("只读自检通过")
            page.locator("#schedule-form [name=mode]").select_option("random")
            page.locator("#schedule-form [name=start]").fill("18:00")
            page.locator("#schedule-form [name=end]").fill("20:00")
            page.locator("#schedule-form button").click()
            playwright.expect(page.locator("#status")).to_contain_text("定时设置已保存")
            assert store.user(900)["clock"] == "18:00-20:00"
            page.locator("#upload-preview-button").click()
            page.locator("#upload-preview").wait_for(state="visible")
            assert "2050" in page.locator("#preview-content").inner_text()
            page.locator("#upload-confirm").click()
            playwright.expect(page.locator("#status")).to_contain_text("已排队")
            page.locator("#jobs button", has_text="取消任务").click()
            playwright.expect(page.locator("#status")).to_contain_text("已取消")
            with db.transaction() as c:
                job = store.enqueue(900, c=c)
                c.execute("UPDATE hust_jobs SET state='accepted',stage='main_accepted' WHERE id=?", (job,))
            from pathlib import Path
            from packages.core.hustrun_routes import ROUTE_DIR
            history = settings.data_dir / 'hustrun' / '800' / '900' / str(job)
            history.mkdir(parents=True)
            points=json.loads((ROUTE_DIR/'route_hand.json').read_text())
            (history/'session.json').write_text(json.dumps({'record':{'points':[{'a':a,'o':o} for a,o in points],
                'dllc':'2.05','start_date':'2026-11-10 19:00:00'}}))
            page.reload()
            playwright.expect(page.locator('#jobs')).to_contain_text('学校审核：有效')
            page.locator('#jobs button',has_text='查看轨迹').first.click()
            page.locator('#route-large').wait_for(state='visible')
            playwright.expect(page.locator('#route-detail')).to_contain_text('历史轨迹')
            assert page.locator('#route-large').evaluate('(img)=>img.naturalWidth') == 1200
            page.locator('#route-close').click()
            playwright.expect(page.locator('#upload-preview-button')).to_be_enabled()
            playwright.expect(page.locator('#upload-preview-button')).to_contain_text('核对上传信息')
            assert campus_calls.count('/reviews') == 1
            page.locator('#reviews-refresh').click()
            playwright.expect(page.locator('#reviews-info')).to_contain_text('没有需要重新查询')
            assert campus_calls.count('/reviews') == 2
            page.locator("#records-refresh").click()
            page.locator("#records-list article").wait_for()
            assert page.locator("#records-list img").count() == 0
            assert "<img" in page.locator("#records-list").inner_text()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(tmp_path / "sports-mobile.png"), full_page=True)
            page.locator("#web-logout").click()
            page.locator("#web-login-panel").wait_for(state="visible")
            page.locator("#web-login-form [name=qq]").fill("900")
            page.locator("#web-login-form [name=password]").fill("synthetic-web-password")
            page.locator("#web-login-form button").click()
            page.locator("#panel").wait_for(state="visible")
            friend_link = SportsWebAuth(store).setup_link(901, "朋友")["url"]
            friend_context = browser.new_context(viewport={"width": 1280, "height": 900})
            friend_context.route("**/*", intercept)
            friend = friend_context.new_page()
            friend.on("pageerror", lambda error: errors.append(str(error)))
            friend.goto(friend_link)
            friend.locator("#setup-form [name=password]").fill("synthetic-friend-password")
            friend.locator("#setup-form [name=repeat]").fill("synthetic-friend-password")
            friend.locator("#setup-form button").click()
            friend.locator("#panel").wait_for(state="visible")
            assert "QQ 901" in friend.locator("#summary").inner_text()
            assert friend.evaluate("fetch('/api/sports/users').then(r=>r.status)") == 401
            assert friend.evaluate("fetch('/sports/api/jobs/1').then(r=>r.status)") == 404
            assert friend.evaluate("fetch('/sports/api/jobs/"+str(job)+"/route/image').then(r=>r.status)") == 400
            page.goto(origin + '/#global/accounts')
            page.locator('#sports-users button',has_text='路线与历史轨迹').first.click()
            page.locator('#sports-route-dialog img').wait_for(state='visible')
            assert page.locator('#sports-route-dialog img').evaluate('(img)=>img.naturalWidth') == 1200
            page.locator('#sports-route-dialog button',has_text='#'+str(job)+' ·').click()
            playwright.expect(page.locator('#sports-route-dialog p')).to_contain_text('任务 #'+str(job))
            page.locator('#sports-route-dialog img').wait_for(state='visible')
            page.locator('#sports-route-dialog button',has_text='关闭路线图').click()
            assert not errors, errors
            assert all(path in {"/login", "/login/state", "/check", "/records", "/reviews", "/availability"} for path in campus_calls)
            friend_context.close()
            context.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
