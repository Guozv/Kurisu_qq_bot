"""Offline coverage of provider entry points, including shared adapters.

Inventory by qualified Python function, never by line number. A new call in an
already inventoried function still changes the count. This is a source audit,
not a runtime dispatcher. The actual caller must choose its task explicitly.
"""
import ast
from collections import Counter
from pathlib import Path

from packages.core.model_center.tasks import TASKS


# Modules without a package prefix are relative to packages.core.
_GROUP = ("chat.direct", "chat.automatic", "chat.vision", "chat.tools")
_TURNS = (*_GROUP, "private.chat", "private.vision")
_HINTS = ("private.aux.mail", "private.aux.meeting", "private.aux.page",
          "private.aux.monitor", "private.aux.memory")
_HYBRID = ("chat.judge", "sticker.choose", "link.summary", "memory.compaction",
           "memory.learning", "memory.history")
_SCORES = ("relay.intake", "relay.outbound", "relay.reassessment", "relay.precheck", "relay.reaction")

# Each key describes a concrete call site and the tasks that can reach it.
SITES = {
    "model_center.probes:_run": ("model.probe",),
    "chat:ChatService._answer": _TURNS,
    "gpt_chat:_generate": _TURNS,
    "knowledge:KnowledgeTurn._run": _TURNS,
    "knowledge:KnowledgeTurn.speak": _TURNS,
    "knowledge:KnowledgeTurn.compose": ("research.compose",),
    "knowledge:KnowledgeTurn.answer_from_context": ("research.compose",),
    "group_agent:reply": _TURNS,
    "group_agent:_prepare": ("group.plan",),
    "group_agent:refresh_before_send": ("group.refresh",),
    "group_agent:_requested_sources": ("group.sources",),
    "group_agent:_check": ("group.check",),
    "group_agent:_apply_gpt_correction": ("group.correction",),
    "group_agent:_review": ("group.review",),
    "group_agent:_check_unverified": ("group.unverified",),
    "group_agent:unverified_reply": ("group.unverified",),
    "group_edit:complete_deliverable": ("group.rewrite",),
    "group_edit:polish_tone": ("group.tone",),
    "group_threads:_pick": ("group.threads",),
    "group_threads:_resolve_public": ("group.resolve",),
    "autoreply:should_auto_reply": ("chat.judge",),
    "autoreply:should_auto_reply.original": ("chat.judge", "chat.judge_vision"),
    "apps.qqbot.group_turn:GroupTurns.review": ("chat.review",),
    "refine:refine_reply": ("chat.refine", "chat.vision", "private.vision"),
    "post_answer:answer": ("chat.post",),
    "vision_query:query_from_images": ("chat.vision_query",),
    "gptlang:generate": ("chat.gptlang",),
    "websearch:SearchClient.search": ("research.search",),
    "research_sources:_choose": ("research.choose",),
    "research_sources:supplement": ("research.discover",),
    "research_sources:audit_draft": ("research.audit",),
    "chatgpt_search:ChatGPTSearch.discover": ("research.discover",),
    "chatgpt_search:ChatGPTSearch.audit": ("research.audit",),
    "stickers:StickerVision.classify": ("sticker.classify",),
    "stickers:StickerVision.describe": ("sticker.describe",),
    "sticker_choice:AutoSticker.choose": ("sticker.choose",),
    "sticker_choice:AutoSticker.choose.original": ("sticker.choose",),
    "apps.qqbot.plugins.linkreader:_read": ("link.read",),
    "url_auto_summary:summarize_url_with_deepseek": ("link.summary",),
    "url_auto_summary:summarize_url_with_deepseek.original": ("link.summary",),

    "agent_runtime:run_loop": ("private.agent", "private.review"),
    "reasoning_turn:ReasoningTurn.call": (*_TURNS, "chat.post", "private.agent", "private.review"),
    "agent_research:Research.gpt": ("private.research",),
    "agent_research:Research._report.write": ("private.aux.monitor", "private.aux.page"),
    "agent_web:search": ("private.web",),
    "personal_tools:PersonalTools.public_context": ("private.context",),
    "document_agent:_decide": ("private.document",),
    "document_agent:_synthesis": ("private.synthesis",),
    "apps.qqbot.document_chat:_answer": ("private.answer", "private.aux.file"),
    "apps.qqbot.personal:PersonalAgent.process_mail": ("private.aux.mail", "private.aux.meeting"),
    "apps.qqbot.personal:PersonalAgent.process_mail.ask": ("private.mail",),
    "goal_reasoning:ask": ("private.goal", "private.goal_source"),
    "patrol_run:model.ask": ("private.patrol",),
    "bot_management_planner:_choice": ("private.management",),
    "private_hybrid:PrivateAuxiliary.offer.work": _HINTS,
    "private_hybrid:PrivateAuxiliary.complete": ("private.aux.file", "private.aux.memory", "private.memory_item"),
    "private_memory:PrivateMemory._learn_batch": ("private.aux.memory",),
    "private_memory:PrivateMemory._learn": ("private.memory_item",),
    "packages.chat.history:_private_summary": ("memory.private_summary",),
    "group_context:summarize_member": ("memory.member_summary",),
    "group_context_history:GroupContextArchive._invoke_compaction_llm": ("memory.compaction",),
    "group_context_history:GroupContextArchive._invoke_compaction_llm.original": ("memory.compaction",),
    "memory_feedback:receive": ("memory.feedback",),
    "profile_dialogue:handle_profile_request": ("memory.profile",),
    "profile_learning:ProfileLearner._group": ("memory.learning",),
    "profile_learning:ProfileLearner._group.original_call": ("memory.learning",),
    "profile_learning:ProfileLearner._summarize_history": ("memory.history",),
    "profile_learning:ProfileLearner._summarize_history.original_call": ("memory.history",),

    "hybrid:AuxiliaryModelRouter.detect_llama": ("hybrid.probe",),
    "hybrid:AuxiliaryModelRouter._sample": ("hybrid.probe",),
    "hybrid:AuxiliaryModelRouter.probe": ("hybrid.probe",),
    "hybrid:AuxiliaryModelRouter.run": _HYBRID,
    "hybrid:AuxiliaryModelRouter._attempt": (*_HYBRID, *_HINTS, *_SCORES, "hybrid.probe",
                                              "relay.blind", "relay.review", "relay.probe"),
    "relay_ai:RelayAI.probe": ("relay.probe",),
    "relay_ai:RelayAI.review": ("relay.review",),
    "relay_ai:RelayAI._request_qwen": (*_SCORES, "relay.review", "relay.blind"),
    "relay_ai:RelayAI._run_v2_call": _SCORES,
    "relay_ai:RelayAI.evaluate_intake": ("relay.intake", "relay.reassessment"),
    "relay_ai:RelayAI.evaluate_outbound": ("relay.outbound", "relay.reassessment"),
    "relay_ai:RelayAI._pick.submit": ("relay.blind",),
    "relay_engine:RelayRuntime._screen": ("relay.blind",),
    "relay_engine:RelayRuntime._review_batch": ("relay.review",),
    "relay_precheck:_vote": ("relay.precheck",),
    "relay_reactions:check_purpose": ("relay.reaction",),
    "relay_stages.intake:IntakeStage._exec_intake_batch": ("relay.intake",),
    "relay_stages.outbound:OutboundStage._exec_outbound_batch": ("relay.outbound",),
    "relay_stages.reassessment:_evaluate": ("relay.reassessment",),

    "tibo_announcements:classify_posts": ("tibo.announcement",),
    "tibo_editor:screen": ("tibo.screen",),
    "tibo_editor:TiboEditor.review": ("tibo.review", "tibo.fallback"),
    "ai_daily:generate": ("daily.write",),
    "ai_daily_research:ResearchCollector.research": ("daily.research",),
    "cs_top20:CsTop20Service._format_broadcast": ("cs.top20",),
    "top20_art:inspect_card": ("cs.inspect",),
    "top20_posters:tick": ("cs.poster",),
    "services.ddl_reminder.service:ReminderService._draft": ("ddl.draft",),
    "services.gmail_notifier.service:GmailNotifier.render": ("gmail.summary",),
    "llm:LLMClient.summarize": ("gmail.summary",),
    "services.steam_notifier.intros:GameIntros.ensure": ("steam.intro",),
    "services.pixiv_downloader.review:Reviewer.check": ("pixiv.review",),
    "media:MediaService._voice": ("local.speech",),
    "services.speech_recognizer.server:SenseVoiceEngine.transcribe": ("local.speech",),
    "semantic_memory:_Encoder.encode": ("local.embedding",),
}

