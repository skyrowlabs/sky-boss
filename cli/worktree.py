"""``dev worktree`` — a second checkout, so two agents never share one branch.

A linked worktree is the answer to "I need a different branch" in a tree
somebody else is standing in. It costs disk and a provisioning step; it does not
cost the other agent their uncommitted work, which a `git switch` does.

**Remove it when the work is done.** A stranded tree holds hundreds of megabytes
and possibly a whole running stack.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import click

from .helpers import PROJECT_ROOT, detail, fail, git, item, line, ok, run

# Bootstrap only: `scripts/` is not a package on the path for a CLI module.
sys.path.insert(0, str(PROJECT_ROOT))
from scripts import tree_lock  # noqa: E402
from scripts.identity import ASSIGNMENT  # noqa: E402
from scripts.installs import host_requirements, npm_drift, python_drift  # noqa: E402
from scripts.paths import IDENTITY_KEYS  # noqa: E402

#: tests/test_cli_smoke.py runs this module's argument-less commands for real.
SMOKE_EXECUTES = True


def _venv_inputs(root: Path) -> dict:
    """`{repo-relative path: bytes}` for everything the host venv is built from.

    The requirements files `scripts/installs.py` names, plus `pyproject.toml` when it
    declares a project. Paths as well as contents, so a file only one side has counts.
    """
    seen = host_requirements(root)
    pyproject = root / "pyproject.toml"
    if pyproject.is_file() and "[project]" in pyproject.read_text(encoding="utf-8").splitlines():
        seen["pyproject.toml"] = pyproject.read_bytes()
    return seen


def _link_venv(target: Path) -> None:
    """Borrow the primary's `.venv` when both trees ask for the same packages and it holds them.

    A missing one makes pyright print where it looked, on the line above its errors; a
    borrowed one for the wrong versions prints nothing, so declining by name is the safe answer.
    """
    venv = PROJECT_ROOT / ".venv"
    if not venv.is_dir() or (target / ".venv").exists():
        return
    behind = python_drift(venv / "bin" / "python", PROJECT_ROOT)
    if _venv_inputs(PROJECT_ROOT) != _venv_inputs(target):
        item("did NOT link .venv — this branch's requirements differ from the primary's")
    elif behind:
        item(f"did NOT link .venv — the primary's does not match its own requirements: {', '.join(behind[:5])}")
    else:
        (target / ".venv").symlink_to(venv.resolve())
        item("linked .venv (the primary's)")
        return
    detail("  python3.12 -m venv .venv && .venv/bin/pip install -r scripts/requirements.txt")


def _link_node_modules(target: Path) -> None:
    """Borrow the primary's `node_modules` when it holds this branch's lockfile, as `.venv` is borrowed.

    `check pre-push` runs eslint out of it, so a worktree without one fails on
    `command not found` (sky.boss), and so does one linked to an emptied directory.
    """
    modules = PROJECT_ROOT / "node_modules"
    if not modules.is_dir() or (target / "node_modules").exists():
        return
    locks = [root / "package-lock.json" for root in (PROJECT_ROOT, target)]
    primary, branch = (lock.read_bytes() if lock.exists() else None for lock in locks)
    if primary != branch:
        item("did NOT link node_modules — this branch's package-lock.json differs from the primary's")
        detail("  npm ci")
    elif primary is not None and npm_drift(modules, locks[0]):
        item("did NOT link node_modules — the primary's does not hold what package-lock.json names")
        detail("  npm ci")
    else:
        (target / "node_modules").symlink_to(modules.resolve())
        item("linked node_modules (the primary's)")


def start_point(base: str) -> str:
    """What `worktree new` cuts from: origin's branch, or the local one if origin says it has none.

    Only that answer falls back. An unreachable origin keeps failing, because a
    stale local branch would be cut from without a word.
    """
    asked = ["git", "ls-remote", "--exit-code", "origin", f"refs/heads/{base}"]
    local = ["git", "rev-parse", "-q", "--verify", f"refs/heads/{base}"]
    absent = subprocess.run(asked, cwd=str(PROJECT_ROOT), capture_output=True).returncode == 2
    if absent and subprocess.run(local, cwd=str(PROJECT_ROOT), capture_output=True).returncode == 0:
        return base
    run(["git", "fetch", "origin", base])
    return f"origin/{base}"


#: Written above each line `worktree new` comments out of a copied `.env`.
_PRIMARY_PIN_NOTE = "# This named the primary's stack. Set this tree's own value here (scripts/identity.py)."


def _copy_env(source: Path, target: Path) -> list[str]:
    """Copy the primary's `.env`, commenting out its `IDENTITY_KEYS`; returns the keys it held back.

    A copied pin makes the new tree act on the primary's stack, and agrees with
    an inherited one, so `scripts/identity.py` has nothing to refuse.
    """
    shutil.copy2(source, target)  # first, so the file keeps the primary's mode
    out, held_back = [], []
    for raw in source.read_bytes().decode("utf-8", "surrogateescape").splitlines(keepends=True):
        match = ASSIGNMENT.match(raw.rstrip("\r\n"))
        if match and match.group(1) in IDENTITY_KEYS:
            held_back.append(match.group(1))
            out.append(f"{_PRIMARY_PIN_NOTE}\n# {raw}")
        else:
            out.append(raw)
    if held_back:
        target.write_bytes("".join(out).encode("utf-8", "surrogateescape"))
    return list(dict.fromkeys(held_back))


@click.group()
def worktree() -> None:
    """Linked worktrees — one checkout per branch."""


@worktree.command()
@click.argument("path")
@click.option("-b", "--branch", help="branch to create (defaults to the directory name)")
@click.option(
    "--base",
    default="develop",
    show_default=True,
    help="branch to cut from: origin's, or the local one when origin has no such branch",
)
def new(path: str, branch: str, base: str) -> None:
    """Create a worktree with its own branch, .env and scratch space."""
    target = Path(path).expanduser().resolve()
    branch = branch or target.name

    if target.exists():
        fail(f"{target} already exists")
        sys.exit(1)

    start = start_point(base)
    if run(["git", "worktree", "add", "-b", branch, str(target), start]).returncode != 0:
        fail("git worktree add failed")
        sys.exit(1)
    item(f"cut from {start}")

    # The .env is untracked, so a new tree has none — and a tree that cannot
    # boot is a tree whose suite silently skips everything.
    env = PROJECT_ROOT / ".env"
    if env.exists():
        held_back = _copy_env(env, target / ".env")
        item("copied .env")
        if held_back:
            item(f"commented out {', '.join(held_back)} in it — set this tree's own value")

    # Untracked and required too: `pyrightconfig.json` pins its interpreter relative to
    # itself, so in a tree with no .venv pyright falls back to PATH and reports the
    # consequences (jam.sense: 0 errors in the primary, 27 here, same commit).
    _link_venv(target)
    _link_node_modules(target)

    (target / "tmp").mkdir(exist_ok=True)

    ok(f"worktree at {target} on branch '{branch}'")
    detail()
    detail(f"cd {target}")
    detail("./dev check pre-push")
    detail()
    detail(f"When you are done:  dev worktree drop {target}")


def stranded(target: Path) -> list[str]:
    """Commits that removing `target` would lose: those only its detached HEAD reaches.

    A worktree on a branch loses nothing, because the branch outlives `git
    worktree remove`; branches are shared by every worktree of a repository, so
    counting unpushed branches blocked a clean tree for work in another
    (sky.boss). Only a detached HEAD can strand commits.
    """
    on_branch = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=str(target), capture_output=True)
    if on_branch.returncode == 0:
        return []
    found = subprocess.run(
        ["git", "log", "HEAD", "--not", "--branches", "--tags", "--remotes", "--oneline"],
        cwd=str(target),
        capture_output=True,
        text=True,
    )
    return found.stdout.splitlines()


@worktree.command()
@click.argument("path")
@click.option("--force", is_flag=True, help="remove even with uncommitted work or stranded commits")
def drop(path: str, force: bool) -> None:
    """Remove a worktree, refusing if it still holds work.

    The refusal on stranded commits is the important half: a detached
    worktree's commits are reachable from nothing but its own HEAD, so that
    refusal is the only thing between them and silent deletion.
    """
    target = Path(path).expanduser().resolve()
    if not target.exists():
        fail(f"no such worktree: {target}")
        sys.exit(1)

    dirty = subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(target), capture_output=True, text=True
    ).stdout.strip()
    if dirty and not force:
        fail(f"{target} has {len(dirty.splitlines())} uncommitted change(s) — refusing")
        detail("That work belongs to somebody. Commit it, or pass --force if you are sure.")
        sys.exit(1)

    # The third guard, and the one that was missing. `git status` and stranded
    # commits both describe the tree's *contents*; neither says whether somebody
    # is using it right now. A suite run does not dirty a tree and does not
    # create commits, so a checkout with a live `suite` hold is clean, pushed,
    # and was removed here with a green tick — out from under a running job.
    #
    # `root=target`, not a bare `holders()`. Holds are per-checkout, so the
    # module constant answers about *this* tree: the obvious fix would have
    # returned an empty list and reported "nothing holding it" about a tree it
    # never looked at. Naming the tree is the whole point of the guard.
    held = tree_lock.holders(root=target)
    if held and not force:
        fail(f"{target} has {len(held)} live hold(s):")
        for hold in held:
            item(f"{hold.owner} (pid {hold.pid}, {hold.kind} hold)")
        detail("Something is working in there now. Wait for it, or pass --force if you are sure.")
        sys.exit(1)

    lost = stranded(target)
    if lost and not force:
        fail(f"{target} has a detached HEAD holding {len(lost)} commit(s) on no branch, tag or remote:")
        for commit_line in lost[:5]:
            item(commit_line)
        detail("Removing the worktree loses them. Put a branch on HEAD and push it, or --force.")
        sys.exit(1)

    run(["git", "worktree", "remove", *(["--force"] if force else []), str(target)])
    ok(f"removed {target}")


@worktree.command(name="list")
def list_cmd() -> None:
    """Every worktree, and whether it holds anything."""
    line(git("worktree", "list"))


@worktree.command()
def holders() -> None:
    """Who is holding the primary tree right now."""
    sys.exit(subprocess.run([sys.executable, "scripts/tree_lock.py"], cwd=str(PROJECT_ROOT)).returncode)
