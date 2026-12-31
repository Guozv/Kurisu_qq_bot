"""Exercise owner corrections with a disposable cache and a synthetic, previously sent GIF."""

import io
import os
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID

import pytest
from PIL import Image

from packages.core.relay import RelayStore
from test_admin_management import env as env
from test_admin_workspace import directory
from test_console_ui import console_page
from test_relay_admin import operation
from test_relay_ui import console


def seed_gif(env):
    directory(env)
    relay = RelayStore(env.s, env.db)
    relay.action(
        "source", operation(gid="103", rev=0, enabled=True, models=True, images=True, confirmed=True)
    )
    data = io.BytesIO()
    frames = [Image.new("RGB", (96, 96), c) for c in ("blue", "green")]
    frames[0].save(data, "GIF", save_all=True, append_images=frames[1:], duration=400)
    item = dict(
        gid="103",
        mid="8001",
        uid="207",
        name="测试群友",
        kind="image",
        at=time.time() - 60,
        reply="",
        historical=False,
        incomplete=False,
        nodes=[dict(speaker="A", text="", images=["testgif"])],
    )
    assert (
        relay.cache.save(item, {"testgif": (data.getvalue(), "image/gif", "0" * 16)}, lambda: True) == "saved"
    )
    key = relay.items()["items"][0]["id"]
    rating = dict(
        model="qwen",
        category="屎",
        score=82,
        description="会动的测试素材",
        reason="原始判断",
        samples=dict(reaction_check="standalone"),
    )
    assert relay.cache.save_assessment(key, "103", rating)
    with env.db.transaction() as c:
        c.execute(
            """INSERT INTO relay_deliveries(scope,id,gid,target,at,ids,receipt)
               VALUES (?, 'testgif', '103','101', ?, json_array(?), 'already-sent')""",
            (relay.key, time.time() - 30, key),
        )
        c.execute(
            """INSERT INTO outbox(dedupe_key,target_kind,target_id,body,status,created_at)
               VALUES ('relay:testgif','group',101,'{}','sent',?)""",
            (time.time() - 30,),
        )
    return relay, key


