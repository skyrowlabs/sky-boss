# Comments

The convention applies to all of your code. The budget below counts only your Python and
JavaScript/TypeScript, and **CI blocks on it.**

## What a Comment Says

A comment says what the code guarantees now, plus one line of why, and links the
issue when there is more. The story — the incident, the date, the measurement — is the
issue or the pull request. Link it; never copy it into a comment or a docstring. `git
blame` leads a reader there.

## The Limits

| Kind                                | Lines |
| ----------------------------------- | ----- |
| Module docstring                    | 20    |
| Class or function docstring         | 12    |
| A test function's docstring         | 3     |
| A block of consecutive comment lines | 12    |

A test's name is its sentence, which is why its docstring gets three lines. The numbers
are `LIMITS` in `scripts/check_comment_budget.py`.

## The Budget

`scripts/check_comment_budget.py` counts the lines past each limit, per kind, and fails
when a count goes over its cap in `comment_budget.json`, beside it. The caps only go down:

```bash
python scripts/check_comment_budget.py --list     # every site over a limit
python scripts/check_comment_budget.py --reclaim  # after a trim: lower the caps to the count
```

With no `comment_budget.json` every cap is 0. When skeletor brings this gate to a
tree that already has code, it records that tree's counts as the first caps, so the gate
is not red on arrival. Nothing raises a cap except an edit to that file, in a commit
somebody reviews.

The caps record which counting rules they were taken under, and are judged by those until
re-recorded. When a release changes how lines are sorted into kinds (a JS/TS file header
became a module docstring in v0.103.0), the upgrade runs `--reclassify`, which re-records
the caps under the new rules and prints both. It refuses while the tree is over its caps
under the old rules.

**Only your lines are counted:** files `.skeletor.json` does not name, and the space
between a template file's two frozen rules. The template's own prose is skeletor's to
trim. Other languages are listed as `not counted`, and a tree with nothing to count
exits 3, no subject.
