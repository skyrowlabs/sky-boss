"""The holds record stays between its rules, and each release condition gives one of four answers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.allowlist import STALE_ADVICE, conditions, read, stale, unconditioned
from scripts.holds import (
    HELD,
    LIFT,
    PERSON,
    UNASKED,
    Asker,
    allowlists,
    evaluate,
    first_tag_with,
    held_pulls,
    recorded,
    skeletor_ref,
)
from scripts.paths import PROJECT_ROOT, SCRIPTS_DIR
from scripts.seams import bounds
from tests.scanning import scanned

pytestmark = pytest.mark.unit

RECORD = SCRIPTS_DIR / "holds_allowlist.yaml"


def gone(key: str, root: Path) -> str | None:
    """Why the hold `key` is stale: its file left the tree."""
    return None if (root / key.partition(":")[0]).exists() else "that file is not in this tree"


def test_the_record_keeps_its_entries_between_its_rules() -> None:
    lines = RECORD.read_text(encoding="utf-8").splitlines()
    found = bounds(lines)
    assert len(found["opening"]) == 1 and len(found["closing"]) == 1, found
    outside = lines[: found["opening"][0] - 1] + lines[found["closing"][0] :]
    strays = [line for line in outside if line.strip() and not line.lstrip().startswith("#")]
    assert not strays, f"{RECORD.name}: these sit outside the two rules: {strays}"


def test_no_hold_has_outlived_its_file() -> None:
    holds, _ = conditions(read(RECORD))
    found = stale(holds, lambda key: gone(key, PROJECT_ROOT))
    assert not found, "\n".join([*found, STALE_ADVICE])


def test_a_hold_is_stale_only_when_its_file_is_gone(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}\n", encoding="utf-8")
    assert gone("package.json:override", tmp_path) is None
    assert gone("missing.toml:exemption", tmp_path)


def test_every_condition_names_an_entry_in_its_own_file() -> None:
    for path in scanned(allowlists(), "allowlists", least=2):
        assert not unconditioned(read(path)), f"{path.name}: a releases_when needs its own `path:label: reason` entry"


def test_a_condition_is_split_from_the_entries_by_its_last_segment() -> None:
    entries = {"a.toml:x": "why", "a.toml:x:releases_when": "true", "b.toml": "why", "b.toml:releases_when": "false"}
    assert conditions(entries) == ({"a.toml:x": "why", "b.toml": "why"}, {"a.toml:x": "true", "b.toml": "false"})
    assert unconditioned({"a.toml:y:releases_when": "ruling"}) == ["a.toml:y"]


def test_conditions_are_read_from_every_allowlist(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts" / "a_allowlist.yaml").write_text('a:x: why\na:x:releases_when: "true"\n', encoding="utf-8")
    (tmp_path / "tests" / "b_allowlist.yaml").write_text("b:y: why\nb:y:releases_when: ruling\n", encoding="utf-8")
    assert recorded(tmp_path) == {"a:x": "true", "b:y": "ruling"}


@pytest.mark.parametrize(
    ("command", "state"), [("true", LIFT), ("false", HELD), ("exit 3", UNASKED), ("no-such-tool-here", UNASKED)]
)
def test_a_command_answers_lift_held_or_could_not_ask(tmp_path: Path, command: str, state: str) -> None:
    verdict = evaluate("a:x", command, tmp_path)
    assert verdict.state == state and verdict.host and command in verdict.detail


def test_a_ruling_waits_on_a_person_and_runs_nothing(tmp_path: Path) -> None:
    assert evaluate("a:x", "ruling", tmp_path, ask=lambda *_: pytest.fail("asked")).state == PERSON


def _github(tags: list[str], contains_from: str | None, state: str = "closed", commit: str = "c0ffee1234") -> Asker:
    """A stub for `gh api`: `ref` contains the commit when it is `contains_from` or a later tag."""
    order = {tag: i for i, tag in enumerate(tags)}

    def ask(path: str, _jq: str) -> str | None:
        if path.endswith("/timeline?per_page=100"):
            return commit
        if "/compare/" in path:
            ref = path.rsplit("...", 1)[1]
            inside = contains_from is not None and order.get(ref, len(tags)) >= order[contains_from]
            return "ahead" if inside else "behind"
        if path.startswith("repos/o/skeletor/tags"):
            return "\n".join(tags)
        return state

    return ask


def _tree(tmp_path: Path, ref: str) -> Path:
    (tmp_path / ".skeletor.json").write_text(json.dumps({"skeletor_ref": ref}), encoding="utf-8")
    return tmp_path


def test_an_open_issue_holds(tmp_path: Path) -> None:
    ask = _github(["v1.0.0"], None, state="open")
    assert evaluate("a:x", "o/skeletor#13", _tree(tmp_path, "v1.0.0"), ask).state == HELD


def test_a_closed_issue_holds_until_the_trees_ref_contains_the_close(tmp_path: Path) -> None:
    tags = ["v1.0.0", "v1.1.0", "v1.2.0", "v1.10.0"]
    behind = evaluate("a:x", "o/skeletor#13", _tree(tmp_path, "v1.0.0"), _github(tags, "v1.2.0"))
    assert behind.state == HELD and "ships in v1.2.0; upgrade to take it" in behind.detail
    unreleased = evaluate("a:x", "o/skeletor#13", _tree(tmp_path, "v1.0.0"), _github(tags, None))
    assert unreleased.state == HELD and "not yet released" in unreleased.detail
    taken = evaluate("a:x", "o/skeletor#13", _tree(tmp_path, "v1.10.0"), _github(tags, "v1.2.0"))
    assert taken.state == LIFT


def test_the_first_tag_is_found_in_version_order_not_text_order() -> None:
    tags = ["v1.10.0", "v1.2.0", "v1.9.0", "v0.9.0"]
    ask = _github(sorted(tags, key=lambda t: tuple(map(int, t[1:].split(".")))), "v1.9.0")
    assert first_tag_with("o/skeletor", "c0ffee1234", ask) == "v1.9.0"


def test_an_issue_gh_cannot_read_is_could_not_ask(tmp_path: Path) -> None:
    assert evaluate("a:x", "o/skeletor#13", _tree(tmp_path, "v1.0.0"), lambda *_: None).state == UNASKED


def test_a_described_ref_is_compared_by_its_commit(tmp_path: Path) -> None:
    assert skeletor_ref(_tree(tmp_path, "v1.0.0-3-gabc1234-dirty") / ".skeletor.json") == "abc1234"
    assert skeletor_ref(_tree(tmp_path, "v1.0.0") / ".skeletor.json") == "v1.0.0"


def test_an_issue_closed_by_hand_waits_on_a_person(tmp_path: Path) -> None:
    ask = _github(["v1.0.0"], None, commit="null")
    assert evaluate("a:x", "o/skeletor#13", _tree(tmp_path, "v1.0.0"), ask).state == PERSON


def test_a_close_on_an_earlier_page_of_the_timeline_is_still_found(tmp_path: Path) -> None:
    ask = _github(["v1.0.0"], "v1.0.0", commit="c0ffee1234\nnull")
    assert evaluate("a:x", "o/skeletor#13", _tree(tmp_path, "v1.0.0"), ask).state == LIFT


def test_a_hold_names_its_pull_request_and_the_segment_is_no_hold_itself(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    record = 'package.json:vite: "waits on the plugin"\npackage.json:vite:pr: "#43"\nx:y:pr: "#9"\nx:z:pr: soon\n'
    (tmp_path / "scripts" / "holds_allowlist.yaml").write_text(record, encoding="utf-8")
    entries = read(tmp_path / "scripts" / "holds_allowlist.yaml")
    assert conditions(entries)[0] == {"package.json:vite": "waits on the plugin"}
    assert held_pulls(tmp_path) == {43: ("package.json:vite", "waits on the plugin")}
    assert unconditioned(entries) == ["x:y"]
