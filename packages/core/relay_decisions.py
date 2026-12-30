"""Owner diagnostics for automatic relay. No model prose, message content or private identifiers."""

REASONS = {
    "reaction": "只有表情或情绪反应",
    "ordinary": "普通照片或日常内容",
    "weak_joke": "槽点或分享价值不足",
    "illustration": "仅有插画，不属于好屎精选",
    "unsuitable": "模型认为不适合转发",
    "legacy": "旧版未记录具体原因",
    "model_skip": "模型没有推荐本批素材",
    "category_mismatch": "模型所选分类与素材类型或规则不符",
    "below_threshold": "评分低于转发门槛",
    "missing_context": "截图缺少可核验的关联讨论",
    "privacy": "未通过本地隐私检查",
    "media": "图片无法读取或识别",
    "input_limit": "图片解码或单份内容超出处理预算",
    "precheck": "本批没有通过本地检查的素材",
    "kind": "素材类型不在规则范围内",
    "sender": "发言人不在规则范围内",
    "blocked": "命中规则屏蔽词",
    "vision": "当前未授权图片筛选或模型暂不能看图",
    "repost": "与近期候选素材重复",
    "trigger": "未满足关键词、域名或重复次数条件",
    "model_error": "模型调用失败或返回格式无效",
    "duplicate": "目标群近七天已有相同或相似内容",
    "hourly_limit": "目标群达到每小时发送上限",
    "target_filtered": "目标群触发去重或发送上限",
    "partial": "部分目标群已排队，其余触发去重或发送上限",
    "queued": "已进入发送队列，结果见投递记录",
}
MODEL_SKIPS = frozenset(
    (
        "reaction",
        "ordinary",
        "weak_joke",
        "illustration",
        "unsuitable",
        "category_mismatch",
        "model_skip",
        "privacy",
        "media",
        "input_limit",
        "precheck",
    )
)


def record_details(c, scope, identifier, rule, code, model="", score=None):
    if type(score) is not int or not 0 <= score <= 100:
        score = None
    c.execute(
        "INSERT INTO relay_decision_details(scope,id,lane,model,code,score,threshold) VALUES(?,?,?,?,?,?,?)",
        (
            scope,
            identifier,
            rule.get("lane", "fun"),
            model if model in ("qwen", "gpt") else "",
            code if code in REASONS else "legacy",
            score,
            rule["threshold"],
        ),
    )


# Earlier builds rechecked the recent window on a busy vision probe. Count only
# items lacking an earlier final decision, without rewriting historical records.
_BATCH_SIZE = """
    CASE WHEN x.code='vision' THEN (
        SELECT count(*) FROM json_each(d.batch) item
         WHERE NOT EXISTS (
            SELECT 1 FROM relay_decisions p, json_each(p.batch) reviewed
             WHERE p.scope=d.scope AND p.rule=d.rule AND p.gid=d.gid
               AND p.at BETWEEN d.at-86400 AND d.at
               AND p.status IN ('queued','skipped','picked') AND reviewed.value=item.value
         )
    ) ELSE json_array_length(d.batch) END
"""


def prefiltered_count(c, scope, today):
    return c.execute(
        f"""SELECT coalesce(sum({_BATCH_SIZE}),0)
              FROM relay_decisions d LEFT JOIN relay_decision_details x USING(scope,id)
             WHERE d.scope=? AND d.rule!='' AND d.at>=? AND d.status='prefiltered'""",
        (scope, today),
    ).fetchone()[0]


def recent(c, scope, cfg):
    rows = c.execute(
        f"""SELECT d.id,d.gid,d.at,d.rule AS rule_id,d.status,{_BATCH_SIZE} AS count,
                  x.lane,x.model,x.code,x.score,x.threshold
             FROM relay_decisions d LEFT JOIN relay_decision_details x USING(scope,id)
            WHERE d.scope=? AND d.rule!='' AND d.status!='trial'
            ORDER BY d.at DESC,d.rowid DESC LIMIT 100""",
        (scope,),
    )
    decisions = []
    for row in rows:
        if not row["count"] or row["gid"] not in cfg["sources"]:
            continue
        rule = cfg["rules"].get(row["rule_id"], {})
        code = row["code"] if row["code"] in REASONS else "legacy"
        decisions.append(
            {
                **dict(row),
                "rule": rule.get("name", "已移除规则"),
                "lane": row["lane"] or rule.get("lane", "fun"),
                "model": row["model"] or "",
                "code": code,
                "reason": REASONS[code],
            }
        )
    return decisions
