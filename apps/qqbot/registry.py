import importlib
import pkgutil
from dataclasses import dataclass

from packages.core.plugin_queries import PreviewField, PreviewSpec


@dataclass(frozen=True)
class BackgroundTaskSpec:
    name: str
    interval_seconds: float
    callback: object
    run_when_disabled: bool = False
    wait_event: object = None


@dataclass(frozen=True)
class PluginSpec:
    name: str
    description: str
    commands: dict[str, str]
    handler: object
    owner_only: bool = False
    private_only: bool = False
    config_keys: tuple[str, ...] = ()
    background_tasks: tuple[BackgroundTaskSpec, ...] = ()
    guide: str = ""
    manage_when_disabled: bool = False
    previews: tuple[PreviewSpec, ...] = ()
    agent_tools: tuple = ()
    group_direct: tuple[str, ...] = ()

    def __post_init__(self):
        # Keep third-party two-tuple declarations loadable during migration.
        if not self.previews or all(isinstance(v, PreviewSpec) for v in self.previews):
            return
        normalized = []
        for value in self.previews:
            if isinstance(value, PreviewSpec):
                normalized.append(value)
            elif isinstance(value, tuple) and len(value) == 2:
                kind, callback = value
                normalized.append(PreviewSpec(kind, kind, callback, (PreviewField("query", "查询内容"),)))
            else:
                raise ValueError("Invalid plugin preview")
        object.__setattr__(self, "previews", tuple(normalized))


def load_plugins():
    package = importlib.import_module("apps.qqbot.plugins")
    result = []
    seen = set()
    previews = set()
    tools = {"read_private_context", "discover_tools"}
    for module in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
        if module.name.startswith("_"):
            continue
        spec = getattr(importlib.import_module(package.__name__ + "." + module.name), "PLUGIN", None)
        if spec:
            if set(spec.group_direct) - spec.commands.keys() or (spec.private_only and spec.group_direct):
                raise ValueError("Invalid direct group command")
            for command in spec.commands:
                if command in seen:
                    raise ValueError("Duplicate plugin command")
                seen.add(command)
            for preview in spec.previews:
                if not isinstance(preview, PreviewSpec) or preview.kind in previews:
                    raise ValueError("Invalid or duplicate plugin preview")
                previews.add(preview.kind)
            for tool in spec.agent_tools:
                if tool.name in tools or tool.write or not tool.public:
                    raise ValueError("Plugin tools must be distinct, public read-only queries")
                tool.validator.check_schema(tool.schema)
                tools.add(tool.name)
            result.append(spec)
    return result
