"""An inherited identity key is refused when this tree disagrees with it; see scripts/identity.py."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from scripts import identity
from scripts.output import EXIT_REFUSED
from tests.shell import group

pytestmark = pytest.mark.unit

KEY = "PROBE_STACK"


@pytest.mark.parametrize(
    ("environ", "own", "linked", "refused"),
    [
        ({}, {KEY: "probe"}, True, False),
        ({KEY: "probe"}, {KEY: "probe"}, True, False),
        ({KEY: "primary"}, {KEY: "probe"}, False, True),
        ({KEY: "primary"}, {KEY: "probe"}, True, True),
        ({KEY: "primary"}, {}, False, False),
        ({KEY: "primary"}, {}, True, True),
    ],
)
def test_a_clash_is_a_different_value_or_unset_in_a_linked_worktree(environ, own, linked, refused):
    assert bool(identity.clashes([KEY], environ, own, linked)) is refused


def test_the_env_file_is_read_as_a_dotenv_consumer_reads_it(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text(
        '# PROBE_STACK=commented\nexport A="quoted # kept"\nB=bare # dropped\nB=last\nC=\n', encoding="utf-8"
    )
    assert identity.tree_values(env) == {"A": "quoted # kept", "B": "last", "C": ""}
    assert identity.tree_values(tmp_path / "absent") == {}


def test_a_linked_worktree_is_told_from_the_primary(tmp_path: Path):
    primary, linked = tmp_path / "primary", tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(primary)], check=True)
    who = ["-c", "user.name=t", "-c", "user.email=t@t.invalid"]
    subprocess.run(["git", "-C", str(primary), *who, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "-q", str(linked)], check=True)
    assert (identity.is_linked(primary), identity.is_linked(linked), identity.is_linked(tmp_path)) == (
        False,
        True,
        False,
    )


def test_the_shell_refuses_an_inherited_mismatch_and_names_the_fix(monkeypatch, tmp_path: Path):
    (tmp_path / ".env").write_text(f"{KEY}=this-tree\n", encoding="utf-8")
    monkeypatch.setattr(identity, "IDENTITY_KEYS", (KEY,))
    monkeypatch.setattr(identity, "PROJECT_ROOT", tmp_path)
    result = CliRunner().invoke(group(), ["check", "--help"], env={KEY: "another-tree"})
    assert result.exit_code == EXIT_REFUSED, result.output
    assert f"env -u {KEY}" in result.output and "sets 'this-tree'" in result.output


def test_no_identity_keys_checks_nothing(monkeypatch):
    monkeypatch.setattr(identity, "IDENTITY_KEYS", ())
    monkeypatch.setenv(KEY, "anything")
    identity.refuse_a_foreign_identity(environ={KEY: "anything"})
