#!/usr/bin/env python3
"""A ratchet on comment length in your own code: the caps only go down.

A comment says what the code guarantees now, plus one line of why; the story is
the issue or PR, linked. `docs/rules/comments.md` is the convention and `LIMITS`
its numbers. This counts the lines over them, per kind, and fails when a count
passes its cap in `scripts/comment_budget.json`.

Only your lines are counted: files `.skeletor.json` does not name, plus the space
between a template file's frozen rules (`scripts/seams.py` finds it). The
template's own prose is skeletor's to trim, not a debt booked to you.

Usage:
    python scripts/check_comment_budget.py            # the gate
    python scripts/check_comment_budget.py --list     # every site over a limit
    python scripts/check_comment_budget.py --reclaim  # lower each cap to the count
    python scripts/check_comment_budget.py --record   # first baseline, when none exists
    python scripts/check_comment_budget.py --reclassify  # re-record under new counting rules
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import sys
import tokenize
from collections import Counter
from pathlib import Path
from typing import NamedTuple

# Bootstrap only: put the package on sys.path so `scripts.paths` — which
# owns every path below — can be imported. See scripts/paths.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import seams  # noqa: E402
from scripts.output import EXIT_NO_SUBJECT, EXIT_REFUSED, detail, emit, fail, item, no_subject, ok  # noqa: E402
from scripts.paths import PROJECT_ROOT, SCAFFOLD_MANIFEST, SCRIPTS_DIR, is_foreign  # noqa: E402

BASELINE = SCRIPTS_DIR / "comment_budget.json"
_REL = BASELINE.relative_to(PROJECT_ROOT).as_posix()

#: Lines allowed per kind before the rest count. `test` is a test function's
#: docstring, since its name is already the sentence.
LIMITS = {"module": 20, "def": 12, "test": 3, "block": 12}

#: How lines are sorted into kinds; the baseline records the one it was counted
#: under, and is judged by it until `--reclassify`. 1 counted every JS/TS
#: comment as a block; 2 reads a file header as module and a JSDoc above a
#: declaration as def (dream-doll).
CLASSIFICATION = 2
#: A JS/TS line a JSDoc above it documents.
_DECLARATION = re.compile(
    r"^(export\s+)?(default\s+)?(async\s+)?(function|class|const|let|var|interface|type|enum|abstract)\b"
)

#: The languages this counter reads. Anything else of yours is reported as not
#: counted, and never makes the gate pass.
PYTHON = (".py",)
SCRIPT = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
_PYTHON_SHEBANG = re.compile(r"#!.*\bpython")
#: What the summary says it counts, so a tree in another language reads its scope.
COUNTS = "Python, JS/TS"
#: Names, not parenthesised tuples: at a 3.14 target black rewrites `except (A, B):`.
_UNREADABLE = (OSError, UnicodeDecodeError)
_UNPARSEABLE = (OSError, ValueError, AttributeError)
_UNTOKENIZABLE = (tokenize.TokenError, SyntaxError)


class Finding(NamedTuple):
    kind: str
    path: str
    line: int
    excess: int


def _language(path: Path) -> str | None:
    if path.suffix in PYTHON:
        return "python"
    if path.suffix in SCRIPT:
        return "script"
    if not path.suffix:
        try:
            with path.open(encoding="utf-8") as handle:
                first = handle.readline()
        except _UNREADABLE:
            return None
        return "python" if _PYTHON_SHEBANG.match(first) else None
    return None


def skeletors(manifest: Path | None = None) -> frozenset[str] | None:
    """Every path skeletor wrote here, held-back additions included; None without a manifest."""
    try:
        data = json.loads((manifest or SCAFFOLD_MANIFEST).read_text(encoding="utf-8"))
    except _UNPARSEABLE:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return None
    return frozenset(data["files"]) | frozenset(data.get("pending_added") or {})


def yours(lines: list[str], whole: bool) -> range:
    """The 1-based lines of a file that are yours: all of it, a seam's space, an open region, or none."""
    if whole:
        return range(1, len(lines) + 1)
    if seams.invites("\n".join(lines)):
        try:
            start, closing = seams.space(lines)
        except ValueError:
            return range(0)
        return range(start + 1, closing)
    opened = seams.open_space(lines)
    return range(opened + 1, len(lines) + 1) if opened is not None else range(0)


def _python(text: str, test_file: bool) -> tuple[set[int], list[tuple[str, int, int]]]:
    """Full-line comment lines, and each docstring as (kind, first line, last line)."""
    comments: set[int] = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT and token.line.strip().startswith("#"):
                if not (token.start[0] == 1 and token.string.startswith("#!")):
                    comments.add(token.start[0])
    except _UNTOKENIZABLE:
        pass
    docs: list[tuple[str, int, int]] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return comments, docs
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) or not node.body:
            continue
        first = node.body[0]
        if not (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)):
            continue
        if not isinstance(first.value.value, str):
            continue
        kind = "module" if isinstance(node, ast.Module) else "def"
        if test_file and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            kind = "test"
        docs.append((kind, first.lineno, first.end_lineno or first.lineno))
    return comments, docs


