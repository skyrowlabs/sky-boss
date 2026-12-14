"""``dev test`` — marker-driven suite selection.

Every suite here maps to exactly one pytest marker, and a test file joins a
suite by declaring that marker. There is **no registry**: no per-suite file
list, no CI step per feature, nothing to forget to update.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from typing import NamedTuple

import click

from scripts.git.green_stamp import say_if_moved, snapshot
from scripts.output import EXIT_NO_SUBJECT, EXIT_REFUSED
from scripts.paths import TESTS_DIR, TMP_DIR

from .helpers import PROJECT_ROOT, detail, fail, no_subject, ok, run, script, shell, skip, step, summarize

#: tests/test_cli_smoke.py runs this module's argument-less commands for real.
SMOKE_EXECUTES = True

#: pytest's exit code for "the marker you asked for selected nothing".
NO_TESTS_COLLECTED = 5


class Suite(NamedTuple):
    """One row of the suite table, and the two questions a row has to answer.

    They were one boolean — "needs the stack" — read for both, which worked only
    because the three original rows happened to agree on them. `ui` broke that
    the moment it arrived: a Textual pilot needs no stack at all, and the row
    was set `True` anyway to buy the empty-suite tolerance. A right behaviour
    from a wrong value is a value the next reader will trust.
    """

    #: `dev test <marker> --help`.
    help: str
    #: Does a fresh scaffold ship tests carrying this marker? If not, an empty
    #: selection is REPORTED rather than failed — pytest calls it exit 5, and a
    #: scaffold that is red the first time anybody runs it teaches a team that
    #: red is normal. `unit` gets no such tolerance: tests ship for it, so
    #: nothing collected there means the harness is broken.
    ships_tests: bool = False
    #: Do the automatic runs — CI, and `dev test all` — include this suite?
    #: False buys an exemption from `tests/test_ci_runs_every_suite.py`, which
    #: otherwise requires a workflow here to select every marker this file
    #: offers.
    #:
    #: Both booleans default to the answer that is safe to get wrong, which is
    #: what makes them defaults rather than a question quietly skipped. Omit
    #: this one and the new suite is OBLIGED to have a job, so forgetting is a
    #: red gate naming the marker; write `scheduled=False` and you have made a
    #: claim somebody can read. The other direction — a suite CI ignores by
    #: default — is the silent hole this whole file exists to close.
    scheduled: bool = True
    #: Required when `scheduled=False`, and one of `UNSCHEDULED`. See there for
    #: why an exemption has to say which kind it is.
    unscheduled: str = ""


#: The two ways a suite can be excused from CI, which have different lifetimes
#: — proto.pilot's distinction, and the reason the exemption is not a bare
#: `False`.
#:
#: `unattended` is a fact about the suite: it cannot run without money or a
#: person, and that stays true however many tests it gains. `empty` is a fact
#: about the tree's *contents*, and contents change — mark one test with the
#: marker and the row is false with no edit to it, no workflow change, and
#: nothing red anywhere. That is the hole this file was rewritten to close,
#: reappearing under its own exemption and therefore past the gate built to
#: catch it.
#:
#: Which is why the two are spelled apart rather than commented apart: an
#: `empty` row implies an emptiness assertion, and
#: `tests/test_ci_runs_every_suite.py` writes it for free from this map. Nobody
#: has to notice they needed one.
UNSCHEDULED = {
    "unattended": "cannot run without money or a person — true whatever tests it gains",
    "empty": "nothing carries this marker yet — asserted, and it expires when something does",
}

#: The suites, and the whole of the table. A test file joins one by declaring
#: the marker; nothing here is a file list.
SUITES = {
    "unit": Suite("host-side tests, no services required", ships_tests=True),
    "integration": Suite("requires the stack up and seeded"),
    # Costs money or needs a person. The one row CI is not expected to run, and
    # the reason that is a field rather than an `if marker != "manual"` in two
    # places, which is what it used to be.
    "manual": Suite(
        "never in scheduled CI — E2E, live third-party, paid APIs",
        scheduled=False,
        unscheduled="unattended",
    ),
    # Empty in a headless tree and that is fine — an empty suite is green, and
    # the row costs nothing until something fills it. It exists as a row rather
    # than as a `--ui` overlay because what a TUI, a browser and an Electron
    # window share is not a framework, it is a failure mode: the interaction can
    # be delivered to nothing. See docs/rules/testing.md § Interaction.
    #
    # `scheduled=True`, and the CI job it obliges is deliberate. The alternative
    # — call `ui` a suite CI cannot run — is false for at least one of the three
    # stacks it names: Textual's pilot is headless and runs on a bare runner. It
    # was also the shipped state, and proto.pilot found what that costs. Their
    # 36 pilot tests match this description word for word, and adopting the
    # marker as written would have deselected every one of them from the unit
    # job with no job left to select them: green over a smaller set, nothing red
    # at any point. A browser or an Electron window may still need a display,
    # and that setup is the adopting repo's — a job failing loudly for want of
    # one is strictly better than tests quietly leaving CI.
    "ui": Suite("drives a user interface; needs a display, a browser, or a pilot"),
}


def _pytest(marker: str, extra: tuple, ci: bool) -> int:
    env_note = " (CI semantics: env-gate skips become failures)" if ci else ""
    step(f"{marker} suite{env_note}")
    env = dict(os.environ)
    if ci:
        # Under CI semantics an env-gate skip is a harness failure, not a pass:
        # CI guarantees the environment, so "skipped everything" must be red.
        env["SB_CI"] = "1"
    cmd = [sys.executable, "-m", "pytest", "tests/", "-m", marker, "-q", "--durations=10", *extra]
    shell(" ".join(cmd))
    import subprocess

    code = subprocess.run(cmd, cwd=str(PROJECT_ROOT), env=env).returncode

    # A suite a scaffold ships no tests for selects nothing, and pytest calls an
    # empty selection an ERROR. So a fresh tree would be red the first time
    # anybody runs it or CI does — and a first check that is red is how a team
    # learns that red is normal.
    #
    # Reported as empty, never as a pass, and never for a suite whose tests
    # ship: nothing collected there means the harness is broken.
    if code == NO_TESTS_COLLECTED and not SUITES[marker].ships_tests:
        skip(f"no {marker} tests are marked yet — the suite is empty, not passing")
        return 0
    return code


#: The coverage budget key for every scheduled suite measured together: what the
#: nightly measures, and what `dev test coverage` measures with no `--suite`.
#: One name for one set; `unit` had meant two (stash.flow).
SCHEDULED_KEY = "scheduled"


def scheduled_suites() -> list[str]:
    """The markers the automatic runs include, in the registry's order."""
    return [marker for marker, suite in SUITES.items() if suite.scheduled]


