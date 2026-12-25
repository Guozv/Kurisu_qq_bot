import importlib
import pkgutil
from dataclasses import dataclass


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


def load_plugins():
    package = importlib.import_module("apps.qqbot.plugins")
    result = []
    seen = set()
    for module in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
        if module.name.startswith("_"):
            continue
        spec = getattr(importlib.import_module(package.__name__ + "." + module.name), "PLUGIN", None)
        if spec:
            for command in spec.commands:
                if command in seen:
                    raise ValueError("Duplicate plugin command")
                seen.add(command)
            result.append(spec)
    return result
