"""Run a headless agent over collected data, and hold the rails around it.

Each job is two stages, and keeping them separate is the whole design:

* **Collection** is deterministic Python with no dependencies. It gathers facts.
  It is cheap, it is testable, and it produces the same answer twice.
* **Triage** is a headless agent that reads those facts, makes the calls a
  script cannot, and writes a report.

A job that skips the collection stage and asks an agent to go and look produces
a different answer every night, and none of them are reproducible.

The rails here exist because each was once absent:

* **A job that cannot read its tree does not guess.** It declines, records why,
  and still pings its heartbeat — an executed-and-declined job must stay
  distinguishable from a dead cron.
* **The prompt is a file, named after the module.** That is how the fix policy
  is resolved, and it means a prompt change is a reviewable diff.
* **`fix_policy` is passed to the agent explicitly.** An agent that does not
  know its blast radius will pick one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# Bootstrap only: put the package on sys.path so `scripts.paths` — which
# owns every path below — can be imported. See scripts/paths.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lanes import LANES, SOURCE_ENV, source_line  # noqa: E402
from scripts.output import line, skip, step  # noqa: E402
from scripts.paths import PROJECT_ROOT  # noqa: E402
from scripts.reporting import run_ledger, shellout  # noqa: E402
from scripts.reporting.jobs import (  # noqa: E402
    AGENT_TOOLS,
    AUTO_PUSH,
    FIX_POLICIES,
    JOBS_BY_KEY,
    SINK_QUEUE,
    SeatError,
    seat_env,
)

PROMPTS = Path(__file__).resolve().parent / "prompts"


#: How long an agent may run before it is killed. A job that hangs holds the
#: tree, and the next job in the grid then runs against a tree somebody else is
#: mid-write in — so the timeout protects the schedule, not just this job.
AGENT_TIMEOUT_S = 900

#: What must pass before the runner pushes, and how long each step may take. The
#: full check, because the tree's pre-push hook wants that tree stamped.
PRE_PUSH = ["./dev", "check", "pre-push"]
PRE_PUSH_TIMEOUT_S = 900
PUSH_TIMEOUT_S = 120

#: The headless agent, as an argv. The default reads the prompt on stdin, because
#: one argv word above 128 KiB fails with E2BIG on Linux (skeletor#16); an
#: override names `{prompt}` instead. Executed directly, never through a shell.
#:
#: One invocation, and it is the tested one. Other agents run headless too —
#: `codex exec`, `cursor-agent -p`, `aider --message … --yes` — and this is
#: deliberately not a table of them, because **nothing here can test one**. An
#: adapter is only correct if it satisfies the contract below, and one that
#: quietly does not is worse than no support at all: it fails unattended, at
#: 03:15, in the one place the failure is invisible.
#: The token replaced with the prompt. Defined once and never spelled again —
#: including in the error below, where writing it literally inside an f-string
#: would double the braces and make skeletor's own renderer read it as a
#: scaffold placeholder. It refuses unknown ones, which is how this was caught.
PROMPT_TOKEN = "{prompt}"

DEFAULT_AGENT_CMD = "claude -p --permission-mode acceptEdits --output-format json"

#: Linux's MAX_ARG_STRLEN: the largest single argv word an override may carry.
ARG_MAX_BYTES = 128 * 1024

#: The collected data a prompt may carry. Over it the run declines rather than cut,
#: since a cut mid-JSON hands the agent data that does not parse.
COLLECTED_MAX = 200_000

#: Override with a full argv template:
#:     SB_AGENT_CMD='some-agent run --yes {prompt}'
#:
#: ## The contract an adapter must satisfy
#:
#: **Exit zero if and only if the agent ran and did the work.** Not "the process
#: started", not "the model replied". `run_ledger.py` records `ok` on a zero
#: exit, and its central rail is that a job whose agent never ran must not report
#: `ok` — a collection stage that succeeded and a triage stage that never started
#: look identical from outside, and the second is a job that has quietly stopped
#: working. An agent that exits 0 after refusing the task inverts that rail, and
#: the ledger then reports health it has no evidence for.
#:
#: **It must take the whole prompt as one argument**, which caps it at 128 KiB;
#: a longer prompt is declined. An agent that reads stdin needs a wrapper script.
#:
#: **It must confine itself to the fix policy in the prompt.**
#: `--permission-mode acceptEdits` is how Claude allows edits without allowing
#: everything; an adapter with no equivalent must supply one, or the blast radius
#: the prompt describes is a suggestion rather than a bound.
AGENT_CMD_VAR = "SB_AGENT_CMD"

#: Set by `dev report <key> --dry-run`. Every job then runs its deterministic
#: stage, says what its agent stage would do, and records nothing: a round can run
#: every job in every tree without spending a token or writing a ledger row.
DRY_RUN_ENV = "SB_DRY_RUN"


def dry_run() -> bool:
    return os.environ.get(DRY_RUN_ENV) == "1"


def usage(stdout: str) -> dict:
    """What the agent spent, from Claude's `--output-format json` result.

    None for each field the output does not carry: an adapter printing text has
    an unmeasured cost, which a 0 would misreport as free.
    """
    try:
        result = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
    except ValueError:
        result = {}
    result = result if isinstance(result, dict) else {}
    cost = result.get("total_cost_usd", result.get("cost_usd"))
    counts = [n for n in (result.get("usage") or {}).values() if isinstance(n, int)]
    return {
        "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
        "num_turns": result["num_turns"] if isinstance(result.get("num_turns"), int) else None,
        "tokens": sum(counts) if counts else None,
    }


def refused(stdout: str) -> list[str]:
    """The tools the agent was refused, from Claude's JSON result's `permission_denials`."""
    try:
        result = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
    except ValueError:
        return []
    denials = result.get("permission_denials") if isinstance(result, dict) else None
    return [str(d.get("tool_name", "?")) for d in denials if isinstance(d, dict)] if isinstance(denials, list) else []


def said(stdout: str) -> str:
    """The agent's reply: the `result` field of a JSON result, else stdout as printed."""
    if not stdout.strip():
        return stdout
    try:
        result = json.loads(stdout.strip().splitlines()[-1])
    except ValueError:
        return stdout
    return result["result"] if isinstance(result, dict) and isinstance(result.get("result"), str) else stdout


