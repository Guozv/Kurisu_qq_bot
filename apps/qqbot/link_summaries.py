"""Route public group links with redirect checks, duplicate suppression and receipt tracking."""

import asyncio

from packages.core.link_reader import LinkReadUnavailable
from packages.core.model_center.runtime import bind
from packages.core.url_auto_summary import (
    BlockedDomainError,
    canonical_dedupe_key,
    check_page_quality,
    domain_blocked,
    extract_auto_url_source,
    format_url_summary,
    is_video_url,
)


def permitted(app, req, *, url=None, urls=(), from_share_card=False) -> bool:
    if req.bot_id != app.settings.bot_qq or req.user_id == req.bot_id:
        return False
    if req.kind != "group" or req.addressed or req.target_id not in app.groups:
        return False
    if app.blacklist.blocked(req.target_id, req.user_id):
        return False
    if app.chat.profiles.is_bot(req.target_id, req.user_id):
        return False
    if not app.db.get_state("features", "linkreader", app.settings.linkreader_enabled):
        return False
    if not app.db.get_state(
        "features", "url_auto_summary", getattr(app.settings, "url_auto_summary_enabled", True)
    ):
        return False
    cfg = app.url_auto_summary.config(req.target_id)
    if not cfg["enabled"]:
        return False
    if from_share_card and not cfg["include_share_cards"]:
        return False
    candidates = (url, *urls)
    for target in candidates:
        if target and domain_blocked(target, cfg["blocked_domains"]):
            return False
    return True


def eligible(app, req) -> bool:
    if not app._url_auto_permitted(req):
        return False
    if not getattr(bind(app.llm, "link.summary", gid=req.target_id), "configured", False):
        return False
    cfg = app.url_auto_summary.config(req.target_id)
    return extract_auto_url_source(req, include_share_cards=cfg["include_share_cards"]) is not None


async def _read(app, gid, url):
    """Check each redirect at fetch time and the full chain against current policy."""
    seen_urls: list[str] = [url]

    def _record_url(target_url: str | None) -> None:
        if target_url and target_url not in seen_urls:
            seen_urls.append(target_url)

    def _check_hop(target_url: str) -> None:
        _record_url(target_url)
        latest_cfg = app.url_auto_summary.config(gid)
        if domain_blocked(target_url, latest_cfg["blocked_domains"]):
            raise BlockedDomainError("domain_blocked")

    try:
        page = await app.link_reader.read(url, url_policy=_check_hop)
    except BlockedDomainError:
        app.url_auto_summary.record_stat(gid, "skipped_blocked_domain")
        return None
    except LinkReadUnavailable:
        app.url_auto_summary.record_stat(gid, "skipped_unreadable")
        return None
    _record_url(page.url)
    latest_cfg = app.url_auto_summary.config(gid)
    if any(domain_blocked(u, latest_cfg["blocked_domains"]) for u in seen_urls):
        app.url_auto_summary.record_stat(gid, "skipped_blocked_domain")
        return None
    return page, seen_urls


async def handle(app, req, scope, *, send, summarize, deliver):
    gid = int(req.target_id)
    cfg = app.url_auto_summary.config(gid)
    found = extract_auto_url_source(req, include_share_cards=cfg["include_share_cards"])
    if not found:
        return None
    url, from_share_card = found
    if domain_blocked(url, cfg["blocked_domains"]):
        app.url_auto_summary.record_stat(gid, "skipped_blocked_domain")
        return None
    lock = app.url_summary_locks.setdefault(gid, asyncio.Lock())
    if lock.locked() or app.url_summary_semaphore.locked():
        app.url_auto_summary.record_stat(gid, "skipped_busy")
        return None
    async with app.url_summary_semaphore, lock:
        if not app._url_auto_permitted(req, url=url, from_share_card=from_share_card):
            app.url_auto_summary.record_stat(gid, "skipped_revoked")
            return None
        if send and app.chat.deliveries.seen(scope, req):
            return None
        dedupe_key = canonical_dedupe_key(url)
        if app.url_auto_summary.is_duplicate(gid, dedupe_key):
            app.url_auto_summary.record_stat(gid, "skipped_duplicate")
            return None
        if app.url_auto_summary.in_cooldown(gid):
            app.url_auto_summary.record_stat(gid, "skipped_cooldown")
            return None

        fetched = await _read(app, gid, url)
        if fetched is None:
            return None
        page, seen_urls = fetched

        def allowed():
            return app._url_auto_permitted(req, urls=seen_urls, from_share_card=from_share_card)

        if not allowed():
            app.url_auto_summary.record_stat(gid, "skipped_revoked")
            return None
        final_dedupe = canonical_dedupe_key(page.url)
        if app.url_auto_summary.is_duplicate(gid, final_dedupe):
            app.url_auto_summary.record_stat(gid, "skipped_duplicate")
            return None
        app.url_auto_summary.record_stat(gid, "parsed")
        if not check_page_quality(page):
            app.url_auto_summary.record_stat(gid, "skipped_low_quality")
            return None
        app.url_auto_summary.record_stat(gid, "llm_calls")
        known_ids = (gid, app.settings.bot_qq, app.settings.owner_qq, req.user_id)
        item = await summarize(
            app.llm,
            app.settings,
            page,
            known_ids=known_ids,
            hybrid=app.hybrid,
            gid=gid,
            allowed=allowed,
        )
        if item is None:
            app.url_auto_summary.record_stat(gid, "skipped_llm_error")
            return None
        if not allowed():
            app.url_auto_summary.record_stat(gid, "skipped_revoked")
            return None
        video = is_video_url(url) or is_video_url(page.url)
        answer = format_url_summary(item, url=page.url, include_url=False, is_video=video)
        extra_keys = (final_dedupe,) if final_dedupe != dedupe_key else ()
        if not send:
            app.url_auto_summary.mark_delivered(gid, dedupe_key, extra_keys=extra_keys, uncertain=False)
            return answer
        report = await deliver(
            app.chat.deliveries,
            scope,
            req,
            answer,
            send,
            allowed,
            quote_reply=True,
        )
        if report is None:
            return None
        if report.state == "sent" or report.parts_sent > 0:
            app.url_auto_summary.mark_delivered(gid, dedupe_key, extra_keys=extra_keys, uncertain=False)
            if report.receipts:
                app.group_context_archive.offer_bot_reply(scope, report.receipts[0], answer)
        elif report.state == "uncertain":
            # Keep cooldown and 10-minute dedupe on uncertain delivery so we never replay blindly.
            app.url_auto_summary.mark_delivered(gid, dedupe_key, extra_keys=extra_keys, uncertain=True)
        elif report.error == "AccessRevoked":
            app.url_auto_summary.record_stat(gid, "skipped_revoked")
        else:
            app.url_auto_summary.record_stat(gid, "send_failed")
        return report
