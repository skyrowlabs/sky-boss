"""The comment budget counts only your lines, and its caps only go down.

The split between your lines and skeletor's is `.skeletor.json` plus the frozen
rules `scripts/seams.py` finds; these tests build both by hand in a scratch tree,
so a fresh scaffold (which has nothing of yours) is not the only case asked.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import check_comment_budget as budget  # noqa: E402
from scripts import seams  # noqa: E402

SIX = {"module": 6, "def": 0, "test": 0, "block": 0}
LONG_DOC = '"""' + "\n".join(f"line {n}" for n in range(25)) + '\n"""\n'


def _block(n: int, mark: str = "#") -> str:
    return "".join(f"{mark} note {k}\n" for k in range(n))


def _seam_file(inside: str) -> str:
    return (
        f"# {seams.INVITATION[0]} lines {seams.INVITATION[1]}.\n"
        + _block(14)
        + f"{seams.TERMINATOR} ──\n# frozen\n\n"
        + inside
        + f"\n{seams.CLOSER} ──\n# frozen too\n"
    )


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(budget, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(budget, "SCAFFOLD_MANIFEST", tmp_path / ".skeletor.json")
    monkeypatch.setattr(budget, "BASELINE", tmp_path / "scripts" / "comment_budget.json")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "paths.py").write_text(_seam_file(""), encoding="utf-8")
    (tmp_path / "scripts" / "output.py").write_text(LONG_DOC, encoding="utf-8")
    manifest = {"files": {"scripts/paths.py": "x", "scripts/output.py": "x"}}
    (tmp_path / ".skeletor.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_a_tree_with_nothing_of_yours_has_no_subject(tree: Path) -> None:
    assert budget.main([]) == budget.EXIT_NO_SUBJECT


def test_without_a_manifest_nothing_is_counted(tree: Path) -> None:
    (tree / ".skeletor.json").unlink()
    assert budget.main([]) == budget.EXIT_REFUSED


def test_your_files_and_your_seam_space_count_and_the_templates_prose_does_not(tree: Path) -> None:
    (tree / "app.py").write_text(LONG_DOC, encoding="utf-8")
    (tree / "web.ts").write_text("const a = 1;\n" + _block(15, "//"), encoding="utf-8")
    (tree / "scripts" / "paths.py").write_text(_seam_file(_block(13) + "X = 1\n"), encoding="utf-8")
    found = budget.scan(tree, budget.skeletors() or frozenset())
    assert budget.counts(found.findings) == {"module": 6, "def": 0, "test": 0, "block": 4}
    assert {f.path for f in found.findings} == {"app.py", "web.ts", "scripts/paths.py"}


def test_a_test_docstring_gets_three_lines_and_a_helper_twelve(tree: Path) -> None:
    (tree / "tests").mkdir()
    body = 'def test_x():\n    """a\n    b\n    c\n    """\n\n\ndef helper():\n    """a\n    b\n    c\n    """\n'
    (tree / "tests" / "test_mine.py").write_text(body, encoding="utf-8")
    assert budget.counts(budget.scan(tree, frozenset()).findings)["test"] == 1


def test_an_open_regions_frozen_block_is_skeletors(tree: Path) -> None:
    rule = f"{seams.OPEN_RULE[0]}fixtures {seams.OPEN_RULE[1]} ──\n"
    text = _block(20) + rule + _block(13) + "\nX = 1\n" + _block(13)
    lines = text.splitlines()
    found = budget.findings("tests/conftest.py", text, "python", budget.yours(lines, whole=False))
    assert [(f.kind, f.excess) for f in found] == [("block", 1)]


def test_record_writes_the_counts_once_and_the_gate_then_holds_them(tree: Path) -> None:
    (tree / "app.py").write_text(LONG_DOC, encoding="utf-8")
    assert budget.main([]) == 1
    assert budget.main(["--record"]) == 0
    assert budget.load_caps() == (SIX, budget.CLASSIFICATION)
    assert budget.main([]) == 0
    assert budget.main(["--record"]) == budget.EXIT_REFUSED


def test_reclaim_lowers_a_cap_and_never_raises_one(tree: Path) -> None:
    (tree / "app.py").write_text(LONG_DOC, encoding="utf-8")
    budget.write_caps({"module": 9, "def": 0, "test": 0, "block": 0})
    assert budget.main(["--reclaim"]) == 0
    assert budget.load_caps() == (SIX, budget.CLASSIFICATION)
    (tree / "web.ts").write_text("const a = 1;\n" + _block(15, "//"), encoding="utf-8")
    assert budget.main(["--reclaim"]) == 1
    assert budget.load_caps() == (SIX, budget.CLASSIFICATION)


def test_an_unreadable_baseline_is_refused_not_passed(tree: Path) -> None:
    (tree / "app.py").write_text("X = 1\n", encoding="utf-8")
    (tree / "scripts" / "comment_budget.json").write_text("{", encoding="utf-8")
    assert budget.main([]) == budget.EXIT_REFUSED


def test_another_language_is_reported_and_never_passes(tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tree / "Program.cs").write_text("class P {}\n", encoding="utf-8")
    assert budget.main([]) == budget.EXIT_NO_SUBJECT
    assert "not counted: 2 file(s)" in capsys.readouterr().err


def test_a_python_script_with_no_suffix_is_read_as_python(tree: Path) -> None:
    (tree / "tool").write_text("#!/usr/bin/env python3\n" + LONG_DOC, encoding="utf-8")
    assert budget.counts(budget.scan(tree, budget.skeletors() or frozenset()).findings)["module"] == 6


def test_a_script_header_is_module_and_a_jsdoc_above_a_declaration_is_def(tree: Path) -> None:
    jsdoc = "/**\n" + _block(14, " *") + " */\n"
    text = _block(22, "//") + "\nconst a = 1;\n" + jsdoc + "export function f() {}\n"
    (tree / "web.ts").write_text(text, encoding="utf-8")
    found = budget.scan(tree, budget.skeletors() or frozenset())
    assert budget.counts(found.findings) == {"module": 2, "def": 4, "test": 0, "block": 0}
    old = budget.scan(tree, budget.skeletors() or frozenset(), classification=1)
    assert budget.counts(old.findings) == {"module": 0, "def": 0, "test": 0, "block": 14}


def test_an_old_baseline_is_judged_by_its_rules_until_reclassified(tree: Path) -> None:
    (tree / "web.ts").write_text(_block(22, "//") + "\nconst a = 1;\n", encoding="utf-8")
    budget.write_caps({"module": 0, "def": 0, "test": 0, "block": 10}, classification=1)
    assert budget.main([]) == 0
    assert budget.main(["--reclassify"]) == 0
    assert budget.load_caps() == ({"module": 2, "def": 0, "test": 0, "block": 0}, budget.CLASSIFICATION)
    assert budget.main([]) == 0


def test_reclassify_is_refused_while_the_old_rules_are_over(tree: Path) -> None:
    (tree / "web.ts").write_text(_block(22, "//") + "\nconst a = 1;\n", encoding="utf-8")
    budget.write_caps({"module": 0, "def": 0, "test": 0, "block": 9}, classification=1)
    assert budget.main(["--reclassify"]) == 1
    assert budget.load_caps() == ({"module": 0, "def": 0, "test": 0, "block": 9}, 1)