#: Claude's own usage-cap notice, anchored to a whole line so an agent quoting it
#: mid-sentence does not match.
_USAGE_CAP_LINE = re.compile(
    r"^\s*you['\u2019]ve hit your (?:[\w-]+ ){0,4}limit\s*\u00b7\s*(?:resets\b|/usage-credits\b)",
    re.IGNORECASE | re.MULTILINE,
)


def hit_usage_cap(returncode: int, stdout: str, stderr: str) -> bool:
    """Did the account's usage cap stop this run, rather than the work it was given?

    Only a non-zero exit counts. An adapter that words its cap differently reads as
    an ordinary failure.
    """
    return returncode != 0 and any(_USAGE_CAP_LINE.search(text or "") for text in (said(stdout or ""), stderr))


def agent_argv(prompt: str) -> list[str]:
    """The command to run, with the prompt substituted in.

    Raises rather than guessing. A template with no `{prompt}` token would run
    the agent with no instruction at all — the failure that looks most like
    success, because the process starts, exits 0, and the ledger records `ok`
    for a job that was never asked to do anything.
    """
    template = os.environ.get(AGENT_CMD_VAR)
    if not template:
        return shlex.split(DEFAULT_AGENT_CMD)
    tokens = shlex.split(template)
    if not tokens:
        raise ValueError(f"{AGENT_CMD_VAR} is set but empty")
    if not any(PROMPT_TOKEN in token for token in tokens):
        raise ValueError(
            f"{AGENT_CMD_VAR}={template!r} has no {PROMPT_TOKEN} token — the agent "
            "would run with no instruction and still exit 0"
        )
    if len(prompt.encode("utf-8")) >= ARG_MAX_BYTES:
        raise ValueError(
            f"{AGENT_CMD_VAR} passes the prompt as one argument, and at {len(prompt.encode('utf-8'))} bytes "
            f"it is over the {ARG_MAX_BYTES} a single argument may hold"
        )
    return [token.replace(PROMPT_TOKEN, prompt) for token in tokens]


