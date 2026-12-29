"""Synthetic public notices, real scheduler and owner-only delivery, no network."""

from contextlib import closing
from datetime import datetime
import json
import re

import httpx
import pytest

from packages.core import patrol, patrol_schedule, transfer_watch as watch
from packages.core.agent_metrics import ZONE
from packages.core.link_reader import LinkReader, LinkReadUnavailable, _extract
from test_admin_management import env as env
from test_agent_engine import agent as agent

START = datetime(2027, 1, 2, 8, 30, tzinfo=ZONE).timestamp()
SITES = tuple(watch.COLUMNS)
CODES = (1279, 1106, 1176, 1438)


def article(i, number=1):
    return f"https://{httpx.URL(SITES[i]).host}/info/{CODES[i]}/{number}.htm"


def anchor(i, title, number=1):
    return f'<a href="{article(i, number)}">{title}</a>'


def pages_for(monkeypatch):
    pages = {url: anchor(i, "普通本科生转专业考核报名") for i, url in enumerate(SITES)}
    reads = []

    async def read(self, url, *, query, url_policy):
        url_policy(url)
        reads.append(url)
        if url not in pages:
            raise LinkReadUnavailable("读取失败")
        return _extract(
            httpx.URL(url),
            "text/html",
            pages[url].encode(),
            "utf-8",
            query,
            links=self.links,
            notice_paths=self.notice_paths,
        )

    monkeypatch.setattr(LinkReader, "read", read)
    return pages, reads


def messages(agent):
    with closing(agent.db.connect()) as c:
        return list(
            c.execute(
                "SELECT o.target_kind, o.target_id, p.brief FROM personal_packages p "
                "JOIN outbox o ON p.token=o.body WHERE p.kind='patrol'"
            )
        )


def proposal(agent):
    agent.store.clock = lambda: START
    payload = watch.params(START)
    receipt = patrol.save(agent.store, payload, "qq:transfer")
    assert receipt == patrol.save(agent.store, payload, "qq:transfer")
    assert "2028-10-31 23:59" in receipt and "每天 09:00" in receipt
    assert len(SITES) == 4 and all(url in receipt for url in SITES)
    key = re.search(r"确认任务 (\w{10}) 1", receipt)[1]
    job = agent.store.get(key)
    assert job["state"] == "awaiting" and agent.store.claim() is None
    assert patrol.visible(json.loads(job["spec"])) == payload
    return key


async def tick(agent, key):
    now = agent.store.get(key)["next_at"]
    assert patrol_schedule.stamp(now).endswith("09:00")
    agent.store.clock = lambda: now
    await agent.run(agent.store.claim())
    return json.loads(agent.store.get(key)["baseline"])["records"]


def test_preset_validation_and_expiry(agent):
    rule = watch.params(START)
    final = datetime(2028, 10, 31, 9, tzinfo=ZONE).timestamp()
    assert patrol_schedule.next_slot(rule["schedule"], final - 1) == final
    assert patrol_schedule.next_slot(rule["schedule"], final) is None
    with pytest.raises(ValueError):
        watch.params(final)
    rule["sources"][0]["target"] = "https://example.org/news"
    with pytest.raises(ValueError):
        patrol.save(agent.store, rule, "wrong-url")
    rule = watch.params(START)
    rule.update(mode="report", schedule={"once": START + 60})
    with pytest.raises(ValueError):
        patrol.validate(agent.settings, agent.db, rule, START)


async def test_confirm_baseline_filter_and_revisions(agent, monkeypatch):
    pages, reads = pages_for(monkeypatch)
    pages[SITES[0]] += anchor(0, "数学与统计学院强基计划学生本研转段工作实施细则", 2)
    pages[article(0, 2)] = "<article>面试时间周六</article>"
    pages[SITES[1]] += anchor(1, "关于做好强基计划学生本研衔接转段接收工作的通知", 2)
    pages[article(1, 2)] = "<article>报名截止周二</article>"
    key = proposal(agent)
    assert not reads
    agent.store.control(key, "approve", 1)
    assert not reads and not agent.store.claim()
    records = await tick(agent, key)
    assert set(records) == {"0", "1", "2", "3"} and not messages(agent)
    assert len(records["0"]) == len(records["1"]) == 1 and records["2"] == records["3"] == {}
    assert "面试时间" not in str(records)
    pages[SITES[2]] = (
        '<a href="/nav.htm">导航</a>' * 180
        + anchor(2, "高考强基计划报名及校测通知")
        + '<a href="https://other.example/info/1176/99.htm">强基转段报名</a>'
        + '<a href="/info/1176/20.htm?token=secret">强基转段</a>'
        + anchor(2, "<h3>强 基 计划跨院接收名额</h3><p>学号 U12345678 姓名 测试</p>", 2) * 2
    )
    pages[article(2, 2)] = "<article>强基转段报名名额两人</article>"
    pages[SITES[3]] += anchor(3, "强基转段考核和报名通知", 2)
    pages[article(3, 2)] = "<article>请在周三前报名</article>"
    pages[article(0, 2)] = "<article>面试时间周日</article>"
    await tick(agent, key)
    [notice] = messages(agent)
    assert (notice["target_kind"], notice["target_id"]) == ("private", agent.settings.owner_qq)
    brief = notice["brief"]
    assert brief.count("新增") == 2 and brief.count("更新") == 1
    assert all(brief.count(article(i, 2)) == 1 for i in (0, 2, 3))
    assert all(x not in brief for x in ("学号", "U12345678", "测试", "高考", "面试时间", "周三"))
    assert set(reads) == set(SITES) | {article(i, 2) for i in range(4)}
    pages[SITES[0]] = anchor(0, "本学期教学安排")
    await tick(agent, key)
    pages[SITES[0]] += anchor(0, "数学与统计学院强基计划学生本研转段工作实施细则", 2)
    await tick(agent, key)
    assert len(messages(agent)) == 1
    agent.router.chat.gpt_llm.complete_message.assert_not_called()


