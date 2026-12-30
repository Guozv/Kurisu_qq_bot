"""Durable, typed admin operations executed by the existing bot runtime."""
import asyncio
import hashlib
import json
import time
from contextlib import closing

from packages.core.admin_catalog import ACTIONS, INDEX, render
from packages.platform import usage
from packages.core.profile_memory import ProfileError, packed

FEATURES={"chat":"聊天","gpt":"GPT 聊天","web":"网页桥接","autoreply":"自动接话",
          "group_profiles":"群友画像","group_profile_learning":"画像自动学习","refine":"回复复核",
          "websearch":"联网搜索","linkreader":"链接阅读","url_auto_summary":"链接自动概括","imagesearch":"图片搜索","multimodal":"多模态",
          "sticker":"表情库","gmail":"邮件通知","ddl":"私人提醒","aidaily":"AI 日报",
          "tibo":"Tibo 公告","steam":"Steam","cs":"赛事订阅","hltv":"HLTV 查询",
          "bili":"B站下载","pixiv":"Pixiv 下载","hustrun":"校园跑","blacklist":"回复黑名单","gptlang":"龙语生成器","quiz":"群聊竞猜","example":"扩展连通测试"}


class ManagementStore:
    def __init__(self,settings,db,*,clock=time.time):
        self.settings,self.db,self.clock=settings,db,clock

    def catalog(self):
        flags=[]
        for key,label in FEATURES.items():
            default=getattr(self.settings,"chatgpt_chat_enabled" if key=="gpt" else key+"_enabled",True)
            flags.append({"id":key,"label":label,"enabled":bool(self.db.get_state("features",key,default))})
        groups=self.db.get_state("access","groups",self.settings.group_ids)
        return {"actions":[{k:v for k,v in action.items() if k not in {"template","mode"}} for action in ACTIONS],
                "features":flags,"groups":[str(g) for g in groups],
                "group_names":{str(g):(self.db.get_state("group_profiles",str(g),{}) or {}).get("group_name","") for g in groups},
                "timezone":"Asia/Shanghai"}

    def submit(self,identifier,action,params,confirmed=False):
        if not isinstance(identifier,str) or not 8<=len(identifier)<=100 or not identifier.isascii():
            raise ProfileError("操作编号无效。")
        if not self.settings.bot_qq or not self.settings.owner_qq:
            raise ProfileError("机器人管理账号尚未配置。",503)
        if isinstance(action,str) and action.startswith("ui."):
            from packages.core.admin_workspace import validate_operation
            validate_operation(action,params,confirmed)
        elif action=="feature":
            if not isinstance(params,dict) or set(params)!={"feature","enabled"} or not isinstance(params["feature"],str) or params["feature"] not in FEATURES or type(params["enabled"]) is not bool:
                raise ProfileError("功能开关无效。")
        else:
            entry,_,_=render(action,params)
            if entry["danger"] and confirmed is not True:
                raise ProfileError("请先确认这项操作及其影响。",409)
        fingerprint=hashlib.sha256(packed([action,params]).encode()).hexdigest()
        with self.db.transaction() as conn:
            existing=conn.execute("SELECT fingerprint,owner FROM admin_jobs WHERE bot=? AND id=?",(self.settings.bot_qq,identifier)).fetchone()
            if existing:
                if existing["owner"] != self.settings.owner_qq or existing["fingerprint"] != fingerprint:
                    raise ProfileError("操作编号已被使用。",409)
            else:
                count=conn.execute("SELECT count(*) FROM admin_jobs WHERE bot=? AND state IN ('queued','running')",(self.settings.bot_qq,)).fetchone()[0]
                if count>=20:
                    raise ProfileError("待处理操作较多，请等待已有操作完成。",429)
                conn.execute("INSERT INTO admin_jobs(bot,id,owner,action,params,fingerprint,state,created_at) VALUES(?,?,?,?,?,?,'queued',?)",
                             (self.settings.bot_qq,identifier,self.settings.owner_qq,action,packed(params),fingerprint,self.clock()))
        return self.job(identifier)

    def job(self,identifier):
        with closing(self.db.connect()) as conn:
            row=conn.execute("SELECT id,action,state,created_at,started_at,finished_at,result,result_data FROM admin_jobs WHERE bot=? AND owner=? AND id=?",
                             (self.settings.bot_qq,self.settings.owner_qq,identifier)).fetchone()
            if not row:
                raise ProfileError("操作不存在。",404)
            return {**dict(row),"data":json.loads(row["result_data"])}

    def recent(self):
        with closing(self.db.connect()) as conn:
            return [{**dict(r),"data":json.loads(r["result_data"])} for r in conn.execute("SELECT id,action,state,created_at,started_at,finished_at,result,result_data FROM admin_jobs WHERE bot=? AND owner=? ORDER BY created_at DESC LIMIT 30",
                                                   (self.settings.bot_qq,self.settings.owner_qq))]


