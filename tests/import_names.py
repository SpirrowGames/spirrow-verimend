"""Shared AST import-name resolution for the patrol import guards (``test_patrol_f.py``, ``test_patrol_g.py``).

Only the resolution lives here; each test file keeps its own import policy."""

from __future__ import annotations

import ast


def imported_names(source: str, package: str, *, include_from_module: bool) -> set[str]:
    """Every name an ``import`` / ``from ... import`` in ``source`` brings in, fully qualified, nested
    imports included: ``import a.b`` gives ``a.b``; ``from a import b, c`` gives ``a.b`` and ``a.c`` (every
    alias). A relative import is resolved against ``package``. With ``include_from_module`` the ``from``
    module itself (``a``) is added too."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                keep = len(parts) - (node.level - 1)
                base = ".".join(parts[:keep]) if keep > 0 else ""
                module = ".".join(x for x in (base, node.module) if x)
            else:
                module = node.module or ""
            if include_from_module and module:
                names.add(module)
            names.update(f"{module}.{a.name}" if module else a.name for a in node.names)
    return names
