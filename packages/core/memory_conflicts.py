"""Resolve event identities without conflating multiple sessions or competing publishers."""

from __future__ import annotations

import json

from . import group_memory_policy as policy, memory_events as events


def select(rows, *, topic, key, correction, at, window, event, match_subject):
    candidates = []
    for row in rows:
        if not policy.same_event(
            row, topic=topic, key=key, recent=abs(row["end_at"] - at) <= window, correction=correction
        ):
            continue
        if not match_subject(row) or not events.compatible(row, event, correction):
            continue
        if not event:
            return row, False
        candidates.append(row)
    if len(candidates) < 2:
        return (candidates[0] if candidates else None), False
    for k in ("session", "date"):
        if not event.get(k):
            continue
        same = [r for r in candidates if events.load(r).get(k) == event[k]]
        if len(same) == 1:
            return same[0], False
        if same:
            candidates = same
    return None, True


def fields(row, values, event, *, preserve=False):
    """Carry over unaffected participants on a reschedule. Old evidence never confirms new values."""
    if not event:
        return
    if preserve:
        for column in ("speaker_names_json", "direct_participants_json", "subjects_json"):
            if not json.loads(values[column]):
                values[column] = row[column]
    events.write(values, event, previous=row, replace=True)
