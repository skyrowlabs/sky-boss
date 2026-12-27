---
commit_range: v0.3.0..HEAD
generated: "2026-12-27T04:11:32Z"
previous_release: v0.3.0
release: unreleased
status: in-flight
---

# Repository Report

> **Window:** unreleased (since v0.3.0) — `v0.3.0..HEAD` (192 commits, at `775d855`)

This window opened at the v0.3.0 tag and is still in flight, so none of it is
in a release yet. **No product code changed since the previous edition**:
`git diff 7468841..775d855 -- skyboss plugin` is empty.

## Metrics

The collected data was taken at `7468841` (180 commits), before the runner
fast-forwarded the checkout to `775d855` (192 commits). The first risk below
explains why. Figures marked "at HEAD" were read at `775d855`.

| Measure | Value | Source |
| ------- | ----- | ------ |
| Commits | 192 at HEAD: 116 non-merge, 76 merges | `./dev docs release-window`; `git rev-list --count --merges` / `--no-merges` |
| Commits by type | chore 41, feat 30, docs 24, fix 11, test 6 | collected data, at `7468841` |
| Most-changed files | `docs/TODO/command-deck.md` 39 commits; `skyboss/deck.py` 30; `tests/test_deck.py` 25; `.skeletor.json` 21; `docs/assets/skeletor-version.svg` 16 | collected data, at `7468841` |
| Tree diff | 190 files, +15,805 / −1,231 (at HEAD) | `git diff --shortstat v0.3.0..HEAD` |
| Product diff | 23 files under `skyboss/` and `plugin/`, +4,767 / −497 (at HEAD) | `git diff --shortstat v0.3.0..HEAD -- skyboss plugin` |
| `skyboss/deck.py` | 6,733 lines (at HEAD) | `wc -l` |
| Findings in collected data | 0 | collected data |

The collected data has no coverage figure, so none is given here.

## What changed

Between `7468841` and `775d855` there are five non-merge commits besides the
previous edition itself (ab9a5a3):

**Tests**

- The deck's attach reload now runs against a real tmux server (5b11e15,
  closes [#110](https://github.com/skyrowlabs/sky-boss/issues/110)). The test is
  `tests/test_deck_tmux.py:53`. It skips when tmux is not on PATH. The CI run on
  `775d855` reported 0 skipped on both Python versions, so it ran there.

**CI**

- Draft discipline now starts on `pull_request` instead of
  `pull_request_target` (7869426, `.github/workflows/pr-draft-discipline.yml:74`).
  GitHub blocks the old trigger in public repositories, so its runs ended in
  `startup_failure`. The job now skips pull requests from forks.

**Dependencies**

- Electron 45.7.0 (de5cfc7) and eslint 10.17.0 (d8b27e3).
- Raised floors: `PyYAML` 6.0.5, `uvicorn` 0.57.0, `platformdirs` 4.15.1 and
  `time-machine` 3.6.0, which was 2.14 (b507388).

Earlier in the window, covered in previous editions: `sb deck tab close`, `q`
stopping an action in its popup, the Claude Desktop session reader, the `for`
column, the deck's profiles and sessions, WATCHERS, the M-/ overlay, the
launcher and folder trust, and skeletor upgrades to v0.104.0.

## Risks

New this week:

- **This report's collected data can be older than the checkout it describes.**
  `scripts/reporting/repo_report.py:71` collects before `run_triage` starts,
  and the fast-forward comes later, at `scripts/reporting/agent_runner.py:326`.
  This run was handed 180 commits at `7468841` while HEAD was `775d855`. Filed
  as [#143](https://github.com/skyrowlabs/sky-boss/issues/143).
- **Draft discipline has not yet posted a comment under its new trigger.** Both
  `pull_request` runs so far were skipped. The job only runs for a pull request
  opened ready, by a person, from this repository
  (`.github/workflows/pr-draft-discipline.yml:94`).

Carried over. `skyboss/` is unchanged, so its locations still hold:

- **The CSS sweep still reads `tmp/like-ci/`** (`tests/test_theme.py:397`).
  A fix is waiting in draft pull request
  [#142](https://github.com/skyrowlabs/sky-boss/pull/142), with its checks
  green. [#116](https://github.com/skyrowlabs/sky-boss/issues/116) stays open
  until it merges.
- **A tab that closes itself can drop out of the save and still be running.**
  `forget_tab` runs before `kill-window` when the pane is the tab's own
  (`skyboss/deck.py:4048`). If the kill fails (`:4050`), the tab is already
  gone from the save. Needs a ruling.
- **`scripts/like_ci.py:26` imports private names** (`_runner_files`, `_take`)
  from `scripts/rehearse_scheduled.py`, so a rename upstream would break it.
- **The comment-budget gate can fail a comment-heavy change**
  (`.github/workflows/ci.yml:188`).
- **The Desktop reader has only been tested against fixtures**
  (`skyboss/agents.py:370`). Desktop records also count towards the registry's
  read total (`:743`). The wording needs a ruling.
- **`--scope outside` includes parked sessions**, which `deck.claimed`
  (`skyboss/deck.py:5461`) can never match. Needs a ruling.
- **Deleting a session cannot be undone.** `shutil.rmtree` at
  `skyboss/decksession.py:260` runs without a backup first. Needs a ruling.
- **The #84 race is narrowed, not closed.** A write by Claude Code between
  the re-read and `os.replace` (`skyboss/decktrust.py:89`) is lost.
- **WATCHERS depends on Linux `/proc`** (`skyboss/background.py:128`).
- **A recheck line can join an operator's draft**: `TELL_AT_ONCE`
  (`skyboss/deck.py:1393`, used at `:1412`). Needs a ruling.
- **This report is published unattended**
  (`AUTO_PUSH.add("repo-report")`, `scripts/reporting/jobs.py:380`).

Closed since the previous edition: the attach reload with no real-tmux test.

## What is unfinished

The ready queue is empty, and no open plan has a `queue_order`. None of the
four plans has changed since the previous edition:

1. [[command-deck]]: `in-progress`, 0 open tasks, updated 2026-12-15.
2. [[deck-tab]]: `planned`, 24 open tasks, updated 2026-11-06.
3. [[grid-observability]]: `planned`, 13 open tasks, updated 2026-11-03.
4. [[highlight]]: `in-review`, updated 2026-09-16. Its review is recorded as
   "pushed to develop".
