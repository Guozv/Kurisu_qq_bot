"""Shared error types without importing any provider or HTTP client."""


class LLMUnavailable(RuntimeError):
    pass
