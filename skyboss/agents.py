"""`sb agents` — who is running right now. See [[agent-sessions]].

**The tower's subject, arriving early and from outside.** The `IN FLIGHT` band
was drawn for jobs sky.boss started; the jobs the operator actually wants to
watch are the ones it did not — several Claude Code sessions side by side across
sibling repos, each holding a working tree. `ps` finds the processes and can
tell you nothing about them: not which repo, not whether the session is working
or waiting, not when it started, not what it is called.

**Same fold as [[roll-call]], a different population.** roll-call asks every
declared project how it is; this asks every provider who is running. It is a
command the surfaces render, never a panel with a reader inside it.

**The record is thin, and nothing else.** `provider · id · name · cwd · status ·
started · pid`. A provider that knows more — context used, model, token spend,
the branch a session sits on — has it dropped rather than half-rendered. The
alternative was a per-provider extras bag, which is useful and is also how a
common vocabulary rots: the first consumer that reads `extras.context` has made
it part of the contract without anyone deciding to. The tower must draw a row
from an adapter it has never heard of without special-casing it, and that is
only true if there is nothing provider-shaped in a row to special-case.

**An adapter that finds nothing is silent.** Nobody has five agent CLIs
installed at once, so *not present* is the common case and prints nothing —
the rule an absent `$SB_HOME` already lives under. The **command** still states
the arithmetic when it has no rows, because otherwise *looked and saw nobody*
and *could not look* are the same empty table.

**It reads. It never touches.** `messagingSocketPath` is a live socket into
another agent's session, and a stop button would put a write into a command
built as an observe. Its path is reported as `to`, the `uds:` address a
SendMessage reaches that session at when a name does not resolve to it. Transcripts are out of this command for a stronger reason:
an agent's transcript is the operator's conversation. The one exception is
`skyboss/messages.py`, by the operator's ruling in [[command-deck]]: it reads
only the peer messages a session received, for the deck's messages pane.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

import rich_click as click

from skyboss.chrome import ago
from skyboss.helpers import child_env
from skyboss.output import Result, emit
from skyboss.view import describe


@dataclass(frozen=True)
class Session:
    """One live agent session, in the one vocabulary every adapter answers in.

    Thin by ruling, not by omission. `status` carries a provider's own word —
    Claude says `busy` / `idle` — so the vocabulary is already one provider's
    shape in this one field. That is a debt and it is stated: the fix when a
    second adapter disagrees is to widen the *enum*, which is a decision, rather
    than to widen the *record*, which is a hole.
    """

    provider: str
    id: str
    name: str = ""
    cwd: str = ""
    status: str = ""
    started: datetime | None = None
    pid: int = 0
    # What a peer sends to so it reaches this session, whatever its name resolves to.
    to: str = ""
    # The provider's own reason for `waiting` (`permission prompt`, `input needed`), empty
    # otherwise. Part of `status`, not an extra: it never appears without it. [[command-deck]] round 27.
    waiting_for: str = ""


@dataclass
class Scan:
    """What one adapter saw, including how hard it looked.

    **`present` and `read` are the counting half.** A detector that reports only
    what it caught answers `0` for *looked and found nobody* and `0` for *never
    looked*, and those want opposite conclusions. An adapter says whether its
    registry was there at all and how many records it got through, so an empty
    table can say which kind of empty it is.
    """

    provider: str
    sessions: list[Session] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    present: bool = False
    read: int = 0
    # Records whose liveness could not be decided — no `/proc` to ask, or a
    # record that pinned no start time. Counted apart from `read` because
    # "cannot tell" is not "not running", and a row is still drawn for each.
    unverified: int = 0


class Adapter(Protocol):
    """One question: *what agent sessions are live*.

    A second provider is a day of reading and a new module, not a refactor —
    which is the whole reason the seam is decided now, with exactly one adapter
    written against a format that was actually opened.
    """

    provider: str

    def scan(self) -> Scan: ...


# ============================================================================
# Liveness
# ============================================================================


def proc_start(pid: int, proc: Path = Path("/proc")) -> str | None:
    """Field 22 of `/proc/<pid>/stat` — when this PID's process began.

    **The comm field is why this is not a `split()`.** Field 2 is the executable
    name in parentheses and may itself contain spaces and parentheses, so the
    only safe read is everything after the *last* `)`, where field 3 is index 0
    and field 22 is therefore index 19.

    Returns `None` for *cannot tell*, which is a third answer and not a false:
    no such process is a `FileNotFoundError` and returns `None` too, so callers
    read it against the record rather than treating it as a verdict.
    """
    try:
        stat = (proc / str(pid) / "stat").read_text()
    except (OSError, ValueError):
        return None
    end = stat.rfind(")")
    if end < 0:
        return None
    fields = stat[end + 2 :].split()
    return fields[19] if len(fields) > 19 else None


def alive(pid: int, started: str, proc: Path = Path("/proc")) -> bool | None:
    """Whether this record's process is still the one running under that PID.

    **Liveness is two fields, not one.** A record outlives the process that
    wrote it, so a PID alone lies twice — once for a crashed session whose file
    is still on disk, once for a PID the kernel has recycled onto something
    else. The record pins its own start tick for exactly this.

    Three answers, and the third is the point: `True` live, `False` gone or
    recycled, `None` *could not tell* — no `/proc` on this platform, or a record
    that pinned no start tick. A reader that collapsed `None` into `False` would
    report a machine it cannot inspect as a machine with nothing running.
    """
    if pid <= 0:
        return None
    if not proc.is_dir():
        return None
    mine = proc_start(pid, proc)
    if mine is None:
        # The directory exists and this PID is not in it: the process is gone.
        return False
    if not started:
        return None
    try:
        return int(mine) == int(started)
    except ValueError:
        return None


# ============================================================================
# The Claude adapter
# ============================================================================

CLAUDE_SESSIONS = Path(".claude") / "sessions"


@dataclass
class Claude:
    """`~/.claude/sessions/<pid>.json`, one file per session, written by the
    session itself.

    **An internal format with no contract.** Undocumented, versioned per record,
    free to change under a client update — and it already has: `.key` files
    appeared beside the JSON, and five fields arrived, inside three days of the
    spec being written. So the glob is narrow, every field is optional, and an
    absent, renamed or unparseable registry degrades to *nothing declared*. It
    never raises, and it never reports an empty success that reads as
    *nothing is running*, which is the same lie facing the other way.
    """

    provider: str = "claude"
    directory: Path | None = None
    proc: Path = Path("/proc")

    def where(self) -> Path:
        # Resolved at call time, never at import: a constant here is a path a
        # test cannot redirect. Same rule [[state-root]] settled.
        return self.directory or (Path.home() / CLAUDE_SESSIONS)

    def scan(self) -> Scan:
        out = Scan(provider=self.provider)
        directory = self.where()
        try:
            files = sorted(directory.glob("*.json"))
        except OSError:
            # An unreadable registry is *not present* as far as anyone can tell
            # from here, and saying so per invocation is the noise an absent
            # home already declines to make.
            return out
        if not directory.is_dir():
            return out
        out.present = True

        for path in files:
            out.read += 1
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError) as exc:
                out.problems.append(f"{self.provider}: {path.name} unreadable — {exc}")
                continue
            if not isinstance(record, dict):
                out.problems.append(f"{self.provider}: {path.name} is not a record")
                continue

            ident = str(record.get("sessionId") or "")
            pid = _int(record.get("pid"))
            if not ident or not pid:
                # Without these two a row cannot be identified or checked, so it
                # is skipped and named rather than drawn as a session nobody can
                # find.
                out.problems.append(f"{self.provider}: {path.name} names no session or pid")
                continue

            live = alive(pid, str(record.get("procStart") or ""), self.proc)
            if live is False:
                # A stale file from a session that has ended is the normal
                # aftermath, not a problem. Counted in `read`, drawn nowhere.
                continue
            if live is None:
                out.unverified += 1

            out.sessions.append(
                Session(
                    provider=self.provider,
                    id=ident,
                    name=str(record.get("name") or ""),
                    cwd=str(record.get("cwd") or ""),
                    # **A null status is a thin record, not a broken one.** One
                    # of four live records carries `null` here today, from the
                    # `sdk-cli` entrypoint. It draws as absent and raises no
                    # warning: an empty cell beside `busy` and `idle` already
                    # reads as *unknown*, and a line per invocation about a
                    # field the provider chose not to set is noise.
                    status=str(record.get("status") or ""),
                    started=epoch_ms(record.get("startedAt")),
                    pid=pid,
                    to=f"uds:{record['messagingSocketPath']}" if record.get("messagingSocketPath") else "",
                    waiting_for=waiting_for(record),
                )
            )
        return out


def waiting_for(record: dict) -> str:
    """Why a `waiting` record waits, in Claude Code's words; empty for any other status or no reason."""
    if record.get("status") != "waiting":
        return ""
    reason = record.get("waitingFor")
    return " ".join(reason.split()) if isinstance(reason, str) else ""


