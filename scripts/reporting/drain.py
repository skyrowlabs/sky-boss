"""One engine for both capture-lane drainers: each issue on its own branch, as its own draft PR.

`agent_task.py` and `agent_fix.py` are a lane and a binding over this, which is
jam.sense's shape (`jam-sense@6cda3ca04`, `scripts/reporting/agent_fix.py`'s
`Drain` descriptor driving `run_drain`): a second, subtly different drainer is how
a lane gets worked by rules nobody wrote down twice. Ported as a shape, not as
code.

Deterministic first, and that ordering is the cost model. Most nights a lane is
empty, and that is found by a `gh issue list`, never by an agent:

1. The runner's rails: the tree is on the base branch, it is clean, the prompt exists.
2. The queue: open issues under the lane's label, oldest first, minus any with
   an open pull request from this drainer and any that has failed `MAX_ATTEMPTS`
   times; those are named. Unreadable is `failed`, because "I could not look" is not "empty".
   Empty is `declined`, with a ledger row and a heartbeat, and no agent.
3. A dry run (`dev report <key> --dry-run`) stops here: it names the issues it
   would take and records nothing.
4. For each issue, up to `ISSUES_PER_RUN`, the agent works on `agent/<lane>/<issue>`
   and commits there, starting from the base branch origin holds. This module
   pushes that branch and opens the draft PR, so the agent never needs to push.
   Each issue is its own ledger row.
   A clean exit with no commit is `declined`, carrying the agent's reply; a
   non-zero exit is `failed`. A usage cap is `failed` too, but spends no attempt:
   the cap is the account's, and nobody looked at the issue.
5. A failed issue ends the run, and so does a `RUN_BUDGET_S` that could not hold
   another whole agent run. The rest wait for the next run.

`--issue N` is a run of one: that issue instead of the oldest.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lanes import ATTEMPT_MARKER, LANES_BY_KEY, MAX_ATTEMPTS, attempts_spent, source_line  # noqa: E402
from scripts.output import EXIT_REFUSED, fail, line, skip, step  # noqa: E402
from scripts.paths import PROJECT_ROOT  # noqa: E402
from scripts.reporting import agent_runner, run_ledger, shellout  # noqa: E402
from scripts.reporting.jobs import (  # noqa: E402
    DEFAULT_ISSUES_PER_RUN,
    FIX_POLICIES,
    ISSUES_PER_RUN,
    JOBS_BY_KEY,
    SeatError,
)

BRANCH_PREFIX = "agent"

#: Another issue starts only when a whole `AGENT_TIMEOUT_S` still fits in this, so a
#: run ends before the next committing job's slot, an hour on in the shipped registry.
RUN_BUDGET_S = 3000


@dataclass(frozen=True)
class Drain:
    job_key: str
    lane_key: str


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    attempts: int


def _gh(*args: str):
    return shellout.run(["gh", *args], cwd=str(PROJECT_ROOT), capture_output=True, text=True)


def _git(*args: str):
    return shellout.run(["git", *args], cwd=str(PROJECT_ROOT), capture_output=True, text=True)


def branch_for(drain: Drain, number: int) -> str:
    return f"{BRANCH_PREFIX}/{drain.lane_key}/{number}"


def free_branch(drain: Drain, number: int) -> str | None:
    """The issue's branch, or the first of `-2`, `-3`, … not taken; None when origin could not be asked.

    A branch left by a closed draft, or by one that never opened, may hold the only
    copy of its commit, so it is stepped past and never reset or force-pushed.
    """
    base = branch_for(drain, number)
    remote = _git("ls-remote", "origin", f"refs/heads/{base}*")
    local = _git("for-each-ref", "--format=%(refname)", f"refs/heads/{BRANCH_PREFIX}/{drain.lane_key}/")
    if remote.returncode != 0 or local.returncode != 0:
        return None
    taken = {row.split()[-1] for row in (remote.stdout + "\n" + local.stdout).splitlines() if row.strip()}
    name, n = base, 1
    while f"refs/heads/{name}" in taken:
        n += 1
        name = f"{base}-{n}"
    return name


def _open_heads() -> set[str] | None:
    """The head branch of every open pull request, or None when GitHub could not be read."""
    prs = _gh("pr", "list", "--state", "open", "--limit", "200", "--json", "headRefName")
    return {pr["headRefName"] for pr in json.loads(prs.stdout or "[]")} if prs.returncode == 0 else None


def _has_draft(drain: Drain, number: int, heads: set[str]) -> bool:
    """Whether an open pull request comes from any branch `free_branch` could have named for this issue."""
    ours = re.compile(re.escape(branch_for(drain, number)) + r"(-\d+)?")
    return any(ours.fullmatch(head) for head in heads)


def _issue(raw: dict) -> Issue:
    return Issue(raw["number"], raw.get("title", ""), raw.get("body") or "", attempts_spent(raw))


def named(drain: Drain, number: int) -> Issue | str:
    """The issue asked for by number, or why it cannot be worked.

    Spent attempts do not refuse it: the limit stops an unattended retry, and
    this is a request.
    """
    label = LANES_BY_KEY[drain.lane_key].label
    viewed = _gh("issue", "view", str(number), "--json", "number,title,body,state,labels,comments,url")
    heads = _open_heads()
    if viewed.returncode != 0 or heads is None:
        return f"GitHub could not be read: {viewed.stderr.strip()[-300:] or 'no pull request list'}"
    raw = json.loads(viewed.stdout)
    if "/pull/" in raw.get("url", ""):
        return "it is a pull request"
    if raw.get("state") != "OPEN":
        return "it is not open"
    if label not in {each["name"] for each in raw.get("labels") or []}:
        return f"it does not carry the {label} label"
    if _has_draft(drain, number, heads):
        return "it already has an open draft pull request from this job"
    return _issue(raw)


def queue(drain: Drain) -> list[Issue] | None:
    """The lane's issues with no open draft, oldest first, or None when GitHub could not be read.

    Issues whose attempts are spent are in it: `run` works none of them, and names them.
    """
    label = LANES_BY_KEY[drain.lane_key].label
    listed = _gh(
        "issue",
        "list",
        "--label",
        label,
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        "number,title,body,createdAt,comments",
    )
    heads = _open_heads()
    if listed.returncode != 0 or heads is None:
        return None
    raws = sorted(json.loads(listed.stdout or "[]"), key=lambda i: i.get("createdAt", ""))
    return [_issue(raw) for raw in raws if not _has_draft(drain, raw["number"], heads)]


def prompt_for(drain: Drain, issue: Issue, branch: str) -> str | None:
    job = JOBS_BY_KEY[drain.job_key]
    prompt_file = agent_runner.PROMPTS / f"{job.module}.md"
    if not prompt_file.exists():
        return None
    return "\n".join(
        [
            prompt_file.read_text(encoding="utf-8"),
            "",
            "---",
            "",
            f"## Your fix policy: `{job.fix_policy}` — {FIX_POLICIES[job.fix_policy]}",
            "",
            f"You are on branch `{branch}`. Commit your change there, with `Fixes-issue: #{issue.number}`",
            "in the message. Do not push, open a pull request or switch branches: the job does that.",
            "",
            f"## Issue #{issue.number}: {issue.title}",
            "",
            f"Earlier attempts: {issue.attempts}. The lane stops retrying at {MAX_ATTEMPTS}.",
            "",
            issue.body[:50_000],
        ]
    )


def _finisher(job, branch: str):
    """One issue's `finish(outcome, ...)`, which writes its ledger row, and the spend that row carries."""
    started = run_ledger.now()
    spent: dict = {}

    def finish(outcome: str, reason: str = "", committed: str | None = None, ran: bool = False) -> int:
        if agent_runner.dry_run():
            skip(f"{job.key} (dry run, nothing recorded): {reason or outcome}")
            return 0
        run_ledger.record(
            run_ledger.Run(
                job=job.key,
                outcome=outcome,
                started=started,
                finished=run_ledger.now(),
                branch=branch,
                agent_ran=ran,
                committed=committed,
                reason=reason,
                **spent,
            )
        )
        agent_runner.heartbeat(os.environ.get(job.heartbeat_var or ""), "down" if outcome == "failed" else "up")
        (skip if outcome == "declined" else line)(f"{job.key} {outcome}: {reason or committed}")
        return 1 if outcome == "failed" else 0

    return finish, spent


