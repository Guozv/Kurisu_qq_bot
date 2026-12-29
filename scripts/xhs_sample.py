"""Pin a group share for the owner-only preview gate. No output of private identifiers."""

import argparse
import asyncio
import time
from types import SimpleNamespace

from packages.core import post_preview, shared_posts, xhs_reader, xhs_url
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.personal_delivery import put, route, state
from packages.core.private_hybrid import private_scope


async def pin(s, db, group, message):
    if group not in db.get_state("access", "groups", s.group_ids):
        raise ValueError("请先核对群授权。")
    a = NapCatClient(s)
    try:
        ctx = SimpleNamespace(group_history=SimpleNamespace(napcat=a), db=db)
        refs = await shared_posts.quote(
            ctx, ConversationScope(s.bot_qq, "group", group), message, time.time()
        )
    finally:
        await a.close()
    matches = [r for r in refs if r.xhs]
    if len(matches) != 1:
        raise ValueError("请指定仅含一条小红书笔记的有效群消息。")
    url = await xhs_url.resolve(matches[0].url, s)
    sample = dict(group=group, message=message, note=xhs_url.note_id(url))
    with db.transaction() as c:
        if not route(c, s) or group not in state(c, "access", "groups", s.group_ids):
            raise ValueError("群或主人授权已变化。")
        key = private_scope(s)
        old = state(c, post_preview.PROBE, key, {})
        if old and old != sample:
            raise ValueError("已有其他核验样本，不会覆盖。")
        if not old:
            cfg = state(c, xhs_reader.NS, key, {})
            if cfg.get("accepted"):
                raise ValueError("请先撤销旧授权，再指定新的验收笔记。")
            put(c, post_preview.PROBE, key, sample)
            put(c, xhs_reader.NS, key, dict(cfg, revision=cfg.get("revision", 0) + 1, updated=time.time()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", type=int, required=True)
    parser.add_argument("--message", type=int, required=True)
    params = parser.parse_args()
    settings = Settings()
    asyncio.run(pin(settings, Database(settings.database_path), params.group, params.message))
    print("已核对原群与笔记标识。未发消息，未保存链接和分享参数。")
