---
commit_range: v0.3.0..HEAD
generated: "2026-12-06T04:10:38Z"
previous_release: v0.3.0
release: unreleased
status: in-flight
---

# Repository Report

> **Window:** unreleased (since v0.3.0) — `v0.3.0..HEAD` (146 commits, at `7b662b9`)

This window opened at the v0.3.0 tag and is still in flight, so none of it is
in a release yet.

**Nothing meaningful changed since the previous edition** (b8ff52a, written at
`d0c252d`): the 6 commits since are that edition and two dependency bumps.
`git diff d0c252d..HEAD -- skyboss plugin` is empty.

## Metrics

The collected data was taken at `d0c252d` (140 commits). `./dev docs
release-window` now reports 146 at `7b662b9`. The six extra commits are listed
under *What changed*.

| Measure | Value | Source |
| ------- | ----- | ------ |
| Commits | 146: 90 non-merge, 56 merges | `./dev docs release-window`; `git rev-list --count --merges` / `--no-merges` |
| Commits by type | chore 29, feat 27, docs 19, fix 9, test 5, at `d0c252d` | collected data. The two bumps and this report's predecessor are not in it |
| Most-changed files | `docs/TODO/command-deck.md` 35 commits; `skyboss/deck.py` 26; `tests/test_deck.py` 23; `.skeletor.json` 18; `docs/assets/skeletor-version.svg` 13 | collected data |
| Tree diff | 161 files, +13,056 / −1,026 | `git diff --shortstat v0.3.0..HEAD` |
| Product diff | 22 files under `skyboss/` and `plugin/`, +4,431 / −461, unchanged | `git diff --shortstat -- skyboss plugin` |
| `skyboss/deck.py` | 6,592 lines, unchanged | `wc -l` |
| Findings in collected data | 0 | collected data |

The collected data has no coverage figure, so none is given here.

## What changed

Since `d0c252d`:

- **Python group** (2d23d76, merged 227bc36): `platformdirs` floor 4.14.5 →
  4.14.8 (`requirements-dev.txt`); `PyYAML` floor 6.0.3 → 6.0.4
  (`requirements.txt`, `scripts/requirements.txt`).
- **Electron** ^45.3.3 → ^45.4.1 (360a507, merged 7b662b9;
  `electron/package.json`).

Earlier in the window, recorded in previous editions: twelve skeletor upgrades
to v0.94.3, `scripts/like_ci.py`, the deck's profiles and sessions (5f4b532),
WATCHERS (19d59c7), the M-/ overlay (3830eef), tab lead and move (55f2036), the
launcher and folder trust (641755c), and the canvas no longer waiting on
NetworkManager (4191326).

## Risks

No new risk this week. All of these are carried over and were re-checked at
`7b662b9`:

- **The CSS sweep still reads `tmp/like-ci/`.** `tests/test_theme.py:397`
  walks `PROJECT_ROOT.rglob("*.css")`, and `scripts/like_ci.py:163` puts a
  clone of the tree under `tmp/`.
  [#116](https://github.com/skyrowlabs/sky-boss/issues/116) is still open.
- **`scripts/like_ci.py:26` imports private names** (`_runner_files`, `_take`)
  from `scripts/rehearse_scheduled.py`. A skeletor upgrade that renames either
  one breaks it without a merge conflict.
- **Deleting a session cannot be undone.** `shutil.rmtree` at
  `skyboss/decksession.py:253` runs without a backup first. Needs a ruling.
- **The #84 race is narrowed, not closed.** A Claude Code write between the
  re-read at `skyboss/decktrust.py:82` and `os.replace` at
  `skyboss/decktrust.py:89` is lost.
- **WATCHERS depends on Linux `/proc`** (`skyboss/background.py:128`). Where it
  cannot be read, every watcher falls back to `SHELL`
  (`skyboss/background.py:125`).
- **The attach reload has no test against a real tmux** (`skyboss/deck.py:2550`,
  `reload_keeping_sizes` at `:4278`).
  [#110](https://github.com/skyrowlabs/sky-boss/issues/110) is still open.
- **A recheck line can join an operator's draft**: `TELL_AT_ONCE`
  (`skyboss/deck.py:1392`, used at `:1411`). Needs a ruling.
- **This report is published unattended** (`AUTO_PUSH` at
  `scripts/reporting/jobs.py:380`).

## What is unfinished

`docs/todo_index.json` has an empty ready queue, and no open plan carries a
`queue_order`. Unchanged since the previous edition:

1. [[command-deck]]: `in-progress`, 0 open tasks.
2. [[deck-tab]]: `planned`, 24 open tasks.
3. [[grid-observability]]: `planned`, 13 open tasks.
4. [[highlight]]: `in-review`. Its review is recorded as "pushed to develop".