def coverage_selection(suites: tuple) -> tuple[str, str]:
    """`(pytest marker expression, budget key)` for `suites`, or for every scheduled suite."""
    if not suites:
        return " or ".join(scheduled_suites()), SCHEDULED_KEY
    return " or ".join(suites), "+".join(suites)


@click.group(invoke_without_command=True)
@click.pass_context
def test(ctx: click.Context) -> None:
    """Run a test suite by marker."""
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        return
    start = snapshot()
    ctx.call_on_close(lambda: say_if_moved(start))


def _make(marker: str, description: str):
    @click.option("--ci", is_flag=True, help="reproduce CI's skip semantics (skips become failures)")
    @click.argument("pytest_args", nargs=-1, type=click.UNPROCESSED)
    def command(ci: bool, pytest_args: tuple) -> None:
        sys.exit(_pytest(marker, pytest_args, ci))

    command.__doc__ = description
    command.__name__ = marker
    return click.command(name=marker, context_settings={"ignore_unknown_options": True})(command)


for _marker, _suite in SUITES.items():
    test.add_command(_make(_marker, _suite.help))


@test.command()
@click.option("--ci", is_flag=True, help="reproduce CI's skip semantics")
def all(ci: bool) -> None:
    """Every scheduled suite, in cost order.

    Read from the registry rather than excluding `manual` by name, which is the
    same question CI asks and was the same literal written twice.
    """
    results = [(m, _pytest(m, (), ci)) for m, suite in SUITES.items() if suite.scheduled]
    sys.exit(summarize(results))


