"""Typed graphical management actions; never accept arbitrary command strings."""
from datetime import datetime
from urllib.parse import urlsplit

from packages.core.profile_memory import ProfileError, number


def field(name,label,kind="text",options=None,required=True):
    return {"name":name,"label":label,"type":kind,"options":options or [],"required":required}


GROUP=field("group","群号","group")
USER=field("user","QQ 号","id")
JOB=field("job","任务编号","id")
ON=field("enabled","状态","select",["on","off"])
BACKEND=field("backend","聊天后端","select",["deepseek","gpt","default"])
ACTIONS=[]


def add(identifier,category,label,template,fields=(),*,danger=False,effect="保存设置",mode="command"):
    ACTIONS.append({"id":identifier,"category":category,"label":label,"template":template,"fields":list(fields),
                    "danger":danger,"effect":effect,"mode":mode})


add("status","系统与权限","查看运行状态","#status",effect="仅查询")
add("quiz.list","群聊竞猜","查看本群竞猜","#竞猜 群 {group}",[GROUP],effect="仅查询")
add("group.list","系统与权限","允许的群","#group list",effect="仅查询")
add("group.add","系统与权限","添加允许群","#group allow {group}",[GROUP])
add("group.remove","系统与权限","移除允许群","#group remove {group}",[GROUP],danger=True,effect="移除群权限并清理该群配置和待发通知")
for action,label in (("grant-reset","授权整群记忆重置"),("revoke-reset","撤销整群重置授权")):
    add("group."+action,"系统与权限",label,"#group "+action+" {group} {user}",[GROUP,USER],danger=True)
add("memory.private","系统与权限","清空主人私聊记忆","#reset",danger=True,effect="清空主人私聊记忆")
add("memory.group","系统与权限","清空整群聊天与动态画像","",[GROUP],danger=True,effect="清空该群聊天记忆、动态画像和图片缓存，人工底稿保留",mode="group_reset")
for action,label in (("list","查看回复黑名单"),("add","添加回复黑名单"),("remove","移除回复黑名单")):
    fields=[] if action=="list" else [USER,field("group","限定群号（留空表示全局）","group",required=False)]
    add("blacklist."+action,"系统与权限",label,"#blacklist "+action+(" {user} {group}" if fields else ""),fields,effect="仅查询" if not fields else "保存设置")
for cmd,label in (("status","模型与授权状态"),("models","可用 GPT 模型"),("group list","各群聊天后端")):
    add("gpt."+cmd.replace(" ","."),"聊天与模型",label,"#gpt "+cmd,effect="仅查询")
add("gpt.model","聊天与模型","选择 GPT 模型","#gpt model {model}",[field("model","模型名称")])
add("gpt.default","聊天与模型","全局默认后端","#gpt default {backend}",[field("backend","后端","select",["deepseek","gpt"])])
add("gpt.private","聊天与模型","主人私聊的个人助手模型","#gpt private {backend}",[BACKEND])
add("gpt.group","聊天与模型","群聊天后端","#gpt group {group} {backend}",[GROUP,BACKEND])
add("autoreply.status","聊天与模型","自动接话状态","#自动回复 状态",effect="仅查询")
add("profiles.status","聊天与模型","画像功能状态","#画像 状态",effect="仅查询")
for cmd,label in (("开启","开启群画像"),("关闭","关闭群画像"),("清空","清空群全部画像")):
    add("profiles."+cmd,"聊天与模型",label,"#画像 "+cmd+" {group}",[GROUP],danger=cmd=="清空",
        effect="删除该群人工和动态画像" if cmd=="清空" else "保存设置")
for cmd,label,extra in (("开启","开启群自动接话",[]),("关闭","关闭群自动接话",[]),
                        ("冷却","自动回复冷却",[field("value","冷却秒数","integer")]),
                        ("间隔","接话判断间隔",[field("value","间隔秒数","integer")]),
                        ("频率","接话积极度",[field("value","频率","select",["低","标准","高"])])):
    add("autoreply."+cmd,"聊天与模型",label,"#自动回复 "+cmd+" {group}"+(" {value}" if extra else ""),[GROUP,*extra])
for cmd,label in (("status","网页会话状态"),("on","启用网页桥接"),("off","关闭网页桥接"),("new","新建网页会话")):
    effect = {"status": "仅查询", "new": "新建独立网页会话"}.get(cmd, "仅改变网页桥接开关，私聊仍由个人助手处理")
    add("web."+cmd,"聊天与模型",label,"#web "+cmd,danger=cmd=="new",effect=effect)
add("web.bind","聊天与模型","绑定网页会话","#web bind {url}",[field("url","ChatGPT 会话链接","url")])
add("web.result","聊天与模型","查询网页请求结果","#web result {request}",[field("request","请求编号")],effect="仅查询")
for cmd,label in (("状态","Tibo 监控状态"),("最近","最近公告"),("检查","立即检查公告"),("补发今天","补发今天公告")):
    add("tibo."+cmd,"日报与公告",label,"#tibo "+cmd,danger=cmd in {"检查","补发今天"},
        effect="可能向订阅群发送公告" if cmd in {"检查","补发今天"} else "仅查询")
