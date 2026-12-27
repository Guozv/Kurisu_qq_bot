"""Review all unseen events, with a baseline that only advances on successful finish."""

import json
import re
from types import SimpleNamespace
import pytest
from packages.core.agent_research import github_source, Research
from packages.core.link_reader import Page
from packages.core.watch_changes import revisions
from test_admin_management import env as env
from test_agent_engine import agent as agent


@pytest.mark.parametrize("kind", ["release", "tag", "file", "breaking", "major", "keyword"])
def test_all_unseen(kind):
    def page(*numbers):
        return github_source(
            dict(event=kind, repo="public/example", keyword="breaking"),
            json.dumps(
                [
                    dict(
                        tag_name=f"v{n}.0.0",
                        name=f"v{n}",
                        sha=f"xyz{n}",
                        commit={"message": str(n)},
                        body="Breaking Changes",
                    )
                    for n in numbers
                ]
            ),
        )

    changes, version = revisions(page(1), "", github=True)
    assert not changes
    changes, next_version = revisions(page(3, 2, 1), version, github=True)
    assert len(changes) == 2 and "2" in changes[-1]["title"]
    assert not revisions(page(1, 2, 3), next_version, github=True)[0]


def test_compare_long_page_and_strip_noise():
    def page(value):
        return [dict(url="https://example.org", text="Home\n" + "title\n" * 1000 + value)]

    _, v = revisions(page("old paragraph"), "")
    assert not revisions(page("old paragraph\n广告\n返回顶部"), v)[0]
    changes, _ = revisions(page("new paragraph\n登录"), v)
    assert "new paragraph" in changes[0]["text"] and "old paragraph" in changes[0]["text"]
    assert "title" not in changes[0]["text"]


async def test_releases_collected_since_last_success(agent):
    s = agent.store
    now = [10000.0]
    s.clock = lambda: now[0]
    receipt = s.create(
        dict(kind="github", repo="public/example", title="仓库变化", minutes=5), mid="r", epoch=0
    )
    tid = re.search("#([a-f0-9]{10})", receipt)[1]
    s.control(tid, "approve", 1)
    events = [{"tag_name": "v1"}]

    async def read(url):
        return Page(url, "GitHub", json.dumps(events))

    agent.router.chat.gpt_llm.complete_message.return_value = {
        "content": json.dumps(dict(summary="两项变化", body="版本变化[1]"))
    }
    reader = SimpleNamespace(read=read)
    first = s.claim()
    r, v = await Research(agent, first, reader).run()
    assert not r
    s.finish(first, r, baseline=v)
    events[:0] = [{"tag_name": "v3"}, {"tag_name": "v2"}]
    now[0] += 310
    next_job = s.claim()
    r, v2 = await Research(agent, next_job, reader).run()
    assert "v2" in r["body"] and "v3" in r["body"]
    assert "v1" not in r["body"] and s.get(tid)["baseline"] == v
    s.finish(next_job, r, baseline=v2)
    now[0] += 310
    last = s.claim()
    assert not (await Research(agent, last, reader).run())[0]