def _off_base(branch: str, base_branch: str) -> str:
    """Why no agent may start in this tree, or empty when one may."""
    if branch != base_branch:
        return f"tree is on '{branch}', not '{base_branch}'"
    return "" if agent_runner.tree_is_clean() else "the tree has uncommitted changes that belong to somebody"


def _parked(job_key: str, issues: list[Issue]) -> str:
    """The clause naming issues whose attempts are spent, or empty: a parked lane must not read as an empty one."""
    if not issues:
        return ""
    numbers = ", ".join(f"#{each.number}" for each in issues)
    retry = f"`./dev report {job_key} --issue <n>`"
    return f"; parked after {MAX_ATTEMPTS} attempts: {numbers} ({retry} retries one)"


def run(drain: Drain, *, issue: int | None = None, base_branch: str = "develop") -> int:
    """Work the lane's oldest issues, or only `issue`, which is refused with exit 2 when it cannot be worked."""
    job = JOBS_BY_KEY[drain.job_key]
    branch = agent_runner.current_branch() or ""
    finish, spent = _finisher(job, branch)
    lane = LANES_BY_KEY[drain.lane_key].label
    parked = ""

    held = _off_base(branch, base_branch)
    if issue is not None:
        found = held or named(drain, issue)
        if isinstance(found, str):
            fail(f"{job.key} cannot work #{issue}: {found}")
            return EXIT_REFUSED
        issues: list[Issue] | None = [found]
    else:
        if held:
            return finish("declined", held)
        issues = queue(drain)
        if issues is None:
            return finish("failed", "GitHub could not be read, so the lane's state is unknown")
        parked = _parked(job.key, [each for each in issues if each.attempts >= MAX_ATTEMPTS])
        issues = [each for each in issues if each.attempts < MAX_ATTEMPTS]
    if not issues:
        return finish("declined", f"the {lane} lane has nothing workable{parked}")
    issues = issues[: ISSUES_PER_RUN.get(job.key, DEFAULT_ISSUES_PER_RUN)]
    if agent_runner.dry_run():
        would = "; ".join(f"#{each.number}: {each.title}" for each in issues)
        return finish("declined", f"would work {would}{parked}")
    if parked:
        skip(f"{job.key}{parked}")

    begun = time.monotonic()
    for at, each in enumerate(issues):
        if at:
            stop = _off_base(agent_runner.current_branch() or "", base_branch)
            if time.monotonic() - begun + agent_runner.AGENT_TIMEOUT_S > RUN_BUDGET_S:
                stop = f"another agent run might not fit in {RUN_BUDGET_S}s"
            if stop:
                skip(f"{job.key} stopped after {at} of {len(issues)} issues: {stop}")
                return 0
            finish, spent = _finisher(job, branch)
        code = _work(drain, each, finish, spent, base_branch)
        # Nothing spent is no agent run: the reason is this tree's, and the next issue would meet it too.
        if code or not spent:
            return code
    return 0


