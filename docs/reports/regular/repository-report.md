---
commit_range: v0.3.0..HEAD
generated: "2026-11-29T04:11:37Z"
previous_release: v0.3.0
release: unreleased
status: in-flight
---

# Repository Report

> **Window:** unreleased (since v0.3.0) — `v0.3.0..HEAD` (140 commits, at `d0c252d`)

This window opened at the v0.3.0 tag and is still in flight, so none of it is
in a release yet.

**No product code changed since the previous edition** (933e88b, written at
`b3e374e`): `git diff b3e374e..HEAD -- skyboss plugin` is empty. The 15 commits
since then are skeletor upgrades, dependency bumps, one test fix and the
previous edition itself.

## Metrics

| Measure | Value | Source |
| ------- | ----- | ------ |
| Commits | 140: 87 non-merge, 53 merges | collected data; `git rev-list --count --merges` / `--no-merges` |
| Commits by type | chore 29, feat 27, docs 19, fix 9, test 5 | collected data. These sum to 89; the rest are merges with no type |
| Most-changed files | `docs/TODO/command-deck.md` 35 commits; `skyboss/deck.py` 26; `tests/test_deck.py` 23; `.skeletor.json` 18; `docs/assets/skeletor-version.svg` 13; `CLAUDE.md` and `docs/todo_index.json` 11 each | collected data |
| Tree diff | 161 files, +13,071 / −1,020 | `git diff --shortstat v0.3.0..HEAD` |
| Test diff | 45 files under `tests/`, +4,978 / −162 | `git diff --shortstat -- tests` |
| Product diff | 22 files under `skyboss/` and `plugin/`, +4,431 / −461 — identical to the previous edition | `git diff --shortstat -- skyboss plugin` |
| Since the previous edition | 43 files, +1,490 / −234, none under `skyboss/` or `plugin/` | `git diff --shortstat b3e374e..HEAD` |
| `skyboss/deck.py` | 6,592 lines at HEAD, unchanged | `wc -l` |
| Findings in collected data | 0 | collected data |

The collected data has no coverage figure, so none is given here.

## What changed

Items marked *(new)* landed after `b3e374e`. Everything else is recorded in
the previous edition and is summarised here only.

### Structure and tooling

- *(new)* **Skeletor v0.88.0 → v0.94.3** in five upgrades (e3cc6f1, d78d14d,
  eb65445, 663d032, 8722036; merged in d0c252d, `.skeletor.json:3`). What
  arrived with them, by file:
  - `scripts/like_ci.py` (+246, new): runs `ci.yml`'s unit job on this host in
    a venv without system site-packages, inside a clone of the tree at
    `tmp/like-ci/checkout` (`scripts/like_ci.py:163`).
  - Five new test files: `tests/test_like_ci.py`,
    `tests/test_upgrade_is_finished.py`,
    `tests/test_shell_fakes_print_with_printf.py`,
    `tests/test_release_freeze_allowlist.py` and
    `tests/test_coverage_nightly_subject.py`.
  - `scripts/hold_anchors.py` (+93, new); `tests/guards.py` (+50) and
    `scripts/manifest.py` (+44) extended.
  - `cli/pr.py`, `cli/test_cmds.py` and `scripts/reporting/status.py` extended.
- *(new)* **Dependencies**: the python group (b0058b3), electron (2e58868) and
  eslint 10.14.0 → 10.15.0 (8aea4ec).
- *(new)* **`tests/test_docs.py` scans only files git does not ignore**
  (9887428). `tmp/like-ci/` held venvs and a copy of the tree, and the
  slug scan had been reading both.
- Earlier in the window: seven further skeletor upgrades to v0.88.0; this
  job's commit is published by the runner (01c610c,
  `scripts/reporting/jobs.py:380`).

### The deck and fixes

Nothing new. Earlier in the window: profiles and sessions separated (5f4b532),
the WATCHERS pane (19d59c7), the M-/ overlay (3830eef), tab lead and move
(55f2036), the launcher, several decks at once, folder trust and the #84 retry
(641755c); the canvas no longer waits on NetworkManager (4191326).

## Risks

- *(new)* **One whole-tree scan still reads `tmp/like-ci/`.** The CSS sweep at
  `tests/test_theme.py:397` walks `PROJECT_ROOT.rglob("*.css")` and skips only
  `vendor`, `.venv` and `node_modules`. `scripts/like_ci.py:163` puts a clone
  of the tree under `tmp/`, so a checkout left from another branch is judged
  as part of this one. `tests/test_imports.py:97` skips `tmp`, and 9887428 fixed
  `tests/test_docs.py`; this one was missed. Filed as
  [#116](https://github.com/skyrowlabs/sky-boss/issues/116).
- *(new)* **Five skeletor upgrades in one day (2026-11-26), merged together.** Each one can
  rename or reshape a template helper this tree imports with no merge conflict
  to show it. `scripts/like_ci.py` already imports private names
  (`_runner_files`, `_take`) from `scripts/rehearse_scheduled.py`
  (`scripts/like_ci.py:26`), so a later upgrade that renames one breaks it
  without a conflict.
- **Deleting a session cannot be undone.** Unchanged:
  `shutil.rmtree` at `skyboss/decksession.py:253`, with no backup first, where
  `tools.toml`, `deck.toml` and `.claude.json` get one. Needs a ruling.
- **The #84 fix narrowed the race but did not close it.** Unchanged: a Claude
  Code write between the re-read at `skyboss/decktrust.py:82` and `os.replace`
  at `skyboss/decktrust.py:89` is still lost.
- **WATCHERS depends on Linux `/proc`** (`skyboss/background.py:128`). Where it
  cannot be read, every watcher degrades to `SHELL`
  (`skyboss/background.py:125`).
- **The attach reload has no test against a real tmux** (`skyboss/deck.py:2550`,
  `:4284`). [#110](https://github.com/skyrowlabs/sky-boss/issues/110) is still
  open.
- **A recheck line can join an operator's draft**: `TELL_AT_ONCE`
  (`skyboss/deck.py:1392`, `:1453`). Needs a ruling.
- **`skyboss/deck.py` is 6,592 lines**, +2,021 in the window. It did not grow
  this week.
- **This report is published unattended** (`scripts/reporting/jobs.py:380`).

## What is unfinished

`docs/todo_index.json` has an empty ready queue, and no open plan carries a
`queue_order`. Unchanged since the previous edition:

1. [[command-deck]]: `in-progress`, priority medium, 0 open tasks, updated
   2026-11-20.
2. [[deck-tab]]: `planned`, priority medium, 24 open tasks, updated 2026-11-06.
3. [[grid-observability]]: `planned`, priority medium, 13 open tasks, updated
   2026-11-03.
4. [[highlight]]: `in-review`, priority low, updated 2026-09-16. Its review is
   recorded as "pushed to develop".
