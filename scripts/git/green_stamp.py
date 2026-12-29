"""The record that a full `check pre-push` passed on one tree, read by `scripts/hooks/pre-push`.

A stamp is an empty file named for `HEAD^{tree}`, in `green-stamps/` under the git
common dir, so a linked worktree shares it and a reworded commit keeps it. Only a
full run on a clean tree writes one: uncommitted changes mean the gates read
something no commit holds, and `--quick` skips the suites.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from scripts.output import detail, warn
from scripts.paths import PROJECT_ROOT

#: The hook spells this directory too, and tests/test_green_stamp.py holds the two together.
STAMPS = "green-stamps"


def _git(*args: str) -> str | None:
    done = subprocess.run(["git", *args], cwd=str(PROJECT_ROOT), capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def _status() -> str | None:
    """`git status --porcelain`, unstripped: a leading space is part of its first entry."""
    done = subprocess.run(["git", "status", "--porcelain"], cwd=str(PROJECT_ROOT), capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def clean_tree() -> str | None:
    """`HEAD^{tree}` when the checkout holds nothing beside it, otherwise `None`."""
    if _git("status", "--porcelain") != "":
        return None
    return _git("rev-parse", "HEAD^{tree}")


class Snapshot(NamedTuple):
    """Where the checkout stood when a run began: `HEAD`, `HEAD^{tree}`, and whether nothing sat beside it."""

    head: str | None
    tree: str | None
    clean: bool


def snapshot() -> Snapshot:
    return Snapshot(_git("rev-parse", "HEAD"), _git("rev-parse", "HEAD^{tree}"), _git("status", "--porcelain") == "")


def moved(start: Snapshot) -> tuple[bool, str] | None:
    """`(files_moved, line)` when HEAD moved since `start`, otherwise `None`.

    A tree that moved graded a mix of two trees, red or green (jam-sense); one
    that did not, an empty commit or a reword, graded one tree.
    """
    now = snapshot()
    if start.head is None or now.head is None or now.head == start.head:
        return None
    span = f"HEAD moved {start.head[:12]}→{now.head[:12]} during this run"
    if now.tree != start.tree:
        return True, f"{span}, and its files with it: this run graded a mix of two trees; re-run."
    return False, f"{span}; the files did not, so the run graded one tree."


def say_if_moved(start: Snapshot) -> None:
    found = moved(start)
    if found is not None:
        (warn if found[0] else detail)(found[1])


def stamp_path(tree: str) -> Path:
    return PROJECT_ROOT / (_git("rev-parse", "--git-common-dir") or ".git") / STAMPS / tree


#: How many names a refusal to stamp prints before it only counts the rest.
SHOWN = 5


def _some(names: list[str]) -> str:
    rest = f" and {len(names) - SHOWN} more" if len(names) > SHOWN else ""
    return ", ".join(names[:SHOWN]) + rest


def record(start: Snapshot, drifted: Sequence[tuple[list[str], str]] = ()) -> None:
    """Stamp the tree the gates started on, if it was clean then and the checkout still is that tree.

    `drifted` is `scripts/installs.py`'s answer. Packages off their pins leave the run
    green and unstamped: it graded versions CI does not install.
    """
    found = moved(start)
    if found is not None and found[0]:
        detail("Not stamped: HEAD's files changed during the run, so it graded no one commit.")
        return
    tree = start.tree if start.clean else None
    if tree is None or clean_tree() != tree:
        dirty = [entry[3:] for entry in (_status() or "").splitlines()]
        named = f": {_some(dirty)}" if dirty else ", which are gone now"
        detail(f"Not stamped: the checkout had uncommitted changes{named}. This run proves nothing about a commit.")
        return
    if drifted:
        for packages, fix in drifted:
            detail(f"Not stamped: {len(packages)} installed package(s) do not match their pins: {_some(packages)}")
            detail(f"  {fix}")
        return
    stamp = stamp_path(tree)
    try:
        stamp.parent.mkdir(exist_ok=True)
        stamp.touch()
    except OSError as error:
        warn(f"green, but the stamp could not be written: {error}")
        return
    detail(f"Stamped tree {tree[:12]}: a push of it to a protected branch will pass.")
