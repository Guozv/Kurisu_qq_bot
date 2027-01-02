"""Scoped profile documents shared by chat, background learning and the admin UI."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from contextlib import closing, nullcontext

from packages.core.model_center import pins
from packages.core import memory_events, memory_trace, profile_policy as policy
from packages.core.profile_errors import ProfileError as ProfileError
from packages.core.group_context import suspect_summary
from packages.core.memory_privacy import redact_privacy

LABELS = {"fact":"事实", "preference":"偏好", "observation":"互动观察", "joke":"群梗",
          "recent":"近期状态", "temporary":"临时状态"}
KINDS = frozenset(LABELS)
MAX_DYNAMIC_FACTS = 60
MAX_HISTORY_ITEMS = 40
MAX_HISTORY_PENDING = 60
MAX_HISTORY_SUMMARY_LEN = 500
CANDIDATE_STALE_DAYS = 30
_EVICT_PRIORITY = {"temporary": -1, "recent": 0, "observation": 1, "joke": 1, "preference": 2, "fact": 2}
SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_documents (
 bot INTEGER NOT NULL, gid INTEGER NOT NULL, uid INTEGER NOT NULL, value TEXT NOT NULL,
 PRIMARY KEY(bot,gid,uid)
);
CREATE TABLE IF NOT EXISTS profile_versions (
 bot INTEGER NOT NULL,gid INTEGER NOT NULL,uid INTEGER NOT NULL,revision INTEGER NOT NULL,
 at REAL NOT NULL,actor TEXT NOT NULL,action TEXT NOT NULL,snapshot TEXT NOT NULL,
 PRIMARY KEY(bot,gid,uid,revision)
);
CREATE TABLE IF NOT EXISTS profile_operations (
 bot INTEGER NOT NULL,operation_id TEXT NOT NULL,gid INTEGER NOT NULL,uid INTEGER NOT NULL,
 fingerprint TEXT NOT NULL,result TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(bot,operation_id)
);
CREATE TABLE IF NOT EXISTS profile_inbox (
 bot INTEGER NOT NULL,gid INTEGER NOT NULL,message_id TEXT NOT NULL,uid INTEGER NOT NULL,
 name TEXT NOT NULL,text TEXT NOT NULL,at REAL NOT NULL,group_epoch INTEGER NOT NULL,
 member_epoch INTEGER NOT NULL,PRIMARY KEY(bot,gid,message_id)
);
CREATE TRIGGER IF NOT EXISTS release_learning_pin AFTER DELETE ON profile_inbox
BEGIN
 DELETE FROM model_pins WHERE bot=OLD.bot AND kind='learning' AND ident=OLD.gid || ':' || OLD.message_id;
END;
CREATE TRIGGER IF NOT EXISTS release_history_pins AFTER DELETE ON profile_documents
BEGIN
 DELETE FROM model_pins WHERE bot=OLD.bot AND kind='profile_history'
 AND ident LIKE OLD.gid || ':' || OLD.uid || ':%';
END;
CREATE TABLE IF NOT EXISTS profile_jobs (
 bot INTEGER NOT NULL,gid INTEGER NOT NULL,last_attempt REAL NOT NULL DEFAULT 0,
 lease_until REAL NOT NULL DEFAULT 0,lease TEXT NOT NULL DEFAULT '',error TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(bot,gid)
);
"""



