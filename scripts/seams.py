#!/usr/bin/env python3
"""Where an append seam's space is, and which comment lines around it are the template's.

A seam is a file that invites an append in so many words, and bounds a space for
it between two frozen rules. `tests/test_narrative_covers_lifecycle_folders.py`
asks the questions; this module is the one home for **finding** the answers,
because two callers need them and they must agree: the test that reads a tree,
and the scaffolder that records what the template wrote.

## Why a record exists at all

The invitation says *"appends, and any prose you write about them"* go between
the rules. For a release only the appends half was checked — `_appends()` parses
the AST, and a comment is not in the AST — so an adopter's paragraph planted
directly above the opening rule passed a 732-test suite (proto.pilot), and a
whole comment block moved from inside the region into the template's prose
passed 227 (stash.flow, the third time that finding was filed). Prose sitting
hard against the template's last line is exactly what cost proto.pilot a
conflict per release for three releases, while its appends were fine throughout.

The tree cannot tell its own comment from the template's by looking: both are
`#` lines. What separates them is who wrote them, and only the scaffolder knows
that. So at scaffold time it records a digest of every comment line outside the
space, per seam file, in `scripts/seam_prose.json` — and the test asks whether
the tree still carries exactly those, in that order, and names each one it does
not recognise.

That record is a second home for a fact, which this template normally refuses.
It earns the place the way `.skeletor.json`'s hashes do: it is checked against
its source on every run, so it cannot drift unnoticed, and it is written by the
scaffolder and by an upgrade's head render, never by hand.

## Open regions

A file whose adopter space runs to end of file (`OPEN_RULE`, no closing rule)
gets the same record over every non-blank line above its rule, code included,
because there the template's side is all of it (mind.head moved an entry up).

## What it does not see, on purpose

- **A template comment you deleted.** Removing template prose is a divergence,
  but it does not put your text at the template's insertion point, which is the
  hazard. Only lines the record does not recognise are reported.
- **Prose that is not a comment.** A docstring or a string literal is code, and
  the append check owns code.
- **Your comment on a code line** (`FOO = 1  # mine`). Full-line comments only.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

# Bootstrap only: put the package on sys.path so `scripts.paths` — which
# owns every path below — can be imported. See scripts/paths.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.output import detail, fail, ok  # noqa: E402
from scripts.paths import PROJECT_ROOT, SCRIPTS_DIR  # noqa: E402

RECORD = SCRIPTS_DIR / "seam_prose.json"

#: The two rules that bound an adopter's space, and the invitation that makes a
#: file a seam. **Assembled from parts, never spelled**: a detector that contains
#: its own needle is its own first finding, and this module is read by the same
#: discovery it implements.
TERMINATOR = "# ── " + " ".join(("Nothing below", "this line is", "skeletor's"))
CLOSER = "# ── " + " ".join(("Skeletor's again", "below this line"))
INVITATION = (" ".join(("**Add", "your own")), " ".join(("as an", "append")))
#: The rule that opens a region running to end of file (the doc-refs allowlist,
#: `tests/conftest.py`): its start and its end, assembled for the same reason.
OPEN_RULE = ("# ── " + "Your ", " ".join(("go below", "this line")))

#: Directories a walk must not enter. The scaffolder and the comment budget walk;
#: the seam test enumerates through git instead.
_SKIP = {"__pycache__", "node_modules", "tmp"}


def invites(text: str) -> bool:
    """Whether this source invites an append, in those words."""
    return all(mark in text for mark in INVITATION)


def bounds(lines: list[str]) -> dict[str, list[int]]:
    """1-based line numbers of each rule. Callers assert there is exactly one of each."""
    return {
        name: [number for number, line in enumerate(lines, start=1) if line.startswith(rule)]
        for name, rule in (("opening", TERMINATOR), ("closing", CLOSER))
    }


def _digest(line: str) -> str:
    return hashlib.sha256(line.rstrip().encode("utf-8")).hexdigest()[:12]


def outside_comments(lines: list[str]) -> list[tuple[int, str]]:
    """Every full-line comment outside the space, as (1-based line, digest).

    Both rule lines are outside by this definition, and the frozen block under
    each is too — they are the template's, so they are in the record like any
    other of its lines.
    """
    start, closing = space(lines)
    return [
        (number, _digest(line))
        for number, line in enumerate(lines, start=1)
        if line.lstrip().startswith("#") and not start < number < closing
    ]


def space(lines: list[str]) -> tuple[int, int]:
    """`(start, closing)`: the adopter's lines are strictly between the two, 1-based.

    The frozen block under the opening rule is the template's, so the space starts
    where that comment run ends.
    """
    found = bounds(lines)
    if len(found["opening"]) != 1 or len(found["closing"]) != 1:
        raise ValueError("a seam needs exactly one opening and one closing rule")
    start = found["opening"][0]
    while start < len(lines) and lines[start].startswith("#"):
        start += 1
    return start, found["closing"][0]


def unrecognised(recorded: list[str], lines: list[str]) -> list[int]:
    """Line numbers of comments outside the space that the record does not account for."""
    return _unaccounted(recorded, outside_comments(lines))


def open_rule(lines: list[str]) -> int | None:
    """1-based line of a file's one open rule; None without exactly one."""
    found = [n for n, line in enumerate(lines, start=1) if line.startswith(OPEN_RULE[0]) and OPEN_RULE[1] in line]
    return found[0] if len(found) == 1 else None


