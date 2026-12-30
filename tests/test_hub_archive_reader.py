"""Archive projections on the private control socket, using only synthetic DOM reads."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
import pytest

from services.site_reader import __main__ as runtime, academic, hub, qr

REQUEST = dict(
    action="verify", archive=True, scope="owner", session="session", flow="b" * 32, account="a" * 32
)
DAILY = hub.HOME + "schedule/getStudentScheduleByDate?DATE=2026-12-19"
SAMPLES = {
    "timetable": [["课程名称", "节次"], ["微积分", "1-2"]],
    "exam": [["课程名称", "考试日期"], ["微积分", "12月31日"]],
    "credit": [["课程名称", "成绩", "学分", "备注"], ["微积分", "95", "3.5", "私密备注"]],
    "grade": [["课程名称", "成绩"], ["微积分", "95"]],
    "notice": [["标题", "发布部门"], ["公告", "教务处"]],
}


def reader(tmp_path, monkeypatch, target, *, changed=False):
    service = runtime.Service(None, runtime.Vault(tmp_path, Fernet.generate_key()), "token")
    url = hub.HOME.rstrip("/") + academic.VIEWS.get(target, "/notice")
    table = SAMPLES[target]
    proof = dict(total=1, full=True, term="2026-2027学年第一学期")
    reads = []

    def page(source):
        async def snapshot(*args):
            reads.append(source)
            cells = [row.copy() for row in table]
            if changed and source == "replay":
                cells[1][2 if target == "credit" else 1] = "4"
            return [cells], proof

        locator = SimpleNamespace(first=SimpleNamespace(wait_for=AsyncMock()), evaluate_all=snapshot)
        return SimpleNamespace(
            url=url, is_closed=lambda: False, wait_for_selector=AsyncMock(), locator=lambda _: locator
        )

    @asynccontextmanager
    async def browser(pw, *, saved):
        replay = page("replay")
        replay.main_frame = object()
        replay.goto = AsyncMock()
        used = {url}
        if target == "timetable":
            used.add(DAILY)
            completed = SimpleNamespace(resource_type="xhr", frame=replay.main_frame, url=DAILY)
            replay.on = lambda event, callback: callback(completed)
        yield None, replay, used, set()

    service.page = page("live")
    service.portal = url
    service.bound = (REQUEST["scope"], REQUEST["session"], REQUEST["flow"])
    service.login = object()
    service.until = float("inf")
    service.observed = {url, DAILY}
    cookies = [dict(domain=hub.address(url).netloc, name="test", value="dummy")]
    service.ctx = SimpleNamespace(pages=[service.page], cookies=AsyncMock(return_value=cookies))
    monkeypatch.setattr(service.shape, "portal", AsyncMock())
    monkeypatch.setattr(qr, "subject", AsyncMock(return_value="U12345678"))
    monkeypatch.setattr(qr, "filters", AsyncMock(return_value=[]))
    monkeypatch.setattr(qr, "destination", AsyncMock(return_value=service.page))
    monkeypatch.setattr(academic, "load", AsyncMock())
    monkeypatch.setattr(academic, "exam_rows", AsyncMock(return_value=table))
    monkeypatch.setattr(hub, "browser", browser)
    return service, reads


@pytest.mark.parametrize("target", ["timetable", "exam", "credit", "grade", "notice"])
async def test_admin_archive_is_scoped_and_uses_same_read(tmp_path, monkeypatch, target):
    service, reads = reader(tmp_path, monkeypatch, target)
    request = dict(REQUEST, target=target)
    verified = await service.handle(request, True)
    checked = await service.handle(dict(request, action="check"), True)
    assert verified["count"] == checked["count"] == 1 and not verified["renew"]
    assert isinstance(checked["rows"][0], str)
    if target != "exam":
        assert reads == ["live", "replay", "replay"]
    record = service.vault.get(request["scope"], request["account"])
    assert "archive_rows" not in record and "微积分" not in str(record)
    if target in {"grade", "notice"}:
        assert "archive_rows" not in verified and "archive_rows" not in checked
        return

    assert verified["archive_rows"] == checked["archive_rows"]
    assert "archive_rows" not in await service.handle(dict(request, action="check", archive=False), True)
    public = await service.handle(dict(request, token="token"), False)
    assert set(public) == {"rows"}
    if target == "credit":
        assert verified["archive_rows"] == checked["rows"] == ["微积分 · 学分 3.5"]
        assert public["rows"][0]["text"].startswith("学分记录 · ")
        assert "3.5" not in str(public)
        local = await service.handle(dict(request, token="token", local=True), False)
        assert local == {"rows": checked["rows"]}
    else:
        assert public["rows"] == verified["archive_rows"]
        row = public["rows"][0]
        assert row["column"] == target
        assert row["date"] == ("2026-12-19" if target == "timetable" else "")
        assert checked["rows"] == ["微积分 · " + row["text"]]


@pytest.mark.parametrize("target", ["credit", "timetable"])
async def test_archive_cannot_bypass_replay_mismatch(tmp_path, monkeypatch, target):
    service, reads = reader(tmp_path, monkeypatch, target, changed=True)
    with pytest.raises(hub.Rejected, match="page"):
        await service.handle(dict(REQUEST, target=target), True)
    assert reads == ["live", "replay"]
    assert service.shape.targets[target] == "compare"
    assert not service.finished and not list(tmp_path.iterdir())