# Shared transport internals, separate from the functions choosing a task.
ADAPTERS = {
    "model_center.runtime:Bound.summarize", "model_center.runtime:auxiliary_call",
    "llm:LLMClient._message", "chatgpt_llm:ChatGPTLLMClient._request_with_budget",
    "chatgpt_search:ChatGPTSearch._call", "hybrid:AuxiliaryClient.request",
    "model_center.qoder:QoderClient.complete_message",
    "top20_art:generate", "speech:SpeechClient.transcribe",
}
MULTIPLE = {
    "model_center.probes:_run": 2,
    "agent_runtime:run_loop": 2, "gpt_chat:_generate": 2, "post_answer:answer": 2,
    "apps.qqbot.group_turn:GroupTurns.review": 2, "autoreply:should_auto_reply.original": 3,
    "apps.qqbot.document_chat:_answer": 2, "gptlang:generate": 2, "group_agent:_review": 3,
    "group_agent:reply": 2, "private_hybrid:PrivateAuxiliary.complete": 2,
    "relay_ai:RelayAI.probe": 2, "relay_ai:RelayAI._run_v2_call": 2,
    "relay_ai:RelayAI._pick.submit": 2, "tibo_announcements:classify_posts": 2,
    "tibo_editor:TiboEditor.review": 2, "relay_stages.reassessment:_evaluate": 2,
}


