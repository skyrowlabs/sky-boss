"""The lane drainers stand down without an agent, and open a draft PR only from a commit."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lanes import LANES_BY_KEY  # noqa: E402
from scripts.output import EXIT_REFUSED  # noqa: E402
from scripts.reporting import agent_runner, drain  # noqa: E402

DRAIN = drain.Drain(job_key="agent-task", lane_key="task")
LABEL = LANES_BY_KEY["task"].label


class World:
    """`gh`, `git` and the agent, answered from fields; every call is recorded."""

    def __init__(self, issues=None, heads=(), gh_ok=True, agent_commits=True, reply="done", agent_code=0):
        self.issues, self.heads, self.gh_ok, self.agent_commits = issues or [], list(heads), gh_ok, agent_commits
        self.reply, self.agent_code = reply, agent_code
        self.head, self.calls, self.agent_ran = "aaa", [], False
        self.recorded: list = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        out, code = "", 0
        if argv[:3] == ["gh", "issue", "list"]:
            out, code = json.dumps(self.issues), 0 if self.gh_ok else 1
        elif argv[:3] == ["gh", "issue", "view"]:
            found = [each for each in self.issues if str(each["number"]) == argv[3]]
            out, code = (json.dumps(found[0]), 0) if found and self.gh_ok else ("", 1)
        elif argv[:3] == ["gh", "pr", "list"]:
            out = json.dumps([{"headRefName": h} for h in self.heads])
        elif argv[:2] == ["git", "rev-parse"]:
            out = self.head
        elif argv[0] == "agent":
            self.agent_ran = True
            if self.agent_commits:
                self.head = chr(ord(self.head[0]) + 1) * 3
            result = {"result": self.reply, "total_cost_usd": 1.5, "num_turns": 7, "usage": {"input_tokens": 4}}
            out, code = json.dumps(result), self.agent_code
        return subprocess.CompletedProcess(argv, code, out, "")


@pytest.fixture
def world(monkeypatch):
    def install(**kwargs):
        made = World(**kwargs)
        monkeypatch.setattr(drain.shellout, "run", made)
        monkeypatch.setattr(agent_runner, "current_branch", lambda: "main")
        monkeypatch.setattr(agent_runner, "tree_is_clean", lambda: True)
        monkeypatch.setattr(agent_runner, "agent_argv", lambda prompt: ["agent", prompt])
        monkeypatch.setattr(drain.run_ledger, "record", made.recorded.append)
        monkeypatch.setattr(drain, "ISSUES_PER_RUN", {})
        monkeypatch.setattr(agent_runner.shutil, "which", lambda name: name)
        return made

    return install


def issue(number, comments=0):
    body = [{"body": drain.ATTEMPT_MARKER}] * comments
    raw = {"number": number, "title": f"t{number}", "body": "b", "createdAt": f"2026-01-0{number}", "comments": body}
    return {**raw, "state": "OPEN", "labels": [{"name": LABEL}], "url": f"https://github.com/o/r/issues/{number}"}


def drafted(made):
    """The head branch of every pull request opened, in order."""
    return [c[c.index("--head") + 1] for c in made.calls if c[:3] == ["gh", "pr", "create"]]


def test_an_empty_lane_is_declined_without_an_agent(world):
    made = world()
    assert drain.run(DRAIN, base_branch="main") == 0
    assert not made.agent_ran and [r.outcome for r in made.recorded] == ["declined"]


def test_an_unreadable_lane_fails_rather_than_reading_as_empty(world):
    made = world(issues=[issue(1)], gh_ok=False)
    assert drain.run(DRAIN, base_branch="main") == 1
    assert not made.agent_ran and made.recorded[0].outcome == "failed"


def test_an_issue_with_an_open_draft_or_spent_attempts_is_skipped(world):
    made = world(issues=[issue(1), issue(2, comments=drain.MAX_ATTEMPTS)], heads=[drain.branch_for(DRAIN, 1)])
    drain.run(DRAIN, base_branch="main")
    assert not made.agent_ran and made.recorded[0].outcome == "declined"
    assert "parked after 3 attempts: #2 " in made.recorded[0].reason and "#1" not in made.recorded[0].reason


def test_a_parked_issue_is_named_beside_the_one_worked(world, capsys):
    made = world(issues=[issue(1, comments=drain.MAX_ATTEMPTS), issue(2)])
    drain.run(DRAIN, base_branch="main")
    assert drafted(made) == [drain.branch_for(DRAIN, 2)]
    printed = capsys.readouterr()
    assert "parked after 3 attempts: #1 " in printed.out + printed.err


def test_an_agent_this_host_cannot_start_spends_no_attempt(world, monkeypatch):
    made = world(issues=[issue(1), issue(2)])
    monkeypatch.setattr(agent_runner.shutil, "which", lambda name: None)
    assert drain.run(DRAIN, base_branch="main") == 0
    assert [(r.outcome, r.agent_ran) for r in made.recorded] == [("declined", False)]
    assert "not on PATH" in made.recorded[0].reason
    assert not any(c[:3] == ["gh", "issue", "comment"] or c[:2] == ["git", "switch"] for c in made.calls)


def test_a_dry_run_names_the_issue_and_records_nothing(world, monkeypatch):
    monkeypatch.setenv(agent_runner.DRY_RUN_ENV, "1")
    made = world(issues=[issue(3)])
    assert drain.run(DRAIN, base_branch="main") == 0
    assert not made.agent_ran and made.recorded == []


def test_a_commit_becomes_a_draft_pr_on_the_lanes_branch(world):
    made = world(issues=[issue(2), issue(1)])
    assert drain.run(DRAIN, base_branch="main") == 0
    created = next(c for c in made.calls if c[:3] == ["gh", "pr", "create"])
    assert "--draft" in created and created[created.index("--head") + 1] == drain.branch_for(DRAIN, 1)
    assert made.recorded[0].outcome == "ok" and made.recorded[0].committed == "bbb"
    assert (made.recorded[0].cost_usd, made.recorded[0].num_turns, made.recorded[0].tokens) == (1.5, 7, 4)


def test_a_clean_exit_with_no_commit_is_declined_with_the_agents_reply(world):
    made = world(issues=[issue(1)], agent_commits=False, reply="Already fixed in 9e92440; stopping.")
    assert drain.run(DRAIN, base_branch="main") == 0
    assert not any(c[:3] == ["gh", "pr", "create"] for c in made.calls)
    assert ["git", "branch", "-D", drain.branch_for(DRAIN, 1)] in made.calls
    comment = next(c for c in made.calls if c[:3] == ["gh", "issue", "comment"])
    assert "Already fixed in 9e92440" in comment[comment.index("--body") + 1]
    assert made.recorded[0].outcome == "declined" and "Already fixed in 9e92440" in made.recorded[0].reason


def test_a_non_zero_exit_is_a_failure_not_a_decline(world):
    made = world(issues=[issue(1)], agent_commits=False, agent_code=1)
    assert drain.run(DRAIN, base_branch="main") == 1
    assert not any(c[:3] == ["gh", "pr", "create"] for c in made.calls)
    assert made.recorded[0].outcome == "failed"
    assert made.recorded[0].agent_ran, "a null seat beside a cost says no agent ran, and one did (sky.vault)"


def test_a_usage_cap_fails_the_run_but_spends_no_attempt(world):
    cap = "You've hit your 5-hour limit \u00b7 resets 7am (America/Chicago)"
    made = world(issues=[issue(1)], agent_commits=False, agent_code=1, reply=cap)
    assert drain.run(DRAIN, base_branch="main") == 1
    assert not any(c[:3] == ["gh", "issue", "comment"] for c in made.calls)
    assert ["git", "branch", "-D", drain.branch_for(DRAIN, 1)] in made.calls
    assert made.recorded[0].outcome == "failed" and "usage cap" in made.recorded[0].reason


def test_an_ordinary_failure_still_spends_an_attempt(world):
    made = world(issues=[issue(1)], agent_commits=False, agent_code=1, reply="the suite is red")
    drain.run(DRAIN, base_branch="main")
    comment = next(c for c in made.calls if c[:3] == ["gh", "issue", "comment"])
    assert drain.ATTEMPT_MARKER in comment[comment.index("--body") + 1]


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "capped"),
    [
        (1, "You\u2019ve hit your weekly limit \u00b7 resets Nov 3, 9am", "", True),
        (1, "", "You've hit your Opus weekly limit \u00b7 resets Mon", True),
        (1, "You've hit your monthly spend limit \u00b7 /usage-credits to raise it", "", True),
        (0, "You've hit your 5-hour limit \u00b7 resets 7am", "", False),
        (1, "The log says You've hit your 5-hour limit \u00b7 resets 7am", "", False),
    ],
)
def test_only_the_cli_s_own_notice_on_a_failed_run_is_a_cap(code, stdout, stderr, capped):
    assert agent_runner.hit_usage_cap(code, stdout, stderr) is capped


def test_each_issues_row_has_its_own_times(world, monkeypatch):
    made = world(issues=[issue(1), issue(2)])
    ticks = iter(range(1, 5))
    monkeypatch.setattr(drain.run_ledger, "now", lambda: str(next(ticks)))
    drain.run(DRAIN, base_branch="main")
    assert [(r.started, r.finished) for r in made.recorded] == [("1", "2"), ("3", "4")]


def test_a_run_works_the_oldest_issues_up_to_its_limit(world, monkeypatch):
    made = world(issues=[issue(4), issue(2), issue(3), issue(1)])
    assert drain.run(DRAIN, base_branch="main") == 0
    assert drafted(made) == [drain.branch_for(DRAIN, n) for n in (1, 2, 3)], "three is the default"
    assert [(r.outcome, r.committed) for r in made.recorded] == [("ok", "bbb"), ("ok", "ccc"), ("ok", "ddd")]
    made = world(issues=[issue(1), issue(2)])
    monkeypatch.setattr(drain, "ISSUES_PER_RUN", {DRAIN.job_key: 1})
    drain.run(DRAIN, base_branch="main")
    assert drafted(made) == [drain.branch_for(DRAIN, 1)], "a tree's own limit is honoured"


def test_a_failed_issue_ends_the_run(world):
    made = world(issues=[issue(1), issue(2)], agent_code=1, agent_commits=False)
    assert drain.run(DRAIN, base_branch="main") == 1
    assert [r.outcome for r in made.recorded] == ["failed"]


def test_an_issue_the_agent_declines_does_not_end_the_run(world):
    made = world(issues=[issue(1), issue(2)], agent_commits=False)
    assert drain.run(DRAIN, base_branch="main") == 0
    assert [r.outcome for r in made.recorded] == ["declined", "declined"]


def test_a_run_no_agent_can_start_in_declines_once(world, monkeypatch):
    made = world(issues=[issue(1), issue(2)])
    monkeypatch.setattr(agent_runner, "tool_grants", lambda key: (_ for _ in ()).throw(ValueError("no seat")))
    assert drain.run(DRAIN, base_branch="main") == 0
    assert [r.reason for r in made.recorded] == ["no seat"]


def test_a_seat_with_no_credential_fails_the_run_and_spends_no_attempt(world, monkeypatch):
    from scripts.reporting import jobs

    made = world(issues=[issue(1), issue(2)])
    monkeypatch.setattr(jobs, "SEATS", (*jobs.SEATS, jobs.Seat("team", "a seat", "TEAM_CLAUDE")))
    monkeypatch.setenv(jobs.SEAT_ENV, "team")
    monkeypatch.delenv("TEAM_CLAUDE", raising=False)
    assert drain.run(DRAIN, base_branch="main") == 1
    assert [(r.outcome, "TEAM_CLAUDE" in r.reason) for r in made.recorded] == [("failed", True)]
    assert not made.agent_ran and not any(call[:3] == ["gh", "issue", "comment"] for call in made.calls)


@pytest.mark.parametrize(("elapsed", "worked"), [(0, 2), (drain.RUN_BUDGET_S, 1)])
def test_another_issue_starts_only_when_a_whole_agent_run_fits(world, monkeypatch, elapsed, worked):
    made = world(issues=[issue(1), issue(2)])
    clock = iter([0, elapsed])
    monkeypatch.setattr(drain.time, "monotonic", lambda: next(clock))
    assert drain.run(DRAIN, base_branch="main") == 0
    assert len(drafted(made)) == worked


def test_a_tree_somebody_began_using_mid_run_is_left_alone(world, monkeypatch):
    made = world(issues=[issue(1), issue(2)])
    monkeypatch.setattr(agent_runner, "tree_is_clean", lambda: not drafted(made))
    assert drain.run(DRAIN, base_branch="main") == 0
    assert len(drafted(made)) == 1


def test_an_issue_asked_for_is_worked_alone_and_past_its_attempts(world):
    made = world(issues=[issue(1), issue(2, comments=drain.MAX_ATTEMPTS), issue(3)])
    assert drain.run(DRAIN, issue=2, base_branch="main") == 0
    assert drafted(made) == [drain.branch_for(DRAIN, 2)]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"labels": [{"name": "other"}]}, LABEL),
        ({"state": "CLOSED"}, "not open"),
        ({"url": "https://github.com/o/r/pull/2"}, "pull request"),
        ({"number": 9}, "could not be read"),
    ],
)
def test_an_issue_that_cannot_be_worked_is_refused(world, capsys, change, said):
    made = world(issues=[issue(1), {**issue(2), **change}])
    assert drain.run(DRAIN, issue=2, base_branch="main") == EXIT_REFUSED
    assert not made.agent_ran and made.recorded == []
    printed = capsys.readouterr()
    assert said in printed.out + printed.err


@pytest.mark.parametrize("suffix", ["", "-2"])
def test_a_draft_on_any_of_the_issues_branches_holds_it(world, suffix):
    made = world(issues=[issue(1)], heads=[drain.branch_for(DRAIN, 1) + suffix])
    assert drain.run(DRAIN, issue=1, base_branch="main") == EXIT_REFUSED
    drain.run(DRAIN, base_branch="main")
    assert not made.agent_ran


def test_another_issues_draft_does_not_hold_this_one(world):
    made = world(issues=[issue(1)], heads=[drain.branch_for(DRAIN, 12)])
    drain.run(DRAIN, base_branch="main")
    assert drafted(made) == [drain.branch_for(DRAIN, 1)]


def test_each_issue_starts_from_what_origin_holds_then(tmp_path, monkeypatch):
    """Real git (node-zero, sky.boss): origin moves before the run and again between its two issues."""
    runs, reasons, starts = [], [], []

    def git(cwd, *args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        done = subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    origin, work, other = tmp_path / "origin.git", tmp_path / "work", tmp_path / "other"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    for clone in (work, other):
        git(tmp_path, "clone", "-q", str(origin), str(clone))
        git(clone, "switch", "-q", "-C", "main")
    git(other, "commit", "-q", "--allow-empty", "-m", "first")
    git(other, "push", "-q", "origin", "main")
    git(work, "pull", "-q", "origin", "main")
    behind = git(work, "rev-parse", "HEAD")

    def advance():
        git(other, "commit", "-q", "--allow-empty", "-m", "merged meanwhile")
        git(other, "push", "-q", "origin", "main")
        return git(other, "rev-parse", "HEAD")

    tips = [advance()]

    def run(argv, **kwargs):
        if argv[0] == "agent":
            starts.append(git(work, "rev-parse", "HEAD"))
            git(work, "commit", "-q", "--allow-empty", "-m", "the fix")
            tips.append(advance())
            return subprocess.CompletedProcess(argv, 0, "done", "")
        if argv[0] == "gh":
            out = json.dumps([issue(1), issue(2)]) if argv[1:3] == ["issue", "list"] else "[]"
            return subprocess.CompletedProcess(argv, 0, out, "")
        return subprocess.run(argv, **{**kwargs, "cwd": str(work)})

    monkeypatch.setattr(drain.shellout, "run", run)
    monkeypatch.setattr(agent_runner.shutil, "which", lambda name: name)
    monkeypatch.setattr(agent_runner, "agent_argv", lambda prompt: ["agent"])
    monkeypatch.setattr(drain.run_ledger, "record", lambda row: (runs.append(row.outcome), reasons.append(row.reason)))
    monkeypatch.setattr(drain, "ISSUES_PER_RUN", {})
    assert drain.run(DRAIN, base_branch="main") == 0, reasons
    assert starts == tips[:2] and behind not in starts
    assert git(work, "rev-parse", "main") == behind, "the checkout itself is never moved"
    git(work, "remote", "set-url", "--push", "origin", str(origin))
    monkeypatch.setattr(drain, "free_branch", lambda *_: "agent/task/9")
    git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert drain.run(DRAIN, base_branch="main") == 1 and "could not fetch main" in reasons[-1]


def test_a_leftover_branch_is_stepped_past_and_kept(tmp_path, monkeypatch):
    """Real git: one leftover here, one only on origin, and issue 510's, which is not issue 51's."""

    def git(*args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "--quiet", "-b", "main")
    git("commit", "--quiet", "--allow-empty", "-m", "first")
    git("init", "--quiet", "--bare", "origin.git")
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    base = drain.branch_for(DRAIN, 51)
    monkeypatch.setattr(drain, "PROJECT_ROOT", tmp_path)
    git("branch", f"{base}0")
    assert drain.free_branch(DRAIN, 51) == base
    git("branch", base)
    git("push", "--quiet", "origin", f"main:refs/heads/{base}-2")
    assert drain.free_branch(DRAIN, 51) == f"{base}-3"
    git("remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert drain.free_branch(DRAIN, 51) is None


def test_the_run_uses_the_free_name_throughout(world, monkeypatch):
    made = world(issues=[issue(1)])
    monkeypatch.setattr(drain, "free_branch", lambda *_: "agent/task/1-2")
    drain.run(DRAIN, base_branch="main")
    switched = next(c for c in made.calls if c[:3] == ["git", "switch", "--no-track"])
    assert switched[4] == "agent/task/1-2" and drafted(made) == ["agent/task/1-2"]
    assert ["git", "push", "-u", "origin", "agent/task/1-2"] in made.calls
