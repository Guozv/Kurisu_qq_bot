"""Technical request metadata shared by chat backends and tools."""


def model_scope(scope):
    """Never pass a private account number as a group override key."""
    if scope.kind == "group":
        return {"gid": scope.target_id}
    return {"scope": "private"}


def chat_task(messages, automatic=False, *, text_task=None):
    """Select by request format, including images added by tools on later rounds."""
    for message in messages:
        parts = message.get("content")
        if message.get("role") != "user" or not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict) and part.get("type") == "image_url":
                image = part.get("image_url")
                if isinstance(image, dict) and image.get("url"):
                    return "chat.vision"
    return text_task or ("chat.automatic" if automatic else "chat.direct")
