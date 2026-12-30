"""The registry, the CLI and the heartbeat config cannot drift apart.

Each half of this was once silent. The schedule lived as a hand-maintained
string several hundred lines from the commands it described, so a registry entry
with no subcommand produced a cron line pointing at nothing, and a subcommand
with no entry produced a job nobody ever scheduled. Neither fails loudly: the
first fails at 3am in a log nobody reads, and the second never fails at all.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

# Bootstrap only: put the package on sys.path so `scripts.paths` — which
# owns every path below — can be imported. See scripts/paths.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scanning import scanned  # noqa: E402
from scripts.lanes import LANES, SOURCE_ENV  # noqa: E402
from scripts.paths import PROJECT_ROOT, SCRIPTS_DIR  # noqa: E402
from scripts.reporting.jobs import (  # noqa: E402
    FIX_POLICIES,
    JOBS,
    JOBS_BY_KEY,
    SINK_QUEUE,
    SINK_READER,
    SINKS,
    _allowlisted,
    crontab_block,
    installed_block,
    merged_crontab,
    unwrapped,
)


def _cli_commands():
    from tests.shell import module

    report = module("report").report

    return set(report.commands) - {"cron", "watch", "status"}


def test_every_registry_entry_has_a_subcommand():
    missing = {job.key for job in JOBS} - _cli_commands()
    assert not missing, f"Registered with no `dev report` subcommand: {sorted(missing)}"


def test_every_subcommand_has_a_registry_entry():
    orphans = _cli_commands() - {job.key for job in JOBS}
    assert not orphans, (
        f"`dev report` subcommands with no registry entry: {sorted(orphans)} — "
        "these are commands nobody will ever schedule."
    )


def test_every_job_module_exists():
    missing = [job.key for job in JOBS if not (SCRIPTS_DIR / "reporting" / f"{job.module}.py").exists()]
    assert not missing, f"Jobs whose module file is missing: {missing}"


def test_every_job_has_a_prompt_named_after_its_module():
    """The prompt's filename is how the fix policy is resolved. A prompt named
    anything else is a job whose blast radius nothing can look up."""
    prompts = SCRIPTS_DIR / "reporting" / "prompts"
    missing = [job.key for job in JOBS if job.agent and not (prompts / f"{job.module}.md").exists()]
    assert not missing, f"Jobs with no prompts/<module>.md: {missing}"


#: The wrapper's name, rendered: what a prompt must spell with its `./`.
CLI_NAME = "dev"


def test_the_prompts_run_the_cli_by_path():
    """A job's agent has no CLI on PATH, and the allow rules name `./<cli>` (dream-doll's `dd`)."""
    prompts = sorted((SCRIPTS_DIR / "reporting" / "prompts").glob("*.md"))
    bare = [
        f"{path.name}: {found.group(0)}"
        for path in scanned(prompts, "job prompts")
        for found in re.finditer(rf"`{re.escape(CLI_NAME)} [^`]*`", path.read_text(encoding="utf-8"))
    ]
    assert not bare, f"Prompts naming the CLI bare, which runs whatever `{CLI_NAME}` is on PATH: {bare}"


def test_fix_policies_are_known():
    unknown = {job.key: job.fix_policy for job in JOBS if job.fix_policy not in FIX_POLICIES}
    assert not unknown, f"Unknown fix policies: {unknown}. Valid: {sorted(FIX_POLICIES)}"


def test_committing_jobs_do_not_share_a_cron_minute():
    """Only one committing job may be in flight at a time.

    Nearly every job spawns an agent that edits and commits the same tree, and
    several regenerate the same derived docs. Run concurrently they race on git
    and on those files — and the loser's work vanishes with no error.
    """
    seen = {}
    for job in (j for j in JOBS if j.commits):
        minute, hour = job.cron.split()[0], job.cron.split()[1]
        days = job.cron.split()[4]
        key = (minute, hour, days)
        assert key not in seen, (
            f"'{job.key}' and '{seen[key]}' both commit and both fire at {hour}:{minute} on day-spec '{days}'. "
            "They will race on the git tree."
        )
        seen[key] = job.key


def test_heartbeat_vars_are_unique():
    seen = {}
    for job in JOBS:
        if not job.heartbeat_var:
            continue
        assert job.heartbeat_var not in seen, (
            f"'{job.key}' and '{seen[job.heartbeat_var]}' share {job.heartbeat_var} — "
            "one dead job would be masked by the other's ping."
        )
        seen[job.heartbeat_var] = job.key


def test_heartbeat_vars_are_documented_in_env_example():
    """A monitor variable no operator can find is a monitor nobody wires up."""
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    missing = [job.heartbeat_var for job in JOBS if job.heartbeat_var and job.heartbeat_var not in env_example]
    assert not missing, f"Heartbeat vars absent from .env.example: {missing}"


def test_allowlisted_jobs_give_a_reason():
    """An unexplained gap in the crontab reads identically to a job that
    silently stopped running. The reason is what distinguishes them."""
    reasonless = [key for key, reason in _allowlisted().items() if not reason]
    assert not reasonless, f"Schedule-allowlist entries with no reason: {reasonless}"


def test_allowlist_names_real_jobs():
    """An entry naming a job that does not exist is a stale exemption.

    The direction with teeth: a job key that leaves the registry and later comes
    back for something else would arrive **pre-exempted from the crontab**, and
    nobody chose that. The job would be registered, documented, and silently
    never scheduled — which is the failure `test_allowlisted_jobs_give_a_reason`
    exists to prevent, arriving through the allowlist instead of past it.
    """
    unknown = set(_allowlisted()) - set(JOBS_BY_KEY)
    assert not unknown, f"Allowlist names jobs that do not exist: {sorted(unknown)} — a stale exemption"


def test_crontab_block_sets_path():
    """cron does not give you your login PATH. A job that works in your shell
    and not under cron is almost always this — and it fails by not finding the
    interpreter, which reads as a broken job rather than a broken PATH."""
    assert "PATH=" in crontab_block()


SIBLING = "\n".join(
    [
        "MAILTO=me",
        "0 3 * * * cd /elsewhere && ./other nightly",
        "# ── BEGIN generated by `dev report cron --print` ──",
        "0 4 * * * cd /a/sibling/tree && ./dev report repo-report >> log 2>&1",
        "# ── END generated ──",
    ]
)


def test_install_keeps_every_line_that_is_not_this_trees():
    """`crontab -` replaces the whole crontab, which held other projects' jobs."""
    merged = merged_crontab(SIBLING + "\n")
    assert merged.startswith(SIBLING + "\n")
    assert crontab_block() in merged


