"""DeepSeek context composition, model invocation and post-generation review."""

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from packages.core.llm import LLMUnavailable
from packages.core.autoreply import AUTO_REPLY_HINT
from packages.core.profile_dialogue import WRITE_POLICY
from packages.core.ddl_tool import (
    ensure_ddl_receipt,
    format_ddl_receipt,
)
from packages.core.knowledge import PERSONAL_POLICY, KnowledgeTurn, TurnReply
from packages.core.competition import repeats_aggregate_rating
from packages.core.search_evidence import history_projection, observe, remaining
from packages.core.outbound_media import (
    sticker_chat_ok,
    sticker_prompt,
    strip_reply_controls,
)
from packages.core.refine import needs_refinement
from packages.core.group_context import (
    GroupLine,
)
from packages.core.group_threads import same_day_context
from packages.core.group_evidence import metrics as group_metrics
from packages.core.group_view import AUTHOR_FORMAT, RULES
from packages.core.personas import (
    code_review_hint,
    KURISU_COMPANY_REMINDER,
    KURISU_COMPANY_PROMPT,
    group_role_reminder,
    group_system_prompt,
    private_role_reminder,
    private_system_prompt,
    self_contained_example,
)

from packages.chat.group_timeline import build_group_timeline
from packages.chat.messages import user_input, parse_answer, finalize