def _work(drain: Drain, issue: Issue, finish, spent: dict, base_branch: str) -> int:
    """The agent's half: branch, run, comment the attempt, and open the draft PR."""
    job = JOBS_BY_KEY[drain.job_key]
    work_branch = free_branch(drain, issue.number)
    if work_branch is None:
        return finish("failed", f"#{issue.number}: origin's branches could not be listed, so none was named")
    prompt = prompt_for(drain, issue, work_branch)
    if prompt is None:
        return finish("declined", f"no prompt for {job.module}; the fix policy is resolved from its name")
    try:
        argv = agent_runner.agent_argv(prompt) + agent_runner.tool_grants(job.key)
        env = agent_runner.agent_env(job.key)
    except ValueError as error:  # an identity that cannot run is a failure: no later run fixes it
        return finish("failed" if isinstance(error, SeatError) else "declined", str(error))
    if agent_runner.unrunnable(argv):
        return finish("declined", agent_runner.unrunnable(argv))

    # Fetched for every issue, and never merged into the checkout: a draft starts from what
    # origin holds now, and carries no commit this checkout has not pushed.
    start = f"refs/remotes/origin/{base_branch}"
    fetched = _git("fetch", "origin", f"+refs/heads/{base_branch}:{start}")
    if fetched.returncode != 0:
        return finish("failed", f"could not fetch {base_branch} from origin: {fetched.stderr.strip()[-300:]}")
    head_before = _git("rev-parse", start).stdout.strip()
    if _git("switch", "--no-track", "-c", work_branch, start).returncode != 0:
        return finish("failed", f"could not create {work_branch}")
    step(f"{job.key}: #{issue.number} on {work_branch}")
    ran = shellout.run(
        argv,
        input=agent_runner.agent_stdin(prompt),
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=agent_runner.AGENT_TIMEOUT_S,
        env=env,
    )
    spent.update(agent_runner.usage(ran.stdout))
    head_after = _git("rev-parse", "HEAD").stdout.strip()
    # A clean exit with no commit is the agent stopping as its prompt allows
    # ("already fixed", "cannot reproduce"), so its reply is the verdict and is kept.
    stopped = ran.returncode == 0 and head_after == head_before
    reply = (agent_runner.said(ran.stdout).strip() or "(the agent said nothing)") if stopped else ""
    comment = (
        f"{ATTEMPT_MARKER}\nAttempt {issue.attempts + 1} (the lane stops at {MAX_ATTEMPTS}) by `{job.key}`; "
        f"agent exit {ran.returncode}, {'committed' if head_after != head_before else 'no commit'}."
    )
    if stopped:
        comment += "\n\nThe agent stopped without committing, and said:\n\n> " + reply[:3000].replace("\n", "\n> ")
    capped = agent_runner.hit_usage_cap(ran.returncode, ran.stdout, ran.stderr)
    if not capped:
        _gh("issue", "comment", str(issue.number), "--body", comment)
    if not agent_runner.tree_is_clean():
        return finish("failed", f"the agent left uncommitted changes on {work_branch}; left for a person", ran=True)
    if ran.returncode != 0 or head_after == head_before:
        _git("switch", base_branch)
        _git("branch", "-D", work_branch)
        if stopped:
            return finish("declined", f"#{issue.number}: the agent stopped without a commit: {reply[:300]}", ran=True)
        if capped:
            return finish("failed", f"#{issue.number}: stopped by the usage cap; no attempt spent", ran=True)
        said = ran.stderr.strip()[-300:] or "exited non-zero"
        return finish("failed", f"#{issue.number}: the agent {said}", ran=True)

    pushed = _git("push", "-u", "origin", work_branch)
    opened = (
        pushed.returncode == 0
        and _gh(
            "pr",
            "create",
            "--draft",
            "--base",
            base_branch,
            "--head",
            work_branch,
            "--title",
            issue.title,
            "--body",
            f"Closes #{issue.number}\n\n{source_line(job.key)}",
        ).returncode
        == 0
    )
    _git("switch", base_branch)
    if not opened:
        return finish(
            "failed",
            f"#{issue.number}: committed on {work_branch}, but the draft PR was not opened",
            committed=head_after[:7],
            ran=True,
        )
    return finish("ok", f"#{issue.number}: draft PR from {work_branch}", committed=head_after[:7], ran=True)
