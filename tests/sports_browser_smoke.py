"""Manual Chromium regression: all requests are intercepted; no campus credentials or uploads."""

import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def run(files):
    calls, errors = [], []
    profile = {
        "name": "",
        "route": "track",
        "distance": 2050,
        "configured": 0,
        "token_exp": 0,
        "auto": 0,
        "masked": "",
    }
    phase = ["captcha"]

    def route(r):
        path = urlsplit(r.request.url).path
        if "/api/" in path:
            calls.append(path)
            value = {}
            if path.endswith("/me"):
                value = {
                    "qq": 900,
                    "csrf": "synthetic",
                    "enabled": True, "has_password": False, "session_expires": time.time()+1800,
                    "jobs_pages": 1, "jobs_total": 0, "today": {"day":"2026-11-12", "occupied":False, "job":None},
                    "backend": {"status":"ok", "fresh":True},
                    "profile": profile,
                    "jobs": [],
                    "schedule": {
                        "enabled": bool(profile["auto"]),
                        "mode": "random",
                        "clock": "18:00-20:00",
                        "planned_at": time.time() + 60,
                        "today_state": "pending",
                    },
                }
            elif path.endswith("/profile"):
                profile.update(r.request.post_data_json)
                profile["configured"] = 1
            elif path.endswith("/login"):
                assert r.request.post_data_json["username"] == "USYNTHETIC"
                value = {"id": "synthetic-flow"}
            elif path.endswith("/login/state"):
                if "answer" in r.request.post_data_json:
                    phase[0] = "dynamic" if phase[0] == "captcha" else "ok"
                    if phase[0] == "ok":
                        profile["token_exp"] = time.time() + 3600
                        profile["auto"] = 1
                        profile["clock"] = "18:00-20:00"
                value = {"status": phase[0], "image": "", "message": ""}
            elif path.endswith("/check"):
                value = {"ok": True, "message": "只读自检通过。"}
            elif path.endswith("/records"):
                number = r.request.post_data_json.get("page", 1)
                value = {
                    "ok": True,
                    "page": number,
                    "pages": 2,
                    "term": {
                        "name": "2026-2027学年秋冬学期",
                        "start": "2026-07-08 00:00:00",
                        "end": "2027-01-17 23:59:59",
                    },
                    "total": 21,
                    "checked_at": time.time(),
                    "cached": False,
                    "notices": [],
                    "summary": {
                        "tips": "本学期汇总",
                        "metrics": [{"label": "评分次数", "value": "24", "unit": "次"}],
                    },
                    "records": [
                        {
                            "begin_time": f"2026-11-0{number} 18:00:00",
                            "end_time": "18:20:00",
                            "distance_km": "2.050",
                            "valid_distance_km": "2.000",
                            "duration": "00:20:00",
                            "status_label": "有效",
                            "reason": "<img src=x onerror=alert(1)>",
                        }
                    ],
                }

            r.fulfill(json=value)
        else:
            name = path.rsplit("/", 1)[-1] or "index.html"
            r.fulfill(
                body=files[name],
                content_type={"html": "text/html", "js": "application/javascript", "css": "text/css"}[
                    name.rsplit(".", 1)[-1]
                ],
            )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", route)
            page.goto("https://example.test/sports/")
            page.locator("#panel").wait_for(state="visible")
            assert page.locator("#check").is_disabled()
            page.get_by_role("button", name="保存参数").click()
            assert "姓名" in page.locator("#status").inner_text()
            page.locator("[name=name]").fill("测试用户")
            page.locator("[name=distance]").fill("2.05")
            page.get_by_role("button", name="保存参数").click()
            assert "2000–10000米" in page.locator("#status").inner_text()
            assert "/sports/api/profile" not in calls
            page.locator("[name=distance]").fill("2050")
            page.get_by_role("button", name="保存参数").click()
            page.wait_for_function("document.getElementById('status').textContent.includes('个人参数已保存')")
            page.get_by_role("button", name="开始校园登录").click()
            assert "学号" in page.locator("#status").inner_text()
            page.locator("[name=username]").fill("USYNTHETIC")
            page.locator("#login [name=password]").fill("synthetic-password")
            page.get_by_role("button", name="开始校园登录").click()
            for word in ("图片验证码", "动态验证码"):
                page.wait_for_function(
                    "document.getElementById('prompt').textContent.includes(" + json.dumps(word) + ")"
                )
                page.locator("[name=answer]").fill("1234")
                page.get_by_role("button", name="提交验证码").click()
            page.wait_for_function("!document.getElementById('check').disabled")
            page.get_by_role("button", name="只读自检", exact=True).click()
            page.wait_for_function("document.getElementById('status').textContent.includes('只读自检通过')")
            page.get_by_role("button", name="刷新本学期记录").click()
            page.wait_for_function("document.getElementById('records-page').textContent.includes('1/2')")
            assert page.locator("#records-list img").count() == 0
            assert "<img" in page.locator("#records-list").inner_text()
            page.locator("#records-next").click()
            page.wait_for_function("document.getElementById('records-page').textContent.includes('2/2')")
            assert page.locator("#records-next").is_disabled()
            assert "每日随机" in page.locator("#schedule-state").inner_text()
            assert "今日计划" in page.locator("#schedule-state").inner_text()
            assert not errors, errors
            print(
                json.dumps(
                    {
                        "browser_flow": "passed",
                        "requests_intercepted": len(calls),
                        "javascript_errors": len(errors),
                    }
                )
            )
        finally:
            browser.close()


if __name__ == "__main__":
    files = (
        json.loads(sys.stdin.readline())
        if "--stdin" in sys.argv
        else {
            p.name: p.read_text() for p in Path("services/admin_web/sports_static").iterdir() if p.is_file()
        }
    )
    run(files)
