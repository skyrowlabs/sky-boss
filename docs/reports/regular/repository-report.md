---
commit_range: v0.3.0..HEAD
generated: "2026-12-13T04:11:02Z"
previous_release: v0.3.0
release: unreleased
status: in-flight
---

# Repository Report

> **Window:** unreleased (since v0.3.0) — `v0.3.0..HEAD` (158 commits, at `71953c3`)

This window opened at the v0.3.0 tag and is still in flight, so none of it is
in a release yet.

## Metrics

| Measure | Value | Source |
| ------- | ----- | ------ |
| Commits | 158: 97 non-merge, 61 merges | collected data; `git rev-list --count --merges` / `--no-merges` |
| Commits by type | chore 35, feat 29, docs 21, fix 9, test 5 | collected data |
| Most-changed files | `docs/TODO/command-deck.md` 36 commits; `skyboss/deck.py` 27; `tests/test_deck.py` 24; `.skeletor.json` 18; `docs/assets/skeletor-version.svg` 13 | collected data |
| Tree diff | 161 files, +13,365 / −1,045 | `git diff --shortstat v0.3.0..HEAD` |
| Product diff | 22 files under `skyboss/` and `plugin/`, +4,584 / −472 | `git diff --shortstat -- skyboss plugin` |
| `skyboss/deck.py` | 6,596 lines | `wc -l` |
| Findings in collected data | 0 | collected data |

The collected data has no coverage figure, so none is given here.

## What changed

These are the 12 commits since the previous edition (`7b662b9`):

**Agent sessions** (`skyboss/agents.py`)

- **`sb agents` now reads Claude Desktop's session store** (aa352af).
  `desktop()` at `skyboss/agents.py:370` puts Desktop's status word on live
  rows that are not busy. It also appends Desktop sessions that have no
  process as `parked`, or as `blocked` when they are waiting on the operator.
  Archived sessions and sessions idle for more than 7 days are left out
  (`PARKED_WINDOW`, `:338`). The store path comes from `desktop_store()`
  (`:344`), and `SB_CLAUDE_DESKTOP` overrides it (`.env.example`). The suite
  sets that variable empty, so no test reads the operator's sidebar
  (`tests/conftest.py`). The plan is [[agent-sessions]] round 5.
- **A `for` column says why a session is waiting** (4360c75). It comes from
  the registry's `waitingFor` (`waiting_for`, `skyboss/agents.py:269`). It is
  drawn only when some row has a value (`SPARSE`, `:596`). The same column
  was added to `sb deck queue` (`skyboss/deck.py:5160`, `:5394`). The plan is
  [[command-deck]] round 27.

**Dependencies**

- Python group (68956d4): `httpx2` ≥2.17.0, `platformdirs` ≥4.14.9,
  `uvicorn` ≥0.55.0.
- Tooling group (223010f): `eslint` ^10.16.0, `globals` ^17.15.0.
- Electron ^45.5.0 (8a74032).
- `cross-spawn` 7.1.2 in the root `package-lock.json` (8132a7e).

Earlier in the window, covered in previous editions: twelve skeletor upgrades
to v0.94.3, `scripts/like_ci.py`, the deck's profiles and sessions (5f4b532),
WATCHERS (19d59c7), the M-/ overlay (3830eef), tab lead and move (55f2036), the
launcher and folder trust (641755c), and the canvas no longer waiting on
NetworkManager (4191326).

## Risks

New this week:

- **The Desktop reader has only been tested against fixtures.**
  `skyboss/agents.py:381` globs `*/*/local_*.json` and reads the fields
  `cliSessionId`, `lastActivityAt`, `isArchived` and
  `postTurnSummary.status_category`. Desktop does not version that format. If
  a Desktop update renames a field, the reader does not fail: it draws nothing
  for those sessions, and that output looks the same as having no parked
  sessions.
- **Desktop records are added to the registry's read count**
  (`tally.read += extra.read`, `skyboss/agents.py:743`). Suppose the registry
  is present but empty, and every Desktop record is archived or older than 7
  days. `empty_reason` then reports "N record(s) read, none live", and N is
  Desktop files, not registry records. Choosing the right wording needs a
  ruling, so this has not been filed.
- **`--scope outside` now includes parked sessions.** They have no process,
  so `deck.claimed` (`skyboss/deck.py:5351`) never matches them, and they are
  listed as outside the deck even though they are not running. Whether that
  is intended needs a ruling.

Carried over and re-checked at `71953c3`:

- **The CSS sweep still reads `tmp/like-ci/`.** `tests/test_theme.py:397`
  walks `PROJECT_ROOT.rglob("*.css")`, and `scripts/like_ci.py:163` checks
  out a clone under `VENVS` (`TMP_DIR / "like-ci"`, `:31`).
  [#116](https://github.com/skyrowlabs/sky-boss/issues/116) is still open.
- **`scripts/like_ci.py:26` imports private names** (`_runner_files`, `_take`)
  from `scripts/rehearse_scheduled.py`. A skeletor upgrade that renames either
  one breaks it without a merge conflict.
- **Deleting a session cannot be undone.** `shutil.rmtree` at
  `skyboss/decksession.py:253` runs without a backup first. Needs a ruling.
- **The #84 race is narrowed, not closed.** A Claude Code write between the
  re-read at `skyboss/decktrust.py:82` and `os.replace` at
  `skyboss/decktrust.py:89` is lost.
- **WATCHERS depends on Linux `/proc`** (`os.readlink` of fd 1,
  `skyboss/background.py:128`). Where that cannot be read, every watcher
  falls back to `SHELL` (`skyboss/background.py:125`).
- **The attach reload has no test against a real tmux** (`skyboss/deck.py:2550`,
  `reload_keeping_sizes` at `:4278`).
  [#110](https://github.com/skyrowlabs/sky-boss/issues/110) is still open.
- **A recheck line can join an operator's draft**: `TELL_AT_ONCE`
  (`skyboss/deck.py:1392`, used at `:1411`). Needs a ruling.
- **This report is published unattended** (`AUTO_PUSH` at
  `scripts/reporting/jobs.py:380`).

## What is unfinished

The ready queue in `docs/todo_index.json` is empty, and no open plan has a
`queue_order`:

1. [[command-deck]]: `in-progress`, 0 open tasks, updated 2026-12-09 (round 27).
2. [[deck-tab]]: `planned`, 24 open tasks.
3. [[grid-observability]]: `planned`, 13 open tasks.
4. [[highlight]]: `in-review`. Its review is recorded as "pushed to develop".