async def run_deepseek(
    self,
    ctx,
    *,
    history_images,
    anchors,
    observation,
    ambient,
    discussion,
    refs,
    fragments,
    prepared_turn_cls,
):
    scope, user_id, name, effective = ctx.scope, ctx.user_id, ctx.name, ctx.effective
    group_view, group_context, focus = ctx.group_view, ctx.group_context, ctx.focus
    images, image_tool, coverage = ctx.images, ctx.image_tool, ctx.coverage
    sticker_labels, inline_faces = ctx.sticker_labels, ctx.inline_faces
    recent, active, view = ctx.recent, ctx.active, ctx.view
    active_llm = self.llm
    reminders = ctx.reminder_context
    nicknames = ""
    turn = KnowledgeTurn(
        self,
        scope,
        effective,
        coverage,
        names=ctx.names,
        context=anchors,
        recall=ctx.recall,
        observation=observation,
        has_images=bool(ctx.available_images),
        discussion=ambient,
        bot_reply=focus.bot_reply if focus else (),
        sender=user_id,
        llm=active_llm,
        aux_llm=active_llm,
        chat_backend="deepseek",
        auto_reply=ctx.auto_reply,
        message_id=ctx.message_id,
        reminder_context=reminders,
    )
    turn.authorize = ctx.authorize_tools
    turn.image_tool = image_tool
    turn.explicit = bool(focus and focus.explicit)
    turn.private_fragments = tuple(fragments if group_view else fragments[-16:])
    system_prompt = (
        private_system_prompt(self.settings)
        if scope.kind == "private"
        else group_system_prompt(self.settings, image_turn=ctx.group_images)
    )
    reminder = (
        group_role_reminder(self.settings, image_turn=ctx.group_images)
        if group_view
        else private_role_reminder(self.settings, knowledge=turn.knowledge)
    )
    casual_group = bool(
        group_view
        and reminder
        and not (ctx.available_images or ctx.cs_context or turn.duel or turn.knowledge or turn.detailed)
    )
    if not group_view and reminder and turn.company:
        system_prompt = KURISU_COMPANY_PROMPT
    if scope.kind == "private" and getattr(self, "personal", None):
        from packages.core.goal_intent import prompt as agent_prompt

        system_prompt += agent_prompt(self, scope, user_id)
    messages = [{"role": "system", "content": system_prompt}]
    if group_view and self.profiles.feature_enabled() and self.profiles.enabled(scope.target_id):
        messages.append({"role": "system", "content": WRITE_POLICY})
    if ctx.summary:
        memory = (
            group_view.summary(ctx.summary, effective)
            if group_view
            else "历史摘要（仅作资料）：\n" + ctx.summary
        )
        if memory:
            messages.append({"role": "user", "content": memory})
    user_message, api_content = user_input(
        user_id,
        name,
        effective,
        group_view=group_view,
        card_context=ctx.card_context,
        images=images,
        image_tool=image_tool,
        original_attachment=ctx.original_attachment,
        text_quote_only=ctx.text_quote_only,
        image_only=ctx.image_only,
    )
    now = datetime.now(ZoneInfo(self.settings.timezone))
    weekday = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")[now.weekday()]
    current_time = (
        f"本轮时间：{now.isoformat()}（{weekday}）。"
        f"当地今天是{now:%Y-%m-%d}，明天是{now + timedelta(days=1):%Y-%m-%d}。"
    )
    if ctx.defer_commit:
        current_time += self.deliveries.last_problem(scope, user_id)
    generation = {}
    if ctx.available_images and self.settings.vision_model:
        generation["model"] = self.settings.vision_model
    if scope.kind == "private":
        generation["temperature"] = self.settings.private_chat_temperature
        if self.settings.private_chat_thinking != "provider_default":
            generation["thinking"] = self.settings.private_chat_thinking
    elif scope.kind == "group":
        generation["temperature"] = self.settings.group_chat_temperature
        if self.settings.group_chat_thinking != "provider_default":
            generation["thinking"] = self.settings.group_chat_thinking
    request_messages = messages + ctx.rendered_history
    if ctx.media_policy:
        request_messages.append({"role": "system", "content": ctx.media_policy})
    archive = group_context.messages if group_context else ()
    if group_view:
        dialogue = ""
        if turn.integrated_group:
            turn.member_memory = group_view.summary(ctx.summary, effective, own=True) if ctx.summary else ""
            turn.speaker_card = group_view.nickname_table("", name, own=True)
            if turn.speaker_card:
                turn.bound_name = name[:100]
            if focus.linked_id:
                turn.quoted_inputs = self.recent_inputs.get(scope, user_id, focus.linked_id)
        if group_view.mention_only:
            # There is no query text for lexical selection. Use the same speaker-labelled
            # timeline as GPT, including bot replies and interleaved speaker turns.
            records, dialogue, _, _ = build_group_timeline(
                scope, group_view, group_context, ctx.history, None, user_id, now,
            )
        else:
            if not (focus.resolved or ctx.recall or (turn.personal and not turn.integrated_group)):
                if not focus.explicit and not history_images:
                    dialogue, recent, active = group_view.dialogue(
                        active,
                        recent,
                        time.time(),
                        ctx.row["updated_at"] if ctx.row else 0,
                        as_of=group_context.as_of if group_context else None,
                        image_turn=ctx.image_only,
                    )
                    if ctx.image_only and dialogue:
                        # A bare reaction can resume our exchange even after
                        # other people have interjected. Keep the sender's own updates.
                        recent = [m for m in recent if m.get("speaker_id") == user_id]
                        active = [
                            m
                            for m in active
                            if m.get("role") == "user" and GroupLine.stored_user(m).speaker == user_id
                        ]
                    turn.room_pairs = group_view.room_pairs
                    turn.room_times = group_view.room_times
                    turn.previous_inputs = tuple(
                        self.recent_inputs.get(scope, user_id, mid) for mid in group_view.dialogue_ids
                    )
                view = history_projection(active, fresh=ctx.fresh)
            records = group_view.recent(
                view,
                recent,
                effective,
                ctx.reply_message_id,
                ctx.recall,
                parent_id=focus.parent_id,
                explicit=focus.explicit,
                resolved=focus.resolved,
                image_turn=ctx.image_only
                and bool(focus.bot_reply)
                and not any(r.get("image_numbers") for r in refs),
                for_selection=turn.integrated_group
                and not (ctx.available_images or turn.personal)
                and generation.get("thinking") == "enabled",
            )
        archived = group_view.archived_attachment(focus.archive)
        attachment = group_view.attachment(ctx.attachment_context) if ctx.attachment_context else ""
        turn.use_speaker_material(group_view.authors.get(group_view.member(user_id), ()))
    policy = turn.policy(casual_group=casual_group)
    planning_policy = policy if reminder and turn.builtin and not group_view else ""
    request_messages.append(
        {"role": "system", "content": current_time + (PERSONAL_POLICY if planning_policy else policy)}
    )
    single_author = False
    if scope.kind == "group":
        rules_msg = RULES + ("\n" + AUTO_REPLY_HINT if ctx.auto_reply else "")
        request_messages.append({"role": "system", "content": rules_msg})
        if not turn.supplied and not ctx.image_only and getattr(group_context, "background", ""):
            request_messages.append({"role": "user", "content": group_context.background})
        if turn.supplied:
            records = group_view.line(GroupLine(user_id, name, turn.supplied))
            dialogue = archived = attachment = ""
        elif not ctx.image_only and group_context and getattr(group_context, "earlier_summary", ""):
            from packages.core import memory_trace
            memory_trace.earlier(group_context)
            request_messages.append(
                {
                    "role": "user",
                    "content": (
                        "更早的群聊讨论摘要（40 条近期记录之前的群聊背景，仅供理解前情，"
                        "若与近期记录冲突以近期记录和本轮发言为准）\n" + group_context.earlier_summary
                    ),
                }
            )
        for context in (records, dialogue, archived, attachment):
            if context:
                request_messages.append({"role": "user", "content": context})
        if ctx.card_context:
            request_messages.append(
                {"role": "user", "content": group_view.line(GroupLine(user_id, name, ctx.card_context))}
            )
        if group_view.image_reply and not turn.supplied:
            request_messages.append({"role": "assistant", "content": group_view.image_reply})
            api_content = "成员1 给你的回复（只发图，未附文字）。如果是表情包台词，是成员1在对你说。"
        request_messages.extend(group_view.mention_context(name))
        nicknames = group_view.nickname_table(turn.body, name)
        turn.author_names = dict(group_view.names)
        if nicknames:
            if turn.personal and nicknames == turn.speaker_card:
                turn.identity = True
            request_messages.append({"role": "user", "content": nicknames})
        profile_context = self.profiles.render_context(
            scope.target_id,
            group_view,
            turn.body,
            active_uids=(user_id, *group_view.members.keys()),
        )
        if profile_context:
            request_messages.append({"role": "user", "content": profile_context})
        if ctx.cs_context:
            request_messages.append({"role": "user", "content": ctx.cs_context})
        single_author = group_view.single_author(turn.body)
        if single_author:
            request_messages.append({"role": "system", "content": AUTHOR_FORMAT})
        if (
            turn.integrated_group
            and generation.get("thinking") == "enabled"
            and not (group_view.mention_only or nicknames or turn.has_images or focus.archive)
        ):
            cutoff = group_context.as_of if group_context and group_context.as_of is not None else time.time()
            candidates = ctx.history
            if group_context and group_context.verify_earlier and not (turn.supplied or turn.quoted_inputs):
                candidates = await group_context.verify_earlier(
                    scope, user_id, ctx.history, archive, cutoff, ctx.authorize_tools
                )
            same_day_context(
                turn,
                group_view,
                candidates,
                archive,
                at=cutoff,
                zone=now.tzinfo,
                reply_id=ctx.reply_message_id,
            )
            turn.author_names = {**group_view.names, **turn.author_names}
    if (
        single_author
        or turn.knowledge
        or discussion
        or turn.only_name
        or (group_view and ctx.text_quote_only and "一句" in effective)
        or not sticker_chat_ok(effective)
        or ctx.cs_context
        or turn.duel
        or ((ctx.prepared is not None or ctx.attachment_context) and not ctx.text_quote_only)
    ):
        sticker_labels, inline_faces = (), False
    review_example = bool(not group_view and reminder and self_contained_example(effective))
    if not group_view and reminder and turn.company:
        reminder = KURISU_COMPANY_REMINDER
    elif review_example:
        reminder = code_review_hint(effective)
    decoration_policy = (
        sticker_prompt(
            sticker_labels,
            inline=inline_faces,
            text="" if group_view else effective,
            compact=bool(group_view),
        )
        if sticker_labels or inline_faces
        else ""
    )
    api_user_content = [{"type": "text", "text": api_content}, *images] if images else api_content
    request_messages.append({"role": "user", "content": api_user_content})
    return await _generate(
        self,
        ctx,
        turn,
        user_message,
        request_messages,
        generation,
        reminder,
        decoration_policy,
        planning_policy,
        sticker_labels,
        inline_faces,
        review_example,
        casual_group,
        nicknames or single_author,
        now,
        prepared_turn_cls,
    )