def unrunnable(argv: list[str]) -> str:
    """Why this host cannot start the agent, or empty when it can. Asked before anything is branched or commented."""
    found = shutil.which(argv[0])
    return "" if found else f"`{argv[0]}` is not on PATH (cron does not give you your login PATH)"


def build_prompt(instructions: str, policy: str, collected: dict) -> str:
    """The job's prompt file, its fix policy, and the collected data; raises when the data is over `COLLECTED_MAX`."""
    body = json.dumps(collected, indent=2, default=str)
    if len(body) > COLLECTED_MAX:
        raise ValueError(f"collection too large: {len(body)} characters, over the {COLLECTED_MAX} a prompt carries")
    return "\n".join(
        [
            instructions,
            "",
            "---",
            "",
            f"## Your fix policy: `{policy}` — {FIX_POLICIES[policy]}",
            "",
            "Do not exceed it. If the right fix is outside it, say so in the report and stop;",
            "an unattended change nobody authorised is worse than a finding nobody acted on.",
            "",
            "## Collected data",
            "",
            "```json",
            body,
            "```",
        ]
    )


def agent_stdin(prompt: str) -> str | None:
    """What the agent reads on stdin: the prompt for the default command, nothing for an override."""
    return None if os.environ.get(AGENT_CMD_VAR) else prompt


def tool_grants(job_key: str) -> list[str]:
    """The arguments that grant a job its `AGENT_TOOLS` entry, for the default command only.

    An override names its own agent and owns its whole argv, so nothing is added to it.
    """
    tools = AGENT_TOOLS.get(job_key, ())
    return ["--allowedTools", *tools] if tools and not os.environ.get(AGENT_CMD_VAR) else []


def agent_env(job_key: str) -> dict[str, str]:
    """The agent's environment: ours, run as the resolved seat, plus the job every capture it files is from.

    The capture command reads it and caps the job; the agent never types it.
    """
    return {**os.environ, **seat_env(), SOURCE_ENV: job_key}


def heartbeat(url: str | None, status: str = "up") -> None:
    """Ping the dead-man switch.

    Pinged on `declined` as well as `ok`, on purpose. A job that executed and
    correctly chose not to answer is working; only a job that did not run at all
    should read as dead. Conflating the two means every legitimate decline pages
    somebody.
    """
    if not url:
        return
    try:
        import urllib.request

        urllib.request.urlopen(f"{url}?status={status}", timeout=10).read()
    except Exception:
        # A heartbeat that fails must never fail the job. The monitor noticing a
        # missed ping is the correct outcome here.
        pass


def current_branch() -> str | None:
    result = shellout.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(PROJECT_ROOT), capture_output=True, text=True
    )
    return result.stdout.strip() or None if result.returncode == 0 else None


def tree_is_clean() -> bool:
    return not shellout.run(
        ["git", "status", "--porcelain"], cwd=str(PROJECT_ROOT), capture_output=True, text=True
    ).stdout.strip()


