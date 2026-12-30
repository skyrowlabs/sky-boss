# Agentic Automation

The project's **self-maintenance system**: registered jobs that watch the repo,
form a judgement about what they find, and act on it.

Each job pairs a **deterministic collection stage** (stdlib Python, no
dependencies, same answer twice) with an **agentic triage stage** — a headless
agent that reads the collected data, makes the calls a script cannot, writes a
report, and commits it.

The separation is the design. A job that skips collection and asks an agent to
go and look produces a different answer every night, and none of them are
reproducible.

---

## The live schedule

The schedule is **generated from one registry** —
[`scripts/reporting/jobs.py`](../scripts/reporting/jobs.py) — and rendered by
`dev report cron --print`. That registry is the source of truth for the crontab,
the `dev report` subcommands, and the status viewer, so those three cannot drift
apart (`tests/test_reporting_jobs.py` asserts it).

```bash
dev report cron --print    # emit the block for `crontab -e`
dev report cron --install  # replace this tree's block; every other line is kept
dev report cron --check    # does the LIVE crontab match the registry?
dev report watch           # what ran recently, and what it decided
```

**Any table in this document is documentation; the registry is the system.**
Never hand-copy a schedule from prose into a crontab, and remember that
*registered* is not *installed in your crontab*. When the two disagree,
`cron --check` tells you which one your machine is actually following.

## The lane drainers, and standing down for free

`agent-task` and `agent-fix` work the capture lanes `dev task` and `dev bug`
file into: up to three issues per run, oldest first, each on its own branch named
`agent/<lane>/<issue>` and opened as its own **draft** pull request for a person to
review. Both live in `scripts/reporting/drain.py`, and they ship switched off in
`scripts/reporting_schedule_allowlist.yaml`. Turning one on means deciding who
reviews its pull requests.

Most nights a lane is empty, so the empty check runs before any agent and costs
a `gh issue list`. An empty lane is `declined`, with a ledger row and a
heartbeat; a lane GitHub could not answer for is `failed`, because "I could not
look" is not "empty". An issue that already has an open draft from its drainer,
or that has failed three times, is skipped; the second kind is named, here and in
`./dev inbox`, so a parked lane never reads as empty. The attempt count is a marker comment
on the issue itself. A run the account's usage cap stopped is `failed` but spends no
attempt, because nobody looked at the issue.

A run stops at the first issue that fails, and does not start another when a whole
agent run might not fit in `RUN_BUDGET_S`. To change how many it works, append
`ISSUES_PER_RUN["agent-fix"] = 1` to `scripts/reporting/jobs.py`. To have one issue
worked now, whatever its place in the queue, run
`dev report agent-fix --issue <n>`. It exits 2 when the issue is closed, lacks the
lane's label, or already has a draft open; spent attempts do not stop it. A branch left
by an earlier attempt is kept, and the new one is named `agent/<lane>/<issue>-2`.

Each branch starts from the base branch origin holds at that moment, fetched before
every issue. The checkout itself is not moved.

`dep-migrate` drains a different queue, and it also ships switched off.
`dependabot-auto-merge.yml` merges patches, minors and dev-tool majors itself,
and labels a runtime major it holds `dependabot-runtime-major`. Each night the
job takes the oldest one, branches from Dependabot's head as
`agent/migrate/<pr>`, and has the agent migrate the code, capped at
`--max-turns`. Then the job runs `dev test unit` itself. Green opens a draft
pull request linking Dependabot's, which stays open. Red opens nothing: it
comments the agent's notes on Dependabot's pull request and labels it
`migration-failed`. A bump that needs no change is labelled
`migration-not-needed`. Either label takes the pull request out of the queue.