async def _generate(
    self,
    ctx,
    turn,
    user_message,
    request_messages,
    generation,
    reminder,
    decoration_policy,
    planning_policy,
    sticker_labels,
    inline_faces,
    review_example,
    casual_group,
    identity,
    now,
    prepared_turn_cls,
):
    scope, user_id, name, effective = ctx.scope, ctx.user_id, ctx.name, ctx.effective
    images, image_tool, group_context = ctx.images, ctx.image_tool, ctx.group_context
    active_llm = self.llm
    reminders = ctx.reminder_context
    started = time.monotonic()
    try:
        result = await turn.run(
            request_messages,
            generation,
            role_reminder=reminder,
            decoration_policy=decoration_policy,
            planning_policy=planning_policy,
        )
    except (LLMUnavailable, TimeoutError):
        if turn.ddl_tool is not None and turn.ddl_tool.committed_writes > 0:
            result = TurnReply(format_ddl_receipt(turn.ddl_tool.history), "unverified", "none")
        else:
            raise
    observe("answer", time.monotonic() - started)
    answer = result.text
    ddl_used = bool(turn.ddl_tool is not None and turn.ddl_tool.calls > 0)
    image_review = {}
    if result.used or ddl_used:
        sticker_labels, inline_faces = (), False
    review_seconds = self.settings.refine_timeout_seconds if review_example or ctx.group_images else 2
    if (
        (not turn.integrated_group or turn.has_images)
        and not result.used
        and not ddl_used
        and not turn.duel
        and not (image_tool and image_tool.calls)
        and not turn.risk
        and not turn.social
        and not (turn.company and reminder)
        and not casual_group
        and self.db.get_state("features", "refine", self.settings.refine_enabled)
        and (review_example or needs_refinement(effective, answer, has_images=bool(images), searched=False))
        and remaining(review_seconds, 0.3) >= 0.25
    ):
        sticker_labels, inline_faces = (), False
        from packages.core.chat import refine_reply

        answer = await refine_reply(
            active_llm,
            request_messages,
            strip_reply_controls(answer),
            question=effective,
            group=scope.kind == "group",
            bundle=None,
            timeout=min(self.settings.refine_timeout_seconds, remaining(review_seconds, 0.2)),
            max_tokens=self.settings.llm_max_tokens,
            generation=generation,
            role_reminder=reminder,
            image_review=image_review if ctx.group_images else None,
        )
        if ctx.group_images:
            turn.review_mode = "vision"
            turn.draft_changed = answer != strip_reply_controls(result.text)
    decoration, answer = parse_answer(scope, user_id, answer, sticker_labels, inline_faces, effective)
    # Check the final prose after optional editing and before saving it.
    if (
        turn.map_turn
        and result.state not in {"grounded", "tool_grounded"}
        and repeats_aggregate_rating(answer, turn.context)
    ):
        corrected = await turn.answer_from_context(result, request_messages, generation, reminder)
        answer = corrected.text
    if turn.integrated_group and not turn.has_images and turn.decision.speculative:
        from packages.core.group_edit import complete_deliverable

        answer = await complete_deliverable(turn, request_messages, answer, generation)
    if turn.active_topics:
        from packages.core.group_agent import refresh_before_send

        answer = await refresh_before_send(turn, answer, generation)
    if not answer:
        if ddl_used and turn.ddl_tool.committed_writes > 0:
            answer = format_ddl_receipt(turn.ddl_tool.history)
        else:
            raise LLMUnavailable("模型未返回有效正文。")
    elif turn.ddl_tool is not None and turn.ddl_tool.should_guard_receipt:
        answer = ensure_ddl_receipt(answer, turn.ddl_tool.history)
    assistant_message, output = finalize(
        scope,
        user_id,
        name,
        ctx.message_id,
        user_message,
        answer,
        decoration,
        reminders=reminders,
        tool=turn.ddl_tool,
        identity=identity or turn.identity or turn.attribution,
        cs_context=turn.coverage.context or turn.active_topics,
        image_tool=image_tool,
        prepared=ctx.prepared,
        group_context=group_context,
        expired=ctx.missing_history and ctx.available_images and ctx.image_question,
    )
    if result.used or turn.duel or turn.risk or not turn.allowed:
        assistant_message["evidence_meta"] = {
            "v": 1,
            "state": result.state,
            "source": result.source,
            "network_permission": turn.allowed,
            "as_of": result.as_of,
            "topic": result.topic or "此前所问的外部事实",
            "freshness": "volatile"
            if (ctx.fresh or turn.duel or turn.risk or turn.coverage.context or turn.active_topics)
            else "historical",
        }
        if turn.refreshed:
            assistant_message["evidence_meta"].update(
                source="group_snapshot",
                state="tool_grounded",
                as_of=datetime.now(now.tzinfo).isoformat(timespec="seconds"),
            )
    metrics = group_metrics(turn) if turn.integrated_group or turn.private_research and turn.web_calls else {}
    if ddl_used:
        metrics["ddl_calls"] = turn.ddl_tool.calls
        metrics["ddl_writes"] = turn.ddl_tool.writes
    if ctx.auto_reply:
        metrics["auto_reply"] = True
    if turn.integrated_group and image_review:
        metrics["image_intent"] = image_review["intent"]
    return prepared_turn_cls(
        scope,
        user_id,
        output,
        user_message,
        assistant_message,
        tuple(images),
        turn.selected_inputs,
        tuple(ctx.names),
        metrics,
    )
