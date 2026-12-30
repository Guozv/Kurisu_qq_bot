"""Bind the owner request independently of optional personal tool providers."""

from contextvars import ContextVar

CURRENT = ContextVar("personal_request", default=None)
