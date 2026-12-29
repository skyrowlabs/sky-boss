"""`worktree new` cuts from origin unless origin says it has no such branch, and copies an `.env` without its pins."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.identity import tree_values  # noqa: E402
from tests.shell import module  # noqa: E402

worktree = module("worktree")


def git(cwd: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clone(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "--quiet", str(origin), str(work))
    git(work, "commit", "--quiet", "--allow-empty", "-m", "first")
    git(work, "push", "--quiet", "origin", "HEAD:main")
    git(work, "branch", "local-only")
    monkeypatch.setattr(worktree, "PROJECT_ROOT", work)
    monkeypatch.setattr(worktree, "run", lambda argv: subprocess.run(argv, cwd=work, capture_output=True))
    return work


def test_a_branch_on_origin_comes_from_origin(clone):
    assert worktree.start_point("main") == "origin/main"


def test_a_branch_only_here_is_cut_locally(clone):
    assert worktree.start_point("local-only") == "local-only"


def test_a_branch_nowhere_stays_origins_to_fail(clone):
    assert worktree.start_point("nowhere") == "origin/nowhere"


def test_an_unreachable_origin_never_falls_back(clone):
    git(clone, "remote", "set-url", "origin", str(clone.parent / "gone.git"))
    assert worktree.start_point("local-only") == "origin/local-only"


@pytest.fixture
def pinned(tmp_path, monkeypatch):
    """A primary `.env` holding two identity pins, and the path a new worktree's copy goes to."""
    source = tmp_path / "primary.env"
    source.write_bytes(b"# head\nexport STACK_NAME=main\r\nSTACK_NAME_OLD=x\nPORT = 80\nTOKEN=a=b")
    source.chmod(0o600)
    monkeypatch.setattr(worktree, "IDENTITY_KEYS", ("STACK_NAME", "PORT", "ABSENT"))
    return source, tmp_path / "copy.env"


def test_a_copied_env_holds_no_identity_key_of_the_primarys(pinned):
    source, target = pinned
    assert worktree._copy_env(source, target) == ["STACK_NAME", "PORT"]
    assert tree_values(source).keys() >= {"STACK_NAME", "PORT"}, "the fixture pins nothing, so this proves nothing"
    assert tree_values(target) == {"STACK_NAME_OLD": "x", "TOKEN": "a=b"}
    assert b"# export STACK_NAME=main\r\n" in target.read_bytes()
    assert target.stat().st_mode & 0o777 == 0o600, "an .env holds secrets, so the copy keeps its mode"


def test_a_tree_with_no_identity_keys_copies_its_env_unchanged(pinned, monkeypatch):
    source, target = pinned
    monkeypatch.setattr(worktree, "IDENTITY_KEYS", ())
    assert worktree._copy_env(source, target) == []
    assert target.read_bytes() == source.read_bytes()


@pytest.mark.parametrize(("behind", "linked"), [([], True), (["starlette 1.0 (requirements.txt wants >=1.1)"], False)])
def test_a_venv_behind_its_own_requirements_is_not_lent(tmp_path, monkeypatch, capsys, behind, linked):
    """sky.boss: both trees asked for the same versions, and the venv held neither tree's."""
    primary, target = tmp_path / "primary", tmp_path / "target"
    (primary / ".venv").mkdir(parents=True)
    target.mkdir()
    monkeypatch.setattr(worktree, "PROJECT_ROOT", primary)
    monkeypatch.setattr(worktree, "python_drift", lambda python, root: behind)
    worktree._link_venv(target)
    assert (target / ".venv").is_symlink() is linked
    printed = capsys.readouterr()
    assert linked or behind[0] in printed.out + printed.err