def _script(lines: list[str], classification: int) -> tuple[set[int], list[tuple[str, int, int]]]:
    """Comment lines, and under classification 2 the header and each JSDoc as (kind, first, last)."""
    found = _script_comments(lines)
    docs: list[tuple[str, int, int]] = []
    if classification < 2:
        return found, docs
    for start, length in _runs(found):
        end = start + length - 1
        after = next((line.strip() for line in lines[end:] if line.strip()), "")
        if not any(line.strip() for line in lines[: start - 1] if not line.startswith("#!")):
            docs.append(("module", start, end))
        elif lines[start - 1].strip().startswith("/**") and _DECLARATION.match(after):
            docs.append(("def", start, end))
    documented = {n for _, start, end in docs for n in range(start, end + 1)}
    return found - documented, docs


def _script_comments(lines: list[str]) -> set[int]:
    """Lines that are wholly `//` or `/* */` comment."""
    found: set[int] = set()
    inside = False
    for number, raw in enumerate(lines, start=1):
        text = raw.strip()
        if inside:
            found.add(number)
            inside = "*/" not in text
        elif text.startswith("/*"):
            found.add(number)
            inside = "*/" not in text[2:]
        elif text.startswith("//"):
            found.add(number)
    return found


def _runs(numbers: set[int]) -> list[tuple[int, int]]:
    """(first line, length) of each run of consecutive line numbers."""
    runs: list[tuple[int, int]] = []
    for number in sorted(numbers):
        if runs and runs[-1][0] + runs[-1][1] == number:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((number, 1))
    return runs


def findings(rel: str, text: str, language: str, region: range, classification: int = CLASSIFICATION) -> list[Finding]:
    """Every docstring and comment block of yours over its limit, in one file."""
    lines = text.splitlines()
    mine = set(region)
    if language == "python":
        parts = Path(rel).parts
        test_file = "tests" in parts[:-1] and bool(re.fullmatch(r"test_.*\.py|.*_test\.py", parts[-1]))
        comments, docs = _python(text, test_file)
    else:
        comments, docs = _script(lines, classification)
    found = [
        Finding(kind, rel, start, end - start + 1 - LIMITS[kind])
        for kind, start, end in docs
        if start in mine and end - start + 1 > LIMITS[kind]
    ]
    found += [
        Finding("block", rel, start, length - LIMITS["block"])
        for start, length in _runs(comments & mine)
        if length > LIMITS["block"]
    ]
    return found


class Scan(NamedTuple):
    findings: list[Finding]
    counted: int
    uncounted: Counter[str]


def scan(root: Path, written: frozenset[str], classification: int = CLASSIFICATION) -> Scan:
    """Your counted files' findings, how many files were counted, and what was not."""
    found: list[Finding] = []
    counted, uncounted = 0, Counter[str]()
    for path in seams.walk(root, "*"):
        rel = path.relative_to(root).as_posix()
        if is_foreign(rel) or path.is_symlink():
            continue
        language = _language(path)
        whole = rel not in written
        if language is None:
            if whole and rel != _REL:
                uncounted[path.suffix or "(no suffix)"] += 1
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except _UNREADABLE:
            continue
        lines = text.splitlines()
        region = yours(lines, whole)
        if any(lines[number - 1].strip() for number in region):
            counted += 1
            found += findings(rel, text, language, region, classification)
    return Scan(found, counted, uncounted)


def counts(found: list[Finding]) -> dict[str, int]:
    return {kind: sum(f.excess for f in found if f.kind == kind) for kind in LIMITS}


def load_caps(path: Path | None = None) -> tuple[dict[str, int], int] | None:
    """The caps and the classification they were counted under; all 0 without a baseline; None if unreadable."""
    path = path or BASELINE
    if not path.exists():
        return dict.fromkeys(LIMITS, 0), CLASSIFICATION
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        caps, classification = data.get("max"), data.get("classification", 1)
    except _UNPARSEABLE:
        return None
    if not isinstance(caps, dict) or not all(isinstance(caps.get(kind), int) for kind in LIMITS):
        return None
    if not isinstance(classification, int) or not 1 <= classification <= CLASSIFICATION:
        return None
    return {kind: caps[kind] for kind in LIMITS}, classification


def write_caps(caps: dict[str, int], path: Path | None = None, classification: int = CLASSIFICATION) -> None:
    payload = {
        "_comment": "Caps for scripts/check_comment_budget.py: lines over each limit. They only go down.",
        "classification": classification,
        "max": caps,
    }
    (path or BASELINE).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _tally(now: dict[str, int], caps: dict[str, int]) -> str:
    return ", ".join(f"{kind} {now[kind]}/{caps[kind]}" for kind in LIMITS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().split("\n")[0])
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--reclaim", action="store_true", help="lower each cap to the current count")
    action.add_argument("--record", action="store_true", help="write the first baseline; refused if one exists")
    action.add_argument(
        "--reclassify", action="store_true", help="re-record the caps under this version's counting rules"
    )
    parser.add_argument("--list", dest="list_all", action="store_true", help="print every site over a limit")
    parser.add_argument("--json", action="store_true", help="the counts and caps on stdout, on every path")
    args = parser.parse_args(argv)
    payload: dict = {"counts": None, "max": None, "over": [], "counted": 0, "not_counted": {}, "classification": None}
    code = _run(args, payload)
    if args.json:
        emit({**payload, "exit": code})
    return code


