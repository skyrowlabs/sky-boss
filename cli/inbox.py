"""``dev inbox`` — what the capture lanes hold, read back.

``dev bug`` and ``dev task`` file into labelled GitHub issues, and a
capture that succeeds into a queue nobody looks at is indistinguishable, from the
filer's side, from one that was acted on. This is the reading half: every open
capture per lane, oldest first, with who filed it, and every job at its cap, since
a capped job files nothing more until somebody reads what it already filed.

Beside the lanes it lists the open Dependabot pull requests waiting on a person:
red on CI, held as a runtime major, or stopped by a cancelled run. Auto-merge
handles the rest, so a green or running one is not listed. One that a hold in
`scripts/holds_allowlist.yaml` names (`path:label:pr`) is listed apart, as held by
that decision, with its reason.

It reads and never closes anything. A lane or listing it could not read is
reported as unread, never as empty.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime

import click

from scripts.holds import held_pulls
from scripts.lanes import (
    LANES,
    MAX_ATTEMPTS,
    SESSION,
    SOURCE_CAP,
    Lane,
    attempts_spent,
    drain_note,
    drainer_of,
    source_line,
)

from ._capture import open_captures
from .helpers import PROJECT_ROOT, detail, emit, item, ok, step, warn

#: tests/test_cli_smoke.py runs this module's argument-less commands for real.
SMOKE_EXECUTES = True

#: The attribution line as a pattern, derived from the line itself so the two cannot drift.
_BEFORE, _AFTER = source_line("\0").split("\0")
_SOURCE = re.compile(re.escape(_BEFORE) + "(.+?)" + re.escape(_AFTER))


def source_of(body: str) -> str:
    """Who filed a capture; a body with no attribution line was filed by a person."""
    found = _SOURCE.search(body or "")
    return found.group(1) if found else SESSION


#: A name rather than a parenthesised tuple in the `except`: at a 3.14 target black
#: rewrites `except (A, B):` into PEP 758's `except A, B:`. A name formats the same everywhere.
_UNPARSEABLE = (AttributeError, ValueError)


def age_days(created: str, now: datetime | None = None) -> int | None:
    try:
        then = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except _UNPARSEABLE:
        return None
    return ((now or datetime.now(UTC)) - then).days


def read_lanes() -> dict[str, list[dict] | None]:
    """`{lane key: its open captures}`, with `None` for a lane that could not be listed."""
    lanes: dict[str, list[dict] | None] = {}
    for lane in LANES:
        issues = open_captures(lane)
        lanes[lane.key] = (
            None
            if issues is None
            else [
                {
                    "number": issue["number"],
                    "title": issue["title"],
                    "source": source_of(issue.get("body", "")),
                    "age_days": age_days(issue.get("createdAt", "")),
                    "attempts": attempts_spent(issue),
                }
                for issue in issues
            ]
        )
    return lanes


#: Conclusions that name a cause. A red pull request's rollup is mostly cancelled
#: fallout, so listing every check that is not green buries the job that failed.
FAILURE_CLASS = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"})

#: What `dependabot-auto-merge.yml` labels a major it will not merge.
HELD_LABEL = "dependabot-runtime-major"


def open_dependabot_prs() -> list[dict] | None:
    """Dependabot's open pull requests; `None` if `gh` could not list them."""
    args = ["gh", "pr", "list", "--author", "app/dependabot", "--state", "open", "--limit", "200"]
    args += ["--json", "number,title,createdAt,labels,statusCheckRollup"]
    try:
        result = subprocess.run(args, cwd=str(PROJECT_ROOT), capture_output=True, text=True)
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    return sorted(json.loads(result.stdout or "[]"), key=lambda pr: pr.get("createdAt", ""))


def _conclusion(check: dict) -> str:
    """A check run's conclusion, or a commit status's state: the rollup carries both shapes."""
    return (check.get("conclusion") or check.get("state") or "").upper()


def _run_id(check: dict) -> int | None:
    """The Actions run a check belongs to; `None` for a commit status, which has no run."""
    found = re.search(r"/actions/runs/(\d+)", check.get("detailsUrl") or "")
    return int(found.group(1)) if found else None


def latest_checks(rollup: list[dict]) -> list[dict]:
    """Each check's newest run, since a rollup also holds the runs a later one superseded.

    Two steps, because a name does not survive a run: one cancelled before its matrix
    expands reports `pytest ${{ matrix.python }}`, which no later name replaces. So a
    workflow's older runs go first, then a re-run within one run is settled by name.
    """
    runs: dict[str | None, int] = {}
    for check in rollup:
        run = _run_id(check)
        if run is not None:
            runs[check.get("workflowName")] = max(run, runs.get(check.get("workflowName"), run))
    current = [c for c in rollup if _run_id(c) in (None, runs.get(c.get("workflowName")))]
    newest: dict[tuple, dict] = {}
    for check in sorted(current, key=lambda c: c.get("startedAt") or ""):
        newest[check.get("workflowName"), check.get("name") or check.get("context")] = check
    return list(newest.values())


