"""Read a QQ command token without consuming ordinary chat text."""


def split_command(text):
    words = text.split(maxsplit=1)
    if not words or not words[0].startswith("#"):
        return "", ""
    return words[0][1:], words[1] if len(words) == 2 else ""


_RETIRED_SEARCH = {prefix + name for prefix in ("#", "/") for name in ("search", "搜", "websearch", "web")}


def retired_search_command(text):
    words = text.split(maxsplit=1)
    return bool(words and words[0].casefold() in _RETIRED_SEARCH)
