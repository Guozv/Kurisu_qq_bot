"""Bridge older configuration entry points and the task-specific editor.

Legacy selectors are the inherited values. An explicit legacy write resets only
the corresponding selector at that scope, leaving unrelated task routes alone.
"""

from __future__ import annotations

import json
import secrets

from packages.core.personal_delivery import put, state

from .changes import save_record


def provider(c, bot, scope, task):
    row = c.execute(
        "SELECT config FROM model_routes WHERE bot=? AND task=? AND scope=?", (bot, task, scope)
    ).fetchone()
    return json.loads(row[0])["provider"] if row else None


def set_backend(c, bot, key, value, *, revoke=False):
    private = key == "private"
    scope = "global" if key == "default" else key
    previous = state(c, "chat_backend", key)
    overrides = []
    for task, config in c.execute(
        "SELECT task,config FROM model_routes WHERE bot=? AND scope=?", (bot, scope)
    ):
        if revoke or task == ("private.chat" if private else "chat.direct"):
            overrides.append(dict(task=task, scope=scope, before=json.loads(config), after=None))
    if not overrides and previous == value:
        return
    if value is None:
        c.execute("DELETE FROM state WHERE namespace='chat_backend' AND key=?", (key,))
    else:
        put(c, "chat_backend", key, value)
    save_record(
        c,
        bot,
        dict(
            summary="清理已撤销的群配置" if revoke else "更新兼容入口的对话后端",
            routes=overrides,
            defaults=[dict(namespace="chat_backend", key=key, before=previous, after=value)],
        ),
        "backend:" + secrets.token_hex(16),
    )


def language(db, bot, backend):
    with db.transaction() as c:
        previous = state(c, "gptlang", "backend")
        rows = [
            dict(task="chat.gptlang", scope="global", before=json.loads(r[0]), after=None)
            for r in c.execute(
                "SELECT config FROM model_routes WHERE bot=? AND scope='global' AND task='chat.gptlang'",
                (bot,),
            )
        ]
        put(c, "gptlang", "backend", backend)
        if previous != backend or rows:
            save_record(
                c,
                bot,
                dict(
                    summary="更新龙语默认后端",
                    routes=rows,
                    defaults=[dict(namespace="gptlang", key="backend", before=previous, after=backend)],
                ),
                "language:" + secrets.token_hex(16),
            )


def selected(db, bot, client, model):
    """Capture the previous default for retrying work. Never store a login or a token."""
    from .catalog import model_id

    login = client.login
    previous = model_id(getattr(client, "model", "") or login.status().get("model"))
    login.select(model)
    client.model = ""
    with db.transaction() as c:
        key = f"{bot}:models"
        known = state(c, "admin_workspace", key, {})
        if isinstance(known.get("items"), dict):
            known["items"]["selected"] = model
            put(c, "admin_workspace", key, known)
        if previous and previous != model:
            save_record(
                c,
                bot,
                dict(
                    summary="切换 ChatGPT 默认型号",
                    selected_before={"gpt": previous},
                    selected_after={"gpt": model},
                ),
                "provider:" + secrets.token_hex(16),
            )