@test.command()
@click.argument("patch", type=click.Path(dir_okay=False))
@click.option("--expect-red", metavar="TEST_ID", help="the test that must go red")
@click.option("--expect-red-cmd", metavar="COMMAND", help="the command that must exit 1; 2 and 3 prove nothing")
def plant(patch: str, expect_red: str | None, expect_red_cmd: str | None) -> None:
    """Prove a gate catches PATCH, in a throwaway copy: green before it, red after."""
    named = ["--expect-red", expect_red] if expect_red else []
    named += ["--expect-red-cmd", expect_red_cmd] if expect_red_cmd else []
    sys.exit(script("scripts/plant.py", str(patch), *named))


def scaffold_only() -> bool:
    """Whether every test file is in `.skeletor.json`; `False` when there is no manifest to ask."""
    from scripts.manifest import scaffolded_paths

    scaffolded = scaffolded_paths()
    found = [path.relative_to(PROJECT_ROOT).as_posix() for path in TESTS_DIR.rglob("test_*.py")]
    # A set test, since `all` here is the `test all` command.
    return scaffolded is not None and bool(found) and set(found) <= scaffolded


def spawning_test_files() -> int:
    """Test files importing `subprocess`, whose children keep the real clock."""
    return sum("subprocess" in path.read_text(encoding="utf-8") for path in TESTS_DIR.rglob("test_*.py"))


@test.command(name="clock-ahead")
@click.argument("days", type=click.IntRange(min=1))
@click.option("--suite", type=click.Choice(sorted(SUITES)), default="unit", show_default=True)
def clock_ahead(days: int, suite: str) -> None:
    """Run a suite with the clock DAYS ahead, to find what a date will break before it does."""
    if importlib.util.find_spec("time_machine") is None:
        no_subject("time-machine is not installed, so no clock can move")
        detail(f"{sys.executable} -m pip install -r scripts/requirements.txt")
        sys.exit(EXIT_NO_SUBJECT)
    if scaffold_only():
        # Every test here is skeletor's, so a green would be about the scaffold and not this product (Dream Doll).
        no_subject("scaffold only: every test file is one skeletor wrote, so no date of this product's is tested")
        sys.exit(EXIT_NO_SUBJECT)
    step(f"{suite} suite, {days} day(s) ahead")
    unshifted = [marker for marker in scheduled_suites() if marker != suite]
    if unshifted:
        # A clock bug waited in `ui` while a `unit`-only run read as cleared (stash.flow).
        detail(f"clock-ahead: {suite} only; not shifted: {', '.join(unshifted)}")
    children = spawning_test_files()
    detail(f"only this process shifted: {children} test file(s) use subprocess, and children keep the real clock")
    os.environ["CLOCK_AHEAD_DAYS"] = str(days)
    sys.exit(run([sys.executable, "-m", "pytest", "tests/", "-m", suite, "-q", "-p", "scripts.clock_shift"]).returncode)


