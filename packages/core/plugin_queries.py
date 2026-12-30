"""Read-only plugin queries. Only data describing form fields crosses the HTTP boundary."""

import re
from dataclasses import asdict, dataclass

from packages.core.profile_memory import ProfileError, number, state

# Existing ui.query wire vocabulary. Plugin-specific subsets are checked again
# when a queued job is executed against the currently installed registry.
PREVIEW_FIELDS = {"group", "query", "budget", "language", "players", "genre", "year", "limit"}


@dataclass(frozen=True)
class PreviewField:
    name: str
    label: str
    type: str = "text"
    required: bool = False
    default: str | int = ""
    options: tuple[tuple[str, str], ...] = ()
    aliases: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None

    def __post_init__(self):
        if (self.name not in PREVIEW_FIELDS or not self.label
                or self.type not in {"text", "integer", "group", "select", "year"}
                or (self.type == "group") != (self.name == "group")
                or (self.type == "integer") != (self.name in {"budget", "limit"})
                or (self.type == "select") != bool(self.options)):
            raise ValueError("Invalid preview field")

    def parse(self, value):
        if self.type == "group":
            return number(value)
        if self.type == "integer":
            if (type(value) is not int or self.minimum is not None and value < self.minimum
                    or self.maximum is not None and value > self.maximum):
                raise ProfileError(f"{self.label}无效。")
            return value
        if (not isinstance(value, str) or "\x00" in value or len(value) > (self.maximum or 2000)
                or self.required and not value.strip()
                or self.options and value not in dict(self.options) and value.casefold() not in self.aliases):
            raise ProfileError(f"请检查{self.label}。")
        return value.strip()


@dataclass(frozen=True)
class PreviewSpec:
    kind: str
    label: str
    callback: object
    fields: tuple[PreviewField, ...] = ()
    guard: object = None
    requires: tuple[str, ...] = ()

    def __post_init__(self):
        if (not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.kind) or not self.label
                or not callable(self.callback) or self.guard is not None and not callable(self.guard)
                or len({f.name for f in self.fields}) != len(self.fields)):
            raise ValueError("Invalid plugin preview")

    def __iter__(self):
        # Keep the original (kind, callback) discovery interface for callers.
        yield self.kind
        yield self.callback

    def enabled(self, conn, settings, plugin):
        return all(state(conn, "features", name, getattr(settings, name + "_enabled", True)) is True
                   for name in (plugin.name, *self.requires))

    def manifest(self):
        return {"kind": self.kind, "label": self.label, "fields": [asdict(f) for f in self.fields]}

    def parse(self, params):
        # A caller can supply its current group even for global reads. The
        # workspace checks access but only forwards declared inputs.
        if params.keys() - {"kind", "group", *(f.name for f in self.fields)}:
            raise ProfileError("该查询不支持这些参数。")
        values = {"kind": self.kind}
        for field in self.fields:
            if field.required and field.name not in params:
                raise ProfileError(f"请填写{field.label}。")
            values[field.name] = field.parse(params.get(field.name, field.default))
        return values