def _inference(module, node):
    fn = node.func
    if isinstance(fn, ast.Name):
        return fn.id in {"auxiliary", "_bailian_payload"}
    if not isinstance(fn, ast.Attribute):
        return False
    # The model center forwards already scoped requests. Audit its HTTP/SDK
    # endpoints and new prompts, without counting generic forwarding twice.
    if module == "model_center.probes" and fn.attr in ("request","complete_message"):
        return True
    if module.startswith("model_center.") and fn.attr in {"complete", "complete_message", "_call"}:
        if node.args and isinstance(node.args[0], (ast.Name, ast.Starred)):
            return False
        if not node.args and any(k.arg is None or k.arg == "messages" and isinstance(k.value, ast.Name)
                                 for k in node.keywords):
            return False
    if fn.attr == "_call":
        return module == "chatgpt_search" or isinstance(fn.value, ast.Call) and _binding(fn.value)
    if fn.attr == "_request" and module == "hybrid":
        return True
    if fn.attr == "complete":
        # RelayQuota.complete records a reservation and does not run inference.
        return not (isinstance(fn.value, ast.Name) and fn.value.id == "quota"
                    or isinstance(fn.value, ast.Attribute) and fn.value.attr == "quota")
    if fn.attr in {"complete_message", "summarize", "transcribe", "decode_stream",
                   "_run_v2_call", "_request_qwen", "evaluate_intake", "evaluate_outbound"}:
        return True
    if fn.attr not in {"call", "audit", "discover", "run", "request", "_request", "offer",
                       "generate", "pick", "review", "create"}:
        return False
    name = ast.unparse(fn)
    return name in {"tier.call", "self.session.run", "self.local.request", "aux._request",
                    "router._request", "art.generate", "self.ai.pick", "self.ai.review"} or name.endswith(
        (".backup_search.discover", ".backup_search.audit", ".aux.offer",
         ".chat.completions.create", ".responses.create", ".embeddings.create"))


