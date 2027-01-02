"""Keep model selection attached to the material, separately from live consent.

One batch has one task, source/rule and snapshot. Model-center changes never
rewrite jobs or grant access. Legacy manual selections and probes stay fixed.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .model_center import runtime
from .model_center.pins import pinned
from .model_center.routing import ModelPolicy


@dataclass(frozen=True)
class Selection:
    task: str
    scope: str
    revision: int
    policy: ModelPolicy | None = None

    def provider(self, original):
        # A stopped source, manual approval or a local rule has no inference.
        if original in ("qwen", "gpt") and self.policy:
            return self.policy.provider
        return original

    def version(self, original):
        return self.policy.model if self.policy else original

    def identity(self, original):
        # Retain the exact old cache identity for material predating the center.
        if not self.revision:
            return original
        return (original, self.task, self.scope, self.revision,
                self.policy.provider if self.policy else "", self.version(""))

    def client(self, original):
        return runtime.bind(original, self.task, scope=self.scope)


_active = ContextVar("relay_model_selection", default=None)


def current():
    return _active.get()


@contextmanager
def select(task, scope, revision):
    with pinned(revision):
        policy = runtime.override(task, scope=scope) if revision else None
        selection = Selection(task, scope, revision, policy)
        token = _active.set(selection)
        try:
            yield selection
        finally:
            _active.reset(token)


def batch(stage, job):
    rule = job.get("rule_id", "")
    manual = rule.startswith("manual:")
    scope = "rule:" + rule if stage == "outbound" and not manual else "source:" + str(job["gid"])
    return select("relay." + stage, scope, 0 if manual else job.get("model_revision", 0))


def source(stage, item):
    return select("relay." + stage, "source:" + str(item["gid"]), item.get("model_revision", 0))


def sample(meter, reason, usage):
    if reason:
        meter["outcome"] = "error"
    if usage:
        meter.update(input_tokens=usage[0], output_tokens=usage[1])