Every agent runs as a **seat**, one of `SEATS` in `scripts/reporting/jobs.py`.
The generated cron block sets `SB_SEAT`, and `cron --check` is
red when the installed block names any seat but `CRON_SEAT`. `personal`, the only
seat shipped, is whoever is logged into `claude` and `gh` on the host. An
automation seat names the variables holding its Claude and GitHub tokens. When
one is unset the run is recorded `failed` and its monitor goes down, rather than
falling back to `personal`. Each ledger row records the seat that ran.
§ Adding a seat has the steps.

Every job starts `schedule_offset()` minutes after its slot, from a hash of the
checkout's path, so checkouts sharing one host's crontab do not all start at
once. Set `SCHEDULE_OFFSET_PINNED` in `jobs.py` to choose it, or 0 to turn it off.

`dev report <key> --dry-run` runs any job's deterministic stage, says what
the agent stage would do, and records nothing.

`overnight` has no agent. Every night it writes `tmp/reporting/overnight.md`:
what failed, what is overdue, or that the night was idle, because "no digest"
reads the same as "the jobs died".

`dev report status --json` is the machine view: every job's last result,
its age, whether it is overdue against its cron schedule, and its next run.
sky.boss reads that envelope, so adding a tree there is a `projects.toml` entry.

## The grid is load-bearing

Two rules generate it, and both are about a resource nothing locks: **one shared
working tree**.

1. **Only one committing job in flight at a time.** Nearly every job spawns an
   agent that edits and commits the same tree, and several regenerate the same
   derived docs. Run concurrently, they race on git and on those files — and the
   loser's work vanishes with no error. Jobs that commit nothing may share a
   window.

2. **Weekly work is partitioned by weekday.** One lane per weekday, sized at
   several times the observed run length. The margin is the point: a block sized
   to today's runtime is a bet that runtime never grows, and it leaves no room
   for the next job. Scheduling as a mutex only works while somebody re-derives
   the whole grid each time a job is added — and that is exactly what stops
   happening.

The nightly spine is a **pipeline**: agents commit → a gate checks what they
committed → a repair job fixes what the gate found → a digest reports the night
as a closed set. Putting the heavy agents *after* the gates would leave every
agent commit ungated until the following night.

## Detection latency should match consequence latency

This is the rule that decides where a check belongs. Nothing on the integration
branch reaches a user until a release, so **a check belongs on a nightly (or on
the release train) unless its cost grows before then**. Two kinds of thing do
grow, and stay fast:

- A **whole-project** gate, where one error blocks every commit repo-wide.
- **Security advisories**, where the window is the exposure.

Everything else is detection at ≤24h, and that is a deliberate trade, not a gap.

## A job that cannot answer correctly declines

`declined` is a first-class outcome, distinct from `failed`. A job that finds the
tree on the wrong branch, or holding somebody's uncommitted work, **stands down,
records why, and still pings its heartbeat** — because a job that executed and
chose not to answer must stay distinguishable from a dead cron.

**Refuse, don't warn.** A job that declines costs you a cycle and nothing else. A
job that warns and proceeds produces a **verdict**, and a wrong verdict is read
as a right one. The two outages behind this rule both had a scheduled job grade
whatever branch the shared tree was sitting on and report green while the real
base branch was failing — and both errors flattered the base branch, which is
the direction that ships something broken.

## Two rails on the outcome record

Enforced once, in [`run_ledger.py`](../scripts/reporting/run_ledger.py), so a new
job cannot forget them:

- **A job whose agent never ran must not report `ok`.** A collection stage that
  succeeded and a triage stage that never started look identical from outside,
  and the second is a job that has quietly stopped working.
- **A red gate may not report `ok`.** A job that finds a problem and records
  success has inverted its own purpose.

## Remediation — what a job may fix itself

Every job carries a `fix_policy`, and it **defaults to `none`**. A job added
without thinking about blast radius gets no autonomy rather than inheriting
whatever the entry above it had.

| Policy       | May                                                          |
| ------------ | ------------------------------------------------------------ |
| `none`       | Report only; never write to the repo                         |
| `own-report` | Write and commit its own report file, nothing else           |
| `docs`       | Repair generated docs and commit them                        |
| `code`       | Open a pull request; never merge, never push to a protected branch |

