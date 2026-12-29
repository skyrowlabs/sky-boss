# Development Guide

## First-Time Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pip install -r scripts/requirements.txt
.venv/bin/pre-commit install --install-hooks && .venv/bin/python scripts/git/install_merge_drivers.py
npm install
cp .env.example .env
./dev check pre-push   # green on a fresh tree
```

**There is no `dev setup`, and there cannot be.** The CLI needs `click`, which
lives in the virtualenv the setup would be creating — so a `setup` subcommand
could not run until after the work it exists to do. This section opened with one
anyway, for long enough that it shipped: the developer guide's very first command
did not exist, in a repository whose `AGENTS.md` explained on the same page that it
never had. Nothing could see the disagreement, because the two files were separate
copies of one instruction.

That was fixed where it could be: this block, the README's and `AGENTS.md`'s were
generated from one source when this repository was scaffolded. **Do not read that
as a standing guarantee** — a guarantee implemented by rendering is spent at the
moment of rendering. All three are static text here, the generator is not present,
and the three files wrap the shared steps differently.

What holds them together now is `tests/test_setup_blocks_agree.py`, which ratchets
on how many leading lines the three blocks agree on and fails when that number
drops. Change a shared step and you change it in all three, by hand — and the test
tells you if you missed one.

That last sentence is a present-tense claim about a mechanism, which is exactly
what the paragraph above says to distrust. It is honest here for the single reason
the warning turns on: the test ships beside this file and runs in the same
`dev check pre-push`, so there is no rendering step between the claim and its
enforcement, and nothing that could separate them later.

Two things it installs are easy to miss, because they live outside version control:

- **Git hooks** (`pre-commit install --install-hooks`, above) — the commit-msg
  format check and the lint gates.
- **The clone-local config** (`scripts/git/install_merge_drivers.py`, on the same
  line) — the `regen-docs` merge driver and `commit.template`. Both live in
  `.git/config`, which is not tracked, so a clone that skipped that line has
  `.gitattributes` naming a driver that does not exist and a `check pre-push` that
  is red until it runs. Verify with `dev check merge-drivers`, which checks and
  never installs.
- **The pre-push hook** (`scripts/hooks/pre-push`, installed by that same script) —
  see [Pushing](#pushing). Git runs a copy under `.git/hooks`, so a changed hook needs
  the installer again, and `check pre-push` is red until it has run.

## Pushing

A push to `develop` or `main` needs evidence that the pushed tree was
checked. Commit first, then run the gates, then push:

```bash
./dev check pre-push
git push
```

A full run on a checkout with nothing uncommitted stamps `HEAD^{tree}` under the git
common dir. The hook reads every ref in the push, and a protected one passes if the
pushed commit's tree is stamped or equals the fetched tip of either branch, which CI has
already seen. Otherwise it refuses and names the command. Other branches, tags and
deletes are not judged.

- **The stamp is per tree.** Rewording a commit keeps it. A merge or a pull that
  produces a new tree needs a fresh run, so every direct push pays for a full
  `check pre-push`.
- **`--quick` never stamps,** and a run with uncommitted changes names them and does not.
- **Packages off their pins are not stamped.** After pulling a merged dependency bump,
  this checkout still runs the old versions until you reinstall, so a green run names the
  packages and the command. `scripts/installs.py` says which files it compares.
- **`git push --no-verify` skips the hook.** Nothing records that it did.
- **An unattended job pushing to a protected branch is refused** until it runs the gates
  first.
- **The installer leaves a pre-push hook it did not write alone,** and `check pre-push`
  stays red until you remove it. To decline the hook, delete `scripts/hooks/pre-push` and
  `tests/test_green_stamp.py`.

## Configuration

Every value the application reads appears in `.env.example` with a comment. The
real `.env` is untracked, and a pre-commit hook refuses any `.env*` that is not
the example — a committed secret is a rotated secret.

Read config through the validated config object, never `os.getenv()` at the
point of use. Validation happens once at startup, so a misconfigured process
refuses to boot rather than failing on the first request that needs the value.

A variable exported in your shell outranks `.env` in every dotenv consumer, so a
key that names which tree or stack a command acts on can point a worktree at
another tree's services. List such keys in `IDENTITY_KEYS` in `scripts/paths.py`
and the CLI refuses, naming the `env -u` fix, when an inherited one disagrees
with this tree: its `.env` sets another value, or this is a linked worktree whose
`.env` leaves it unset. `scripts/identity.py` holds the rule; the list ships empty.

## The Gates

Every gate CI blocks on is runnable locally with the same invocation, **except
the integration suite**, which needs the stack up and so has no host equivalent.
That one exception is declared in `tests/test_pre_push_covers_ci.py`, which fails
when CI grows a blocking gate `pre-push` neither runs nor declares — the earlier
version of this sentence said "everything" and was wrong about three gates.

```bash
./dev check pre-push        # every host-runnable one, in fail-fastest order
./dev check pre-push --quick # no test suites; the rest still run
./dev check lint            # the blocking lint set
./dev check docs            # indexes, tables, links, refs, report anchors
```

Every gate runs even after one fails. One fix per round trip is the thing this
exists to avoid.

Your own gates go in `scripts/gates.py`, as an append to `DOCS_GATES` (run by
`check docs` and `check pre-push`) or `PRE_PUSH_GATES` (`check pre-push` alone).
Editing a list in `cli/check.py` instead conflicts with every
release that adds a gate there.

## Testing

Suites are selected by **marker**, and a test file joins a suite by declaring
one. There is no registry to update:

```python
pytestmark = [pytest.mark.unit]
```

```bash
./dev test unit             # host-side, no services
./dev test integration      # needs the stack up
./dev test all              # everything except `manual`
./dev test unit --ci        # reproduce CI's skip semantics locally
./dev test coverage -w 20   # the worst-covered modules — where a test buys most
./dev test coverage --suite unit --suite ui   # only these suites, budgeted as unit+ui
```

`--ci` sets `SB_CI=1`, under which an env-gate skip becomes a **failure**.
That is the difference between "the suite passed" and "the suite ran".

The coverage ratchet runs in `.github/workflows/coverage-nightly.yml`, so a drop
is found the night after it merges. To find it before the merge instead, add a
`./dev test coverage` step to `ci.yml`'s unit job. That is opt-in because it
costs every pull request: one tree measured a slower unit job, and a timing test
that went red under it twice out of two runs.

Full rules: [`docs/rules/testing.md`](rules/testing.md).

### Reproducing CI and the clock

`dev test clock-ahead <days>` runs a suite with the clock moved forward, to find a test that will break on a date before it does. It needs `time-machine`, from `scripts/requirements.txt`, and prints `no subject` without it, or when every test file is one skeletor wrote, since a green would then say nothing about this product. It names the scheduled suites it did not shift, so a `unit` run never reads as clearing them. Only this process shifts, so a child a test spawns keeps the real clock; the run says how many test files use `subprocess`.

`dev test like-ci` runs `ci.yml`'s unit job here as the runner does: each matrix interpreter (`--python` picks one), a venv built from `.github/actions/unit-setup`'s own install steps with no system site-packages, the job's own `run:` lines, and one CPU through `taskset`. `-- <pytest args>` runs a repro instead, and `--repeat N` loops it, which is what a race that only CI hits needs. It exits 2, naming the part, when this host cannot reproduce one (no interpreter for a leg, no `taskset`): a partial imitation is what it replaces. The steps run in a fresh copy of the tracked files at `tmp/like-ci/checkout/`, as the runner's checkout is, so an install step never writes into this tree; the venvs are cached under `tmp/like-ci/`, keyed by interpreter and install files.

## CI/CD Pipeline

**Every event runs everything.** The column is the same on every row, and that
is the finding rather than a formatting accident — this fork gates no job on
event class, so the table's only job is to say so per event rather than leave a
reader inferring a cost model from a workflow that has none.

| Event                          | What runs                                        | ~min |
| ------------------------------ | ------------------------------------------------ | ---- |
| Draft PR, docs-only            | `CI Gate` + `pytest` + `eslint` + `All checks`   | ~2   |
| Draft PR carrying code         | `CI Gate` + `pytest` + `eslint` + `All checks`   | ~2   |
| Ready PR → `develop`           | `CI Gate` + `pytest` + `eslint` + `All checks`   | ~2   |
| Ready PR → `main`              | `CI Gate` + `pytest` + `eslint` + `All checks`   | ~2   |
| Ready PR opened by Dependabot  | `CI Gate` + `pytest` + `eslint` + `All checks`   | ~2   |
| Push to `develop` or `main`    | `CI Gate` + `pytest` + `eslint` + `All checks`, and Release Please on `main` | ~2   |

**This table said something else until 2026-09-11, and it had never been true
here.** It arrived as the template's placeholder and was never adapted: it named
a `Node` job this workflow does not have, gave a draft PR three jobs and a
`main` PR "everything", and priced a docs-only event at one minute. Every one of
those is a claim about the template's job graph, which round 7 of
[[skeletor-adoption]] declined. Nothing read the table, so nothing disagreed with
it — `tests/test_ci_pipeline_table.py` arrived in skeletor v0.26.0 and failed on
the first run, which is the check doing exactly what it was written for.

`docs-only.cjs` still runs and still classifies, and the `All checks` job prints
its verdict. It **reports**; it gates nothing. When a genuinely expensive job
arrives it is that output the job should be gated on, and this table gets rows
that differ from each other for the first time.

Three things are load-bearing, and only the first two are about this tree today:

1. **A required context that reports `skipped` satisfies branch protection.**
   So gating is done with `if:` on the job, never `paths-ignore` on the trigger
   — a required check that never reports at all blocks the PR forever. This is
   not hypothetical here: `needs:` is itself a way to report `skipped`, which is
   why `CI Gate` is in the required list rather than the leaves alone.

   **A matrix job is the exception, and `pytest` is why.** The unit suite runs
   once per interpreter, as `pytest <version>`, and a skipped matrix is never
   expanded: one check reports, named `pytest ${{ matrix.python }}` with the
   expression unexpanded, so a protection naming `pytest <version>` waits for
   ever. `unit-tests` has no `if:` — here since round 7, upstream since
   skeletor v0.59.0, because its tests read `docs/` — so the only skip is a
   failed `CI Gate`, which `pytest` fails rather than passes. **Require `pytest`, never
   `pytest <version>`**: it is one job that `needs:` the matrix and always
   reports, so a change to the matrix also costs no protection edit. Which
   contexts are required is a setting no file here can see — ask the API (see
   `CLAUDE.md` § Branches).

   **Change it one branch at a time, and only once that branch carries the
   job.** A pull request runs the `ci.yml` of its merge commit, so a required
   context reaches it only if the base or the head has the job that reports it.
   Require `pytest` on a branch whose `ci.yml` predates it and every pull request
   into that branch from a branch cut from it — a hotfix into `main`, here —
   waits forever on a check nothing will run. `main` is the one that lags: it
   gets the job only when `develop` is next merged into it.
2. **Requiring a context costs nothing; only running a job does.** Size the
   required list for what must gate. Never trim it to save minutes.
3. **The Dependabot exemption is a mechanism, not a courtesy** — where one is
   needed. `docs-only.cjs` implements it and nothing here consumes it, because
   with no gating there is nothing for a bump to be exempt *from*. It becomes
   load-bearing the moment rule 1 gets a second job to apply to: auto-merge
   fires as soon as branch protection is satisfied, so an exemption that is
   missing then lets every eligible bump merge having run nothing.

### Dependency updates

`.github/dependabot.yml` proposes version updates monthly, each held back five
days (`cooldown`) so a hijacked release can be yanked before it is proposed.
`.github/workflows/dependabot-auto-merge.yml` merges a Dependabot pull request
once CI passes on it, using the GitHub App's token (`APP_ID`, `APP_PRIVATE_KEY`)
so the merge itself runs CI on the base branch. Patches and minors merge,
security updates included, and so does a major in a dev manifest
(`scripts/requirements.txt`, `requirements-dev*.txt`, `package.json`
devDependencies), because the suite running under it is the migration test. A
major anywhere else is runtime and is left for a person. The decision, and the
list of dev manifests to extend, is `.github/scripts/dependabot-hold.cjs`. Without the App's secrets it merges
nothing and says so in the run.

The lint tools (black, flake8, isort, pyright) are ignored there. Each is pinned
in two files and `tests/test_lint_tool_parity.py` is red until both agree, so a
bump to one of them could never merge. Bump those by hand, in both files.

## Releases

Versioning is Conventional Commits → Release Please. Commit types decide the
bump; `CHANGELOG.md` and `VERSION` are generated. **Never hand-edit either.**

**Known: a pull request merged with a merge commit lists its change twice.**
GitHub writes the PR title into the merge commit's body by default, and Release
Please reads that line as a second commit (sky.vault, sky.boss and proto.pilot,
each at its first releases). The template leaves merge settings to you: squash
merges, or PR titles with a hidden type such as `chore:`, avoid it.

The release lands on `main`, so back-merge it. Until you do,
`develop` does not contain the release commit, and `git describe` there
names the release before this one (mind.head):

```bash
git fetch origin && git switch develop && git merge --ff-only origin/main && git push
```

A fast-forward, because a merge commit is a commit no check has run on, and a
`develop` with required checks takes it only by admin bypass (sky.vault).
After a promote `develop` is normally an ancestor of `main`,
so the fast-forward gives the same tree. If git refuses, `develop` has moved
since: open the back-merge as a pull request from `main` and merge it
with a merge commit, so it runs the checks and keeps the release commit an ancestor.

**This tree versioned by annotated tag until 2026-11-04**, when Jeston moved every
adopter to Release Please and accepted that versions restart at the template's
`0.1.0` seed. `v0.1.0` is the one tag from the tag era, so the first release here
is whatever the commits since it earn.

A release closes the report window: in-flight reports under
`docs/reports/regular/` freeze into `docs/reports/releases/<tag>/`. See
[`docs/rules/docs.md`](rules/docs.md).

## Command Output

Every command splits its output the same way: **stdout is what a caller
consumes** (a `--json` payload, a generated block, a listing you may pipe) and
**stderr is what only a human reads** (status lines, progress, and the "what to
do next" under an error).

Both land on your terminal, so an interactive run looks the same either way. The
difference appears the moment you pipe one:

```bash
python scripts/check_doc_tables.py --json | jq        # payload only
./dev check docs 2>/dev/null                        # silent: it is all narration
```

Every `scripts/check_*.py` supports `--json` and answers on **every** path,
including the ones that pass — a ratchet you can only read when it is red says
nothing about which way it has been moving.

Nothing spells a status symbol or picks a stream by hand; it all comes from
`scripts/output.py`, and `dev check output` enforces that by pattern.
Full rules: [`docs/rules/output.md`](rules/output.md).

## Reproducing a CI Failure Locally

```bash
./dev check lint                        # 1. fastest feedback; catches most CI rejections
./dev test unit --ci                    # 2. CI's skip semantics
SB_PYTHON=.venv-ci/bin/python ./dev check pre-push   # 3. CI's exact interpreter
```

Step 3 matters more than it looks. A local venv that has drifted from CI's
pinned interpreter produces failures that exist in one environment and not the
other, and the tool names are identical, so the version never occurs to anyone.

### After an upgrade

An upgrade that writes leaves `tmp/upgrade/REPORT.md` behind: the conflict
count, the base it started from and each pending file are filled in, and every
other section says in a comment what belongs there. Fill those in, whoever ran
it, so every upgrade of this tree is reported the same way. A second run of the
same upgrade, such as `--ported`, keeps what you wrote and marks a conflict you
resolved; an upgrade to a different version starts the file again.

### A scheduled workflow

No pull request runs a job triggered by `schedule:`, so its first real run is
the night after the merge. Run it here first:

```bash
./dev check scheduled --plan   # what would run, and where it would stop
./dev check scheduled          # run it: the working tree, a clean venv
```

It rehearses the working tree as `git add -A` would commit it, so run it straight
after an upgrade, before committing. It exits 3, no subject, when no job could be
rehearsed in full: nothing was checked, and it still names where each job stopped.

A clean venv is the point. A dependency only that job needs is missing there
and present in your `.venv`, so the rehearsal fails and your own suite passes.
What it cannot stand in for (another action, a secret, a condition beyond
`github.event_name`) stops the job, and the job is reported as not rehearsed,
never as passing. `scripts/rehearse_scheduled.py` has the rules.

A job that writes a coverage report under `tmp/` (the coverage nightly does)
leaves a copy in `tmp/rehearsed/<workflow>/<job>/`, and the run prints its path
with the job's own ratchet call. That is a nightly-faithful number to compare
against. Recording it as the baseline is a separate act: add `--update` yourself.