def test_install_replaces_this_trees_block_and_strays_in_place(monkeypatch, tmp_path):
    import scripts.reporting.jobs

    monkeypatch.setattr(scripts.reporting.jobs, "SCHEDULE_ALLOWLIST", tmp_path / "none.yaml")  # every job scheduled
    ours = JOBS[0].cron_line()
    stale = crontab_block().replace(ours, "1 1 * * * " + ours.split(" ", 5)[5])
    merged = merged_crontab(f"{stale}{SIBLING}\n{ours}\n")
    assert merged == crontab_block() + SIBLING + "\n"
    assert merged_crontab(merged) == merged


def test_install_saves_the_crontab_it_replaces(monkeypatch, tmp_path):
    import subprocess

    import scripts.paths
    from scripts.reporting import shellout
    from tests.shell import module

    report = module("report")
    calls = []

    def crontab(argv, **kwargs):
        calls.append((argv, kwargs.get("input")))
        return subprocess.CompletedProcess(argv, 0, SIBLING + "\n" if argv[1] == "-l" else "", "")

    monkeypatch.setattr(shellout, "run", crontab)
    monkeypatch.setattr(scripts.paths, "TMP_DIR", tmp_path)
    monkeypatch.setattr(report, "PROJECT_ROOT", tmp_path)
    report._install(SIBLING + "\n")
    assert calls == [(["crontab", "-"], merged_crontab(SIBLING + "\n"))]
    assert [p.read_text(encoding="utf-8") for p in (tmp_path / "reporting").iterdir()] == [SIBLING + "\n"]


def test_a_host_in_another_zone_is_named(monkeypatch):
    import time

    from scripts.reporting.jobs import SCHEDULE_TZ, host_zone_disagreement

    for zone, disagrees in ((SCHEDULE_TZ.key, False), ("Etc/GMT-14", True)):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        assert bool(host_zone_disagreement()) is disagrees, zone
    monkeypatch.undo()
    time.tzset()