async def test_failures_are_silent_and_keep_prior_state(agent, monkeypatch):
    pages, _ = pages_for(monkeypatch)
    key = proposal(agent)
    agent.store.control(key, "approve", 1)
    before = await tick(agent, key)
    pages[SITES[0]] = "<main>网站维护中</main>"
    for _ in range(3):
        assert await tick(agent, key) == before
    assert not messages(agent)
    pages[SITES[1]] += anchor(1, "强基转段报名通知", 2)
    await tick(agent, key)
    [notice] = messages(agent)
    assert article(1, 2) in notice["brief"] and "正文未能核验" in notice["brief"]
    pages[article(1, 2)] = "<article>报名安排</article>"
    prior = await tick(agent, key)
    del pages[article(1, 2)]
    assert await tick(agent, key) == prior
    assert len(messages(agent)) == 1
    pages[article(1, 2)] = "<article>调整报名安排</article>"
    await tick(agent, key)
    assert len(messages(agent)) == 2
    agent.router.chat.gpt_llm.complete_message.assert_not_called()


@pytest.mark.parametrize("attr", ['id="vsb_content"', 'id="vsb_content_2"', 'class="v_news_content"'])
async def test_notice_content_inside_form_and_visible_publication_date(agent, monkeypatch, attr):
    pages, _ = pages_for(monkeypatch)
    story = anchor(0, "强基计划考核报名...", 2).replace("<a ", '<a title="强基计划考核报名及转段工作细则" ')
    pages[SITES[0]] = f"<ul><li>{story}<span>2027-03-01</span></li></ul>"
    pages[article(0, 2)] = (
        f"<form><div {attr}>考核时间周三<span hidden>隐藏内容</span><textarea>表单资料</textarea>"
        "<button>报名</button></div></form><div>下一篇新公告</div>"
    )
    key = proposal(agent)
    agent.store.control(key, "approve", 1)
    old = await tick(agent, key)
    body = list(old["0"].values())[0]["body"]
    assert body
    pages[article(0, 2)] = (
        pages[article(0, 2)]
        .replace("隐藏内容", "隐藏")
        .replace("表单资料", "文字")
        .replace("新公告", "旧公告")
    )
    assert await tick(agent, key) == old
    pages[SITES[0]] = pages[SITES[0]].replace("03-01", "03-02")
    await tick(agent, key)
    [notice] = messages(agent)
    assert "更新" in notice["brief"] and "转段工作细则" in notice["brief"]
    assert "2027年03月02日" in notice["brief"]
    pages[article(0, 2)] = pages[article(0, 2)].replace("周三", "周四")
    await tick(agent, key)
    assert len(messages(agent)) == 2


async def test_ambiguous_notices_need_transfer_context_and_never_include_rosters(agent, monkeypatch):
    pages, _ = pages_for(monkeypatch)
    key = proposal(agent)
    agent.store.control(key, "approve", 1)
    await tick(agent, key)
    pages[SITES[2]] += (
        anchor(2, "强基计划报名及考核", 2)
        + anchor(2, "<div>本研转段考核安排</div><p>学号及姓名 测试姓名</p>", 3)
        + anchor(2, "关于测试姓名同学强基转段工作的通知", 4)
    )
    pages[article(2, 2)] = "<article>强基计划高考入围名单</article>"
    pages[article(2, 3)] = "<article>强基计划学生转段工作</article>"
    await tick(agent, key)
    [notice] = messages(agent)
    assert article(2, 2) not in notice["brief"]
    assert all(article(2, n) in notice["brief"] for n in (3, 4))
    assert "测试姓名" not in notice["brief"]