def peer_index(directory: Path | None = None) -> dict[tuple, str]:
    """How a received message's sender maps to a session id, from Claude's registry.

    Two keys per record: `("pid", pid, procStart)` and `("socket", path)`, matching
    a peer entry's `verifiedPeerPid`/`verifiedPeerProcStart` and `from: "uds:<path>"`.
    Stale records are included; the caller keeps only ids that are live.
    """
    out: dict[tuple, str] = {}
    where = directory or (Path.home() / CLAUDE_SESSIONS)
    try:
        files = sorted(where.glob("*.json"))
    except OSError:
        return out
    for path in files:
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or not record.get("sessionId"):
            continue
        ident = str(record["sessionId"])
        pid, start = _int(record.get("pid")), str(record.get("procStart") or "")
        if pid and start:
            out[("pid", pid, start)] = ident
        if record.get("messagingSocketPath"):
            out[("socket", str(record["messagingSocketPath"]))] = ident
    return out


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def epoch_ms(value) -> datetime | None:
    """`startedAt` as an instant. Milliseconds since the epoch, UTC.

    **This is not the normalisation [[schedule]] refuses**, and the difference
    is worth stating because the rule looks like it should bite. There, a
    provider writes `2026-08-30T05:15:00-05:00` and the offset is part of what
    it said, so rewriting it to UTC would erase a disagreement between projects
    that ought to be visible. An epoch has no zone to erase: `1788229475837`
    means one instant and only one, and rendering it as UTC states that instant
    rather than choosing between readings of it.
    """
    ms = _int(value)
    if not ms:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


