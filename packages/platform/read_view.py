"""Protect read-only projections, including calls through worker threads."""

from contextvars import ContextVar

# Scoped to a single request, never to the whole process or the worker's DB.
read_view = ContextVar("kurisu_read_view", default=False)


class ProjectionPending(RuntimeError):
    """An owner worker has not finished provisioning the read model yet."""
