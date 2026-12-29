"""Explicit per-clause targets for mixed public research. No private state or model-inferred URLs."""

import re

from . import agent_public, owner_tools
from .agent_dialogue import private_search
from .workflow_state import Grant

_SPLIT = re.compile(
    r"[，,。、；;\n]|(?:并且?|以及|然后|同时|再|和|与)(?=\s*(?:再|搜|找|查|看|检索|联网|打开|阅读|读|GitHub|llama\.cpp|论文|文献|网页|https?://|arxiv))",
    re.I,
)
_PUBLIC = re.compile(r"搜索|查找|搜一下|搜网页|查网页|联网|查询|公开资料|网页搜索|查一下|检索")
_PAPER = re.compile(r"论文|文献|arxiv", re.I)
_REPO = re.compile(r"github", re.I)
_TERMINAL = re.compile(r"(?:并|然后|再)(?:比较|对比|总结|汇总|整理|分析|给出|筛选|综合|形成|写出|生成)")


def _paper(body):
    topic = agent_public.paper_topic(re.sub("^检索", "搜索", body))
    if not topic:
        return ""
    # The arXiv API accepts English topic terms. Map only literal concepts the owner supplied.
    topic = re.sub("最近的?|最新的?|近期的?", " ", topic).replace("量化", " quantization ")
    return " ".join(topic.split())


def mixed(text, settings, grants):
    """Keep URL/repo order and interleave explicit independent paper/search clauses."""
    if not _SPLIT.search(text):
        return grants
    parts = _SPLIT.split(text)
    if not grants and not any(_PAPER.search(s) for s in parts):
        return grants
    out = []
    unresolved = []
    for clause in parts:
        body = re.sub(r"^(?:然后|同时|再|并且?|以及|\s)+", "", clause).strip()
        body = _TERMINAL.split(body, 1)[0].strip()
        if not body:
            continue
        if agent_public.PUBLIC_URL.search(body) or agent_public.GIT_TEXT.search(body):
            for g in grants:
                if (
                    g.key == "read"
                    and g.target in body
                    or g.key == "github"
                    and g.target[1].casefold() in body.casefold()
                ):
                    if g not in out:
                        out.append(g)
            continue
        if _REPO.search(body):
            if re.search(r"(?<![a-z0-9_./-])llama\.cpp(?![a-z0-9_./-])", body, re.I):
                repo = "ggml-org/llama.cpp"
                target = agent_public.github_request(
                    "GitHub " + repo, intent=body if agent_public.github_actions(body) else "提交"
                )
                out.append(Grant("github", "公开 GitHub · " + repo, target))
                if not any(g.key == "read" for g in grants):
                    out.append(
                        Grant(
                            "read",
                            "llama.cpp 官方说明",
                            "https://raw.githubusercontent.com/ggml-org/llama.cpp/master/README.md",
                        )
                    )
            else:
                unresolved.append("GitHub 仓库名")
            continue
        if _PAPER.search(body):
            if query := _paper(body):
                grant = Grant("papers", "公开论文", query)
                if grant not in out:
                    out.append(grant)
            elif owner_tools.PAPER.search(body) or grants:
                unresolved.append("论文主题")
        elif _PUBLIC.search(body):
            topic = re.sub(
                r"^(?:搜索网页|检索网页|查网页|搜网页|检索|查找|网页搜索|搜索公开资料)\s*[：:]?", "搜索", body
            )
            if query := private_search(topic, settings):
                if not re.fullmatch("网页|公开资料|相关(?:资料|网页)|相关", query):
                    grant = Grant("search", "公开资料检索", query)
                    if grant not in out:
                        out.append(grant)
                    continue
            unresolved.append("网页检索词")
    if unresolved and (out or grants):
        raise ValueError("请分别写明" + "、".join(dict.fromkeys(unresolved)) + "，没有启动部分任务。")
    out.extend(g for g in grants if g not in out)
    if len(out) > 5:
        raise ValueError("每次最多核对五个公开来源。")
    if sum(g.key == "search" for g in out) > 2:
        raise ValueError("每次最多指定两个独立的公开检索词。")
    return out