# ============================================================================
# Claude Desktop — sessions the registry cannot see
# ============================================================================

#: How far back a parked Desktop session is still drawn. Ruled 2026-12-07.
PARKED_WINDOW = timedelta(days=7)
PARKED = "parked"
#: The Desktop word that outranks `parked`: the session is waiting on the operator.
BLOCKED = "blocked"


def desktop_store() -> Path | None:
    """Where Claude Desktop keeps one record per Code-tab session, or `None`.

    `SB_CLAUDE_DESKTOP` overrides it, and set empty turns the read off; the
    suite sets it so no test reads the operator's sidebar."""
    if "SB_CLAUDE_DESKTOP" in os.environ:
        return Path(os.environ["SB_CLAUDE_DESKTOP"]) if os.environ["SB_CLAUDE_DESKTOP"] else None
    home = Path.home()
    if sys.platform == "darwin":
        root = home / "Library" / "Application Support" / "Claude"
    elif os.name == "nt":
        root = Path(os.environ["APPDATA"]) / "Claude" if os.environ.get("APPDATA") else None
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "Claude"
    return root / "claude-code-sessions" if root else None


@dataclass
class Desktop:
    """What Desktop's store added to one `agents` answer."""

    sessions: list[Session]
    problems: list[str] = field(default_factory=list)
    read: int = 0