def number(value, *, zero=False):
    if isinstance(value,str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or not (0 if zero else 1) <= value < 2**63:
        raise ProfileError("群号或 QQ 号无效。")
    return value


def text(value, limit):
    if not isinstance(value,str) or len(value) > limit or "\x00" in value:
        raise ProfileError("文本长度或格式无效。")
    return " ".join(value.split())


def packed(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"))


def state(conn, namespace, key, default=None):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?",(namespace,str(key))).fetchone()
    return json.loads(row[0]) if row else default


def empty_history():
    return {"summary":"","items":[],"pending":[],"needs_compact":False,"compacted_at":0,"archived_total":0}


def _normalize_history(raw):
    if not isinstance(raw,dict):
        return empty_history()
    items=[item for item in raw.get("items",[]) if isinstance(item,dict) and item.get("id") and item.get("text")]
    pending=[item for item in raw.get("pending",[]) if isinstance(item,dict) and item.get("id") and item.get("text")]
    summary=raw.get("summary","")
    summary=summary[:MAX_HISTORY_SUMMARY_LEN] if isinstance(summary,str) else ""
    archived_total=raw.get("archived_total",0)
    if isinstance(archived_total,bool) or not isinstance(archived_total,int) or archived_total<0:
        archived_total=0
    compacted_at=raw.get("compacted_at",0)
    if isinstance(compacted_at,bool) or not isinstance(compacted_at,(int,float)):
        compacted_at=0
    return {
        "summary":summary,
        "items":items[-MAX_HISTORY_ITEMS:],
        "pending":pending[-MAX_HISTORY_PENDING:],
        "needs_compact":bool(raw.get("needs_compact",False) and pending),
        "compacted_at":compacted_at,
        "archived_total":archived_total,
    }


def empty_document():
    return {"revision":0,"epoch":0,"learning":True,"since":0,"updated_at":0,"facts":[],"history":empty_history()}


class ProfileMemory:
    def __init__(self,settings,db,*,clock=time.time):
        self.settings,self.db,self.clock = settings,db,clock
        self.bot = settings.bot_qq
        db.execute_script(SCHEMA)

    def _group(self,conn,gid):
        from packages.core.group_profiles import _normalize_group
        return _normalize_group(gid,state(conn,"group_profiles",gid))

    def _doc(self,conn,gid,uid):
        row = conn.execute("SELECT value FROM profile_documents WHERE bot=? AND gid=? AND uid=?",(self.bot,gid,uid)).fetchone()
        if not row:
            return empty_document()
        doc = json.loads(row[0])
        doc["history"] = _normalize_history(doc.get("history"))
        doc.setdefault("facts",[])
        return doc

    def _history_known_ids(self, gid=0, uid=0):
        owner_qq = int(getattr(self.settings, "owner_qq", 0) or 0)
        return tuple({int(gid or 0), int(uid or 0), int(self.bot or 0), owner_qq} - {0})

    @staticmethod
    def _append_history(doc,fact,reason,now,*,known_ids=()):
        history = _normalize_history(doc.get("history"))
        entry = {
            "id":fact["id"],
            "topic":redact_privacy(fact["topic"],known_ids=known_ids,limit=80),
            "kind":fact["kind"],
            "text":redact_privacy(fact["text"],known_ids=known_ids,limit=240),
            "alias":redact_privacy(fact.get("alias",""),known_ids=known_ids,limit=60),
            "source":fact.get("source","auto"),
            "first_at":fact.get("first_at") or fact.get("updated_at",now),
            "last_at":fact.get("updated_at",now),
            "archived_at":now,
            "reason":reason,
            "evidence":[
                {**e,"quote":redact_privacy(e.get("quote",""),known_ids=known_ids,limit=180)}
                for e in list(fact.get("evidence",[]))[-2:]
                if isinstance(e,dict)
            ],
        }
        if entry["source"] == "auto" and entry["kind"] == "fact":
            entry["kind"] = policy.classify(entry["kind"], entry["text"])
        topic_key = str(entry["topic"]).casefold()
        history["items"] = [i for i in history["items"] if str(i.get("topic","")).casefold()!=topic_key]+[entry]
        history["items"] = history["items"][-MAX_HISTORY_ITEMS:]
        # A temporary status stays in the admin history but never becomes a long-lived prompt summary.
        history["pending"] = [i for i in history["pending"] if str(i.get("topic","")).casefold()!=topic_key]
        if entry["kind"] != "temporary":
            history["pending"] = [*history["pending"], entry][-MAX_HISTORY_PENDING:]
        history["needs_compact"] = bool(history["pending"])
        history["archived_total"] = int(history.get("archived_total",0))+1
        doc["history"] = history

    def archive_overflow(self,doc,*,now=None):
        """Deterministically expire and evict low-priority auto facts over MAX_DYNAMIC_FACTS.

        Pinned facts and active owner-authored facts are never auto-evicted.
        Returns True if doc["facts"] or doc["history"] changed.
        """
        at = self.clock() if now is None else now
        doc["history"] = _normalize_history(doc.get("history"))
        facts = list(doc.get("facts",[]))
        changed = False
        kept = []
        stale_cutoff = at - CANDIDATE_STALE_DAYS * 86400
        for fact in facts:
            protected = bool(fact.get("pinned")) or (fact.get("source") == "owner" and fact.get("status") != "deleted")
            if not protected and fact.get("source") == "auto":
                if fact.get("status") == "candidate" and (fact.get("updated_at") or 0) <= stale_cutoff:
                    changed = True
                    continue
                expires_at = policy.expires_at(fact)
                if fact.get("status") == "active" and expires_at and expires_at <= at:
                    self._append_history(doc, fact, "expired", at)
                    changed = True
                    continue
            kept.append(fact)

        # Short-lived observations share at most a third of the available automatic slots.
        capacity = MAX_DYNAMIC_FACTS - sum(bool(policy.protected(f)) for f in kept)
        short = [f for f in kept if f["kind"] in policy.SHORT_LIVED and not policy.protected(f)]
        excess = len(short) - max(0, capacity // 3)
        if excess > 0:
            short.sort(key=lambda f: (f["status"] != "candidate", _EVICT_PRIORITY[f["kind"]], f["updated_at"]))
            for victim in short[:excess]:
                kept.remove(victim)
                if victim["status"] == "active":
                    self._append_history(doc, victim, "overflow", at)
            changed = True

        while len(kept) > MAX_DYNAMIC_FACTS:
            # Priority 1: unpinned auto candidates (drop without polluting history)
            candidates = [(i,f) for i,f in enumerate(kept)
                          if not f.get("pinned") and f.get("source")=="auto" and f.get("status")=="candidate"]
            if candidates:
                idx,_ = min(candidates, key=lambda pair:(pair[1].get("updated_at") or 0, pair[0]))
                kept.pop(idx)
                changed = True
                continue
            # Priority 2: unpinned auto active facts (recent -> observation/joke -> fact), oldest first
            evictable = [(i,f) for i,f in enumerate(kept)
                         if not f.get("pinned") and f.get("source")=="auto" and f.get("status")=="active"]
            if evictable:
                idx,victim = min(evictable, key=lambda pair:(_EVICT_PRIORITY.get(pair[1].get("kind"),2), pair[1].get("updated_at") or 0, pair[0]))
                kept.pop(idx)
                self._append_history(doc, victim, "overflow", at)
                changed = True
                continue
            # Priority 3: oldest deleted tombstones
            tombstones = [(i,f) for i,f in enumerate(kept) if f.get("status")=="deleted"]
            if tombstones:
                idx,_ = min(tombstones, key=lambda pair:(pair[1].get("updated_at") or 0, pair[0]))
                kept.pop(idx)
                changed = True
                continue
            # All remaining items are pinned or active owner-authored facts
            break

        if changed:
            doc["facts"] = kept
        return changed

    def _put(self,conn,gid,uid,doc):
        if uid:
            # Each pending history item is a separate work item. A later addition must
            # not silently change the provider for items waiting on a retry.
            old = {v["id"]: v for v in self._doc(conn, gid, uid)["history"]["pending"]}
            new = {v["id"]: v for v in _normalize_history(doc.get("history"))["pending"]}
            for key in old.keys() | new.keys():
                if old.get(key) == new.get(key):
                    continue
                ident = f"{gid}:{uid}:{key}"
                if key in old:
                    pins.forget(conn, self.bot, "profile_history", ident)
                if key in new:
                    pins.remember(conn, self.bot, "profile_history", ident)
        conn.execute("INSERT INTO profile_documents VALUES(?,?,?,?) ON CONFLICT(bot,gid,uid) "
                     "DO UPDATE SET value=excluded.value", (self.bot,gid,uid,packed(doc)))

    def _allowed(self,conn,gid):
        return gid in state(conn,"access","groups",self.settings.group_ids)

    def enabled(self,conn,gid):
        return (self._allowed(conn,gid) and state(conn,"features","group_profiles",self.settings.group_profiles_enabled)
                and self._group(conn,gid)["enabled"])

    def learning(self,conn,gid,uid=0):
        if not self.enabled(conn,gid) or not state(conn,"features","group_profile_learning",
                                                  getattr(self.settings,"group_profile_learning_enabled",True)):
            return False
        if not self._doc(conn,gid,0)["learning"]:
            return False
        if uid:
            member = self._group(conn,gid)["members"].get(str(uid),{})
            if uid == self.bot or member.get("kind") == "bot" or not self._doc(conn,gid,uid)["learning"]:
                return False
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_reply_blacklist'").fetchone():
                if conn.execute("SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND user_id=? AND group_id IN (0,?)",
                                (self.bot,uid,gid)).fetchone():
                    return False
        return True

    def _base(self,conn,gid,uid):
        return self._group(conn,gid)["members"].get(str(uid),
            {"user_id":uid,"nickname":"","card":"","kind":"human","bio":"","aliases":[]})

    def _save_base(self,conn,gid,uid,base):
        group = self._group(conn,gid)
        group["members"][str(uid)] = base
        conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)",("group_profiles",str(gid),packed(group)))

    def _snapshot(self,conn,gid,uid,doc):
        return {"base":self._base(conn,gid,uid) if uid else None,"document":doc}

    def _version(self,conn,gid,uid,doc,actor,action):
        doc["revision"] += 1
        doc["updated_at"] = self.clock()
        self._put(conn,gid,uid,doc)
        conn.execute("INSERT INTO profile_versions VALUES(?,?,?,?,?,?,?,?)",
                     (self.bot,gid,uid,doc["revision"],self.clock(),actor,action,packed(self._snapshot(conn,gid,uid,doc))))
        conn.execute("DELETE FROM profile_versions WHERE bot=? AND gid=? AND uid=? AND revision<?",
                     (self.bot,gid,uid,max(0,doc["revision"]-49)))

    def _initial_version(self,conn,gid,uid,doc):
        conn.execute("INSERT OR IGNORE INTO profile_versions VALUES(?,?,?,?,?,?,?,?)",
                     (self.bot,gid,uid,doc["revision"],self.clock(),"system","initial",packed(self._snapshot(conn,gid,uid,doc))))

    def _visible(self,doc):
        now = self.clock()
        return [f for f in doc["facts"] if f.get("status")=="active" and
                ((expiry := policy.expires_at(f)) is None or expiry > now)]

    def effective(self,base,doc,*,gid=0,query="",compact=False,corrections=()):
        from packages.core.group_profiles import MAX_ALIASES, MAX_BIO_LEN
        result = dict(base)
        facts = self._visible(doc)
        if corrections:
            facts=[f for f in facts if f.get("source")!="auto" or f.get("pinned")
                   or memory_events.scrub((f.get("topic","")+" "+f["text"]).strip(), corrections)==(f.get("topic","")+" "+f["text"]).strip()]
        omitted = {s for f in facts if f["source"] in {"self","owner"} for s in f.get("replaces",[])}
        bio = base["bio"]
        for fragment in sorted(omitted,key=len,reverse=True):
            bio = bio.replace(fragment,"")
        aliases = [a for a in base["aliases"] if a not in omitted]
        for f in facts:
            if f.get("alias") and f["alias"] not in aliases:
                aliases.append(f["alias"])
        result["bio"] = policy.render(facts, LABELS, bio, query=query, limit=90 if compact else MAX_BIO_LEN)
        result["aliases"] = aliases[:MAX_ALIASES]
        history = _normalize_history(doc.get("history"))
        known_ids = self._history_known_ids(gid, base.get("user_id", 0))
        hist_out = ""
        if history["summary"]:
            cleaned = redact_privacy(history["summary"], known_ids=known_ids, limit=200)
            if cleaned and not suspect_summary(cleaned):
                hist_out = cleaned
        elif history["items"]:
            parts = []
            for item in [i for i in history["items"] if i.get("kind") != "temporary"][-2:]:
                item_text = redact_privacy(item.get("text", ""), known_ids=known_ids, limit=120)
                if item_text and not suspect_summary(item_text):
                    parts.append(f"{LABELS.get(item.get('kind'),'信息')}：{item_text}")
            if parts:
                joined = redact_privacy("；".join(parts), known_ids=known_ids, limit=200)
                if joined and not suspect_summary(joined):
                    hist_out = joined
        result["history_summary"] = memory_events.scrub(hist_out, corrections)
        return result

    def detail(self,gid,uid,*,conn=None):
        gid,uid = number(gid),number(uid)
        if conn is None:
            with closing(self.db.connect()) as connection:
                return self.detail(gid,uid,conn=connection)
        if not self._allowed(conn,gid):
            raise ProfileError("此群未获准。",403)
        doc = self._doc(conn,gid,uid)
        base = self._base(conn,gid,uid)
        active_facts_count = sum(1 for f in doc["facts"] if f.get("status") != "deleted")
        return {"group_id":str(gid),"user_id":str(uid),"base":{**base,"user_id":str(uid)},
                "document":doc,"effective":{**self.effective(base,doc,gid=gid,corrections=memory_events.rules(conn, self.bot, gid, now=self.clock())),"user_id":str(uid)},
                "active_facts_count":active_facts_count,"max_facts":MAX_DYNAMIC_FACTS,
                "learning_active":bool(self.learning(conn,gid,uid))}

    def groups(self):
        with closing(self.db.connect()) as conn:
            result=[]
            for gid in state(conn,"access","groups",self.settings.group_ids):
                group=self._group(conn,gid)
                doc=self._doc(conn,gid,0)
                result.append({"group_id":str(gid),"name":group["group_name"],"enabled":group["enabled"],
                               "profiles_enabled":bool(state(conn,"features","group_profiles",self.settings.group_profiles_enabled)),
                               "learning_enabled":bool(state(conn,"features","group_profile_learning",getattr(self.settings,"group_profile_learning_enabled",True))),
                               "learning":doc["learning"],"learning_active":bool(self.learning(conn,gid)),
                               "revision":doc["revision"],"members":len(group["members"])})
            return result

    def members(self,gid,query="",offset=0,limit=40):
        gid=number(gid)
        with closing(self.db.connect()) as conn:
            if not self._allowed(conn,gid):
                raise ProfileError("此群未获准。",403)
            entries=[]
            for uid,base in self._group(conn,gid)["members"].items():
                doc=self._doc(conn,gid,int(uid))
                effective=self.effective(base,doc)
                searchable=" ".join([uid,base["nickname"],base["card"],*base["aliases"],*effective["aliases"]]).casefold()
                if query.casefold() in searchable:
                    hist = _normalize_history(doc.get("history"))
                    entries.append({"user_id":uid,"name":base["card"] or base["nickname"] or uid,
                                    "kind":base["kind"],"updated_at":doc["updated_at"],"learning":doc["learning"],
                                    "facts":len(self._visible(doc)),"revision":doc["revision"],
                                    "history_count":len(hist["items"]),
                                    "has_history":bool(hist["summary"] or hist["items"])})
            entries.sort(key=lambda e:(-e["updated_at"],int(e["user_id"])))
            return {"items":entries[offset:offset+limit],"total":len(entries)}

    def history(self,gid,uid):
        self.detail(gid,uid)
        with closing(self.db.connect()) as conn:
            return [{"revision":r["revision"],"at":r["at"],"actor":r["actor"],"action":r["action"],
                     "snapshot":json.loads(r["snapshot"])} for r in conn.execute(
                         "SELECT * FROM profile_versions WHERE bot=? AND gid=? AND uid=? ORDER BY revision DESC LIMIT 50",
                         (self.bot,int(gid),int(uid)))]

    def _fact(self,payload,*,source,existing=None,evidence=None):
        kind=payload.get("kind",(existing or {}).get("kind","fact"))
        if not isinstance(kind,str) or kind not in KINDS:
            raise ProfileError("画像条目类型无效。")
        value=text(payload.get("text",""),240)
        if not value:
            raise ProfileError("条目内容不能为空。")
        topic=text(payload.get("topic",(existing or {}).get("topic",value[:80])),80)
        if not topic:
            raise ProfileError("条目主题不能为空。")
        alias=text(payload.get("alias",""),60)
        replaces=payload.get("replaces",[])
        if not isinstance(replaces,list) or len(replaces)>12:
            raise ProfileError("更正内容无效。")
        replaces=[text(s,400) for s in replaces if s]
        pinned=payload.get("pinned",source!="auto")
        if type(pinned) is not bool:
            raise ProfileError("固定选项无效。")
        if source == "auto":
            # A summary may phrase a concrete self-report ("我一直使用 Vim") as a
            # preference. Use the authenticated evidence for classification when present.
            basis = " ".join(e["quote"] for e in evidence) if evidence else value
            kind = policy.classify(kind, basis)
        lifetime = policy.lifetime(kind, payload.get("ttl_days")) if source == "auto" and not pinned else 0
        return {"id":(existing or {}).get("id") or uuid.uuid4().hex,"topic":topic,"kind":kind,"text":value,
                "alias":alias,"replaces":replaces,"source":source,"pinned":pinned,"status":"active",
                "evidence":(existing or {}).get("evidence",[]),"updated_at":self.clock(),
                "expires_at":self.clock()+lifetime if lifetime else None}

    def mutate(self,gid,uid,operation,payload,*,actor,expected_revision,operation_id,conn=None):
        gid,uid,actor=number(gid),number(uid,zero=True),number(actor)
        if not isinstance(operation,str):
            raise ProfileError("操作类型无效。")
        owner=actor==self.settings.owner_qq
        if not owner:
            raise ProfileError("群友画像仅限主人修改，你没有改动画像的权限。",403)
        if uid==0 and operation!="set_group_learning" or uid!=0 and operation=="set_group_learning":
            raise ProfileError("操作对象无效。")
        if not isinstance(payload,dict) or type(expected_revision) is not int:
            raise ProfileError("缺少画像版本。")
        operation_id=text(operation_id,160)
        if not operation_id:
            raise ProfileError("缺少操作编号。")
        fingerprint=hashlib.sha256(packed([gid,uid,operation,payload,actor,expected_revision]).encode()).hexdigest()
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            if not self._allowed(conn,gid):
                raise ProfileError("此群未获准。",403)
            previous=conn.execute("SELECT fingerprint,result FROM profile_operations WHERE bot=? AND operation_id=?",
                                  (self.bot,operation_id)).fetchone()
            if previous:
                if previous["fingerprint"]!=fingerprint:
                    raise ProfileError("操作编号已被使用。",409)
                return json.loads(previous["result"])
            doc=self._doc(conn,gid,uid)
            if doc["revision"]!=expected_revision:
                raise ProfileError("画像已在别处更新，请刷新后重试；当前编辑内容可保留。",409)
            self._initial_version(conn,gid,uid,doc)
            if operation=="upsert_base":
                if set(payload)-{"nickname","card","aliases","bio","kind"}:
                    raise ProfileError("人工画像字段无效。")
                base=self._base(conn,gid,uid)
                for key,limit in (("nickname",80),("card",80),("bio",400)):
                    if key in payload:
                        base[key]=text(payload[key],limit)
                if "kind" in payload:
                    if payload["kind"] not in {"human","bot"}:
                        raise ProfileError("成员类型无效。")
                    base["kind"]=payload["kind"]
                if "aliases" in payload:
                    aliases=payload["aliases"]
                    if not isinstance(aliases,list) or len(aliases)>16:
                        raise ProfileError("别名最多十六个。")
                    base["aliases"]=list(dict.fromkeys(text(a,60) for a in aliases if a))
                self._save_base(conn,gid,uid,base)
            elif operation in {"set_group_learning","set_member_learning"}:
                if type(payload.get("enabled")) is not bool:
                    raise ProfileError("开关值无效。")
                doc["learning"]=payload["enabled"]
            elif operation=="upsert_fact":
                existing=next((f for f in doc["facts"] if f["id"]==payload.get("id")),None)
                if payload.get("id") and existing is None:
                    raise ProfileError("条目不存在。",404)
                if existing is None and isinstance(payload.get("topic"),str):
                    existing=next((f for f in doc["facts"] if f["topic"].casefold()==payload["topic"].strip().casefold()),None)
                if existing is None and isinstance(payload.get("replaces"),list):
                    fragments=[s for s in payload["replaces"] if isinstance(s,str) and s]
                    matching=[f for f in doc["facts"] if f["status"]!="deleted"
                              and any(s in f["text"] or s==f.get("alias") for s in fragments)]
                    if len(matching)==1:
                        existing=matching[0]
                patch=payload.get("patch")
                if patch is not None:
                    if not existing or not isinstance(patch,dict) or set(patch)!={"old","new"}:
                        raise ProfileError("请指定要更正的条目和原文片段。")
                    old,new=text(patch["old"],240),text(patch["new"],240)
                    if not old or existing["text"].count(old)!=1:
                        raise ProfileError("要更正的原文不唯一或已变化，请重新说明。",409)
                    payload={**payload,"text":existing["text"].replace(old,new,1)}
                fact=self._fact(payload,source="owner" if owner else "self",existing=existing)
                base=self._base(conn,gid,uid)
                if any(s not in base["bio"] and s not in base["aliases"]
                       and not (existing and (s in existing["text"] or s==existing.get("alias"))) for s in fact["replaces"]):
                    raise ProfileError("要替换的旧内容已变化，请刷新后更正。",409)
                # Replacing a dynamic item already removes its old text; only
                # literal manual fragments need an overlay on the preserved base.
                fact["replaces"]=[s for s in fact["replaces"] if s in base["bio"] or s in base["aliases"]]
                doc["facts"]=[f for f in doc["facts"] if f["id"]!=fact["id"]]+[fact]
                self._save_base(conn,gid,uid,base)
            elif operation=="delete_fact":
                fact=next((f for f in doc["facts"] if f["id"]==payload.get("id")),None)
                if fact is None:
                    raise ProfileError("条目不存在。",404)
                fact.update(status="deleted",source="owner" if owner else "self",pinned=True,updated_at=self.clock())
            elif operation=="clear_dynamic":
                doc["facts"]=[]
                doc["history"]=empty_history()
                conn.execute("DELETE FROM profile_versions WHERE bot=? AND gid=? AND uid=?",(self.bot,gid,uid))
            elif operation=="clear_history":
                doc["history"]=empty_history()
            elif operation=="restore_history_item":
                item_id=payload.get("id")
                if not isinstance(item_id,str) or not item_id:
                    raise ProfileError("缺少要恢复的历史条目编号。")
                history=_normalize_history(doc.get("history"))
                target=next((i for i in history["items"] if i.get("id")==item_id),None)
                if target is None:
                    raise ProfileError("历史画像条目不存在。",404)
                restored=self._fact({
                    "topic":target.get("topic",""),
                    "kind":target.get("kind","fact"),
                    "text":target.get("text",""),
                    "alias":target.get("alias",""),
                    "replaces":[],
                    "pinned":False,
                },source="owner",existing={"evidence":list(target.get("evidence",[]))})
                existing_topic=next((f for f in doc["facts"] if f["topic"].casefold()==restored["topic"].casefold()),None)
                if existing_topic:
                    if (existing_topic.get("pinned") or existing_topic.get("source")=="owner"
                            or existing_topic.get("status")=="deleted"):
                        raise ProfileError("活跃动态中已存在同主题的固定、主人或已删除条目，禁止覆盖恢复；请先手动编辑或清理该主题。",409)
                    restored["id"]=existing_topic["id"]
                    doc["facts"]=[f for f in doc["facts"] if f["id"]!=existing_topic["id"]]+[restored]
                else:
                    doc["facts"].append(restored)
                history["items"]=[i for i in history["items"] if i.get("id")!=item_id]
                history["pending"]=[i for i in history["pending"] if i.get("id")!=item_id]
                history["needs_compact"]=bool(history["pending"])
                doc["history"]=history
            elif operation=="restore_version":
                version=payload.get("revision")
                if type(version) is not int:
                    raise ProfileError("恢复版本无效。")
                row=conn.execute("SELECT snapshot FROM profile_versions WHERE bot=? AND gid=? AND uid=? AND revision=?",
                                 (self.bot,gid,uid,version)).fetchone()
                if not row:
                    raise ProfileError("历史版本不存在。",404)
                saved=json.loads(row[0])
                self._save_base(conn,gid,uid,saved["base"])
                doc["facts"]=saved["document"]["facts"]
                doc["history"]=_normalize_history(saved["document"].get("history"))
            else:
                raise ProfileError("不支持的画像操作。")
            if uid and operation in {"upsert_fact","restore_history_item"}:
                self.archive_overflow(doc)
            if len(doc["facts"])>MAX_DYNAMIC_FACTS:
                raise ProfileError("已固定或主人条目超过 60 条上限，请先取消固定或删除部分旧条目。")
            # Every explicit edit invalidates an in-flight learning batch.
            doc["epoch"]+=1
            doc["since"]=self.clock()
            if uid:
                conn.execute("DELETE FROM profile_inbox WHERE bot=? AND gid=? AND uid=?",(self.bot,gid,uid))
            else:
                conn.execute("DELETE FROM profile_inbox WHERE bot=? AND gid=?",(self.bot,gid))
            self._version(conn,gid,uid,doc,("owner:" if owner else "member:")+str(actor),operation)
            result={"ok":True,"revision":doc["revision"]}
            conn.execute("INSERT INTO profile_operations VALUES(?,?,?,?,?,?,?)",
                         (self.bot,operation_id,gid,uid,fingerprint,packed(result),self.clock()))
            return result

    def reset(self,gid,uid=None,*,conn=None):
        if conn is None:
            with self.db.transaction() as transaction:
                return self.reset(gid,uid,conn=transaction)
        gid=number(gid)
        memory_trace.forget(conn,self.bot,gid,uid)
        selector=" AND uid=?" if uid is not None else ""
        args=(self.bot,gid,*((uid,) if uid is not None else ()))
        doc=self._doc(conn,gid,uid or 0)
        doc.update(facts=[],history=empty_history(),epoch=doc["epoch"]+1,since=self.clock())
        if uid is None:
            conn.execute("DELETE FROM profile_documents WHERE bot=? AND gid=? AND uid<>0",(self.bot,gid))
        for table in ("profile_versions","profile_operations","profile_inbox"):
            conn.execute(f"DELETE FROM {table} WHERE bot=? AND gid=?"+selector,args)
        self._version(conn,gid,uid or 0,doc,"system","reset")

    def edit_base(self,gid,uid,update):
        """Legacy command adapter: read and patch one member under the write lock."""
        with self.db.transaction() as conn:
            base=self._base(conn,gid,uid)
            update(base)
            doc=self._doc(conn,gid,uid)
            self._initial_version(conn,gid,uid,doc)
            self._save_base(conn,gid,uid,base)
            doc.update(epoch=doc["epoch"]+1,since=self.clock())
            conn.execute("DELETE FROM profile_inbox WHERE bot=? AND gid=? AND uid=?",(self.bot,gid,uid))
            self._version(conn,gid,uid,doc,"owner:"+str(self.settings.owner_qq),"edit_base")
            return dict(base)

    def rendered_group(self,group,*,query="",compact=False,revisions=None):
        gid = group["group_id"]
        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            memory_trace.profile_snapshot(self, gid, conn)
            corrections=memory_events.rules(conn, self.bot, gid, now=self.clock())
            members={}
            for uid,base in group["members"].items():
                doc=self._doc(conn,gid,int(uid))
                if revisions is not None:
                    revisions[int(uid)]=doc["revision"]
                members[uid]=self.effective(base,doc,gid=gid,query=query,compact=compact,corrections=corrections)
            return {**group,"members":members}

    def invalidate_pending(self):
        with self.db.transaction() as conn:
            for gid in state(conn,"access","groups",self.settings.group_ids):
                doc=self._doc(conn,gid,0)
                doc.update(epoch=doc["epoch"]+1,since=self.clock())
                self._version(conn,gid,0,doc,"owner:"+str(self.settings.owner_qq),"learning_gate")
            conn.execute("DELETE FROM profile_inbox WHERE bot=?",(self.bot,))