for cmd,label in (("订阅","添加 Tibo 订阅群"),("取消","取消 Tibo 订阅群")):
    add("tibo."+cmd,"日报与公告",label,"#tibo "+cmd+" {group}",[GROUP])
add("aidaily.status","日报与公告","AI 日报状态","#AI日报 状态",effect="仅查询")
add("aidaily.brief","日报与公告","查看最近日报","#AI日报",effect="仅查询")
add("aidaily.detail","日报与公告","向主人 QQ 重发详细日报","#AI日报 详细",danger=True,effect="向主人 QQ 私聊发送合并转发")
for cmd,label in (("subscribe","订阅 Steam 群通知"),("unsubscribe","取消 Steam 群通知")):
    add("steam."+cmd,"Steam 与赛事",label,"#steam "+cmd+" {group}",[GROUP])
add("steam.price","Steam 与赛事","查询游戏史低","#steam 史低 {query}",[field("query","游戏名、AppID 或链接")],effect="查询；图表可能发送至主人 QQ")
add("steam.deals","Steam 与赛事","查询优惠推荐","#steam 优惠 {filter}",[field("filter","预算、类型等筛选条件",required=False)],effect="查询；图表可能发送至主人 QQ")
add("steam.new","Steam 与赛事","查看新游戏","#steam 新游",effect="查询；图表可能发送至主人 QQ")
for cmd,label in (("状态","赛事订阅状态"),("订阅群","默认赛事订阅群"),("大赛","近期大赛")):
    add("cs."+cmd,"Steam 与赛事",label,"#cs "+cmd,effect="仅查询")
add("cs.refresh","Steam 与赛事","刷新近期大赛","#cs 大赛 刷新 {count}",[field("count","数量","integer")],effect="联网查询")
for cmd,label in (("加","添加默认赛事订阅群"),("删","移除默认赛事订阅群")):
    add("cs.groups."+cmd,"Steam 与赛事",label,"#cs 订阅群 "+cmd+" {group}",[GROUP])
for cmd,label in (("关注","关注赛事或战队"),("取消","取消赛事或战队关注")):
    add("cs.follow."+cmd,"Steam 与赛事",label,"#cs "+cmd+" {group} {kind} {url}",
        [GROUP,field("kind","类型","select",["赛事","战队"]),field("url","HLTV 链接","url")])
    add("cs.top20."+cmd,"Steam 与赛事",("关注" if cmd=="关注" else "取消")+"年度 Top 20 推送", "#cs "+cmd+" {group} top20",[GROUP])
for cmd,label in (("一键关注","批量关注近期大赛"),("一键取消","批量取消近期大赛")):
    add("cs.bulk."+cmd,"Steam 与赛事",label,"#cs "+cmd+" {group} {selection}",[GROUP,field("selection","赛事编号或范围，例如 1-5")],danger=True)
for cmd,label in (("赛程","查看群赛事日程"),("列表","查看群赛事订阅")):
    add("cs."+cmd,"Steam 与赛事",label,"#cs "+cmd+" {group}",[GROUP],effect="仅查询")
add("cs.top20","Steam 与赛事","HLTV 年度 Top 20","#cs top20 {year}",[field("year","年份（可留空）","integer",required=False)],effect="仅查询")
for cmd,label in (("赛程","HLTV 赛程"),("赛果","HLTV 赛果"),("数据","HLTV 战绩"),("BP","HLTV 地图禁选")):
    add("hltv."+cmd,"Steam 与赛事",label,"#hltv "+cmd+" {group} {query}",[GROUP,field("query","战队、选手或比赛链接",required=False)],effect="联网查询")
for cmd,label,fields in (("新闻","HLTV 新闻",[]),("排名","HLTV 世界排名",[field("query","条数","integer")]),("选手","查找 HLTV 选手",[field("query","选手名")])):
    add("hltv."+cmd,"Steam 与赛事",label,"#hltv "+cmd+(" {query}" if fields else ""),fields,effect="联网查询")
add("ddl.list","提醒与邮件","查看私人提醒","#ddl list",effect="仅查询")
add("ddl.add","提醒与邮件","添加提醒","#ddl add {when} | {title} | {minutes}",
    [field("when","北京时间","datetime-local"),field("title","任务名称"),field("minutes","提前分钟，例如 1440,60,0")])
add("ddl.edit","提醒与邮件","修改提醒","#ddl edit {job} {when} | {title}",[JOB,field("when","北京时间","datetime-local"),field("title","任务名称")])
for cmd,label in (("done","完成提醒"),("delete","删除提醒")):
    add("ddl."+cmd,"提醒与邮件",label,"#ddl "+cmd+" {job}",[JOB],danger=cmd=="delete")
