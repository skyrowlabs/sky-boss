"""Whether each hold with a release condition may now be lifted, asked on this host.

A condition is a `:releases_when` entry in any `*_allowlist.yaml` (`scripts/allowlist.py`).
Its value is one of three things:

- `ruling`: a person decides, so it is listed as waiting on one and never run.
- `owner/repo#N`: an issue in skeletor, the repository this tree is rendered from.
  Closed is not shipped: it lifts once `.skeletor.json`'s `skeletor_ref` contains the
  commit that closed it, and until then names the first tag that does.
- anything else: a shell command run from the repository root. Exit 0 lifts, exit 1
  holds, and any other exit, a timeout or a missing tool is "could not ask", because a
  condition that reads the network must not read as held while offline.

Nothing here fails a check: `dev doctor` reports the answers, each naming its host.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from scripts.allowlist import RULING, conditions, pulls, read
from scripts.paths import PROJECT_ROOT, SCAFFOLD_MANIFEST

LIFT, HELD, UNASKED, PERSON = "may be lifted", "held", "could not ask", "waits on a person"
CONDITION_TIMEOUT_S = 60
ISSUE = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")
_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
#: `git describe` output: the commit is the `-g<sha>` part, and `-dirty` names no commit.
_DESCRIBED = re.compile(r"-g([0-9a-f]{7,40})(?:-dirty)?$")
#: Names, not parenthesised tuples: at a 3.14 target black rewrites `except (A, B):`.
_UNREADABLE = (OSError, ValueError)
_UNSTARTED = (OSError, subprocess.TimeoutExpired)
_NOT_JSON = (OSError, ValueError, AttributeError)

#: `gh api <path> --jq <filter>`: the output, or `None` when gh could not answer.
Asker = Callable[[str, str], "str | None"]


class Verdict(NamedTuple):
    key: str
    condition: str
    state: str
    detail: str
    host: str


def allowlists(root: Path = PROJECT_ROOT) -> list[Path]:
    """Every `*_allowlist.yaml` under `scripts/` and `tests/`, which is where they ship."""
    return sorted(path for folder in ("scripts", "tests") for path in (root / folder).glob("*_allowlist.yaml"))


def recorded(root: Path = PROJECT_ROOT) -> dict[str, str]:
    """`{entry key: condition}` across every allowlist; an unreadable one is skipped."""
    found: dict[str, str] = {}
    for path in allowlists(root):
        try:
            found.update(conditions(read(path))[1])
        except _UNREADABLE:
            continue
    return found


def held_pulls(root: Path = PROJECT_ROOT) -> dict[int, tuple[str, str]]:
    """`{pull request number: (hold key, its reason)}` across every allowlist; an unreadable one is skipped."""
    found: dict[int, tuple[str, str]] = {}
    for path in allowlists(root):
        try:
            entries = read(path)
        except _UNREADABLE:
            continue
        rest, _ = conditions(entries)
        found.update({number: (key, rest[key]) for number, key in pulls(entries).items() if key in rest})
    return found


def gh(path: str, jq: str) -> str | None:
    """`gh api`, read to the last page when the path asks for pages: skeletor has more than 100 tags."""
    pages = ["--paginate"] if "per_page=" in path else []
    try:
        done = subprocess.run(
            ["gh", "api", *pages, path, "--jq", jq], capture_output=True, text=True, timeout=CONDITION_TIMEOUT_S
        )
    except _UNSTARTED:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def run_command(command: str, root: Path) -> tuple[str, str]:
    """`(state, detail)` for a shell command condition."""
    try:
        done = subprocess.run(
            command, shell=True, cwd=str(root), capture_output=True, text=True, timeout=CONDITION_TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        return UNASKED, f"`{command}` ran past {CONDITION_TIMEOUT_S}s"
    except OSError as error:
        return UNASKED, f"`{command}` did not start: {error}"
    said = (done.stderr or done.stdout).strip().splitlines()
    tail = f": {said[-1][:120]}" if said and done.returncode not in (0, 1) else ""
    state = {0: LIFT, 1: HELD}.get(done.returncode, UNASKED)
    return state, f"`{command}` exited {done.returncode}{tail}"


def skeletor_ref(manifest: Path = SCAFFOLD_MANIFEST) -> str | None:
    """The commit-ish `.skeletor.json` records, as GitHub can resolve it."""
    try:
        ref = json.loads(manifest.read_text(encoding="utf-8")).get("skeletor_ref")
    except _NOT_JSON:
        return None
    if not isinstance(ref, str) or not ref:
        return None
    described = _DESCRIBED.search(ref)
    return described.group(1) if described else ref.removesuffix("-dirty")


def _contains(repo: str, commit: str, ref: str, ask: Asker) -> bool | None:
    status = ask(f"repos/{repo}/compare/{commit}...{ref}", ".status")
    return None if status is None else status in ("ahead", "identical")


def first_tag_with(repo: str, commit: str, ask: Asker) -> str | None:
    """The oldest `vX.Y.Z` tag containing `commit`, by bisection over the tags in version order."""
    names = (ask(f"repos/{repo}/tags?per_page=100", ".[].name") or "").split()
    versions = sorted((tuple(map(int, m.groups())), name) for name in names if (m := _TAG.match(name)))
    tags = [name for _, name in versions]
    low, high, found = 0, len(tags) - 1, None
    while low <= high:
        middle = (low + high) // 2
        if _contains(repo, commit, tags[middle], ask):
            found, high = tags[middle], middle - 1
        else:
            low = middle + 1
    return found


def issue(repo: str, number: str, ref: str | None, ask: Asker) -> tuple[str, str]:
    """`(state, detail)` for `repo#number`: lifted only once the tree's ref holds the closing commit."""
    state = ask(f"repos/{repo}/issues/{number}", ".state")
    if state is None:
        return UNASKED, f"gh could not read {repo}#{number}"
    if state != "closed":
        return HELD, f"{repo}#{number} is {state}"
    timeline = f"repos/{repo}/issues/{number}/timeline?per_page=100"
    # One line per page, so the last close is the last line that names a commit.
    pages = (ask(timeline, '[.[] | select(.event=="closed")] | last | .commit_id') or "").split()
    closed = next((line for line in reversed(pages) if line != "null"), None)
    if closed is None:
        return PERSON, f"{repo}#{number} was closed without a commit, so nothing ships it; a person decides"
    if ref is None:
        return UNASKED, f"{repo}#{number} closed in {closed[:9]}, and .skeletor.json names no skeletor_ref to compare"
    holds = _contains(repo, closed, ref, ask)
    if holds is None:
        return UNASKED, f"{repo}#{number} closed in {closed[:9]}; gh could not compare it with {ref}"
    if holds:
        return LIFT, f"{repo}#{number} closed in {closed[:9]}, and this tree's {ref} contains it"
    tag = first_tag_with(repo, closed, ask)
    if tag is None:
        return HELD, f"{repo}#{number} closed in {closed[:9]}, not yet released"
    return HELD, f"{repo}#{number} closed, ships in {tag}; upgrade to take it"


def evaluate(key: str, condition: str, root: Path = PROJECT_ROOT, ask: Asker = gh) -> Verdict:
    host = socket.gethostname()
    if condition == RULING:
        return Verdict(key, condition, PERSON, "released by a ruling, not a command", host)
    reference = ISSUE.match(condition)
    if reference:
        state, said = issue(reference.group(1), reference.group(2), skeletor_ref(root / SCAFFOLD_MANIFEST.name), ask)
    else:
        state, said = run_command(condition, root)
    return Verdict(key, condition, state, said, host)


def standing(root: Path = PROJECT_ROOT, ask: Asker = gh) -> list[Verdict]:
    """Every condition in the tree, asked now."""
    return [evaluate(key, condition, root, ask) for key, condition in sorted(recorded(root).items())]
