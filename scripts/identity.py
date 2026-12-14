"""Refuse a command whose shell names a different tree than the one it runs in.

A variable exported in the shell outranks the tree's `.env` in every dotenv
consumer, so a `COMPOSE_PROJECT_NAME` left over from the primary checkout makes
a command in a linked worktree act on the primary's stack (jam.sense). A tree
lists its identity keys in `IDENTITY_KEYS` in `scripts/paths.py`, and the shell
refuses (it never warns) when an inherited one disagrees with this tree:

* the tree's `.env` sets the key to another value, in any checkout; or
* this is a linked worktree and its `.env` leaves the key unset. The value was
  set for some other tree, and `worktree new` may have commented the pin out.

Only the primary checkout lets an unset key pass. An empty `IDENTITY_KEYS`, the
default, checks nothing.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.output import EXIT_REFUSED, detail, fail  # noqa: E402
from scripts.paths import IDENTITY_KEYS, PROJECT_ROOT  # noqa: E402

ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_GIT_UNAVAILABLE = (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired)


class Clash(NamedTuple):
    key: str
    inherited: str
    own: str | None


def _value(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    return re.split(r"\s+#", raw, maxsplit=1)[0]


def tree_values(env_file: Path) -> dict:
    """What `env_file` assigns, last assignment winning; an absent file assigns nothing."""
    try:
        text = env_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    found = (ASSIGNMENT.match(line) for line in text.splitlines())
    return {match.group(1): _value(match.group(2)) for match in found if match}


def is_linked(root: Path) -> bool:
    """Whether `root` is a linked worktree. Outside git it is nobody's linked worktree."""
    try:
        dirs = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            cwd=str(root), capture_output=True, text=True, check=True, timeout=5,
        ).stdout.split()  # fmt: skip
    except _GIT_UNAVAILABLE:
        return False
    return len(dirs) == 2 and Path(dirs[0]).resolve() != Path(dirs[1]).resolve()


def clashes(keys: Iterable[str], environ: Mapping[str, str], own: Mapping[str, str], linked: bool) -> list:
    """Each inherited key this tree disagrees with: a different value, or unset in a linked worktree."""
    found = []
    for key in keys:
        if key not in environ:
            continue
        mine = own.get(key)
        if (mine is None and linked) or (mine is not None and mine != environ[key]):
            found.append(Clash(key, environ[key], mine))
    return found


def refuse_a_foreign_identity(root: Path | None = None, environ: Mapping[str, str] | None = None) -> None:
    """Exit 2, naming each clashing key and the `env -u` fix, or return when there is none."""
    keys = tuple(IDENTITY_KEYS)
    if not keys:
        return
    root = PROJECT_ROOT if root is None else root
    environ = os.environ if environ is None else environ
    found = clashes(keys, environ, tree_values(root / ".env"), linked=is_linked(root))
    if not found:
        return
    for clash in found:
        mine = f"sets {clash.own!r}" if clash.own is not None else "leaves it unset, in a linked worktree"
        fail(f"{clash.key}={clash.inherited!r} comes from your shell, and this tree's .env {mine}")
    detail("This command would act on another tree's stack. Run it without them:")
    detail(f"  env {' '.join(f'-u {clash.key}' for clash in found)} <command>")
    sys.exit(EXIT_REFUSED)
