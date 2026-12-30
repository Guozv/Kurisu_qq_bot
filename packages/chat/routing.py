"""QQ chat classification shared by admission, timeout and plugin dispatch."""

from dataclasses import dataclass
import re

from packages.core.qq_commands import split_command

HELP_PATTERN = re.compile(r"^(?:#(?:help|帮助)|-help)(?:\s+(.*))?$", re.I | re.S)
MANAGEMENT_SUBCOMMANDS = frozenset(
    {"", "help", "status", "on", "off", "default", "private", "group", "model", "models"}
)
BUILTINS = frozenset({"status", "feature", "group", "reset", "memory"})
ALIASES = {"帮助": "help", "状态": "status", "清空记忆": "reset"}


def parse_help(text):
    match = HELP_PATTERN.fullmatch(text.strip())
    return (match.group(1) or "").strip() if match else None


def _oneshot(command, argument, has_media):
    if command != "gpt":
        return False, ""
    stripped = argument.strip()
    if not stripped:
        return bool(has_media), ""
    if stripped.split(None, 1)[0].lower() in MANAGEMENT_SUBCOMMANDS:
        return False, ""
    return True, stripped


def parse_gpt_oneshot(text, *, has_media=False):
    return _oneshot(*split_command(text), has_media)


@dataclass(frozen=True, repr=False)
class Selection:
    source: str
    command: str
    argument: str
    help_topic: str | None
    has_media: bool
    oneshot: bool
    prompt: str

    def api_turn(self, plugins):
        return (
            self.help_topic is None
            and self.command not in BUILTINS
            and (self.oneshot or not any(self.command in plugin.commands for plugin in plugins))
        )

    def uses_web(self, req, web_private):
        return req.kind == "private" and web_private and not self.oneshot


def select(req):
    has_media = bool(
        req.attachments or req.reply_message_id is not None or req.forward_ids or req.share_cards
    )
    # Cache only on the request. Never retain private prompts across turns.
    previous = getattr(req, "_selection", None)
    if isinstance(previous, Selection) and previous.source == req.text and previous.has_media == has_media:
        return previous
    command, argument = split_command(req.text.strip())
    oneshot, prompt = _oneshot(command, argument, has_media)
    result = Selection(
        req.text, ALIASES.get(command, command), argument, parse_help(req.text), has_media, oneshot, prompt
    )
    if hasattr(req, "_selection"):
        req._selection = result
    return result


def timeout_seconds(req, settings, research, *, complex_question):
    budget = research + 25 if research else 0
    if not (select(req).has_media or complex_question):
        return max(35.0, budget)
    # Downloads and speech recognition may run sequentially before generation.
    media = sum(ref.kind in {"image", "audio"} for ref in req.attachments)
    if req.reply_message_id is not None or req.forward_ids:
        media = max(settings.media_max_images, media)
    preparation = media * settings.media_timeout_seconds
    if any(ref.kind == "audio" for ref in req.attachments):
        preparation += settings.speech_timeout_seconds
    return max(60.0, preparation + max(20.0, budget))


@dataclass(frozen=True)
class TurnBudget:
    """One clock for the QQ queue and generation. Research may start after queueing."""

    started: float
    seconds: float | None
    direct_gpt: bool
    research: bool

    def queue(self, now):
        if self.direct_gpt:
            return self.generation(now)
        if self.research:
            return self.seconds * 2
        return self.seconds

    def generation(self, now):
        if self.seconds is None or self.research:
            return self.seconds
        return max(0.001, self.seconds - (now - self.started))
