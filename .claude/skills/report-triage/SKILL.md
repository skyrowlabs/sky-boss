---
name: report-triage
description: Turn a report's findings into filed work — re-verify each claim against the live tree, drop the ones already done, dedupe against issues in every state, route the rest to the artifact that owns them, and file only what nothing tracks. Use when the user says "triage the report", "action the findings", "what should we do about the repo report", or names a report under docs/reports/.
---

# /report-triage — Turn a Report's Findings Into Work

A report ends in findings, and nothing reads them unless somebody opens the file.
This skill is that reader.

**A report cannot know what was fixed after its data was collected.** Some of its
findings are already done by the time you read them, and filing those spends a
drainer's run on finished work. So the order is **verify → dedupe → route →
file**, and most of the effort belongs in the first two.

---

## Step 0 — Read the last pass

```bash
ls docs/reports/occasional/
```

Read the most recent triage there, if there is one. It says what was already
done, what was filed and what was left to the owner. A finding that keeps coming
back is usually an owner decision misfiled as a task.

## Step 1 — Pull out the claim list

```bash
ls docs/reports/releases/       # frozen editions, one directory per tag
ls docs/reports/regular/        # in-flight editions
```

For a release, read **every** edition frozen under its tag, in full: one that
summarises the others drops some of their findings.

List each claim that something is wrong, risky, unfinished or worth doing,
including the ones written only as prose. Note which edition it came from and the
commit range in that edition's header, which bounds how stale it can be.

**Do not summarise.** A summary of a report is a second report.

## Step 2 — Re-check every claim against the live tree

Find the cheapest command that settles each one:

| The claim                       | What settles it                                       |
| ------------------------------- | ----------------------------------------------------- |
| a file still does something     | read the live file, not the report's quote of it      |
| an issue is open, or undecided  | `gh issue view <n> --json state,stateReason,comments` |
| a fix has not shipped           | `git merge-base --is-ancestor <fix> <tag>`            |
| a count or a measurement        | re-run the command that produced it                   |

`--is-ancestor` answers by exit code: 0 shipped in that tag, 1 did not, anything
else means git could not tell. "Fixed on `develop`" and "shipped in
`<tag>`" are different statements; check the one the report makes.

Give every claim one verdict:

- **live** — you saw it still true, at a commit you can name.
- **already done** — name the commit or issue that closed it.
- **needs re-measuring** — you could not settle it cheaply. Never call this live.

**Before calling a finding live, look for a decision against it** where the code
is: a comment, a docstring, a plan's `## Dropped … and why` section. A report
sees the symptom and not the reason, and filing one asks an agent to undo a
choice somebody recorded.

## Step 3 — Dedupe against issues in all states

```bash
gh issue list --state all --search "<distinctive phrase from the finding>"
```

**All** states, not only open: a closed issue may be the fix, or the refusal.
Check `docs/TODO/README.md` too, for a plan that already carries the work.

Never file a second issue on a subject that has one. If the report adds something
the open issue lacks, that is a comment on the issue.

## Step 4 — Route each live finding to its owner

| The finding is                             | Where it goes                                            |
| ------------------------------------------ | -------------------------------------------------------- |
| a defect you can reproduce                 | `dev bug`                                            |
| small, self-contained work, not a defect   | `dev task`                                           |
| more than one sitting's work               | a `docs/TODO/` plan with a `shelf_status`                |
| a choice only the owner can make           | an owner decision, handed back with your recommendation  |

When a finding waits on the owner, file any part that does not, such as the check
that would have caught it.

## Step 5 — File, with provenance

Open `--finding` or `--why` with `From <report>-<tag>:`, so the next pass can tell
which edition a row came from. For an in-flight edition, `<tag>` is the release
its window starts from.

```bash
./dev bug "<one line>" \
  --finding "From <report>-<tag>: <path:line + what is wrong, re-checked at <sha>>" \
  --reproduce "<exact command; observed vs expected>" \
  --scope "<what is in, and what is explicitly out>" \
  --acceptance "<the assertions; the command that must pass>"

./dev task "<one line>" \
  --what "<the change, in terms of the files it touches>" \
  --why "From <report>-<tag>: <what is worse today without it>" \
  --acceptance "<the assertions; the command that must pass>"
```

There is no `--source` flag to pass: the job runner attributes a job's captures,
and one you file by hand is recorded as a session's.

Write the reproduction from the tree you checked, not from the report's prose.
If a capture is refused or falls back to a local file, say so in the sweep: that
finding is not in the queue.

## Step 6 — Write the sweep down

One file, `docs/reports/occasional/<date>-<slug>.md`, with `triage` in the slug so
Step 0 finds it, and the `> **Analyzed at:**` header that folder's README shows.
In this order:

1. **Already done** — each stale claim, with what closed it. This is the expensive
   half to work out again.
2. **Live and already tracked** — the issue or plan, and how you re-checked it.
3. **Filed** — each new issue or plan.
4. **Owner decisions** — the options, and your recommendation.
5. **Needs re-measuring** — what you could not settle, and what would settle it.

Every claim from Step 1 appears once. Then run `dev check docs` and commit the
file as `docs(reports):`.

---

## What to hand back

A short brief, not the tables: how many claims, how many were already done, how
many you filed, then each owner decision with your recommendation.

## Rules

1. **Fix nothing here.** Fixing turns a reading pass into an implementation pass.
2. **Never edit a frozen edition.** A correction goes in an `## Errata` block on
   the current in-flight edition, naming the release it corrects.
3. **Keep no index of triage passes.** Step 0's `ls` finds them, and a registry is
   one more thing to forget.
