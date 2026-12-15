"""Each exemption in a declared config section has a hold, and each such hold has its exemption."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.exemption_holds import disagreements, entries

pytestmark = pytest.mark.unit

MYPY = ("pyproject.toml", "tool.mypy.overrides", "module")
RUFF = ("pyproject.toml", "tool.ruff.lint.per-file-ignores", "")


def _tree(tmp_path: Path, toml: str, holds: str) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pyproject.toml").write_text(toml, encoding="utf-8")
    (tmp_path / "scripts" / "holds_allowlist.yaml").write_text(holds, encoding="utf-8")
    return tmp_path


def test_this_trees_exemptions_and_holds_agree() -> None:
    assert not disagreements(), "\n".join(disagreements())


def test_both_section_shapes_are_read(tmp_path: Path) -> None:
    toml = '[[tool.mypy.overrides]]\nmodule = ["a.b", "c"]\n[tool.ruff.lint.per-file-ignores]\n"t/*.py" = ["E1"]\n'
    root = _tree(tmp_path, toml, "")
    assert entries(root, *MYPY) == {"a.b", "c"} and entries(root, *RUFF) == {"t/*.py"}


def test_an_unheld_exemption_and_an_outlived_hold_both_fail(tmp_path: Path) -> None:
    holds = 'pyproject.toml:tool.mypy.overrides:a.b: "legacy"\npyproject.toml:tool.mypy.overrides:gone: "old"\n'
    root = _tree(tmp_path, '[[tool.mypy.overrides]]\nmodule = ["a.b", "c"]\n', holds)
    assert disagreements(root, (MYPY,)) == [
        "pyproject.toml:tool.mypy.overrides:c: an exemption with no hold",
        "pyproject.toml:tool.mypy.overrides:gone: a hold whose exemption is gone",
    ]


def test_a_declared_file_that_cannot_be_read_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path, "not = [toml", "")
    assert disagreements(root, (MYPY,)) == ["pyproject.toml: declared in EXEMPTION_SECTIONS, but missing or unreadable"]