@test.command(name="like-ci", context_settings={"ignore_unknown_options": True})
@click.option("--python", "version", metavar="X.Y", help="one leg of the unit job's matrix; default every leg")
@click.option("--repeat", type=click.IntRange(min=1), default=1, show_default=True, help="run it N times")
@click.argument("pytest_args", nargs=-1, type=click.UNPROCESSED)
def like_ci(version: str | None, repeat: int, pytest_args: tuple) -> None:
    """Run ci.yml's unit job here as the runner does: its interpreter, installs and one CPU.

    \b
    `-- <pytest args>` runs that instead of the job's own lines, to repeat a repro
    without paying for the whole job. Exits 2, naming the part, when this host
    cannot reproduce one: an imitation that is partly CI is what this replaces.
    """
    import shlex

    from scripts import like_ci as ci

    try:
        job, versions, installs, commands = ci.plan(version)
        found = {leg: ci.find_interpreter(leg) for leg in versions}
        missing = [leg for leg, python in found.items() if python is None]
        if missing:
            have = [leg for leg in versions if leg not in missing]
            hint = f"; pass --python {have[0]} for the leg this host has" if have else ""
            raise ci.Refused(f"no python{' or python'.join(missing)} on PATH{hint}")
        lines = [f"python -m pytest {shlex.join(pytest_args)}"] if pytest_args else commands
        red = 0
        tree = ci.checkout()
        step(f"copied the tracked files to {tree.relative_to(PROJECT_ROOT)}, where CI's steps run")
        try:
            for leg in versions:
                action = ci.ACTION.relative_to(PROJECT_ROOT)
                step(f"python {leg}: building or reusing the venv, then running the install steps from {action}")
                venv = ci.build(str(found[leg]), leg, installs, job, tree)
                cpu = ci.one_cpu()
                for attempt in range(1, repeat + 1):
                    step(f"python {leg}, run {attempt} of {repeat}, on CPU {cpu} alone")
                    red += ci.run(lines, venv, job, tree, cpu) != 0
        finally:
            # A copy left behind is a second tree to anything that walks the disk (dream-doll's vitest).
            shutil.rmtree(tree, ignore_errors=True)
    except ci.Refused as refused:
        fail(f"not like CI: {refused}")
        sys.exit(EXIT_REFUSED)
    total = len(versions) * repeat
    if red:
        fail(f"{red} of {total} run(s) red")
        sys.exit(1)
    ok(f"{total} run(s) green, as the runner would run them")


@test.command(name="suites")
@click.option("--scheduled", "only_scheduled", is_flag=True, help="only the suites the automatic runs include")
def suites_cmd(only_scheduled: bool) -> None:
    """Every suite's marker, one per line: what a workflow reads instead of a list of its own."""
    for marker in scheduled_suites() if only_scheduled else list(SUITES):
        click.echo(marker)


@test.command()
@click.option("-w", "--worst", default=20, show_default=True, help="how many modules to list")
@click.option(
    "--suite",
    "suites",
    multiple=True,
    type=click.Choice(sorted(SUITES)),
    help="measure these suites (budgeted as e.g. `unit+ui`); default: every scheduled one, as the nightly does",
)
def coverage(worst: int, suites: tuple) -> None:
    """Measure coverage and list the worst-covered modules.

    The list is the point: it tells you where a new test buys the most, which is
    a better question than "what is the number".

    **The report path is one variable, passed to both.** It was two literals
    three lines apart that did not match: pytest was asked for
    `term-missing` only, and `check_coverage_budget.py` then looked for
    `tmp/coverage.xml` and found nothing. Its own docstring gives the correct
    invocation, so the file that knows the answer was the one being told.

    **And the checker's exit code was discarded**, which is the worse half and
    was hidden by the first: `sys.exit(code)` carried pytest's result, so this
    command printed the ratchet's ❌ and returned **0**. A gate that reports its
    own failure as success is worse than one that never runs — the output says
    it looked. Both are one fix, and the second is why the first survived: with
    nothing to measure the ratchet never disagreed, so nothing ever tested
    whether disagreement was reported.

    **The suite is a choice, and several can be measured as one.** It measured
    `unit` alone, so a module only the `ui` suite exercises read as uncovered
    own code and the ratchet went red on code that was tested (stash.flow, #3).
    `--suite unit --suite ui` runs `-m "unit or ui"` against the budget key
    `unit+ui`.
    """
    marker, key = coverage_selection(suites)
    report = TMP_DIR / "coverage.xml"
    report.parent.mkdir(parents=True, exist_ok=True)
    code = run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/",
            "-m",
            marker,
            "-q",
            "--cov",
            "--cov-report=term-missing",
            f"--cov-report=xml:{report}",
        ]
    ).returncode
    if code == 0:
        code = run(
            [sys.executable, "scripts/check_coverage_budget.py", "--suite", key, "--xml", str(report)]
        ).returncode
    sys.exit(code)
