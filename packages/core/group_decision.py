"""Turn-scoped group context and evidence decisions. No identities or executable queries."""
from dataclasses import dataclass, field, replace


DECIDE = (
    '在同一 JSON 内补充 "task":"reply","evidence":"open","needs":[]。'
    "task 是本轮要做的动作。可选 recall 回忆原话、transform 按要求加工、choose 选择、"
    "attribute 找出群里哪位说过某事、explain 解释、verify 查证、social 闲聊或分享、reply 回应、clarify 对象不明，"
    "forecast 主观预测或拟榜、opinion 评价、creative 代写或填完作品。"
    '另给 "deliverable":"reply"（也可选 score、ranking、full_text），"tone":"normal"（也可选 banter 斗嘴、repair 纠错）。'
    "问对阵预测时优先给 score，要求排榜时选 ranking 并给出原话要求的名次数量 amount，没指定用 0。"
    "对方要你猜就选 forecast，不把猜未来写成查已公布的结果。请填完、写成成品用 creative 和 full_text。"
    "追问更正对象时保留原来要做的任务，不改成介绍对象。发现自己前后矛盾选 repair。"
    "对方请你表达偏好、提议或替他决定时选 choose，缺少可选条件不妨碍给建议。"
    "只有所指对象本身没法确定、无法继续时才选 clarify。调侃、分享日常和情绪选 social。"
    "task 和 evidence 分开判断。随口问含义、双关、笑点是 explain，即使要查公开用法也保持 explain，"
    "此时把 evidence 设为 verify。如果他已描述足以解释笑点的行为，选 explain 和 given。"
    "解读这个行为不需要先弄清当事人是谁，别因此选澄清。"
    "问具体指代、真实出处、是否属实选 verify，先查公开资料再判断歧义。陌生不等于没有对象。"
    "没有私人线索时不要猜是群友。有明确群内或私下指代时只按当前群的材料回答，不搜索成员。"
    "只有追问某句群消息是谁说的才选 attribute，只选择有明确依据的发言编号，涉及旁人同时选 use_room。"
    "问自己是谁仍使用 personal=identity。不要自己猜人名。"
    "evidence 决定还需要什么。仅给定材料就能完成的复述、索引、排序、改写、按偏好选择用 given，"
    "包括接着使用历史结果。只问原话就不能替他查新情况。不要为自加的理由扩大任务。"
    "必须依赖外部事实、对方要查证、对象的现况或新的属性用 verify，不能把旧清单本身当成现况的证据。"
    "闲聊、创作、预测、能直接解释的稳定常识或还未确定是否需要查证，用 open。"
    "主观结论和虚构内容本身不用查，评价前提、实时状况和确需引用的细节才要查证。"
    "needs 只列需要另行核实的公开事实，每一项从 current 原话逐字摘出相应的短语。"
    "来源要求、表达方式和格式不是独立事实，留在原话里，不列入 needs。"
    "相关对象已经在旧输出中时用 output_ids 保留它，不把对象重复抄进 needs。"
    "新话题直接选空编号。不要给出检索词、网址、昵称、账号或答案。"
)

TOPIC_CHOICE = (
    "public_topics 是本群正在讨论或刚收到通知的公共对象，topic_ids 是独立的对象编号。"
    '在同一个 JSON 中返回 "topic_use":"none","topic_ids":[]。'
    "明确接某个公共事件选 event 和对应编号。仅借领域理解简称、上一届或别的对象选 domain，"
    "不要把当前对阵套给它。无关选 none。存在多个同样合理的指代才选 ambiguous 并列出候选。"
    "省略对阵、补充阶段、问后续进展或接梗时，结合时间、前后文和当前进度判断。"
    "同群只有一个符合的对象就接上，哪怕此前是别人触发的公告。公共对象与成员自己的经历分开。"
    "当前的领域和具体事件分开看。换了队伍或人物但仍属 public_domains 时选 domain，保留同领域候选编号。"
    "明确引用、本人具体说过的时间和对象优先于群内热门话题。现在的比赛不能替代他刚说过的去年那场。"
    "问这几个人、这两方的过往表现时，仍须用 event 绑定双方，历史数据另查。不要因为要查过去的资料就丢掉对象。"
    "往绩比较、其他比赛和实时数据的查证选 verify。仅需公告已有的内容、对当前情况的玩笑或猜测可用 given。"
)


@dataclass(frozen=True)
class ContextDecision:
    origin: str = "direct"
    task: str = "reply"
    evidence: str = "open"
    needs: tuple[str, ...] = ()
    selected: tuple[int, ...] = ()
    outputs: tuple[int, ...] = ()
    origins: tuple[str, ...] = ()
    own_count: int = 0
    room_count: int = 0
    earlier_count: int = 0
    earlier_selected: tuple[int, ...] = ()
    keep_reply: bool = False
    own_premises: tuple[str, ...] = field(default=(), repr=False)
    changes: tuple[str, ...] = ()
    topic_use: str = "none"
    topic_ids: tuple[int, ...] = ()
    deliverable: str = "reply"
    amount: int = 0
    tone: str = "normal"

    @property
    def speculative(self):
        return self.task in ("forecast", "opinion", "creative")

    def interpret(self, obj, question, *, origin, topics=()):
        """Only bounded, verbatim spans of the current request may become research needs."""
        task = obj.get("task")
        mode = obj.get("evidence")
        if task not in ("reply", "social", "recall", "choose", "transform", "attribute", "verify", "explain",
                        "clarify", "forecast", "opinion", "creative"):
            task = "reply"
        if mode not in ("open", "given", "verify"):
            return self
        raw = obj.get("needs")
        spans = []
        if isinstance(raw, list):
            for span in raw[:8]:
                if (isinstance(span, str) and span.strip() and len(span) <= 96 and span in question
                        and span.isprintable() and span not in spans):
                    spans.append(span)
        if task == "verify" or spans:
            mode = "verify"
        output = obj.get("deliverable")
        if output not in ("score", "ranking", "full_text"):
            output = "full_text" if task == "creative" else "reply"
        tone = obj.get("tone")
        amount = obj.get("amount")
        if output != "ranking" or type(amount) is not int or not 1 <= amount <= 50:
            amount = 0
        use, raw_ids = obj.get("topic_use"), obj.get("topic_ids")
        ids = ()
        if topics and use in ("event", "domain", "ambiguous") and isinstance(raw_ids, list):
            if all(type(i) is int and 0 < i <= len(topics) for i in raw_ids):
                ids = tuple(dict.fromkeys(raw_ids))
            if not raw_ids and len(topics) == 1 and use != "ambiguous":
                ids = (1,)
            if use == "ambiguous" and len(ids) < 2:
                ids = ()
        return replace(self, origin=origin, task=task, evidence=mode, needs=tuple(spans), amount=amount,
                       topic_use=use if ids else "none", topic_ids=ids, deliverable=output,
                       tone=tone if tone in ("banter","repair") else "normal")

    def revise(self, reason, **values):
        return replace(self, **values, changes=(*self.changes, reason))

    def metrics(self):
        # Never log question, snippets, names, generated focus, tools' arguments, or QQ IDs here.
        return dict(path=self.origin, task=self.task, evidence=self.evidence, own_count=self.own_count,
                    topic_use=self.topic_use, topic_count=len(self.topic_ids), deliverable=self.deliverable,
                    origins=self.origins, tone=self.tone,
                    room_count=self.room_count, selected=self.selected, outputs=self.outputs,
                    earlier_count=self.earlier_count, earlier_selected=self.earlier_selected,
                    need_count=len(self.needs), changes=self.changes)