The policy is passed to the agent **explicitly** in its prompt — an agent that
does not know its blast radius will pick one. What exceeds the policy is
escalated as a finding, not acted on: an unattended change nobody authorised is
worse than a finding nobody acted on.

## Which agent runs the triage stage

The collection stage is deterministic Python with no dependencies. Only triage
shells out. The default, and the only invocation tested here, reads the prompt
on stdin:

```bash
claude -p --permission-mode acceptEdits --output-format json
```

`--output-format json` is what puts `cost_usd`, `num_turns` and `tokens` on each
ledger row. An agent that prints anything else still runs; its rows carry
`null` there, which reads as "not measured" rather than as free.

An override is an argv template in `SB_AGENT_CMD`. `{prompt}` is
replaced with the whole prompt and the argv is executed directly, never through a
shell, so `codex exec {prompt}` and `aider --yes --message={prompt}` both work as
shapes. One argument holds at most 128 KiB on Linux, so a longer prompt is
declined for an override; the default has no such limit. A collection over
200,000 characters is declined for either, rather than cut mid-JSON.

**There is deliberately no table of supported agents.** Nothing in this
repository can test one, and an adapter that is subtly wrong fails unattended at
03:15, which is the one place the failure is invisible. Before pointing this at
something else, satisfy the contract in `scripts/reporting/agent_runner.py` —
above all: **exit non-zero unless the agent actually did the work.** The ledger
records `ok` on a zero exit, and its central rail is that a job whose agent
never ran must not report `ok`. An agent that exits 0 after refusing the task
inverts that rail, and the ledger then reports health it has no evidence for.

A template with no `{prompt}` token is refused rather than run: an agent invoked
with no instruction starts, does nothing, and exits 0 — the failure that looks
most like success.

A zero exit is not enough on its own. A job that names an artifact is `failed`
when neither HEAD nor the artifact moved, and a job that commits is `failed` when
HEAD did not move. The row's reason names any tools the agent was refused, read
from the JSON result's `permission_denials`.

**To run a shipped job at another time**, append its cadence and cron fields in the
same file's own space, then run `./dev report cron --install`:

```python
SCHEDULE["agent-fix"] = ("Mon 03:15", "15 3 * * 1")
```

`report cron --check` finds a job's line by its command and does not compare its
time, so it stays green over a crontab that still holds the old one.

**When a job needs a tool your allow rules do not grant**, add it in
`scripts/reporting/jobs.py` as an append in that file's own space, not in the
crontab line:

```python
AGENT_TOOLS["repo-report"] = ("Bash(./dev docs *)",)
```

The runner passes these as `--allowedTools` on the default command. An
`SB_AGENT_CMD` override gets nothing added, because it names its
own agent and its whole argv. A grant for a job that no longer exists fails
`tests/test_reporting_jobs.py`.

**To have a job's commit reach origin**, append `AUTO_PUSH.add("repo-report")`
in the same space. It is off by default, because it opens and auto-merges a pull
request unattended on this host's credentials, with no review. The runner does
this, not the agent, so no grant needs a push. It takes only a commit that touches
nothing but the job's `writes` file, after a full `./dev check pre-push`, and
never forces. The commit goes to a `report/<job>-<sha>` branch and the base branch
is put back; the next run fast-forwards it to whatever merged.

An `ok` row means the pull request is open with auto-merge set, not that it merged.
The job's next run asks: a pull request closed unmerged, or open with failed
checks, gets a `failed` row of its own naming it, and that run then closes it and
opens a new one. One still pending when the next run starts is replaced without a
verdict. A job stopped before its branch is pushed is recorded `failed` with its
commit still local, and later runs fail until that commit is pushed or dropped.

