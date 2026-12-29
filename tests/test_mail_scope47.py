"""Only synthetic sender, subject and file metadata. No Gmail or QQ calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core import workflow_private, workflow_mail
from test_admin_management import env as env
from test_workflow import agent as agent, q
from test_workflow47 import prepare_mail


@pytest.mark.parametrize("head", [
    "找最新一封由 teacher@example.org 发来的主题为“课程统计”的邮件",
    '找最新一封邮件 from:teacher@example.org，subject:"课程统计"',
])
async def test_preserve_all_selectors_and_check_before_open(monkeypatch, head):
    text = head + "，只把附件「一月.xlsx」按月汇总生成表格发给我。"
    target = workflow_private.mail_grant(text).target
    assert target["query"] == 'from:teacher@example.org subject:"课程统计"'
    assert target["filename"] == "一月.xlsx"
    base = dict(mid="mid", thread="test", subject="课程统计", sender="Teacher <teacher@example.org>", stamp=2)
    for changes in ({"sender": "Teacher <other@example.org>"}, {"subject": "其他课程"}):
        fake = AsyncMock(return_value=("t", {"items": [{**base, **changes}]}))
        monkeypatch.setattr(workflow_mail, "read", fake)
        with pytest.raises(workflow_mail.NeedsInput, match="no_mail"):
            await workflow_mail.collect(SimpleNamespace(), target)
        assert fake.await_count == 1
    target["table_ext"] = [".xlsx"]
    files = [{"name": "二月.xlsx"}]
    fake = AsyncMock(side_effect=[("t", {"items": [base]}), ("u", {**base, "files": files})])
    monkeypatch.setattr(workflow_mail, "read", fake)
    with pytest.raises(workflow_mail.NeedsInput, match="no_attachment"):
        await workflow_mail.collect(SimpleNamespace(), target)
    assert fake.await_count == 2


@pytest.mark.parametrize("condition", [
    "来自某学院的主题为“课时”的邮件",
    "由 a@example.org 或者 b@example.org 发来的邮件",
    "邮件 from:a@example.org，to:b@example.org",
    "邮件 from:a@example.org，subject:课时，subject:财务",
    "主题为“课程”的邮件，只处理附件 一月.xlsx",
    "主题为“课程”的邮件，只处理附件一月.xlsx按月汇总",
    "主题为“课程”的邮件，只处理第二个附件",
    "最近三天主题为“课程”的邮件",
    "主题为“课程”的邮件，只处理附件「一月.xlsx」和「二月.xlsx」",
])
def test_unenforceable_constraints_blocked(condition):
    with pytest.raises(ValueError):
        workflow_private.mail_grant("找最新一封" + condition + "，按月份汇总 Excel 发我。")


@pytest.mark.parametrize("restriction", [
    "不发给我，仅放管理页", "只放到管理页", "无需发送", "我在网页自行下载", "禁止推送到 QQ",
])
async def test_no_upload_if_delivery_was_declined(agent, restriction):
    _, api, _ = prepare_mail(agent)
    text = "找最新一封主题为“课时”的邮件，把附件 Excel 按月汇总生成表格，" + restriction + "。"
    answer = await agent.router.handle(q(text))
    assert "未读取邮件" in answer
    assert not agent.store.claim()
    api.search.assert_not_awaited()
    api.attachment.assert_not_awaited()
