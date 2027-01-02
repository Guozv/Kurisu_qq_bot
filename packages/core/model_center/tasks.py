"""Model tasks and their legacy policy keys. Never inspect conversation content here.

IDs are persistent configuration keys. Providers describe compatible adapters,
not permission to send data. Existing feature, service and scope checks still
apply. A task can have several callers, or share an adapter with another task.
The source inventory in tests/test_model_inventory.py records those relations.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TaskSpec:
    id: str
    module: str
    name: str
    description: str
    default: str
    providers: tuple[str, ...]
    capabilities: tuple[str, ...] = ("text",)
    scope: str = "global"
    effort: str = ""
    fallback: str = ""
    phase: int = 2
    role: str = "qqbot"


_CHAT = ("deepseek", "gpt", "qoder_cn")
_HYBRID = (*_CHAT, "qwen")
_GPT = ("gpt",)
_QWEN = ("qwen",)
_QWEN_OR_QODER = ("qwen", "qoder_cn")
_JSON = ("text", "json")
_TOOLS = ("text", "tools")
_VISION = ("text", "vision")
_VISUAL_JSON = (*_VISION, "json")
_SEARCH = ("text", "web")
_GROUP = "群聊"
_RESEARCH = "检索与核实"
_PRIVATE = "私人助手"
_MEMORY = "记忆与画像"
_RELAY = "搬运"


def _group(key, name, description, *, capabilities=_JSON, effort="disabled", fallback=""):
    return TaskSpec("group." + key, _GROUP, name, description, "deepseek", _CHAT, capabilities,
                    scope="group", effort=effort, fallback=fallback)


def _private(key, name, description, capabilities=("text",), *, effort="medium", fallback="", phase=3):
    return TaskSpec("private." + key, _PRIVATE, name, description, "gpt", _GPT, capabilities,
                    scope="private", effort=effort, fallback=fallback, phase=phase)


def _hint(key, name, description):
    return TaskSpec("private.aux." + key, "私人辅助", name, description, "aux." + key, _QWEN_OR_QODER, _JSON,
                    scope="private", fallback="跳过定位提示，主任务仍会读取原文节选", phase=3)


def _relay(key, name, description, *, default="qwen", scope="source", effort="", fallback=""):
    providers = _QWEN if default == "qwen" else ("qwen", "gpt")
    if key in {"intake", "outbound", "precheck", "reaction", "review", "reassessment"}:
        providers = (*providers, "qoder_cn")
    return TaskSpec("relay." + key, _RELAY, name, description, default, providers, _VISUAL_JSON,
                    scope=scope, effort=effort, fallback=fallback, phase=4)


_SPECS = (
    TaskSpec("chat.direct", _GROUP, "直接回复", "处理群友呼叫和追问，可调用本轮获准的工具。",
             "chat", _CHAT, _TOOLS, scope="group", effort="direct"),
    TaskSpec("chat.automatic", _GROUP, "主动回复", "生成主动插话或决定放弃本轮回复。",
             "chat", _CHAT, _TOOLS, scope="group", effort="automatic"),
    TaskSpec("chat.vision", _GROUP, "群聊看图", "处理当前图片和群图片工具调回的原图。",
             "chat_vision", _CHAT, (*_VISION, "tools"), scope="group"),
    TaskSpec("chat.tools", _GROUP, "对话工具选择", "随当前回复模型选择网页、HLTV、群记忆、图片和提醒等工具。",
             "chat", _CHAT, _TOOLS, scope="group", fallback="跟随本轮对话模型"),
    TaskSpec("chat.judge", _GROUP, "主动回复判断", "根据群聊上下文判断是否参与对话。",
             "hybrid.judge", _HYBRID, scope="group", effort="disabled", fallback="辅助分流失败时用会话后端判断"),
    TaskSpec("chat.judge_vision", _GROUP, "带图回复判断", "判断是否参与带图的群聊，跳过纯文字分流。",
             "chat_vision", _CHAT, _VISION, scope="group", fallback="判断失败时不插话"),
    TaskSpec("chat.review", _GROUP, "插话发送前复核", "有新群消息时检查草稿应保留、重写还是取消。",
             "chat", _CHAT, scope="group", effort="disabled", fallback="取消本次插话"),
    TaskSpec("chat.refine", "对话", "文字回复润色", "复核文字草稿与原问题，带图请求沿用看图模型。",
             "deepseek", _CHAT, _JSON, fallback="保留原草稿"),
    TaskSpec("chat.post", "对话", "分享内容问答", "仅根据已获准读取的原帖正文回答。",
             "chat", _CHAT, scope="group", effort="direct"),
    TaskSpec("chat.vision_query", _RESEARCH, "图片检索词", "预留接口，可从本次图片提取公开对象，目前没有调用方。",
             "vision", _CHAT, _VISUAL_JSON),
    TaskSpec("chat.gptlang", "对话", "龙语生成", "沿用龙语插件独立的后端设置。", "gptlang", _CHAT, effort="low"),
    _group("threads", "话题选择", "选择本轮相关的群消息、回复和话题。", effort="low",
           fallback="首轮未返回有效编号时关闭思考重试"),
    _group("resolve", "对象消歧", "根据发言和已知话题复核省略的公开对象。"),
    _group("plan", "工具规划", "根据当前授权的群工具规划资料读取。", capabilities=(*_TOOLS, "json"), effort="low"),
    _group("sources", "来源选择", "选择问题要求核对的资料来源。"),
    _group("check", "证据核查", "对照已有材料检查候选结论。", effort=""),
    _group("review", "群聊草稿复核", "检查草稿与提问、证据的关系，可要求继续调用工具。",
           capabilities=(*_TOOLS, "json"), effort=""),
    _group("correction", "整合纠错", "将独立联网核查的意见写回草稿。"),
    _group("unverified", "缺少证据时作答", "资料不足或互相冲突时生成并复核答复。", effort=""),
    _group("rewrite", "补全成稿", "按用户要求补全未完成的改写或成稿。"),
    _group("tone", "语气调整", "调整群聊回复的表达，保持事实和原意。"),
    _group("refresh", "进展更新", "发送前根据同一事件的最新记录修订草稿。"),
    TaskSpec("research.search", _RESEARCH, "公开联网检索", "百炼使用模型内置搜索，独立搜索接口只返回检索结果。",
             "deepseek", ("deepseek",), _SEARCH, effort="disabled"),
    TaskSpec("research.choose", _RESEARCH, "检索页面选择", "根据公开检索结果选择要阅读的网页和备选来源。",
             "deepseek", _CHAT, _JSON, effort="disabled"),
    TaskSpec("research.compose", _RESEARCH, "知识问答整理", "根据检索材料提炼结论，或在证据不足时整理初稿。",
             "deepseek", _CHAT, fallback="使用现有证据继续作答"),
    TaskSpec("research.discover", _RESEARCH, "补充来源", "使用独立的 ChatGPT 搜索连接查找可引用的资料。",
             "gpt", _GPT, _SEARCH, effort="provider_default"),
    TaskSpec("research.audit", _RESEARCH, "联网核实草稿", "独立搜索公开事实并返回修正意见和来源。",
             "gpt", _GPT, (*_SEARCH, "json"), effort="provider_default"),
    TaskSpec("sticker.classify", "表情包", "表情识别", "识别候选图片是否为可收录的表情。",
             "vision", _CHAT, _VISUAL_JSON),
    TaskSpec("sticker.describe", "表情包", "表情描述", "为已收录图片生成表情说明和使用场景。",
             "vision", _CHAT, _VISUAL_JSON, effort="disabled"),
    TaskSpec("sticker.choose", "表情包", "回复选图", "按已发送的回复和候选说明决定是否附加表情。",
             "hybrid.sticker", _HYBRID, _JSON, scope="group", effort="disabled", fallback="辅助分流失败时沿用原模型"),
    TaskSpec("link.read", "链接", "手动阅读链接", "回答用户针对指定网页的问题。", "deepseek", _CHAT, fallback="返回网页开头及来源"),
    TaskSpec("link.summary", "链接", "自动链接摘要", "群聊中自动概括已读取的网页。",
             "hybrid.url", _HYBRID, _JSON, scope="group", effort="disabled", fallback="辅助分流失败时使用摘要模型"),

    TaskSpec("private.chat", _PRIVATE, "普通私聊", "使用私聊后端处理普通对话，自主模式另有授权约束。",
             "private", _CHAT, _TOOLS, scope="private", effort="direct", phase=2),
    TaskSpec("private.vision", _PRIVATE, "普通私聊看图", "在普通私聊路径中读取本轮图片。",
             "chat_vision", _CHAT, (*_VISION, "tools"), scope="private", phase=2),
    _private("agent", "自主对话与工具", "处理主人请求、查看获准的图片、规划并调用私人工具。",
             (*_VISION, "tools"), effort="direct", phase=2),
    _private("review", "自主任务验收", "沿用本轮自主对话模型，独立复核执行结果与任务要求。", effort="direct"),
    _private("web", "联网查询", "根据获准公开的检索词查找来源。", _SEARCH),
    _private("context", "公开背景补查", "在普通私聊中补查公开背景资料。", _SEARCH),
    _private("research", "后台研究与监控", "检索、分工阅读、补查原文和编写报告。",
             (*_SEARCH, "tools"), effort="deep"),
    _private("document", "文档阅读", "调用文件工具检索、查看并分析主人选择的文档和页面图片。",
             (*_VISION, "tools"), effort="max"),
    _private("synthesis", "文档证据整理", "从已获准的文档片段中选择回答依据。", _JSON, fallback="保留该批次首尾的原文片段"),
    _private("answer", "知识库问答", "根据私人文档原文片段回答问题。", effort="max", fallback="返回相关原文节选"),
    _private("mail", "邮件与会议整理", "阅读脱敏邮件，可补查正文，整理摘要和待办草稿。", (*_TOOLS, "json")),
    _private("goal", "长期目标", "规划目标、检索已授权来源并复核进度。", (*_SEARCH, "json")),
    _private("goal_source", "赛事候选发现", "在长期目标中搜索赛事报名原文和引用。", _SEARCH, effort="low"),
    _private("patrol", "定期巡查", "分析巡查要求、检索公开资料并汇总获准读取的信息。", (*_SEARCH, "tools")),
    _private("management", "管理操作预览", "从可用的管理操作中选择预览方案，不代替执行确认。",
             _TOOLS, fallback="返回管理帮助"),
    TaskSpec("private.aux.file", "私人辅助", "兼容模式文档回答", "普通私聊使用原文片段作答，此路径关闭辅助分流。",
             "aux.file", ("deepseek", "qoder_cn"), scope="private", effort="disabled", fallback="返回相关原文节选", phase=3),
    TaskSpec("private.memory_item", "私人辅助", "单条记忆提取", "不使用批量分流授权，仅由原服务整理单条记忆。",
             "deepseek", ("deepseek",), _JSON, scope="private", effort="disabled", phase=3),
    TaskSpec("private.aux.memory", "私人辅助", "私人记忆候选", "提取私人记忆候选或批量定位原文。",
             "aux.memory", ("deepseek", "qwen", "qoder_cn"), _JSON, scope="private", effort="disabled",
             fallback="仅在授权有效时沿用原模型逐条提取", phase=3),
    _hint("mail", "邮件摘录", "批量定位长邮件中的日期和事项。"),
    _hint("meeting", "会议摘录", "批量定位 Gemini 会议邮件中的日期和事项。"),
    _hint("page", "网页摘录", "为并行研究定位网页证据。"),
    _hint("monitor", "监控摘录", "在监控来源中定位变更原文。"),
    TaskSpec("memory.private_summary", _MEMORY, "私聊历史摘要", "概括较早的私聊内容。",
             "summary", _CHAT, scope="private", fallback="原服务未配置时可用 GPT，失败则保留限长记录", phase=3),
    TaskSpec("memory.member_summary", _MEMORY, "群成员摘要", "按群和发言人更新对话摘要。",
             "summary", _CHAT, scope="group", effort="disabled", fallback="原服务未配置时可用已启用的 GPT", phase=3),
    TaskSpec("memory.compaction", _MEMORY, "群聊记录压缩", "从授权群记录整理摘要与记忆证据。",
             "hybrid.memory", _HYBRID, _JSON, scope="group", effort="disabled", fallback="辅助分流失败时使用摘要模型", phase=3),
    TaskSpec("memory.feedback", _MEMORY, "记忆反馈", "处理群友针对已有记忆的明确反馈。",
             "chat", _CHAT, _JSON, scope="group", effort="disabled", phase=3),
    TaskSpec("memory.profile", _MEMORY, "画像对话", "根据群成员提出的请求处理画像信息。",
             "deepseek", _CHAT, _JSON, scope="group", effort="disabled", phase=3),
    TaskSpec("memory.learning", _MEMORY, "画像学习", "从获准群消息中提取成员画像与表达习惯候选。",
             "hybrid.learning", _HYBRID, _JSON, scope="group", effort="disabled", fallback="辅助分流失败时沿用原模型", phase=3),
    TaskSpec("memory.history", _MEMORY, "画像历史压缩", "整理成员画像的历史变化。",
             "hybrid.history", _HYBRID, _JSON, scope="group", effort="disabled", fallback="辅助分流失败时沿用原模型", phase=3),

    _relay("intake", "入库评分", "按来源授权批量评估文字与图片，包含人工指定的重评任务。",
           default="relay.intake", effort="relay", fallback="按队列策略重试，失败不记零分"),
    _relay("outbound", "出库复评", "按搬运规则复评，人工审核和本地判定不发起模型请求。",
           default="relay.outbound", scope="rule", effort="relay", fallback="按队列策略重试，未通过不得发送"),
    _relay("blind", "盲测与规则试跑", "盲测分别请求两个模型，规则试跑遵守已启用的模型设置。",
           default="relay.blind", scope="rule"),
    _relay("review", "素材库复核", "复核素材库中获准处理的候选图片和上下文。"),
    _relay("precheck", "入库前预审", "对暂存图片做用途预审，保留分歧和待重试状态。"),
    _relay("reaction", "反应图复核", "独立核对候选素材用途，保留原始评分与不同意见。"),
    _relay("reassessment", "历史重评", "隔离执行历史素材的入库或出库重评。"),
    _relay("probe", "搬运视觉探测", "使用合成样例检查视觉与结构化输出能力。", scope="global"),
    TaskSpec("model.probe", "服务检测", "手动能力检测", "仅由管理员明确选择型号并确认后发送合成样例。",
             "manual", _HYBRID, phase=2),
    TaskSpec("hybrid.probe", "辅助模型", "辅助服务探测", "用固定测试输入检查连通性、输出格式和恢复状态。",
             "qwen", _QWEN, phase=4),
    TaskSpec("tibo.announcement", "Tibo", "公告筛选与改写", "兼容入口。机器人日常播报使用动态初筛、多源精读和紧急文字核实。",
             "deepseek", _CHAT, _JSON, effort="disabled", phase=4),
    TaskSpec("tibo.screen", "Tibo", "动态初筛", "结合历史消息和已有公告评估候选动态。",
             "deepseek", _CHAT, _JSON, effort="disabled", phase=4),
    TaskSpec("tibo.review", "Tibo", "多源精读", "核实原帖、关联来源及图片后撰写公告。",
             "gpt", _CHAT, _VISUAL_JSON, effort="medium", fallback="紧急公告可转文字核实，其余延期", phase=4),
    TaskSpec("tibo.fallback", "Tibo", "紧急文字核实", "仅在精读不可用且公告紧急时核实纯文字证据。",
             "deepseek", _CHAT, _JSON, effort="disabled", fallback="无法核实则延期", phase=4),
    TaskSpec("daily.research", "AI 日报", "新闻检索", "检索新闻并核对服务返回的引用来源。",
             "gpt", _GPT, (*_SEARCH, "json"), effort="high", fallback="检索失败时使用备用资讯源", phase=4),
    TaskSpec("daily.write", "AI 日报", "日报撰写", "根据已收集的来源生成日报。",
             "gpt_or_deepseek", _CHAT, _JSON, effort="disabled", fallback="GPT 生成失败时使用原文字模型", phase=4),
    TaskSpec("cs.top20", "CS 与 HLTV", "年度排名播报", "根据 HLTV 正文整理选手排名和入选理由。",
             "gpt_or_deepseek", _CHAT, fallback="使用本地播报模板", phase=4),
    TaskSpec("cs.inspect", "CS 与 HLTV", "排名海报核对", "核对官方图片中的选手、年份和排名并生成配文。",
             "gpt", _CHAT, _VISUAL_JSON, effort="medium", phase=4),
    TaskSpec("ddl.draft", "提醒", "提醒草稿", "解析提醒内容、截止时间和提前通知设置。",
             "deepseek", _CHAT, _JSON, phase=4),
    TaskSpec("gmail.summary", "Gmail", "长邮件摘要", "兼容直发的长邮件摘要，使用个人邮件队列时由私人助手的邮件与会议整理处理。",
             "summary", ("deepseek", "qoder_cn"), fallback="摘要失败时使用原始邮件节选", phase=4, role="gmail"),
    TaskSpec("steam.intro", "Steam", "游戏简介", "显式选择后，用于 QQ 主动查询新游戏的官方商店资料。价格、订阅推送和管理预览使用原缓存。",
             "summary", _CHAT, _JSON, fallback="使用官方简介、类型或缓存内容", phase=4),
    TaskSpec("pixiv.review", "Pixiv", "图片安全审核", "由下载服务使用独立审核模型和固定审核策略。",
             "pixiv", ("deepseek",), _VISUAL_JSON, fallback="不可用、结论不明确或未通过时拒绝放行", phase=4, role="pixiv"),

    TaskSpec("cs.poster", "CS 与 HLTV", "排名海报生成", "使用独立图片编辑接口生成海报背景。",
             "image", ("image",), ("generation",), phase=0),
    TaskSpec("local.embedding", "本地模型", "语义向量", "本地 BGE 用于群记忆、私人记忆、文档与任务检索。",
             "bge", ("bge",), ("embedding",), phase=0),
    TaskSpec("local.speech", "本地模型", "语音识别", "由本地 SenseVoice 服务转写 QQ 语音。",
             "speech", ("speech",), ("speech",), phase=0, role="speech"),
)

TASKS = {spec.id: spec for spec in _SPECS}
if len(TASKS) != len(_SPECS):
    raise ValueError("Duplicate model task ID")