async def process(app):
    store=ManagementStore(app.settings,app.db)
    now=store.clock()
    # Idle management polling must not compete with a foreground receipt for a write lock.
    # A new job arriving just after the read is picked up on the next one-second tick.
    bot = app.settings.bot_qq
    with closing(app.db.connect()) as conn:
        if not conn.execute(
            """SELECT 1 FROM admin_jobs WHERE bot=? AND
                   (state='queued' OR (state='running' AND started_at<?)
                    OR (state NOT IN ('running','queued') AND created_at<?))
               UNION ALL SELECT 1 FROM admin_uploads WHERE bot=? AND at<? LIMIT 1""",
            (bot, now-600, now-30*86400, bot, now-3600),
        ).fetchone():
            return
    with app.db.transaction() as conn:
        conn.execute("DELETE FROM admin_uploads WHERE bot=? AND at<?",(app.settings.bot_qq,now-3600))
        conn.execute("UPDATE admin_jobs SET state='uncertain',result='运行中断，结果需核对；不会自动重试。',finished_at=? WHERE bot=? AND state='running' AND started_at<?",
                     (now,app.settings.bot_qq,now-600))
        conn.execute("UPDATE admin_jobs SET state='expired',result='操作等待过久，已停止执行。',finished_at=? WHERE bot=? AND state='queued' AND created_at<?",
                     (now,app.settings.bot_qq,now-1800))
        conn.execute("DELETE FROM admin_jobs WHERE bot=? AND created_at<? AND state NOT IN ('queued','running')",(app.settings.bot_qq,now-30*86400))
        row=conn.execute("SELECT * FROM admin_jobs WHERE bot=? AND state='queued' ORDER BY created_at LIMIT 1",(app.settings.bot_qq,)).fetchone()
        if not row:
            return
        conn.execute("UPDATE admin_jobs SET state='running',started_at=? WHERE bot=? AND id=?",(now,app.settings.bot_qq,row["id"]))
    started = time.monotonic()
    action_id = row["action"]
    tracked = action_id == "feature" or action_id in INDEX
    result,status,structured="","done",{}
    try:
        if row["owner"]!=app.settings.owner_qq:
            raise ProfileError("管理账号已变更，本操作已停止。",403)
        params=json.loads(row["params"])
        if row["action"].startswith("ui."):
            from packages.core.admin_workspace import OPERATIONS, execute
            tracked = action_id in OPERATIONS
            async with asyncio.timeout(240):
                response=await execute(app,row["action"],params,row["id"])
            result=response["message"]
            structured=response.get("data",{})
            if response.get("outcome") in {"failed","uncertain"}:
                status=response["outcome"]
        elif row["action"]=="feature":
            name=params["feature"]
            if name not in FEATURES or type(params["enabled"]) is not bool:
                raise ProfileError("功能开关无效。")
            app.set_feature(name,params["enabled"])
            assert app.db.get_state("features",name) is params["enabled"]
            result=FEATURES[name]+"已"+("开启" if params["enabled"] else "关闭")+"。"
            structured={"feature":name,"enabled":params["enabled"]}
        else:
            result, status = await app.run_admin_command(row, params, now)
        if result is None:
            result="操作已提交。异步下载或推送结果请查看对应任务状态。"
    except ProfileError as exc:
        status,result="failed",str(exc)
        structured={"status":exc.status,"error_code":"validation"}
    except ValueError as exc:
        status,result="failed",str(exc)[:300]
    except asyncio.CancelledError:
        status,result="uncertain","处理被中断，结果需核对，不会自动重试。"
        raise
    except Exception as exc:
        status,result="uncertain","处理未能确认完成（"+type(exc).__name__+"），不会自动重试。"
    finally:
        with app.db.transaction() as conn:
            conn.execute("UPDATE admin_jobs SET state=?,finished_at=?,result=?,result_data=? WHERE bot=? AND id=? AND state='running'",
                         (status,store.clock(),str(result)[:16000],packed(structured),app.settings.bot_qq,row["id"]))
        if tracked:
            usage.record(app.db, "admin", action_id, started, status == "done")