def open_space(lines: list[str]) -> int | None:
    """1-based line after which an open region's space starts: past its rule and the frozen block under it."""
    start = open_rule(lines)
    if start is None:
        return None
    while start < len(lines) and lines[start].startswith("#"):
        start += 1
    return start


def above_open(lines: list[str]) -> list[tuple[int, str]]:
    """Every non-blank line above the open rule, as (1-based line, digest): the template's side."""
    rule = open_rule(lines)
    if rule is None:
        raise ValueError("an open region needs exactly one opening rule")
    return [(n, _digest(line)) for n, line in enumerate(lines[: rule - 1], start=1) if line.strip()]


def unrecognised_above(recorded: list[str], lines: list[str]) -> list[int]:
    """Line numbers above an open rule that the record does not account for: yours, on the template's side."""
    return _unaccounted(recorded, above_open(lines))


def _unaccounted(recorded: list[str], present: list[tuple[int, str]]) -> list[int]:
    """Lines in `present` the recorded sequence does not account for.

    A sequence match rather than set membership, because the template repeats
    lines — a bare `#` separator is the most common comment in these files — so
    a set would accept a planted `#` anywhere. Order is what places a line.
    """
    matcher = difflib.SequenceMatcher(a=recorded, b=[digest for _, digest in present], autojunk=False)
    extra: list[int] = []
    for tag, _, _, low, high in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            extra += [present[index][0] for index in range(low, high)]
    return extra


def _candidates(root: Path, pattern: str) -> list[Path]:
    """Files under `root` matching `pattern`, without what git ignores when there is a git to ask.

    A fresh render has no `.git`. A `--force` adoption does, and an ignored directory
    there is nobody else's: breeze-brain's tracked record named an ignored clone.
    """
    if not (root / ".git").exists():
        return sorted(root.rglob(pattern))
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        return sorted(root.rglob(pattern))
    return sorted(root / name for name in listed.stdout.split("\0") if name and Path(name).match(pattern))


def walk(root: Path, pattern: str = "*.py") -> Iterable[Path]:
    """Files under `root` matching `pattern`, outside dot-directories and scratch, and not ignored."""
    for path in _candidates(root, pattern):
        if not path.is_file():
            continue
        parts = path.relative_to(root).parts
        if any(part.startswith(".") or part in _SKIP for part in parts[:-1]):
            continue
        yield path


def record(root: Path = PROJECT_ROOT) -> dict[str, list[str]]:
    """Each seam file's outside comments, digested — what the scaffolder writes."""
    seams: dict[str, list[str]] = {}
    for path in walk(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        if invites(text):
            seams[path.relative_to(root).as_posix()] = [digest for _, digest in outside_comments(text.splitlines())]
    return seams


def record_open(root: Path = PROJECT_ROOT) -> dict[str, list[str]]:
    """Each open region's lines above its rule, digested — the template's side of it."""
    regions: dict[str, list[str]] = {}
    for path in [*walk(root), *walk(root, "*.yaml")]:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if open_rule(lines) is not None:
            regions[path.relative_to(root).as_posix()] = [digest for _, digest in above_open(lines)]
    return regions


def load(path: Path = RECORD) -> dict[str, list[str]] | None:
    if not path.exists():
        return None
    seams: dict[str, list[str]] = json.loads(path.read_text(encoding="utf-8"))["seams"]
    return seams


def load_open(path: Path = RECORD) -> dict[str, list[str]] | None:
    """The open regions' record; None when the file, or that half of it, is missing."""
    if not path.exists():
        return None
    regions: dict[str, list[str]] | None = json.loads(path.read_text(encoding="utf-8")).get("open")
    return regions


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().split("\n")[0])
    parser.add_argument("--write", action="store_true", help="record the template's comment lines (scaffold time)")
    args = parser.parse_args()
    if not args.write:
        detail("Nothing to do without --write. The check is the test:")
        detail("  pytest tests/test_narrative_covers_lifecycle_folders.py")
        return 0
    try:
        seams = record()
    except ValueError as error:
        fail(f"cannot record the seams: {error}")
        return 1
    if not seams:
        fail("no file in this tree invites an append, so there is nothing to record")
        return 1
    data = {
        "_generated": "by scripts/seams.py --write, at scaffold time. Do not edit: it records which comment "
        "lines skeletor wrote, and an edit makes your own prose read as the template's.",
        "seams": seams,
        "open": record_open(),
    }
    RECORD.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    ok(f"recorded {len(seams)} seam file(s) in {RECORD.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
