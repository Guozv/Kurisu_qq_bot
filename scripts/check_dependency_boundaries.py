#!/usr/bin/env python3
"""Keep packages independent of QQ and admin entry points as old imports are removed."""

import argparse
import ast
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path("scripts/dependency_baseline.txt")
FORBIDDEN = ("apps.qqbot", "services.admin_web")


def imports(tree: ast.AST) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            # The two names are reserved even when spelled with leading dots.
            # ast stores those dots separately in node.level.
            for alias in node.names:
                yield alias.lineno, f"{node.module}.{alias.name}" if node.module else alias.name
        elif isinstance(node, ast.Call) and node.args:
            name = node.args[0]
            if not isinstance(name, ast.Constant) or not isinstance(name.value, str):
                continue
            if ast.unparse(node.func) in {"__import__", "import_module", "importlib.import_module"}:
                yield node.lineno, name.value.lstrip(".")


def scan(root: Path) -> dict[str, list[int]]:
    packages = root / "packages"
    if not packages.is_dir():
        raise FileNotFoundError(packages)
    found: dict[str, list[int]] = {}
    for path in packages.rglob("*"):
        if path.suffix not in {".py", ".pyi"} or not path.is_file():
            continue
        tree = ast.parse(path.read_bytes(), filename=str(path))
        for line, target in imports(tree):
            if any(target == name or target.startswith(name + ".") for name in FORBIDDEN):
                key = f"{path.relative_to(root).as_posix()} -> {target}"
                found.setdefault(key, []).append(line)
    return found


def check(root: Path, *, prune: bool = False) -> int:
    baseline = root / BASELINE
    expected = Counter(baseline.read_text(encoding="utf-8").splitlines())
    found = scan(root)
    actual = Counter({key: len(lines) for key, lines in found.items()})
    added = actual - expected
    stale = expected - actual
    for key in sorted(added):
        lines = ", ".join(map(str, sorted(found[key])))
        print(f"New dependency (+{added[key]}): {key} (lines {lines})")
    if added:
        return 1
    if stale:
        if not prune:
            for key in sorted(stale):
                print(f"Removed dependency (-{stale[key]}): {key}")
            print("Run python scripts/check_dependency_boundaries.py --prune")
            return 1
        baseline.write_text("".join(f"{key}\n" for key in sorted(actual.elements())), encoding="utf-8")
    print(f"Dependency boundaries OK ({actual.total()} existing imports)")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prune", action="store_true", help="remove obsolete allowances only")
    raise SystemExit(check(ROOT, prune=parser.parse_args().prune))