def desktop(live: list[Session], store: Path | None, now: datetime) -> Desktop:
    """`live` with Desktop's word on its rows, then the parked rows after them.

    Desktop spawns a session's process only while it is in use, so the registry
    misses every sidebar session it has parked. Same contract as the registry:
    internal, unversioned, every field optional, and absent means silent. Only
    the `agents` command calls this — the deck reads `busy`/`idle` and must not
    meet Desktop's words. See [[agent-sessions]] round 5.
    """
    out = Desktop(sessions=list(live))
    try:
        files = sorted(store.glob("*/*/local_*.json")) if store and store.is_dir() else []
    except OSError:
        return out
    records: list[dict] = []
    for path in files:
        out.read += 1
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            out.problems.append(f"claude desktop: {path.name} unreadable — {exc}")
            continue
        if isinstance(record, dict):
            records.append(record)

    by_cli = {}
    for r in records:
        for key in (r.get("cliSessionId"), r.get("lastAssistantCliSessionId")):
            if key:
                by_cli.setdefault(str(key), r)
    seen: set[int] = set()
    for i, s in enumerate(out.sessions):
        r = by_cli.get(s.id)
        if r is None:
            continue
        seen.add(id(r))
        word = _desktop_word(r)
        if word and s.status != "busy":
            out.sessions[i] = replace(s, status=word, waiting_for=s.waiting_for if word == "waiting" else "")

    cutoff = now - PARKED_WINDOW
    parked = []
    for r in records:
        last = epoch_ms(r.get("lastActivityAt"))
        if id(r) in seen or r.get("isArchived") or last is None or last < cutoff:
            continue
        ident = str(r.get("cliSessionId") or r.get("sessionId") or "")
        if not ident:
            continue
        status = BLOCKED if _desktop_word(r) == BLOCKED else PARKED
        parked.append(
            (
                last,
                Session(
                    provider="claude",
                    id=ident,
                    name=str(r.get("title") or ""),
                    cwd=str(r.get("cwd") or ""),
                    status=status,
                ),
            )
        )
    # Undated, so `order` keeps them after every live row; newest activity first.
    out.sessions += [s for _, s in sorted(parked, key=lambda pair: pair[0], reverse=True)]
    return out


def _desktop_word(record: dict) -> str:
    summary = record.get("postTurnSummary")
    return str(summary.get("status_category") or "") if isinstance(summary, dict) else ""


def providers() -> list[Adapter]:
    """Every adapter this build ships.

    A list rather than a registry, and a function rather than a constant: it is
    what a test replaces, and it is where round 2 will put the question of
    *which* are enabled if that turns out to be operator content.
    """
    return [Claude()]


# ============================================================================
# The fold
# ============================================================================


def fold(adapters: list[Adapter]) -> tuple[list[Session], list[str], Scan]:
    """Every adapter's answer, in one order, with one tally.

    Pure with respect to the filesystem — it asks the adapters it is handed and
    nothing else, which is what makes the ordering and the tally testable with
    no registry on disk.
    """
    sessions: list[Session] = []
    problems: list[str] = []
    tally = Scan(provider="")
    for adapter in adapters:
        scan = adapter.scan()
        sessions.extend(scan.sessions)
        problems.extend(scan.problems)
        tally.present = tally.present or scan.present
        tally.read += scan.read
        tally.unverified += scan.unverified
    return order(sessions), problems, tally


def order(sessions: list[Session]) -> list[Session]:
    """Oldest first, so the session that has been going longest is at the top —
    which is the one whose context is nearest the bottom.

    A session with no start time sorts after every one that has one, for
    [[schedule]]'s reason: among rows ordered by time, a row with no time has
    nowhere honest to sit, and putting it first makes the least certain thing
    look the most imminent."""
    # The `started` binding is repeated in the key rather than reused from the
    # filter because a comprehension's condition does not narrow the element
    # type: `s.started` is still `datetime | None` inside `key=`, and `sorted`
    # has no overload for a key that may return None. Two names, one read.
    dated = sorted(
        [(s.started, s) for s in sessions if s.started is not None],
        key=lambda pair: pair[0],
    )
    undated = [s for s in sessions if not s.started]
    return [s for _, s in dated] + undated


# ============================================================================
# Claims — two live sessions in one repository
# ============================================================================

# Variables that point git somewhere other than the directory it is run in. An
# operator's shell may export one, and inherited here it would put every
# session in the same repository.
_GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")


class CannotTell(Exception):
    """The probe could not ask — no git, or git did not answer in time."""


def git_common_dir(cwd: str) -> str | None:
    """The object store `cwd` belongs to, or `None` when it is in no repository.

    **Run on sky.boss's own initiative, so its output never reaches `data`** —
    it is a grouping key and nothing else. `--git-common-dir` is what makes a
    worktree and its main checkout one repository, which comparing `cwd`s
    cannot. Raises `CannotTell` rather than returning `None` for a missing git,
    because *not a repository* and *could not ask* want different sentences.
    """
    if not cwd or not Path(cwd).is_dir():
        return None
    env = {k: v for k, v in child_env().items() if k not in _GIT_REDIRECTS}
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=5,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CannotTell(str(exc)) from exc
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