@pytest.mark.parametrize("legacy", [True, False], ids=["classic", "react"])
@pytest.mark.parametrize("width", [375, 1360])
def test_correct_sent_and_archived_gif(env, legacy, width):
    pw = pytest.importorskip("playwright.sync_api")
    relay, key = seed_gif(env)
    writes = []
    with console(env, width) if legacy else console_page(env, width=width, write={"relay"}) as session:
        p = session[0] if legacy else session
        p.on("request", lambda r: writes.append(r) if r.method == "POST" else None)
        p.evaluate("hash=>location.hash=hash", "#groups/relay/library" if legacy else "#/relay/library")
        root = p.locator(".relay") if legacy else p.locator("main")

        def select(filter_value):
            if legacy:
                root.get_by_label("状态/分歧").select_option(filter_value)
                root.get_by_role("button", name="筛选", exact=True).click()
            else:
                root.get_by_label("状态与分歧").select_option(filter_value)

        def detail():
            if legacy:
                root.get_by_role("button", name="详情", exact=True).click()
            elif width < 1120:
                root.get_by_role("button", name="会动的测试素材", exact=True).click()
            d = p.locator("dialog[open]") if legacy or width < 1120 else p.locator("aside.detail")
            d.get_by_role("group", name="纠正表情识别").wait_for()
            return d

        def correct(d, title, confirm):
            messages = []
            if not legacy:

                def handle(dialog):
                    messages.append(dialog.message)
                    dialog.accept() if confirm else dialog.dismiss()

                p.once("dialog", handle)
            target = d.get_by_role("button", name=title, exact=True)
            target.click()
            if legacy:
                confirmation = p.locator("dialog[open]").last
                messages.append(confirmation.inner_text())
                if confirm:
                    confirmation.get_by_role("button", name="确认纠正").evaluate("b=>{b.click();b.click()}")
                else:
                    confirmation.get_by_role("button", name="关闭").click()
            for hint in (
                "仅在管理页",
                "保留原评分",
                "已发消息不会撤回，纠正后不自动补发",
                "仅供审阅",
                "不能直接发送",
            ):
                assert hint in messages[0]

        select("sent")
        d = detail()
        pw.expect(d).to_contain_text("Qwen 独立复核 · 有独立内容")
        pw.expect(d).to_contain_text("82")
        correct(d, "是纯表情，归档", False)
        assert not writes
        correct(d, "是纯表情，归档", True)
        pw.expect(root.locator(".relay-item" if legacy else "tbody tr")).to_have_count(0)
        select("archived")
        d = detail()
        pw.expect(d).to_contain_text("主人纠正 · 纯表情 · 仅供审阅")
        pw.expect(d.get_by_role("button", name="是纯表情，归档")).to_be_disabled()
        pw.expect(d.get_by_role("button", name="预览发送")).to_have_count(0)
        correct(d, "不是纯表情，改为屎", True)
        pw.expect(root.locator(".relay-item" if legacy else "tbody tr")).to_have_count(0)
        select("sent")
        d = detail()
        pw.expect(d).to_contain_text("主人纠正 · 屎 · 仅供审阅")
        pw.expect(d).to_contain_text("原始判断")
        correct(d, "不是纯表情，改为涩图", True)
        if legacy:
            pw.expect(root).to_contain_text("主人纠正 · 涩图 · 仅供审阅")
            d = detail()
        pw.expect(d).to_contain_text("主人纠正 · 涩图 · 仅供审阅")
        pw.expect(d.get_by_role("button", name="不是纯表情，改为涩图")).to_be_disabled()
        assert d.evaluate("el=>el.scrollWidth<=el.clientWidth")
        if folder := os.getenv("KURISU_RELAY_SCREENSHOTS"):
            p.screenshot(path=Path(folder) / f"correction-{legacy}-{width}.png", animations="disabled")
        if legacy or width < 1120:
            d.locator("header").get_by_role("button", name="关闭").click()
        root.get_by_label("第 1 条").check()
        for name in ("预览发送", "手动发送"):
            pw.expect(root.get_by_role("button", name=name, exact=True)).to_have_count(0)
        assert len(writes) == 3
        assert all(r.url.endswith("/relay/correct_reaction") for r in writes)
        assert [r.post_data_json["decision"] for r in writes] == ["reaction", "fun", "art"]
        assert all(r.post_data_json["item_id"] == key and r.post_data_json["confirmed"] for r in writes)
        assert len({UUID(r.post_data_json["operation_id"]) for r in writes}) == 3
        [stored] = relay.items()["items"]
        assert stored["correction"] == "art" and stored["review_only"] and stored["reaction_corrected"]
        assert stored["intake"]["score"] == 82
        assert stored["deliveries"] == [dict(target="101", status="sent")]
        with closing(env.db.connect()) as c:
            assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
            assert c.execute("SELECT status FROM outbox").fetchone()[0] == "sent"


@pytest.mark.parametrize("writable", [False, True])
def test_reaction_correction_pending_permissions(env, writable):
    pw = pytest.importorskip("playwright.sync_api")
    relay, key = seed_gif(env)
    assert relay.cache.save_assessment(
        key,
        "103",
        dict(
            model="qwen",
            category="屎",
            score=82,
            review_status="pending",
            is_reaction=True,
            samples=dict(reaction_check="disputed"),
            at=time.time() + 1,
        ),
    )
    with console_page(env, write={"relay"} if writable else False) as p:
        p.evaluate("location.hash='#/relay/library'")
        detail = p.locator("aside.detail")
        pw.expect(detail).to_contain_text("两次判断不一致，待核")
        pw.expect(detail).to_contain_text("纯反应表情")
        buttons = detail.get_by_role("group", name="纠正表情识别").get_by_role("button")
        pw.expect(buttons).to_have_count(3)
        if not writable:
            for b in buttons.all():
                pw.expect(b).to_be_disabled()
            return
        for b in buttons.all():
            pw.expect(b).to_be_enabled()
        p.once("dialog", lambda d: d.accept())
        buttons.first.evaluate("b=>{b.click();b.click()}")
        pw.expect(detail).to_contain_text("主人纠正 · 屎 · 仅供审阅")
        pw.expect(detail.get_by_role("button", name="预览发送")).to_have_count(0)
        [row] = relay.items()["items"]
        assert row["review_status"] == "pending" and row["correction"] == "fun"
        with closing(env.db.connect()) as c:
            assert (
                c.execute("SELECT count(*) FROM relay_requests WHERE action='correct_reaction'").fetchone()[0]
                == 1
            )