def test_every_line_waits_this_checkouts_offset_and_the_block_names_its_seat(monkeypatch):
    from scripts.reporting import jobs

    assert 0 <= jobs.schedule_offset() < jobs.OFFSET_SPAN_MINUTES
    monkeypatch.setattr(jobs, "SCHEDULE_OFFSET_PINNED", 5)
    assert all(job.cron_line().split(" ", 5)[5].startswith("sleep 300 && ") for job in JOBS)
    monkeypatch.setattr(jobs, "SCHEDULE_OFFSET_PINNED", 0)
    assert not any("sleep" in job.cron_line() for job in JOBS)
    assert f"{jobs.SEAT_ENV}={jobs.CRON_SEAT}" in crontab_block().splitlines()


def test_a_seat_resolves_by_name_and_refuses_without_its_credential(monkeypatch):
    from scripts.reporting import jobs

    assert jobs.resolve_seat({}).name == jobs.DEFAULT_SEAT and jobs.seat_env({}) == {}
    with pytest.raises(jobs.SeatError):
        jobs.resolve_seat({jobs.SEAT_ENV: "teem"})
    team = jobs.Seat("team", "an automation seat", "TEAM_CLAUDE", "TEAM_GH")
    monkeypatch.setattr(jobs, "SEATS", (*jobs.SEATS, team))
    with pytest.raises(jobs.SeatError, match="TEAM_CLAUDE"):
        jobs.seat_env({jobs.SEAT_ENV: "team"})
    granted = jobs.seat_env({jobs.SEAT_ENV: "team", "TEAM_CLAUDE": "c", "TEAM_GH": "g"})
    assert granted == {"CLAUDE_CODE_OAUTH_TOKEN": "c", "GH_TOKEN": "g"}