def claims(
    sessions: list[Session],
    probe: Callable[[str], str | None] = git_common_dir,
) -> tuple[dict[str, str], int]:
    """Which sessions share a repository, as a letter per session id, and how
    many sessions could not be asked about.

    **Advisory, and derived.** A letter marks that two or more live sessions sit
    in one repository; it never locks, refuses or ranks. Letters run in the
    order sessions arrive — oldest first — so `A` is the claim held longest.
    A session alone in its repository, or in none, has no letter. See
    [[agent-sessions]] round 3 and `docs/open.md` item 7.
    """
    keyed: dict[str, str] = {}
    asked: dict[str, str | None] = {}
    unknown = 0
    for s in sessions:
        if s.cwd not in asked:
            try:
                asked[s.cwd] = probe(s.cwd)
            except CannotTell:
                asked[s.cwd] = None
                unknown += 1
                continue
        elif asked[s.cwd] is None:
            continue
        key = asked[s.cwd]
        if key:
            keyed[s.id] = key

    members: dict[str, list[str]] = {}
    for ident, key in keyed.items():
        members.setdefault(key, []).append(ident)
    letters: dict[str, str] = {}
    shared = [ids for ids in members.values() if len(ids) > 1]
    for n, ids in enumerate(shared):
        for ident in ids:
            letters[ident] = _letter(n)
    return letters, unknown


def _letter(n: int) -> str:
    """`A`…`Z`, then `AA`, `AB`… — a label, so it never runs out."""
    out = ""
    n += 1
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


# What the table draws, in order, and what it keeps but does not draw. Hidden
# rather than dropped: a machine reading the envelope still gets the identity
# and the pid. A view describes; it never filters.
INLINE = ("provider", "name", "status", "for", "claim", "up", "cwd")
HIDDEN = ("id", "pid", "started", "primary", "to")
#: Columns drawn only when some row has a value: empty on every row is the common case.
SPARSE = ("for", "claim")


def rows_of(
    sessions: list[Session], now: datetime, letters: dict[str, str] | None = None, primary: set[str] | None = None
) -> list[dict]:
    """The envelope's rows. `up` is arithmetic on two instants, which is the
    thing [[schedule]] round 1 licensed — sky.boss may order and may subtract;
    only a provider may judge. A `primary` session's name is drawn with the deck's `*`."""
    from skyboss.deck import PRIMARY_MARK

    letters, primary = letters or {}, primary or set()
    return [
        {
            "provider": s.provider,
            "name": s.name,
            **({"name_parts": [[s.name, None], [PRIMARY_MARK, "sb.accent"]]} if s.id in primary else {}),
            "primary": s.id in primary,
            "status": s.status,
            "for": s.waiting_for,
            "claim": letters.get(s.id, ""),
            "up": ago((now - s.started).total_seconds()) if s.started else "",
            "cwd": s.cwd,
            "id": s.id,
            "pid": s.pid,
            "started": s.started.isoformat() if s.started else "",
            "to": s.to,
        }
        for s in sessions
    ]


def view_of(rows: list[dict]) -> dict:
    """Authored, not inferred — these keys are sky.boss's own vocabulary, so
    there is nothing to infer, only an order to state and three columns to keep
    out of the way. Widths still come from `skyboss/view.py`, or flex grows a
    second opinion. See [[table-views]] and [[schedule]] round 3.

    `for` and `claim` are drawn only when some row has one: an empty column on
    every agent table would spend width on the common case of nobody waiting
    and no contention."""
    inline = [k for k in INLINE if k not in SPARSE or any(r.get(k) for r in rows)]
    hidden = list(HIDDEN) + [k for k in SPARSE if k not in inline]
    columns = [describe(key, rows) for key in inline]
    for column in columns:
        if column["key"] == "name" and any(r.get("primary") for r in rows):
            from skyboss.deck import marked_width

            column["segments"] = "name_parts"
            hidden.append("name_parts")
            column["max"] = max([column["max"]] + [marked_width(r["name"], r.get("primary")) for r in rows])
            column["min"] = column["max"]  # a cut name would lose the mark at its end
    return {
        "columns": columns,
        "details": [],
        "hidden": hidden,
        "authored": True,
    }


