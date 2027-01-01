"""A short-lived input view for already authorized Qwen forwards.

Items, previews, GPT requests and outbound messages always use the public nodes.
The extra text is never serialized or used as the source of a delivery.
"""

from __future__ import annotations

from collections import OrderedDict
from threading import Lock


class InputBuffer:
    """At most 128 forwards (16,000 code points each), separate for each cache."""

    def __init__(self):
        self._lock = Lock()
        self._data = OrderedDict()

    def put(self, key, item, policy, texts):
        with self._lock:
            self._data[key] = (str(item["gid"]), str(item["mid"]), item["at"], policy, dict(texts))
            while len(self._data) > 128:
                self._data.popitem(last=False)

    def get(self, item, policy, cutoff):
        key = item["id"]
        with self._lock:
            saved = self._data.get(key)
            if not saved:
                return {}
            gid, mid, stamp, grant, texts = saved
            if (gid, mid, stamp) != (str(item["gid"]), str(item.get("mid")), item.get("at")):
                return {}
            if stamp <= cutoff or grant != policy:
                self._data.pop(key, None)
                return {}
            # Each value is (the stored text, the locally credential-masked original).
            return {
                i: original
                for i, (public, original) in texts.items()
                if i < len(item["nodes"]) and item["nodes"][i]["text"] == public
            }

    def drop(self, gid, mid=None):
        with self._lock:
            for key, (g, m, *_) in list(self._data.items()):
                if str(gid) == g and (mid is None or str(mid) == m):
                    del self._data[key]

    def prune(self, conn, cutoff):
        # The admin and the bot can remove material in separate processes.
        with self._lock:
            if not self._data:
                return
            marks = ",".join("?" for _ in self._data)
            keep = {
                r[0]
                for r in conn.execute(
                    f"SELECT id FROM items WHERE id IN ({marks}) AND at>? AND archived=0 AND excluded=0",
                    (*self._data, cutoff),
                )
            }
            for key in self._data.keys() - keep:
                del self._data[key]
