---
commit_range: v0.3.0..HEAD
generated: "2026-12-20T04:11:23Z"
previous_release: v0.3.0
release: unreleased
status: in-flight
---

# Repository Report

> **Window:** unreleased (since v0.3.0) — `v0.3.0..HEAD` (180 commits, at `7468841`)

This window opened at the v0.3.0 tag and is still in flight, so none of it is
in a release yet.

## Metrics

The collected data was taken at `dd3191a` (178 commits). HEAD has since moved
to `7468841`, two commits later. Its own figures are marked "at HEAD".

| Measure | Value | Source |
| ------- | ----- | ------ |
| Commits | 180 at HEAD: 110 non-merge, 70 merges | `./dev docs release-window`; `git rev-list --count --merges` / `--no-merges` |
| Commits by type | chore 41, feat 30, docs 23, fix 11, test 6 | collected data |
| Most-changed files | `docs/TODO/command-deck.md` 39 commits; `skyboss/deck.py` 30; `tests/test_deck.py` 25; `.skeletor.json` 21; `docs/assets/skeletor-version.svg` 16 | collected data |
| Tree diff | 188 files, +15,709 / −1,191 (at HEAD) | `git diff --shortstat v0.3.0..HEAD` |
| Product diff | 23 files under `skyboss/` and `plugin/`, +4,767 / −497 (at HEAD) | `git diff --shortstat -- skyboss plugin` |
| `skyboss/deck.py` | 6,733 lines (at HEAD) | `wc -l` |
| Findings in collected data | 0 | collected data |

The collected data has no coverage figure, so none is given here.

## What changed

These are the 12 non-merge commits since the previous edition (`548ec2e`):

**Deck** (`skyboss/deck.py`, `skyboss/deckasks.py`)

- **`sb deck tab close NAME [--force]`** (35c9c63, closes #132). `close_tab`
  is at `skyboss/deck.py:4032`. It refuses to close the lead tab, and refuses
  a busy or waiting agent unless `--force` is given. It kills the tab's window
  (`:4049`) and removes the tab from the deck's save through `forget_tab`
  (`:4015`). It never edits `deck.toml`. Instead it warns which
  `sb deck profile edit` command would drop the tab from the profile.
- **`q` stops an action that is running in its popup** (c7d59da, fixes #128).
  The command now runs in its own process group (`start_new_session=True`,
  `:5147`). `_stop` (`:6381`) sends TERM and then KILL to that group.
- **A `pr:` test now reads the repo that its merge command names** (93e92bd).
  The repo comes from the `--repo`/`-R` flag in a `gh` `--run`
  (`skyboss/deckasks.py:101`), not from the row's working directory.

**Reporting**

- **The agent-task and agent-fix lanes drain weekly on Thursdays**, at 02:15
  and 03:15 (48e86a9). This is set by `_WEEKLY_DRAIN` in
  `scripts/reporting/jobs.py:386`.

**Scaffold**

- Three skeletor upgrades: v0.101.0 (659482f), v0.102.0 (a885287) and
  v0.104.0 (5f4b080). v0.101.0 added the comment-budget gate
  (`scripts/check_comment_budget.py`) and `scripts/holds.py`. Its CI step was
  ported by hand into the held `ci.yml`.

**Tests and docs**

- Parked-session fixtures are now dated from the real clock (dafc55b). The
  fixed 2026-12-07 dates had fallen outside the 7-day window on 2026-12-14,
  so the tests started failing on that date.
- The `agent-sessions` body header now carries its last round's date (b52c6dc).
- `/feature` now covers planning only, and "implement X" goes to `/implement`
  (8be09b8).

**Dependencies**

- Electron 45.6.1 (d96e6fc). `uvicorn` 0.56.0 and `httpx2` 2.18.1 (7018eef).

Earlier in the window, covered in previous editions: the Claude Desktop
session reader (aa352af), the `for` column (4360c75), skeletor upgrades to
v0.94.3, the deck's profiles and sessions, WATCHERS, the M-/ overlay, tab
lead and move, and the launcher and folder trust.

## Risks

New this week:

- **A tab that closes itself can drop out of the save and still be running.**
  When the closing pane is the tab's own (`own`, `skyboss/deck.py:4046`),
  `forget_tab` runs before `kill-window`. If `kill-window` then fails
  (`:4050`), the command raises an error, but the tab has already been removed
  from the save and the session record. The next resume will not reopen it.
  The order is forced: a pane cannot record anything after its own window is
  killed. So this needs a ruling on the right behaviour, not just a fix, and
  it has not been filed.
- **The comment-budget gate is new to CI** (659482f). Its budget is
  `scripts/comment_budget.json`, and it now runs on every push
  (`.github/workflows/ci.yml:188`). A
  comment-heavy change that passed last week can fail this week.

Carried over and re-checked at `7468841`:

- **The CSS sweep still reads `tmp/like-ci/`** (`tests/test_theme.py:397`).
  [#116](https://github.com/skyrowlabs/sky-boss/issues/116) is still open.
- **`scripts/like_ci.py:26` imports private names** (`_runner_files`, `_take`)
  from `scripts/rehearse_scheduled.py`. v0.101.0 changed 58 lines of that
  module without a conflict. The next rename would also arrive without
  one.
- **The Desktop reader has only been tested against fixtures**
  (`skyboss/agents.py:370`). Desktop records also count towards the registry's
  read total (`tally.read += extra.read`, `:743`). Wording that needs a ruling.
- **`--scope outside` includes parked sessions**, which `deck.claimed`
  (`skyboss/deck.py:5461`) can never match. Needs a ruling.
- **Deleting a session cannot be undone.** `shutil.rmtree` at
  `skyboss/decksession.py:260` runs without a backup first. Needs a ruling.
- **The #84 race is narrowed, not closed.** A write by Claude Code between
  the re-read and `os.replace` (`skyboss/decktrust.py:89`) is lost.
- **WATCHERS depends on Linux `/proc`** (`skyboss/background.py:128`).
- **The attach reload has no test against a real tmux**
  (`reload_keeping_sizes`, `skyboss/deck.py:4388`).
  [#110](https://github.com/skyrowlabs/sky-boss/issues/110) is still open.
- **A recheck line can join an operator's draft**: `TELL_AT_ONCE`
  (`skyboss/deck.py:1393`, used at `:1412`). Needs a ruling.
- **This report is published unattended**
  (`AUTO_PUSH.add("repo-report")`, `scripts/reporting/jobs.py:380`).

Nothing new was filed. Every new risk above needs a ruling, and the carried
work items already have issues.

## What is unfinished

The ready queue in `docs/todo_index.json` is empty, and no open plan has a
`queue_order`:

1. [[command-deck]]: `in-progress`, 0 open tasks, updated 2026-12-15.
2. [[deck-tab]]: `planned`, 24 open tasks.
3. [[grid-observability]]: `planned`, 13 open tasks.
4. [[highlight]]: `in-review`. Its review is recorded as "pushed to develop".