def _in_scope(sessions: list[Session], scope: str, result: Result) -> list[Session] | None:
    """Sessions inside or outside the deck, or None when the deck could not be read."""
    from skyboss import deck

    claimed, why = deck.claimed(sessions)
    if claimed is None:
        result.degrade(f"{why} — no session can be placed {PLACES[scope]}")
        return None
    inside = scope == "deck"
    return [s for s in sessions if (s.id in claimed) == inside]


def empty_reason(tally: Scan, consulted: int) -> str:
    """Why there are no rows — the sentence that keeps an empty table honest.

    Three endings, and they are three different facts. No registry anywhere is
    *nothing to look at*; records read and none surviving is *looked, and they
    have all ended*; neither is *this machine has no agents running*, which is
    what a bare empty table would have implied for all three.
    """
    providers = f"{consulted} provider{'s' if consulted != 1 else ''} consulted"
    if not tally.present:
        return f"no sessions — {providers}, no registry present"
    if tally.read:
        return f"no sessions — {providers}, {tally.read} record(s) read, none live"
    return f"no sessions — {providers}, registry present and empty"


SCOPES = ("all", "deck", "outside")
#: How a scope reads in a sentence.
PLACES = {"deck": "in the deck", "outside": "outside the deck", "all": "anywhere"}


@click.command(name="agents")
@click.option("--only", metavar="NAMES", help="Ask only these providers, comma-separated.")
@click.option(
    "--scope",
    type=click.Choice(SCOPES),
    default="all",
    show_default=True,
    help="deck: sessions running in a `sb deck` pane. outside: every other live session.",
)
@emit
def agents(only: str | None, scope: str = "all") -> Result:
    """Which agent sessions are running right now, across every provider.

        sb agents
        sb agents --only claude

    Claude Desktop sessions also show Desktop's own status (`blocked`,
    `review_ready`, `completed`) when not busy. Desktop sessions with no process,
    active in the last 7 days, follow as `parked` (`blocked` when waiting on you).

    An observe — a window may pin it and refresh it on a cadence. It reads what
    each session published about itself and never starts, stops, or messages
    one.
    """
    result = Result()
    adapters = providers()

    wanted = {n.strip() for n in only.split(",")} if only else None
    if wanted:
        missing = wanted - {a.provider for a in adapters}
        if missing:
            raise click.UsageError(f"no such provider: {', '.join(sorted(missing))}")
        adapters = [a for a in adapters if a.provider in wanted]

    sessions, problems, tally = fold(adapters)
    for problem in problems:
        result.warn(problem)

    if tally.unverified:
        # Counted out loud, because a row sky.boss could not verify looks
        # exactly like one it did. This is the same distinction `present` and
        # `read` exist for, one row down.
        result.warn(
            f"{tally.unverified} session(s) drawn unverified — "
            "no /proc to confirm the process is still the one that wrote the record"
        )

    # Before the parked rows join: a session with no process holds no claim.
    letters, unknown = claims(sessions)
    if wanted is None or "claude" in wanted:
        extra = desktop(sessions, desktop_store(), datetime.now(timezone.utc))
        sessions = extra.sessions
        for problem in extra.problems:
            result.warn(problem)
        tally.read += extra.read
    if unknown:
        # Counted for the reason `unverified` is: a row with no letter looks
        # the same whether it is alone in its repository or was never asked.
        result.warn(f"claims not derived for {unknown} directory(ies) — git could not be asked")

    primary: set[str] = set()
    if scope != "all":
        # Letters were derived from every session, so a filtered row keeps its letter.
        sessions = _in_scope(sessions, scope, result)
        if sessions is None:
            result.data = []
            return result
        if scope == "deck":
            from skyboss import deck

            primary = deck.primary_ids(sessions)

    now = datetime.now(timezone.utc)
    result.data = rows_of(sessions, now, letters, primary)
    if not result.data:
        result.warn(f"no sessions {PLACES[scope]}" if scope != "all" else empty_reason(tally, len(adapters)))
        return result
    result.view = view_of(result.data)
    return result
