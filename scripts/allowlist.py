#!/usr/bin/env python3
"""One reader for every `key: reason` allowlist in this repository.

There were four copies of this function. They agreed on the format and drifted
on the parsing, which is exactly how a shared format fails: each copy is correct
about the keys its own caller happens to use, and nothing compares them.

`check_workflow_drift.py` paid for it. Its keys are `<workflow>.yml:<job-id>` —
they contain a colon — and its copy split each line on the *first* colon, so
`ci.yml:integration: reason` parsed to the key `ci.yml` and matched nothing the
checker ever asked about. The documented escape hatch could not exempt a single
job, in any scaffold, ever. A fresh tree could not show it: no enrolled jobs, an
empty allowlist, green. It waits for the first person with a real divergence to
record, who finds the check will not go quiet and deletes the check.

## Two rules, and they are the whole module

**A reason is not optional.** An intended divergence with a reason is a decision
record somebody can re-evaluate; one without is indistinguishable from a line
somebody half-typed, and it stays forever. An entry with no reason is dropped
rather than honoured — silently exempting something on the strength of a
half-typed line is the failure the allowlist exists to prevent.

**An exemption is checked against the thing it exempts.** A reason makes an
entry a decision; nothing keeps the decision *true*. `stale()` is where each
caller says what "still needed" means for its own domain — that part cannot be
shared, because a file that now passes and a job that no longer diverges are
different questions. What is shared is that the question gets asked at all, and
the shape of the answer.

Both directions matter and they fail differently. An entry whose target was
fixed has outlived its reason. An entry whose target left the tree is worse: the
name can come back for something else and arrive **pre-exempted**, which is an
exemption nobody chose.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

#: `key: reason`, splitting on the first colon **followed by whitespace**.
#: A key may itself contain colons (`ci.yml:integration`) and a reason may
#: contain several, so neither `partition(":")` nor `rsplit` is correct.
_ENTRY = re.compile(r"^(.*?):\s+(.*)$")


def read(path: Path) -> dict[str, str]:
    """Every `key: reason` in `path`. Missing file, comments and blanks: skipped.

    A key written twice raises: a dict keeps the last, so a template entry and an
    adopter's copy of it merged clean and one reason silently replaced the other
    (proto.pilot, six keys).
    """
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    twice: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENTRY.match(line)
        if not match:
            # A bare key with no reason. Dropped, not honoured — see the
            # module docstring: an exemption with nothing behind it should
            # fail loudly at the check rather than quietly at the allowlist.
            continue
        # Quotes come off BEFORE the emptiness test, because `key: ""` is the
        # spelling that got past this. `_ENTRY` needs a space after the colon,
        # so `key:` alone never matched and the rule above looked enforced —
        # but a quoted-empty or quoted-whitespace reason matched, survived
        # unquoting as `""`, and was honoured as a decision nobody wrote.
        # A blank reason is not a shorter reason; it is the absence the
        # docstring says to drop, wearing punctuation.
        reason = unquote(match.group(2).strip()).strip()
        if not reason:
            continue
        key = match.group(1).strip()
        if key in out:
            twice.append(key)
        out[key] = reason
    if twice:
        raise ValueError(f"{path.name}: key(s) written twice, so one reason silently replaces another: {twice}")
    return out


def unquote(value: str) -> str:
    """`value` without ONE matched pair of surrounding quotes; `\\"` and `\\\\` decoded inside `"…"`.

    Stripping every quote at both ends ate the closing quote of a shell
    `releases_when` condition that ends in one (dream-doll).
    """
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        return re.sub(r'\\(["\\])', r"\1", inner) if value[0] == '"' else inner
    return value


def stale(entries: dict[str, str], still_needed: Callable[[str], str | None]) -> list[str]:
    """Entries that no longer need to exist, as ready-to-print findings.

    `still_needed(key)` returns `None` when the entry is doing its job, or a
    short phrase saying why it is not — "there is no such file", "it passes the
    check now". The phrase is the caller's, because only the caller knows what
    the entry was exempting.
    """
    return [f"{key}: allowlisted, but {why}" for key in sorted(entries) if (why := still_needed(key)) is not None]


#: The last key segment that gives the entry before it a release condition:
#: `path:label:releases_when: "<command>"`, a reserved segment as `:anchor` is.
RELEASES_WHEN = "releases_when"
#: The one literal condition: the entry waits on a person's ruling, not a command.
RULING = "ruling"
#: The last key segment naming the pull request a hold keeps open:
#: `path:label:pr: "#43"`, so `inbox` reports it as held rather than waiting (dream-doll).
PULL = "pr"
_PULL_NUMBER = re.compile(r"^#?(\d+)$")


def conditions(entries: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """`(entries, {key: release condition})`, with each `key:releases_when` moved to the second map.

    For holds `stale()` cannot decide (an open PR, an override, an upstream
    release, a ruling); an entry with no condition is permanent until deleted.
    """
    rest: dict[str, str] = {}
    found: dict[str, str] = {}
    for key, value in entries.items():
        held, sep, last = key.rpartition(":")
        if sep and held and last == RELEASES_WHEN:
            found[held] = value
        elif not (sep and held and last == PULL):
            rest[key] = value
    return rest, found


def pulls(entries: dict[str, str]) -> dict[int, str]:
    """`{pull request number: the hold keeping it open}` from each `key:pr` entry; a malformed number is skipped."""
    found: dict[int, str] = {}
    for key, value in entries.items():
        held, sep, last = key.rpartition(":")
        number = _PULL_NUMBER.match(value.strip())
        if sep and held and last == PULL and number:
            found[int(number.group(1))] = held
    return found


def unconditioned(entries: dict[str, str]) -> list[str]:
    """Conditions and pull requests whose key is not itself an entry, so they belong to no hold."""
    rest, found = conditions(entries)
    named = set(found) | set(pulls(entries).values())
    return sorted(key for key in named if key not in rest)


#: The sentence every consumer prints when it reports a stale entry. One copy,
#: because the instruction is the part a reader acts on and three wordings of it
#: would be three different instructions.
STALE_ADVICE = (
    "A stale entry is deleted, not re-justified: what it recorded is gone, so it "
    "now exempts something nobody decided to exempt."
)