def run_triage(job_key: str, collect: Callable[[], dict] | dict, *, base_branch: str = "develop") -> int:
    """Run one job's agent stage over what `collect` returns.

    Pass the function, not its result: it is called after the rails, and after an
    `AUTO_PUSH` job's fast-forward, so the agent reads data about the commit it starts
    on (node-zero, sky.boss). A dict is what an older job collected before either.
    """
    job = JOBS_BY_KEY[job_key]
    started = run_ledger.now()
    branch = current_branch() or ""

    def decline(reason: str, outcome: str = "declined") -> int:
        skip(f"{job.key} {outcome}: {reason}")
        if dry_run():
            return 0
        run_ledger.record(
            run_ledger.Run(
                job=job.key,
                outcome=outcome,
                started=started,
                finished=run_ledger.now(),
                branch=branch,
                agent_ran=False,
                reason=reason,
            )
        )
        # A decline is up: it executed correctly and chose not to answer.
        heartbeat(os.environ.get(job.heartbeat_var or ""), "down" if outcome == "failed" else "up")
        return 1 if outcome == "failed" else 0

    # ── Rails, before anything expensive ────────────────────────────────
    if branch != base_branch:
        # A job that grades whatever branch the shared tree was sitting on
        # produces a verdict about the wrong code — and the error always
        # flatters the base branch, which is the direction that ships broken.
        return decline(f"tree is on '{branch}', not '{base_branch}' — refusing to grade the wrong code")

    if job.commits and not tree_is_clean():
        # Somebody's uncommitted work is here. An unattended run that resolves
        # an anomaly by stashing or discarding it is worse than one that stops.
        return decline("the tree has uncommitted changes that belong to somebody")

    prompt_file = PROMPTS / f"{job.module}.md"
    if not prompt_file.exists():
        return decline(
            f"no prompt at {prompt_file.relative_to(PROJECT_ROOT)} — the fix policy is resolved from its name"
        )

    if job.key in AUTO_PUSH and not dry_run():
        _follow_up(job, branch)
        _catch_up(branch)
    collected = collect() if callable(collect) else collect
    policy = job.fix_policy
    try:
        prompt = build_prompt(prompt_file.read_text(encoding="utf-8"), policy, collected)
        argv = agent_argv(prompt) + tool_grants(job.key)
    except ValueError as exc:
        return decline(str(exc))
    if dry_run():
        skip(f"{job.key} (dry run, nothing recorded): would run {argv[0]} over {len(prompt)} characters of prompt")
        return 0

    head_before = _head()
    artifact_before = _artifact_hash(job)
    step(f"{job.key}: running {argv[0]} (policy: {policy})")
    try:
        result = subprocess.run(
            argv,
            input=agent_stdin(prompt),
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=AGENT_TIMEOUT_S,
            env=agent_env(job.key),
        )
    except FileNotFoundError:
        return decline(f"`{argv[0]}` is not on PATH (cron does not give you your login PATH)")
    except SeatError as error:
        return decline(str(error), "failed")  # no later run fixes it, so it must page somebody
    except subprocess.TimeoutExpired:
        run_ledger.record(
            run_ledger.Run(
                job=job.key,
                outcome="failed",
                started=started,
                finished=run_ledger.now(),
                branch=branch,
                agent_ran=True,
                reason=f"agent exceeded {AGENT_TIMEOUT_S}s and was killed",
            )
        )
        heartbeat(os.environ.get(job.heartbeat_var or ""), "down")
        return 1

    head_after = _head()
    agent_ran, reason, pull = _settled(job, result, head_before, head_after, artifact_before, branch)
    run_ledger.record(
        run_ledger.Run(
            job=job.key,
            outcome="ok" if agent_ran else "failed",
            started=started,
            finished=run_ledger.now(),
            branch=branch,
            agent_ran=agent_ran,
            committed=head_after if job.commits and head_after != head_before else None,
            findings=(
                _filed_since(job.key, started)
                if job.findings_sink == SINK_QUEUE
                else int(collected.get("finding_count", 0) or 0)
            ),
            reason=reason,
            pull=pull,
            **usage(result.stdout),
        )
    )
    heartbeat(os.environ.get(job.heartbeat_var or ""), "up" if agent_ran else "down")
    line(said(result.stdout)[-4000:])
    return 0 if agent_ran else 1


def _outcome(job, result, head_moved: bool, artifact_before: str | None) -> tuple[bool, str]:
    """Whether the run did its work, and the reason when it did not."""
    agent_ran = result.returncode == 0
    # `ok` is a claim about the artifact, not the exit code. This recorded `ok`
    # for an agent that exited 0 having written nothing, with `committed` set to
    # whatever HEAD already was, so the heartbeat said up over a report that had
    # stopped changing — measured on a fresh tree with the agent replaced by
    # `true`. HEAD and the artifact are read on both sides of the run; "wrote"
    # is one of them moving, the only thing a run can prove about itself
    # without reading its own output. A job naming no artifact has nothing to
    # prove and keeps the exit code's answer.
    wrote = head_moved or _artifact_hash(job) != artifact_before
    if agent_ran and not wrote and _artifact_hash(job) is not None:
        agent_ran = False
        reason = "agent exited 0 and wrote nothing — neither HEAD nor its artifact moved"
    elif agent_ran and job.commits and not head_moved:
        # A committing job's work is the commit: an artifact written and left behind is
        # a run that was stopped short, often by a refused tool (stash-flow).
        agent_ran = False
        reason = "agent exited 0 and committed nothing, and this job's work is a commit"
    else:
        reason = "" if agent_ran else (result.stderr.strip()[-500:] or "agent exited non-zero")
    return agent_ran, reason


