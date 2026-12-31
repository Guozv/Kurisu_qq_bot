"""Per-group routing of validated Tibo events, without interpreting post text."""

LABELS = {"all": "全部公告", "reset": "重置相关", "product": "GPT / Codex 动态"}
NAMESPACE = "tibo_section"


def event_section(event):
    # Older assessments contain only the editor's structured event type.
    if event.get("section") in ("reset", "product"):
        return event["section"]
    return (
        "reset"
        if event.get("event_type", event.get("kind")) in ("usage_reset", "banked_reset")
        else "product"
    )


def selected(decision, section):
    if not decision.get("notify") or section not in LABELS:
        return None
    if section == "all":
        return decision
    if decision.get("version") != 2:
        return decision if event_section(decision) == section else None
    events = [e for e in decision["events"] if event_section(e) == section]
    return dict(decision, events=events) if events else None