def test_the_default_command_reads_a_prompt_past_the_argv_limit_on_stdin(monkeypatch):
    """skeletor#16: one argv word over 128 KiB is E2BIG; the default keeps the prompt out of argv."""
    from scripts.reporting import agent_runner

    monkeypatch.delenv(agent_runner.AGENT_CMD_VAR, raising=False)
    prompt = "x" * (agent_runner.ARG_MAX_BYTES * 2)
    argv = agent_runner.agent_argv(prompt)
    assert max(len(word) for word in argv) < 100 and "{prompt}" not in " ".join(argv), argv
    reader = [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"]
    ran = subprocess.run(reader, input=agent_runner.agent_stdin(prompt), capture_output=True, text=True, check=True)
    assert ran.stdout.strip() == str(len(prompt))


def test_an_override_too_long_for_one_argument_is_refused(monkeypatch):
    from scripts.reporting import agent_runner

    monkeypatch.setenv(agent_runner.AGENT_CMD_VAR, "some-agent {prompt}")
    assert agent_runner.agent_stdin("BODY") is None
    with pytest.raises(ValueError, match="over the"):
        agent_runner.agent_argv("x" * agent_runner.ARG_MAX_BYTES)


def test_agent_argv_honours_the_override(monkeypatch):
    from scripts.reporting.agent_runner import AGENT_CMD_VAR, agent_argv

    monkeypatch.setenv(AGENT_CMD_VAR, "some-agent run --yes {prompt}")
    assert agent_argv("BODY") == ["some-agent", "run", "--yes", "BODY"]


def test_every_tool_grant_names_a_job():
    """An exemption is checked against what it exempts: a grant for a removed job is stale."""
    from scripts.reporting.jobs import AGENT_TOOLS, AUTO_PUSH, ISSUES_PER_RUN, SCHEDULE

    stale = sorted((set(AGENT_TOOLS) | AUTO_PUSH | set(ISSUES_PER_RUN) | set(SCHEDULE)) - set(JOBS_BY_KEY))
    assert not stale, f"AGENT_TOOLS, AUTO_PUSH, ISSUES_PER_RUN or SCHEDULE name jobs that do not exist: {stale}"


def test_a_grant_reaches_the_default_command_and_not_an_override(monkeypatch):
    from scripts.reporting import agent_runner

    key = JOBS[0].key
    monkeypatch.setitem(agent_runner.AGENT_TOOLS, key, ("Bash(./x docs *)",))
    monkeypatch.delenv(agent_runner.AGENT_CMD_VAR, raising=False)
    assert agent_runner.tool_grants(key) == ["--allowedTools", "Bash(./x docs *)"]
    monkeypatch.setenv(agent_runner.AGENT_CMD_VAR, "some-agent run {prompt}")
    assert agent_runner.tool_grants(key) == []


def test_agent_argv_refuses_a_template_with_no_prompt(monkeypatch):
    """The failure that looks most like success.

    An agent invoked with no instruction starts, does nothing, and exits 0 — and
    the ledger then records `ok` for a job that was never asked to do anything.
    Refusing here turns that into a decline with a reason.
    """
    from scripts.reporting.agent_runner import AGENT_CMD_VAR, agent_argv

    monkeypatch.setenv(AGENT_CMD_VAR, "some-agent run --yes")
    with pytest.raises(ValueError, match="no .*prompt.* token"):
        agent_argv("BODY")


def test_agent_command_is_documented_for_operators():
    """A knob no operator can find is a knob nobody turns — the same rule the
    heartbeat variables follow."""
    from scripts.reporting.agent_runner import AGENT_CMD_VAR

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert AGENT_CMD_VAR in env_example


def test_a_siblings_crontab_line_is_not_read_as_ours():
    """A crontab is per-user. Every project on this machine shares one file.

    `report cron --check` matched a bare `report <key>` against all of
    `crontab -l`, so a sibling repository running the same job key answered for
    us — a green check whose entire purpose is to catch a job that is registered
    and **not** installed. The needle is the directory and the wrapper name,
    which are the two things that make a line ours and the two a user has no
    reason to edit.

    The third assertion is the one that keeps the other two honest: the forged
    line must still contain the bare key, because that is what the old
    predicate matched. Without it a typo in the forgery would make this pass by
    testing nothing — a plant that did not land is indistinguishable from a
    gate that works.
    """
    for job in scanned(JOBS, "registered jobs"):
        assert job.needle() in unwrapped(job.cron_line()), f"{job.key}: our own line is not recognised as ours"

        elsewhere = job.cron_line().replace(str(PROJECT_ROOT), "/somewhere/else/another-repo")
        wrapper = job.cron_line().replace(" ./", " ./other-")
        for forged, what in ((elsewhere, "another checkout"), (wrapper, "another wrapper")):
            assert f"report {job.key}" in forged, f"{job.key}: the {what} plant did not land"
            assert job.needle() not in unwrapped(forged), f"{job.key}: a line from {what} read as ours"


def _prompt(job) -> str:
    return (SCRIPTS_DIR / "reporting" / "prompts" / f"{job.module}.md").read_text(encoding="utf-8")


def test_every_report_declares_where_its_findings_go():
    """A report with no sink re-derives the same finding every edition, unacted on."""
    for job in scanned(JOBS, "registered jobs"):
        if job.writes == "—":
            assert job.findings_sink is None, f"{job.key} writes no report but declares a findings_sink"
        else:
            assert job.findings_sink in SINKS, (
                f"{job.key} writes {job.writes} and declares findings_sink={job.findings_sink!r}; "
                f"choose one of {SINKS} — see SINKS in scripts/reporting/jobs.py"
            )


def test_a_reader_sink_names_its_reader():
    """`reader` is the sink that silently stops happening, so it has to say who."""
    for job in scanned(JOBS, "registered jobs"):
        assert (job.findings_sink == SINK_READER) == bool(job.reader.strip()), (
            f"{job.key}: findings_sink={job.findings_sink!r} with reader={job.reader!r} — a "
            "reader sink names who reads it and how often, and only a reader sink does"
        )


def test_a_queue_sink_is_one_the_prompt_files_into():
    """Declared and wired are checked together: the prompt runs a capture command."""
    intake = re.compile(r"\./\S+ (?:{}) ".format("|".join(lane.key for lane in LANES)))
    for job in scanned(JOBS, "registered jobs"):
        files = job.agent and bool(intake.search(_prompt(job)))
        assert (job.findings_sink == SINK_QUEUE) == files, (
            f"{job.key}: findings_sink={job.findings_sink!r}, and its prompt "
            f"{'does' if files else 'does not'} run a capture command"
        )


def test_the_agent_runs_as_its_job(monkeypatch):
    """Every capture the agent files is attributed to, and capped against, this job."""
    import subprocess

    from scripts.reporting import agent_runner

    seen = {}

    def agent(argv, **kwargs):
        seen.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(agent_runner, "current_branch", lambda: "main")
    monkeypatch.setattr(agent_runner, "tree_is_clean", lambda: True)
    monkeypatch.setattr(agent_runner.run_ledger, "record", lambda run: None)
    monkeypatch.setattr(agent_runner.subprocess, "run", agent)
    job = scanned(JOBS, "registered jobs")[0]
    agent_runner.run_triage(job.key, {}, base_branch="main")
    assert seen.get(SOURCE_ENV) == job.key


@pytest.mark.parametrize("flag", ["--check", "--install"])
def test_a_linked_worktree_is_refused_the_crontab(monkeypatch, tmp_path, flag):
    """Its lines would name a path `worktree drop` removes (sky.boss)."""
    import subprocess

    from click.testing import CliRunner

    from scripts.reporting import shellout
    from tests.shell import module

    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    main, linked = tmp_path / "main", tmp_path / "linked"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    git(main, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "s")
    git(main, "worktree", "add", "-q", str(linked))
    report = module("report")
    monkeypatch.setattr(report, "PROJECT_ROOT", main)
    assert report._main_checkout() is None
    monkeypatch.setattr(report, "PROJECT_ROOT", linked)
    real = shellout.run

    def no_crontab(argv, **kwargs):
        assert argv[0] != "crontab", "the refusal did not hold, and this would write the host's crontab"
        return real(argv, **kwargs)

    monkeypatch.setattr(shellout, "run", no_crontab)
    result = CliRunner().invoke(report.report, ["cron", flag])
    assert result.exit_code == 2 and str(main.resolve()) in result.output.replace("\n", ""), result.output


@pytest.mark.parametrize("held", ["every", "all but one"])
def test_cron_check_on_an_empty_crontab_is_green_only_when_every_job_is_held(monkeypatch, tmp_path, held):
    import subprocess

    from click.testing import CliRunner

    import scripts.reporting.jobs
    from scripts.reporting import shellout
    from tests.shell import module

    keys = [job.key for job in JOBS] if held == "every" else [job.key for job in JOBS[1:]]
    allowlist = tmp_path / "schedule_allowlist.yaml"
    allowlist.write_text("".join(f"{key}: 'held by this test'\n" for key in keys), encoding="utf-8")
    monkeypatch.setattr(scripts.reporting.jobs, "SCHEDULE_ALLOWLIST", allowlist)
    monkeypatch.setattr(shellout, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, "", ""))
    result = CliRunner().invoke(module("report").report, ["cron", "--check"])
    assert result.exit_code == (0 if held == "every" else 1), result.output