def _binding(node):
    fn = node.func
    return (isinstance(fn, ast.Name) and fn.id == "bind"
            or isinstance(fn, ast.Attribute) and fn.attr == "bind" and ast.unparse(fn.value).endswith("model_center"))


class Inventory(ast.NodeVisitor):
    def __init__(self, module):
        self.module = module
        self.scope = []
        self.calls = Counter()

    def record(self):
        self.calls[self.module + ":" + ".".join(self.scope)] += 1

    def visit_FunctionDef(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Call(self, node):
        if _inference(self.module, node):
            self.record()
        if _binding(node) and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            key = node.args[1].value
            if isinstance(key, str):
                assert key in TASKS, f"{self.module} uses unknown model task {key!r}"
        self.generic_visit(node)

    def visit_Attribute(self, node):
        # Historical reassessment selects the bound method before invoking it.
        if node.attr in {"evaluate_outbound", "evaluate_intake"} and self.module == "relay_stages.reassessment":
            self.record()
        self.generic_visit(node)

    def visit_Constant(self, node):
        if self.module == "speech" and node.value == "/transcribe":
            self.record()
        if isinstance(node.value, str) and node.value.endswith(
            ("chat/completions", "/responses", "/images/edits", "/images/generations", "/embeddings")
        ):
            self.record()


def test_inventory_covers_inference_calls():
    root = Path(__file__).resolve().parents[1]
    actual = Counter()
    for directory in ("apps", "packages", "services"):
        for path in (root / directory).rglob("*.py"):
            module = ".".join(path.relative_to(root).with_suffix("").parts).removeprefix("packages.core.")
            visitor = Inventory(module)
            visitor.visit(ast.parse(path.read_bytes(), filename=str(path)))
            actual.update(visitor.calls)
    expected = Counter({site: MULTIPLE.get(site, 1) for site in SITES.keys() | ADAPTERS})
    assert actual == expected, {"unregistered": actual - expected, "missing": expected - actual}


def test_task_bindings_and_service_boundaries():
    assert set(TASKS) == {task for tasks in SITES.values() for task in tasks}
    assert MULTIPLE.keys() <= SITES.keys() | ADAPTERS
    for key, task in TASKS.items():
        assert task.id == key and "." in key and task.module and task.name and task.description
        assert task.scope in {"global", "group", "private", "source", "rule"}
        assert task.phase in {0, 2, 3, 4}
        assert task.providers and task.capabilities and task.default
        if "web" in task.capabilities:
            assert "qoder_cn" not in task.providers
        if task.phase == 0:
            assert task.providers == (task.default,)
    assert TASKS["private.agent"].providers == ("gpt",)
    assert "vision" in TASKS["private.document"].capabilities
    assert "qoder_cn" not in TASKS["relay.blind"].providers
    assert "qoder_cn" not in TASKS["relay.probe"].providers
    assert "qoder_cn" in TASKS["relay.intake"].providers
    assert TASKS["gmail.summary"].role == "gmail"
    assert TASKS["pixiv.review"].role == "pixiv"
    assert TASKS["local.speech"].role == "speech"


def test_new_or_duplicated_calls_are_visible_without_line_numbers():
    source = """
async def example():
    await another_provider.complete([])
    await another_provider.complete([])
    await client.responses.create(input=[])
    await client.post(base + "/chat/completions")
    quota.complete()
"""
    scan = Inventory("example")
    scan.visit(ast.parse(source))
    assert scan.calls == {"example:example": 4}


def test_bound_calls_and_generic_adapter_forwarding():
    scan = Inventory("feature")
    scan.visit(ast.parse("""
async def execute():
    await bind(client, "chat.direct").complete(messages)
    await bind(search, "research.discover")._call(content=question)
"""))
    assert scan.calls == {"feature:execute": 2}

    wrapper = Inventory("model_center.helpers")
    wrapper.visit(ast.parse("""
async def execute():
    await client.complete(messages)
    await client.complete_message(*args, **kwargs)
    await client.complete([{"role": "user", "content": question}])
"""))
    assert wrapper.calls == {"model_center.helpers:execute": 1}
