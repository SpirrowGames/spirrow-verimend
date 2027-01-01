"""Shared fixtures."""

import subprocess
from collections.abc import Callable
from pathlib import Path
from textwrap import dedent

import pytest


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


def _write_repo(root: Path, files: dict[str, str]) -> str:
    """Write ``files`` (dedented) under ``root``, commit them, return the commit SHA."""
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text).lstrip("\n"), encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fixture")
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def write_repo() -> Callable[[Path, dict[str, str]], str]:
    """Write ``{path: source}`` under a root, commit it, return the commit SHA."""
    return _write_repo
