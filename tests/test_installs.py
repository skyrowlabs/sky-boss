"""An install that does not match this tree's pins is named, and a run over one earns no stamp."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import installs
from scripts.git import green_stamp
from scripts.paths import PROJECT_ROOT, REQUIREMENTS

pytestmark = pytest.mark.unit

RULED = REQUIREMENTS.relative_to(PROJECT_ROOT)


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A tree whose requirements the fixture writes, and a venv holding `Lib-A` 2.0 and `lib_b` 1.0."""
    (tmp_path / RULED).parent.mkdir(parents=True)
    held = json.dumps({"Lib-A": "2.0", "lib_b": "1.0"})
    real = subprocess.run

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, held, "") if argv[0] == "python" else real(argv, **kwargs)

    monkeypatch.setattr(installs.subprocess, "run", run)
    return tmp_path


def _off(root, text: str, rel=RULED) -> list[str]:
    (root / rel).write_text(text, encoding="utf-8")
    return installs.python_drift("python", root)


def test_a_version_the_pins_refuse_is_named_and_one_they_allow_is_not(root):
    assert _off(root, "# note\nlib_a>=1.5  # why\nlib-b==1.0\n") == []
    assert _off(root, "lib_a==1.9\nlib.b>=1.0\n") == [f"lib_a 2.0 ({RULED.as_posix()} wants ==1.9)"]


def test_only_the_toolchains_own_file_makes_an_absent_package_a_mismatch(root):
    assert [entry.split()[0] for entry in _off(root, "absent>=1\n")] == ["absent"]
    (root / RULED).write_text("", encoding="utf-8")
    assert _off(root, "absent>=1\nlib-a<2\n", Path("requirements-x.txt")) == ["lib-a 2.0 (requirements-x.txt wants <2)"]


def test_includes_are_followed_markers_honoured_and_deeper_files_left_alone(root):
    (root / "service").mkdir()
    (root / "service" / "requirements.txt").write_text("lib-a==9\n", encoding="utf-8")
    assert _off(root, "lib-a==9; python_version < '3'\n--index-url https://x.invalid\n") == []
    (root / "service" / "requirements.txt").write_text("lib-b==9\n", encoding="utf-8")
    assert _off(root, "-r ../service/requirements.txt\n") == ["lib-b 1.0 (service/requirements.txt wants ==9)"]


def test_an_environment_that_cannot_be_asked_does_not_match(tmp_path):
    assert installs.python_drift(tmp_path / "no-python", tmp_path) != []


def test_an_npm_install_off_its_lockfile_is_named_with_the_command(root):
    (root / RULED).write_text("", encoding="utf-8")
    (root / "node_modules").mkdir()
    lock = {"": {}, "node_modules/vite": {"version": "2"}, "node_modules/gone": {"version": "1"}}
    lock["node_modules/other-os"] = {"version": "1", "optional": True}
    (root / "package-lock.json").write_text(json.dumps({"packages": lock}), encoding="utf-8")
    record = root / "node_modules" / ".package-lock.json"
    record.write_text(json.dumps({"packages": {"node_modules/vite": {"version": "1"}}}), encoding="utf-8")
    assert installs.drift("python", root) == [(["gone", "vite"], "npm ci")]
    record.unlink()
    assert installs.drift("python", root)[0][1] == "npm ci", "an unreadable record is not a match"


def test_a_run_over_drifted_packages_is_not_stamped(tmp_path, monkeypatch, capsys):
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "first"]):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.setattr(green_stamp, "PROJECT_ROOT", tmp_path)
    start = green_stamp.snapshot()
    assert start.tree is not None
    green_stamp.record(start, [([f"p{n}" for n in range(7)], "npm ci")])
    said = capsys.readouterr().err
    assert "7 installed package(s)" in said and "p4 and 2 more" in said and "npm ci" in said
    assert not green_stamp.stamp_path(start.tree).exists()
    green_stamp.record(start, [])
    assert green_stamp.stamp_path(start.tree).exists()


def test_the_real_interpreter_can_be_asked():
    held = installs.python_drift(sys.executable)
    assert not [entry for entry in held if "could not list" in entry], held