def _settled(job, result, head_before: str, head_after: str, artifact_before: str | None, branch: str):
    """The run's verdict, its reason, and the pull request it opened if it publishes.

    Refusals go on the reason in an `ok` run too, where nothing else would show them.
    """
    agent_ran, reason = _outcome(job, result, head_before != head_after, artifact_before)
    pull = None
    now = current_branch()
    if agent_ran and job.commits and now != branch:
        agent_ran, reason = False, f"agent left the checkout on '{now}', not '{branch}'; the next run would decline"
    elif agent_ran and job.key in AUTO_PUSH:
        problem, note, pull = _publish(job, head_before, head_after, branch)
        agent_ran, reason = not problem, f"committed but not landed: {problem}" if problem else note
    denied = refused(result.stdout)
    notes = [reason] if reason else []
    if denied:
        notes.append(f"it was refused {len(denied)} tool call(s): {', '.join(sorted(set(denied)))}")
    return agent_ran, "; ".join(notes), pull


def _git(*args: str, timeout: int = PUSH_TIMEOUT_S):
    return shellout.run(["git", *args], cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=timeout)


def _gh(*args: str):
    return shellout.run(["gh", *args], cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=PUSH_TIMEOUT_S)


#: `gh` missing, slow, or answering with something that is not JSON.
_UNCOUNTABLE = (OSError, subprocess.TimeoutExpired, ValueError)


def _filed_since(job_key: str, started: str) -> int | None:
    """How many captures `job_key`'s agent filed since `started`; `None` when `gh` could not say.

    Read back by the attribution line every capture carries, across every lane, so
    an issue with two lane labels counts once. `None`, never 0: "could not count"
    and "found none" are different answers (breeze-brain, 2026-11-08).
    """
    filed: set[int] = set()
    for lane in LANES:
        try:
            listed = _gh(
                "issue", "list", "--label", lane.label, "--state", "all",
                "--search", f"created:>={started[:10]}", "--limit", "200",
                "--json", "number,body,createdAt",
            )  # fmt: skip
            issues = json.loads(listed.stdout or "[]") if listed.returncode == 0 else None
        except _UNCOUNTABLE:
            issues = None
        if not isinstance(issues, list):
            return None
        filed |= {
            issue["number"]
            for issue in issues
            if source_line(job_key) in (issue.get("body") or "") and (issue.get("createdAt") or "") >= started
        }
    return len(filed)


def _catch_up(branch: str) -> None:
    """Fast-forward the checkout to what merged since the last run. A failure is the publish check's to name."""
    if _git("fetch", "origin", branch).returncode == 0:
        _git("merge", "--ff-only", f"origin/{branch}")


def _unlandable(job, head_before: str, head_after: str, branch: str) -> str:
    """Why this commit may not leave the checkout, or empty when it may."""
    changed = _git("diff", "--name-only", head_before, head_after).stdout.split()
    if changed != [job.writes]:
        return f"the commit touches more than {job.writes}: {', '.join(changed) or 'nothing'}"
    checked = shellout.run(PRE_PUSH, cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=PRE_PUSH_TIMEOUT_S)
    if checked.returncode != 0:
        return f"`{' '.join(PRE_PUSH)}` exited {checked.returncode}: {checked.stdout.strip()[-300:]}"
    fetched = _git("fetch", "origin", branch)
    if fetched.returncode != 0:
        return f"`git fetch` failed: {fetched.stderr.strip()[-300:]}"
    if _git("merge-base", "--is-ancestor", head_before, f"origin/{branch}").returncode != 0:
        return f"'{branch}' holds commits origin does not, and a pull request would carry them"
    return ""