WRAPPERS = ("", "$HOME/.local/bin/with-seat team", "/opt/other --quiet")


def _set_wrapper(monkeypatch, wrapper):
    from scripts.reporting import jobs

    monkeypatch.setattr(jobs, "CRON_WRAPPER", wrapper)


def test_a_wrapper_runs_every_job_and_the_line_is_still_ours(monkeypatch):
    for wrapper in WRAPPERS:
        _set_wrapper(monkeypatch, wrapper)
        for job in scanned(JOBS, "registered jobs"):
            between = f" {wrapper} " if wrapper else " "
            assert f"cd {PROJECT_ROOT} &&{between}./dev report {job.key} >> " in job.cron_line()
            assert job.needle() in unwrapped(job.cron_line()), wrapper


def test_an_install_replaces_a_block_made_under_another_wrapper(monkeypatch, tmp_path):
    """Found only under today's wrapper, the old block would stay beside the new one and every job run twice."""
    from scripts.reporting import jobs

    scheduled = tmp_path / "schedule_allowlist.yaml"  # a tree may hold every job off, and its block has no line
    scheduled.write_text("", encoding="utf-8")
    monkeypatch.setattr(jobs, "SCHEDULE_ALLOWLIST", scheduled)
    for old in WRAPPERS:
        for new in WRAPPERS:
            _set_wrapper(monkeypatch, old)
            live = "0 1 * * * /somebody/elses\n" + crontab_block()
            assert installed_block(live), old
            _set_wrapper(monkeypatch, new)
            assert merged_crontab(live) == "0 1 * * * /somebody/elses\n" + crontab_block(), (old, new)


def test_a_wrapped_job_runs_from_the_line_as_cron_would(tmp_path, monkeypatch):
    """The line is executed, not read: the wrapper gets the job as arguments, in the checkout, and its exit code."""
    from scripts.reporting import jobs

    checkout, wrapper = tmp_path / "tree", tmp_path / "with-seat"
    (checkout / jobs.CRON_LOG).parent.mkdir(parents=True)
    wrapper.write_text('#!/bin/sh\nTEAM_CLAUDE="for-$1"; export TEAM_CLAUDE; shift; exec "$@"\n', encoding="utf-8")
    cli = checkout / "dev"
    cli.write_text('#!/bin/sh\nprintf "%s\\n" "$TEAM_CLAUDE $PWD $*"; exit 7\n', encoding="utf-8")
    for script in (wrapper, cli):
        script.chmod(0o755)
    monkeypatch.setattr(jobs, "SCHEDULE_OFFSET_PINNED", 0)
    monkeypatch.setattr(jobs, "CRON_CWD", str(checkout))
    _set_wrapper(monkeypatch, "$HOME/with-seat team")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    ran = subprocess.run(["/bin/bash", "-c", JOBS[0].command()], env=env, capture_output=True, text=True)
    logged = (checkout / jobs.CRON_LOG).read_text(encoding="utf-8").strip()
    assert (ran.returncode, logged) == (7, f"for-team {checkout} report {JOBS[0].key}"), ran.stderr


