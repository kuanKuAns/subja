"""Architecture guard: src/subja/core must stay a pure-function kernel."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import pytest

CORE_DIR = Path(__file__).resolve().parents[1] / "src" / "subja" / "core"
CORE_FILES = sorted(CORE_DIR.glob("*.py"))
SUBJA_DIR = CORE_DIR.parent
WEB_IMPORT_FILES = [
    *CORE_FILES, *sorted((SUBJA_DIR / "adapters").glob("*.py")),
    SUBJA_DIR / "pipeline.py", SUBJA_DIR / "cli.py",
]

FORBIDDEN_MODULES = {
    "httpx",
    "subprocess",
    "filelock",
    "platformdirs",
    "os",
    "shutil",
    "socket",
    "tempfile",
    "pathlib",
    "urllib",
    "http",
    "requests",
    "fcntl",
    "pysubs2",
}
FORBIDDEN_SHELL_MODULES = {
    "subja.cache",
    "subja.cli",
    "subja.config",
    "subja.pipeline",
    "subja.adapters",
}
FORBIDDEN_ATTRIBUTES = {"environ", "getenv", "read_text", "write_text", "read_bytes", "write_bytes"}


def _imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            found.add(module)
            found.update(f"{module}.{alias.name}" for alias in node.names)
    return found


def test_core_files_are_present() -> None:
    names = {p.name for p in CORE_FILES}
    assert {
        "timeline.py",
        "segment.py",
        "glossary.py",
        "translator.py",
        "typeset.py",
        "render.py",
    } <= names


@pytest.mark.parametrize("path", CORE_FILES, ids=lambda p: p.name)
def test_core_module_is_pure(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for name in _imports(tree):
        root = name.split(".")[0]
        assert root not in FORBIDDEN_MODULES, f"{path.name} imports {name}"
        assert not any(
            name == shell or name.startswith(shell + ".") for shell in FORBIDDEN_SHELL_MODULES
        ), f"{path.name} imports shell module {name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in FORBIDDEN_ATTRIBUTES, f"{path.name} uses .{node.attr}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "print", "input", "exec", "eval"}, (
                f"{path.name} calls {node.func.id}()"
            )


@pytest.mark.parametrize("path", WEB_IMPORT_FILES, ids=lambda p: str(p.relative_to(SUBJA_DIR)))
def test_web_imports_stay_lazy(path: Path) -> None:
    pending = [ast.parse(path.read_text(encoding="utf-8"))]
    forbidden = {"fastapi", "starlette", "uvicorn"}
    if path == SUBJA_DIR / "cli.py":
        forbidden.update({"subja.web", "web", ".web"})
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name in _imports(node):
                assert not any(name == mod or name.startswith(mod + ".") for mod in forbidden)
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend(ast.iter_child_nodes(node))


def test_web_is_an_optional_extra() -> None:
    package = tomllib.loads((SUBJA_DIR.parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    project = package["project"]
    assert sorted(project["dependencies"]) == ["filelock", "httpx", "platformdirs", "rich"]
    assert project["optional-dependencies"]["web"] == ["fastapi>=0.115,<1.0", "uvicorn>=0.32,<1.0"]
    assert package["build-system"]["build-backend"] == "hatchling.build"
    assert package["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == ["src/subja"]