def _close_earlier(job, topic: str) -> list[str]:
    """Close this job's older pull requests, which a new report replaces. Returns their numbers."""
    listed = _gh("pr", "list", "--state", "open", "--json", "number,headRefName")
    closed = []
    for pull in json.loads(listed.stdout or "[]") if listed.returncode == 0 else []:
        if pull["headRefName"].startswith(f"report/{job.key}-") and pull["headRefName"] != topic:
            number = str(pull["number"])
            if _gh("pr", "close", number, "--delete-branch", "--comment", f"Replaced by {topic}.").returncode == 0:
                closed.append(f"#{number}")
    return closed


#: A check conclusion (or a status's state) that keeps auto-merge from firing.
_FAILED_CHECK = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}


def _follow_up(job, branch: str) -> None:
    """Append a `failed` row when the last report pull request closed unmerged or its checks failed.

    A row of its own: the ledger is append-only, and the verdict is about an
    earlier run. Merged, still pending, unreadable, or already followed up: nothing.
    """
    rows = run_ledger.runs_of(job.key)
    found = run_ledger.last_opened(rows)
    if found is None:
        return
    at, url = found
    if any(url in (row.get("reason") or "") for row in rows[at + 1 :]):
        return
    viewed = _gh("pr", "view", url, "--json", "state,statusCheckRollup")
    try:
        pull = json.loads(viewed.stdout) if viewed.returncode == 0 else None
    except ValueError:
        return
    if not isinstance(pull, dict):
        return
    failed = [
        check.get("name") or check.get("context") or "?"
        for check in pull.get("statusCheckRollup") or []
        if (check.get("conclusion") or check.get("state")) in _FAILED_CHECK
    ]
    if pull.get("state") == "CLOSED":
        why = "closed without merging"
    elif pull.get("state") == "OPEN" and failed:
        why = f"cannot auto-merge, its checks failed: {', '.join(failed)}"
    else:
        return
    when = run_ledger.now()
    run_ledger.record(
        run_ledger.Run(job=job.key, outcome="failed", started=when, finished=when, branch=branch, reason=f"{url} {why}")
    )


def _publish(job, head_before: str, head_after: str, branch: str) -> tuple[str, str, str | None]:
    """Land the job's commit through a pull request set to auto-merge. Returns (problem, note, url).

    The runner does this, not the agent, so no grant ever includes a push. Only the
    job's own file, never forced. A pushed commit leaves the base branch, which then
    fast-forwards to the merge on the next run.
    """
    problem = _unlandable(job, head_before, head_after, branch)
    if problem:
        return problem, "", None
    topic = f"report/{job.key}-{head_after}"
    pushed = _git("push", "origin", f"HEAD:refs/heads/{topic}")
    if pushed.returncode != 0:
        return f"`git push` refused: {pushed.stderr.strip()[-300:]}", "", None
    _git("reset", "--keep", head_before)
    closed = _close_earlier(job, topic)
    title = _git("log", "-1", "--format=%s", head_after).stdout.strip()
    body = f"The `{job.key}` job's report, opened by its runner."
    opened = _gh("pr", "create", "--base", branch, "--head", topic, "--title", title, "--body", body)
    if opened.returncode != 0:
        return f"`gh pr create` failed, the commit is on {topic}: {opened.stderr.strip()[-300:]}", "", None
    url = opened.stdout.strip()
    merging = _gh("pr", "merge", url, "--auto", "--merge")
    if merging.returncode != 0:
        return f"{url} is open but will not auto-merge: {merging.stderr.strip()[-300:]}", "", None
    replaced = f", replacing {', '.join(closed)}" if closed else ""
    return "", f"{url} set to auto-merge{replaced}; whether it lands is CI's", url


def _head() -> str:
    return shellout.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=str(PROJECT_ROOT), capture_output=True, text=True
    ).stdout.strip()


def _artifact_hash(job) -> str | None:
    """A digest of `job.writes`, or `None` when the job names no file or it is absent."""
    if not job.writes or job.writes == "—":
        return None
    path = PROJECT_ROOT / job.writes
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()
