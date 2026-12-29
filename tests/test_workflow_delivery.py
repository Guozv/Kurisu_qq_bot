from unittest.mock import AsyncMock

import pytest

from packages.core.config import Settings
from packages.core.napcat import NapCatClient, SendRejected, SendUncertain


@pytest.fixture
def client(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                 onebot_access_token="synthetic", qq_protocol_backend="neronet")
    c = NapCatClient(s)
    c.call = AsyncMock(return_value={"file_id": "private-receipt"})
    return c


async def test_verified_table_upload_is_always_to_owner_and_requires_receipt(client):
    digest = await client.send_owner_table("课程汇总.csv", b"term,hours\n2026,42\n")
    assert len(digest) == 64 and "private-receipt" not in digest
    op, payload = client.call.await_args.args
    assert op == "upload_private_file" and payload["user_id"] == 900
    assert payload["name"] == "课程汇总.csv" and "group_id" not in payload
    client.call.return_value = {"message_id": 7}
    with pytest.raises(SendUncertain):
        await client.send_owner_table("result.csv", b"a,b\n1,2")
    assert client.call.await_count == 2


@pytest.mark.parametrize("name", ["../a.csv", "a\n.csv", "a.pdf", "a.xlsm", "a.xlsx", ".csv", "C:\\a.csv"])
async def test_unexpected_uploads_are_rejected(client, name):
    with pytest.raises(SendRejected):
        await client.send_owner_table(name, b"a,b\n1,2")
    client.call.assert_not_awaited()