`./dev doctor` checks the route before a run needs it: every check the base
branch requires is defined by a workflow a report pull request starts, and `gh`
is signed in and `origin` answers under the environment the installed crontab
gives its jobs, in the checkout that crontab names. It also reports
`allow_auto_merge` and `allow_merge_commit`, which the runner's `--merge` needs.

## cron does not give you your login PATH

A job that works in your shell and not under cron is almost always this, and it
fails by not finding an interpreter — which reads as a broken job rather than a
broken environment. The generated crontab block sets `PATH` explicitly for
exactly this reason; `tests/test_reporting_jobs.py` asserts it still does.

---

## Adding a job

1. Add a `Job(...)` entry to `scripts/reporting/jobs.py`. **Decide its
   `fix_policy` explicitly**, and if it writes a report, its `findings_sink`:
   where a finding goes that the job may not fix. Name the prompt file after the
   module (`prompts/<module>.md`) — that is how the policy is resolved.
2. Write `scripts/reporting/<module>.py` with a `main()`: deterministic
   collection, then `agent_runner.run_triage(<key>, collected)`. Shell out
   through `scripts/reporting/shellout.py`: cron's `PATH` can lack the tool,
   and a bare `subprocess.run` then raises instead of returning a code.
3. Write `scripts/reporting/prompts/<module>.md`. State what **not** to write as
   explicitly as what to write — an unconstrained report is padded to look
   substantial and is not read next week either.
4. Add its heartbeat variable to `.env.example`.
5. If it writes into `docs/reports/regular/`: **seed the report file** and add
   its filename to `ANCHORED_REPORTS` in `scripts/docs/release_window.py`, so
   the window is stamped and the release freeze archives it. Then have the
   prompt re-stamp **only** that report (`--apply --only <name>.md`) — a bare
   `--apply` dirties every anchored report, and a job that then commits just its
   own leaves the rest claiming a refresh that never happened.
6. If it should not be scheduled yet, add it to
   `scripts/reporting_schedule_allowlist.yaml` **with a reason**. Otherwise
   re-run `dev report cron --install`.

Steps 1–5 are cross-checked by `tests/test_reporting_jobs.py`, and step 2's
shell-outs by `tests/test_reporting_shellout.py`. Only step 6's
crontab half is unenforceable from here — it is a change to a crontab on a host
this repo cannot see.

---

## Adding a seat

1. In `scripts/reporting/jobs.py`, append the seat in that file's own space, and
   say that scheduled jobs use it:

   ```python
   SEATS += (Seat("team", "the automation seat", "TEAM_CLAUDE_TOKEN"),)
   CRON_SEAT = "team"
   CRON_WRAPPER = "$HOME/.local/bin/with-seat team"
   ```

   The third field names the variable holding a `claude setup-token` token. A
   fourth names one holding a GitHub token; without it the seat uses `gh`'s login.
2. Declare each variable in `.env.example`, empty, with `# secret` on the line above.
3. Supply the token. Cron starts with an almost empty environment and no login
   session, so a token exported in your shell never reaches a job. `CRON_WRAPPER` is
   the command every cron line runs its job through, and **putting the token in the
   environment is its work**: it is host tooling this repository does not ship. It
   takes the job as its trailing arguments and passes its output and exit code on.
   Without a token it should still run the job with the variable unset, so the
   refusal reaches the ledger and the monitor.
4. Run `dev report cron --install`, then `dev report cron --check`. The installed
   block does not follow the registry by itself.

Never write a token into `jobs.py`, `CRON_WRAPPER` or the crontab: the first two are
committed, and `cron --install` saves copies of the third.

`cron --check` does not try the token. The first run does, and says so in
`dev report watch`.

## What this is not

It is not a replacement for review, and it is not a way to get more work done
unattended. It is a way to make the repo's **slow-moving problems visible on a
schedule** — the ones nobody would ever choose to look for on a Tuesday, and
which are therefore found by accident, late, or never.