def _run(args: argparse.Namespace, payload: dict) -> int:
    written = skeletors()
    if written is None:
        fail(f"no readable {SCAFFOLD_MANIFEST.name}, so nothing says which files are skeletor's and which yours")
        detail("Counting all of it would book the template's prose to you; nothing was counted.")
        return EXIT_REFUSED
    loaded = load_caps()
    if loaded is None:
        fail(f"{_REL} cannot be read, so nothing was compared. Restore it: git restore {_REL}")
        return EXIT_REFUSED
    caps, classification = loaded
    result = scan(PROJECT_ROOT, written, classification)
    now = counts(result.findings)
    payload.update(counts=now, counted=result.counted, not_counted=dict(result.uncounted))
    payload.update(classification=classification)
    if result.uncounted:
        every = ", ".join(f"{suffix} {n}" for suffix, n in result.uncounted.most_common())
        detail(f"not counted: {sum(result.uncounted.values())} file(s) in no language this reads ({every})")
    if args.list_all:
        for f in sorted(result.findings, key=lambda f: (f.path, f.line)):
            item(f"{f.path}:{f.line} {f.kind} +{f.excess}")
    if not result.counted:
        no_subject(f"comment budget ({COUNTS}): none of yours to count")
        return EXIT_NO_SUBJECT
    if args.record:
        return _record(now)
    over = [kind for kind in LIMITS if now[kind] > caps[kind]]
    payload.update(max=caps, over=over)
    if args.reclassify and not over:
        return _reclassify(now, caps, classification, payload)
    if args.reclaim:
        payload["max"] = _reclaim(now, caps, classification)
    elif over:
        _explain(over, now, caps, result.findings)
    else:
        ok(f"comment budget ({COUNTS}): {_tally(now, caps)} ({result.counted} file(s) of yours counted)")
        if now != caps:
            detail("A trim left slack. Lock it in: python scripts/check_comment_budget.py --reclaim")
        if classification < CLASSIFICATION:
            detail(f"Counted under rules {classification}; this version has {CLASSIFICATION}. Re-record: --reclassify")
    return 1 if over else 0


def _record(now: dict[str, int]) -> int:
    """The first baseline, written by the scaffolder or an upgrade when the gate arrives."""
    if BASELINE.exists():
        fail(f"{_REL} exists; --record writes only the first one. Lower it with --reclaim.")
        return EXIT_REFUSED
    if not any(now.values()):
        ok(f"comment budget: nothing of yours over a limit, so no {_REL} is needed")
        return 0
    write_caps(now)
    ok(f"recorded {_REL}: {_tally(now, now)}")
    return 0


def _reclassify(now: dict[str, int], caps: dict[str, int], classification: int, payload: dict) -> int:
    """New caps under this version's rules, once the tree is within its caps under the old ones."""
    if classification == CLASSIFICATION:
        ok(f"comment budget: already counted under rules {CLASSIFICATION} ({_tally(now, caps)})")
        return 0
    result = scan(PROJECT_ROOT, skeletors() or frozenset())
    new = counts(result.findings)
    write_caps(new)
    payload.update(max=new, counts=new, classification=CLASSIFICATION)
    ok(f"comment budget reclassified, rules {classification} → {CLASSIFICATION}")
    detail(f"before: {_tally(now, caps)}")
    detail(f"after:  {_tally(new, new)}")
    return 0


def _reclaim(now: dict[str, int], caps: dict[str, int], classification: int) -> dict[str, int]:
    lowered = {kind: min(caps[kind], now[kind]) for kind in LIMITS}
    if lowered == caps:
        ok(f"comment budget: nothing to reclaim ({_tally(now, caps)})")
        return caps
    write_caps(lowered, classification=classification)
    ok(f"lowered {_REL}: {_tally(now, lowered)}")
    return lowered


def _explain(over: list[str], now: dict[str, int], caps: dict[str, int], found: list[Finding]) -> None:
    for kind in over:
        fail(f"comment budget exceeded: {kind} {now[kind]} > {caps[kind]} (+{now[kind] - caps[kind]})")
        for f in sorted((f for f in found if f.kind == kind), key=lambda f: -f.excess)[:5]:
            item(f"{f.path}:{f.line} +{f.excess}")
    detail("Say what the code guarantees, link the issue for the story: docs/rules/comments.md.")
    detail("Every site: python scripts/check_comment_budget.py --list. The caps never go up.")


if __name__ == "__main__":
    sys.exit(main())
