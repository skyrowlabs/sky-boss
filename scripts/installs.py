"""Does what is installed here match what this tree pins?

A merged dependency bump changes a requirements file or a lockfile and installs
nothing, so every checkout that pulled it runs its gates against the old versions
(dream-doll: 12 green gates, 34 packages off the lockfile; sky.boss: a worktree
handed a venv behind four pins). `dev check pre-push` reads this before it
stamps a tree, and `dev worktree new`, where the tier ships it, before it
lends an environment.

Both answers name packages. An install that could not be read is reported as one
that does not match, because neither caller may act on "unknown".
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from scripts.paths import PROJECT_ROOT, REQUIREMENTS

#: Named, not a parenthesised tuple in the `except`: black writes that one differently at a 3.14 target.
_UNREADABLE = (OSError, ValueError, KeyError, TypeError, AttributeError)
_NO_ANSWER = (OSError, ValueError, subprocess.TimeoutExpired)
_VERSIONS = (
    "import importlib.metadata as m, json;"
    "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions() if d.metadata['Name']}))"
)


def host_requirements(root: Path = PROJECT_ROOT) -> dict[str, bytes]:
    """`{repo-relative path: bytes}` for every requirements file the host venv is built from.

    `scripts.paths.REQUIREMENTS`, the `requirements*.txt` beside the root's own files,
    and whatever either includes with `-r`. Deeper ones are not read: in a repository
    of several services they describe container images (jam.sense), and a bump to one
    says nothing about this environment.
    """
    seen: dict[str, bytes] = {}
    pending = [root / REQUIREMENTS.relative_to(PROJECT_ROOT), *sorted(root.glob("requirements*.txt"))]
    while pending:
        path = pending.pop()
        try:
            key = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            continue  # a `-r` reaching outside the tree is not this tree's input
        if key in seen or not path.is_file():
            continue
        seen[key] = path.read_bytes()
        for entry in seen[key].decode("utf-8", "replace").splitlines():
            if entry.strip().startswith("-r "):
                pending.append(path.parent / entry.strip()[3:].strip())
    return seen


def python_drift(python: Path | str, root: Path = PROJECT_ROOT) -> list[str]:
    """Packages `python` holds at a version `root`'s requirements refuse, or lacks and must have.

    Only `REQUIREMENTS` makes an absent package a mismatch: a root-level file may be an
    optional set this host never installed (project-x's audio one).
    """
    from packaging.requirements import InvalidRequirement, Requirement  # noqa: PLC0415  (pytest brings it)

    try:
        asked = subprocess.run([str(python), "-c", _VERSIONS], capture_output=True, text=True, timeout=60)
        have = {_normal(name): version for name, version in json.loads(asked.stdout).items()}
    except _NO_ANSWER:
        return [f"{python} could not list its packages"]
    required = REQUIREMENTS.relative_to(PROJECT_ROOT).as_posix()
    found = []
    for rel, text in host_requirements(root).items():
        for entry in text.decode("utf-8", "replace").splitlines():
            try:
                wanted = Requirement(re.split(r"\s+(?:#|--)", entry.strip(), maxsplit=1)[0])
            except InvalidRequirement:
                continue  # blank, a comment, an option, a path or a URL: no version is named
            if wanted.marker is not None and not wanted.marker.evaluate():
                continue
            version = have.get(_normal(wanted.name))
            if version is None and rel == required:
                found.append(f"{wanted.name} (not installed, {rel} wants it)")
            elif version is not None and not wanted.specifier.contains(version, prereleases=True):
                found.append(f"{wanted.name} {version} ({rel} wants {wanted.specifier})")
    return sorted(set(found))


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def npm_drift(modules: Path, lock: Path) -> list[str]:
    """Packages `modules` holds that differ from `lock`, or lacks. npm's own record of the install says.

    `node_modules/.package-lock.json` is that record. It never lists the root, and
    it omits optional packages npm skipped on this platform, so only those may be
    missing; every entry it does hold must equal the lockfile's.
    """
    try:
        locked = json.loads(lock.read_text(encoding="utf-8"))["packages"]
        installed = json.loads((modules / ".package-lock.json").read_text(encoding="utf-8"))["packages"]
        wanted = {path: entry for path, entry in locked.items() if path}
        off = {path for path, entry in installed.items() if wanted.get(path) != entry}
        off |= {path for path, entry in wanted.items() if path not in installed and not entry.get("optional")}
    except _UNREADABLE:
        return [f"{modules.name} records no install that can be compared with {lock.name}"]
    return sorted(path.removeprefix("node_modules/") for path in off)


def drift(python: Path | str, root: Path = PROJECT_ROOT) -> list[tuple[list[str], str]]:
    """`(packages, the command that fixes them)` for each toolchain here that does not match; empty when all do."""
    found = []
    packages = python_drift(python, root)
    if packages:
        found.append((packages, f"{python} -m pip install " + " ".join(f"-r {rel}" for rel in host_requirements(root))))
    modules, lock = root / "node_modules", root / "package-lock.json"
    if modules.is_dir() and lock.is_file():
        packages = npm_drift(modules, lock)
        if packages:
            found.append((packages, "npm ci"))
    return found