@pytest.mark.parametrize(
    ("installed", "code", "says"),
    [
        (("team", "w team"), 0, "matches the registry"),
        (("personal", "w team"), 1, "to personal, and this tree's jobs run as 'team'"),
        (("team", ""), 1, "CRON_WRAPPER"),
        (("team", "w other"), 1, "CRON_WRAPPER"),
    ],
)
def test_cron_check_holds_the_installed_seat_and_wrapper_to_the_registrys(monkeypatch, tmp_path, installed, code, says):
    """A repo that changed its seat and did not reinstall goes on billing the old one, and read as green."""
    from click.testing import CliRunner

    from scripts.reporting import jobs, shellout
    from tests.shell import module

    allowlist = tmp_path / "schedule_allowlist.yaml"
    allowlist.write_text("", encoding="utf-8")
    monkeypatch.setattr(jobs, "SCHEDULE_ALLOWLIST", allowlist)
    monkeypatch.setattr(jobs, "host_zone_disagreement", lambda: "")
    monkeypatch.setattr(module("report"), "_main_checkout", lambda: None)
    monkeypatch.setattr(jobs, "CRON_SEAT", installed[0])
    _set_wrapper(monkeypatch, installed[1])
    live = f"{jobs.SEAT_ENV}=somebody-elses\n" + crontab_block()
    monkeypatch.setattr(jobs, "CRON_SEAT", "team")
    _set_wrapper(monkeypatch, "w team")
    monkeypatch.setattr(shellout, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, live, ""))
    result = CliRunner().invoke(module("report").report, ["cron", "--check"])
    assert result.exit_code == code and says in " ".join(result.output.split()), result.output


def test_only_a_lane_drainer_takes_an_issue_and_it_reaches_the_job(monkeypatch):
    import importlib

    from click.testing import CliRunner

    from tests.shell import module

    report = module("report")
    drainers = {lane.drainer_job for lane in LANES}
    takes = {key for key in JOBS_BY_KEY if any(p.name == "issue" for p in report.report.commands[key].params)}
    assert takes == drainers & set(JOBS_BY_KEY) and takes
    for key in sorted(takes):
        given = []
        job_module = importlib.import_module(f"scripts.reporting.{JOBS_BY_KEY[key].module}")
        monkeypatch.setattr(job_module.drain, "run", lambda _drain, issue=None, seen=given: seen.append(issue) or 0)
        assert CliRunner().invoke(report.report, [key, "--issue", "7"]).exit_code == 0
        assert CliRunner().invoke(report.report, [key]).exit_code == 0
        assert given == [7, None]


def test_a_schedule_append_moves_the_job_and_nothing_else():
    """Executed from the file with the append in its own space, where an adopter puts it."""
    source = (SCRIPTS_DIR / "reporting" / "jobs.py").read_text(encoding="utf-8")
    space = "# ── Skeletor's again below this line"
    assert source.count(space) == 1
    key = scanned([job.key for job in JOBS if job.agent], "agent jobs", least=2)[1]
    line = f'SCHEDULE["{key}"] = ("Mon 01:07", "7 1 * * 1")\n'
    names: dict = {"__name__": "jobs_with_an_append", "__file__": str(SCRIPTS_DIR / "reporting" / "jobs.py")}
    module = sys.modules[names["__name__"]] = type(sys)(names["__name__"])
    module.__dict__.update(names)
    try:
        exec(compile(source.replace(space, line + space), "jobs.py", "exec"), module.__dict__)
    finally:
        del sys.modules[names["__name__"]]
    moved = module.JOBS_BY_KEY[key]
    assert (moved.cadence, moved.cron) == ("Mon 01:07", "7 1 * * 1") and moved.cron_line().startswith("7 1 * * 1 ")
    assert [vars(j) for j in module.JOBS if j.key != key] == [vars(j) for j in JOBS if j.key != key]
