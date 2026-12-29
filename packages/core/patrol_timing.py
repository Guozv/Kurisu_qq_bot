"""Keep user-provided Gmail filters out of schedule and tool selection."""

import re

# A comma inside a quoted subject must not start a separate source.
MAIL_QUERY = re.compile(
    r'(?:Gmail|邮箱|邮件)\s*[:：]\s*((?:[^，。；;\n"“「‘]|"[^"\n]*(?:"|$)|“[^”\n]*(?:”|$)|「[^」\n]*(?:」|$)|‘[^’\n]*(?:’|$))+)',
    re.I,
)
MAIL_SUBJECT = re.compile(r"(?:主题包含|主题为|有关|关于)[「“‘\"]([^”’」\"\n]{1,120})[」”’\"]")
MAIL_OPERATOR = re.compile(
    r"(?<![a-z])(?:from|to|cc|bcc|subject|filename|has|in|is|label|after|before|newer|older|newer_than|older_than)"
    r"[:：]\s*(?:\"[^\"\n]*\"|[^\s，。；;]+)",
    re.I,
)


def mask_mail(text):
    """Mask values with spaces so caller offsets still refer to the original request."""
    if not re.search(r"Gmail|邮箱|邮件", text, re.I):
        return text
    for pattern in (MAIL_QUERY, MAIL_SUBJECT, MAIL_OPERATOR):
        for match in pattern.finditer(text):
            start, end = match.span(1 if pattern.groups else 0)
            text = text[:start] + " " * (end - start) + text[end:]
    return text
