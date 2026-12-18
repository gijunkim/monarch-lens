from __future__ import annotations

import ast
from pathlib import Path

RUNTIME_ROOT = Path(__file__).parents[2] / "src" / "monarch_lens"


def _runtime_modules() -> list[Path]:
    return sorted(RUNTIME_ROOT.rglob("*.py"))


def test_runtime_never_imports_pickle_or_vendored_server() -> None:
    forbidden_roots = {"pickle", "vendor", "monarch_mcp_server"}

    for path in _runtime_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported_roots: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.partition(".")[0])

        assert imported_roots.isdisjoint(forbidden_roots), (
            f"{path} imports a forbidden persistence or vendored runtime module"
        )


def test_runtime_contains_no_known_plaintext_session_path() -> None:
    forbidden_fragments = {
        ".monarch-mcp-server",
        "mm_session.pickle",
        "monarch_session.json",
    }

    for path in _runtime_modules():
        source = path.read_text(encoding="utf-8")
        assert forbidden_fragments.isdisjoint(
            fragment for fragment in forbidden_fragments if fragment in source
        ), f"{path} contains a known plaintext session path"