for feature,label in (("bili","B站视频"),("pixiv","Pixiv 图片")):
    add(feature+".new","下载任务","下载"+label,"#"+feature+" {query}",[field("query","链接或作品编号")],danger=True,effect="创建下载任务，向主人 QQ 发送结果")
    add(feature+".status","下载任务",label+"任务状态","#"+feature+" 状态 {job}",[field("job","任务编号（可留空）","id",required=False)],effect="仅查询")
    add(feature+".cancel","下载任务","取消"+label+"任务","#"+feature+" 取消 {job}",[JOB],danger=True)
    add(feature+".resend","下载任务","重发"+label+"结果","#"+feature+" 重发 {job} {format}",[JOB,field("format","发送方式","select",["默认","文件"])],danger=True,effect="向主人 QQ 重发结果")
add("pixiv.novel","下载任务","下载 Pixiv 小说","#novel {query}",[field("query","小说 ID 或链接")],danger=True,effect="向主人 QQ 发送文件")
add("sticker.list","表情与工具","查看表情库","#表情 列表",effect="仅查询")
add("sticker.upload","表情与工具","上传表情图片","",[field("asset","上传编号"),field("name","名称"),
    field("mood","情绪标签","select",["","开心","无奈","惊讶","难过","困惑","生气","赞同","害羞","吐槽","得意","晚安"],required=False),field("shared","可用范围","select",["共享","主人私聊"])],mode="upload")
add("sticker.collection","表情与工具","表情静默收集","#表情 收集 {enabled}",[ON])
add("sticker.mark","表情与工具","修改表情标签","#表情 标记 {job} {tag}",[JOB,field("tag","情绪标签"),field("group","限定群号（留空为主人/共享）","group",required=False)],mode="scoped")
add("sticker.delete","表情与工具","删除表情","#表情 删除 {job}",[JOB,field("group","限定群号（留空为主人/共享）","group",required=False)],danger=True,mode="scoped")
add("sticker.send","表情与工具","向主人发送表情","#表情 发 {query}",[field("query","表情编号或名称")],danger=True,effect="向主人 QQ 发送表情")
add("link.read","表情与工具","读取公开网页","#读链接 {url} {question}",[field("url","网页链接","url"),field("question","阅读问题",required=False)],effect="联网与模型调用")
add("link.auto.status","表情与工具","群内链接自动概括状态","#读链接 自动 状态",effect="仅查询")
add("link.auto.开启","表情与工具","开启群内链接自动概括","#读链接 自动 开启 {group}",[GROUP])
add("link.auto.关闭","表情与工具","关闭群内链接自动概括","#读链接 自动 关闭 {group}",[GROUP])
add("link.auto.冷却","表情与工具","链接自动概括冷却","#读链接 自动 冷却 {group} {value}",[GROUP,field("value","冷却秒数","integer")])
add("link.auto.卡片","表情与工具","链接自动概括分享卡片","#读链接 自动 卡片 {group} {enabled}",[GROUP,ON])
add("image.search","表情与工具","搜索图片","#搜图 {query}",[field("query","搜索词")],danger=True,effect="联网查询并向主人 QQ 发送图片")
add("gptlang.status","表情与工具","龙语生成器状态","#龙语 状态",effect="仅查询")
add("gptlang.backend","表情与工具","龙语默认后端","#龙语 后端 {backend}",[field("backend","后端","select",["ds","gpt"])])
add("ping","系统与权限","检查命令入口","#ping",effect="仅查询")
add("hustrun.users","校园跑管理","查看已授权用户","#hustrun 用户",effect="仅查询")
add("hustrun.invite","校园跑管理","邀请好友使用校园跑","#hustrun 邀请 {label}",[field("label","好友备注")])
add("hustrun.revoke","校园跑管理","撤销好友校园跑授权","#hustrun 撤销 {user}",[USER],danger=True)
for cmd,label in (("状态","本人校园跑状态"),("日志","本人校园跑日志"),("登录","获取本人校园跑管理链接")):
    add("hustrun."+cmd,"校园跑管理",label,"#hustrun "+cmd,effect="仅查询")
INDEX={a["id"]:a for a in ACTIONS}


def render(identifier,values):
    if not isinstance(identifier,str):
        raise ProfileError("管理操作无效。")
    action=INDEX.get(identifier)
    if not action or not isinstance(values,dict) or set(values)-{f["name"] for f in action["fields"]}:
        raise ProfileError("管理操作或字段无效。")
    normalized={}
    for item in action["fields"]:
        value=values.get(item["name"],"")
        if not isinstance(value,str) or len(value)>1000 or any(c in value for c in ("\n","\r","\x00","|")):
            raise ProfileError(item["label"]+"格式无效。")
        value=value.strip()
        if not value:
            if item["required"]:
                raise ProfileError("请填写"+item["label"]+"。")
        elif item["type"] in {"id","group","integer"}:
            number(value)
        elif item["type"]=="select" and value not in item["options"]:
            raise ProfileError("请选择有效选项。")
        elif item["type"]=="url" and urlsplit(value).scheme not in {"http","https"}:
            raise ProfileError("请填写 HTTP(S) 链接。")
        elif item["type"]=="datetime-local":
            try:
                value=datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                raise ProfileError("日期格式无效。") from None
        normalized[item["name"]]="" if item["name"]=="format" and value=="默认" else value
    return action,action["template"].format(**normalized).strip(),normalized