def waiting_row(pr: dict) -> dict | None:
    """The row for a pull request waiting on a person, or `None` if it is not."""
    checks = latest_checks(pr.get("statusCheckRollup") or [])
    jobs = sorted({c.get("name") or c.get("context") or "?" for c in checks if _conclusion(c) in FAILURE_CLASS})
    held = HELD_LABEL in {label.get("name") for label in pr.get("labels") or []}
    if jobs:
        state, reason = "red", "CI failed, so auto-merge waits"
    elif any(_conclusion(c) == "CANCELLED" for c in checks):
        state, reason = "cancelled", "CI was cancelled, so nothing has judged it"
    elif held:
        state, reason = "held", "a runtime major, which never merges itself"
    else:
        return None
    if held and state != "held":
        reason += "; held as a runtime major too"
    row = {"number": pr["number"], "title": pr["title"], "state": state, "reason": reason, "jobs": jobs}
    return {**row, "age_days": age_days(pr.get("createdAt", ""))}


def read_waiting() -> list[dict] | None:
    """The rows `inbox` lists, oldest first, each with the hold naming it or None; `None` when the listing failed."""
    prs = open_dependabot_prs()
    if prs is None:
        return None
    holds = held_pulls()
    rows = [row for row in map(waiting_row, prs) if row]
    return [{**row, "hold": _hold(holds.get(row["number"]))} for row in rows]


def _hold(found: tuple[str, str] | None) -> dict | None:
    return {"key": found[0], "reason": found[1]} if found else None


def capped(lanes: dict[str, list[dict] | None]) -> dict[str, int]:
    """Jobs at their cap, counting an issue once however many lanes it carries."""
    seen: dict[int, str] = {}
    for issues in lanes.values():
        for issue in issues or []:
            seen[issue["number"]] = issue["source"]
    counts: dict[str, int] = {}
    for source in seen.values():
        if source != SESSION:
            counts[source] = counts.get(source, 0) + 1
    return {source: n for source, n in counts.items() if n >= SOURCE_CAP}


def _print_parked(lane: Lane, issues: list[dict]) -> None:
    """Name the issues this lane's drainer skips for good, which its own run reports as nothing workable."""
    parked = [f"#{issue['number']}" for issue in issues if issue["attempts"] >= MAX_ATTEMPTS]
    if parked and drainer_of(lane) is not None:
        detail(f"  parked after {MAX_ATTEMPTS} attempts: {', '.join(parked)}")
        detail(f"  retry one with `./dev report {lane.drainer_job} --issue <n>`")


def _print_waiting(waiting: list[dict]) -> None:
    open_rows = [pr for pr in waiting if not pr.get("hold")]
    held = [pr for pr in waiting if pr.get("hold")]
    if open_rows:
        step(f"Dependabot — {len(open_rows)} waiting on a person")
    for pr in open_rows:
        age = "?" if pr["age_days"] is None else f"{pr['age_days']}d"
        failed = f": {', '.join(pr['jobs'])}" if pr["jobs"] else ""
        item(f"#{pr['number']} {pr['title']}  ({pr['state']}{failed}, {age}) {pr['reason']}")
    if held:
        step(f"Dependabot — {len(held)} held by a recorded decision")
    for pr in held:
        item(f"#{pr['number']} {pr['title']}  ({pr['hold']['key']}) {pr['hold']['reason']}")


@click.command()
@click.option("--json", "as_json", is_flag=True, help="Print the lanes as JSON.")
def inbox(as_json: bool) -> None:
    """List every open capture, per lane, oldest first.

    \b
    Then every open Dependabot pull request waiting on a person. Reads and
    never closes anything. A lane or listing that could not be read is reported
    as unread, never as empty.
    """
    lanes = read_lanes()
    at_cap = capped(lanes)
    waiting = read_waiting()
    if as_json:
        emit({"lanes": lanes, "at_cap": at_cap, "cap": SOURCE_CAP, "waiting": waiting})
        return
    for lane in LANES:
        issues = lanes[lane.key]
        if issues is None:
            warn(f"{lane.title}: could not be listed (is gh installed and signed in?)")
            continue
        step(f"{lane.title} — {len(issues)} open, {drain_note(lane)}")
        for issue in issues:
            age = "?" if issue["age_days"] is None else f"{issue['age_days']}d"
            item(f"#{issue['number']} {issue['title']}  ({issue['source']}, {age})")
        _print_parked(lane, issues)
    _print_waiting(waiting or [])
    detail()
    for source, count in sorted(at_cap.items()):
        warn(f"{source} is at its cap ({count} of {SOURCE_CAP}): it files nothing more until these are closed")
    unread = [lane.title for lane in LANES if lanes[lane.key] is None]
    if waiting is None:
        warn("Dependabot's pull requests could not be listed (is gh installed and signed in?)")
    if unread:
        warn(f"{len(unread)} lane(s) unread: {', '.join(unread)} — this is not an empty inbox")
    elif waiting is not None and not waiting and not any(lanes.values()):
        ok("every lane read, and nothing is open")
