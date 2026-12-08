---
title: Agent sessions — who is running right now
slug: agent-sessions
category: projects
agent_value: 3
completed: 2026-09-01
updated: 2026-12-07
tags: [observe, agents, adapters]
summary: Lists the agent sessions running right now across every provider, behind an adapter seam, and draws them on an `agents` screen that marks sessions sharing a repository as an advisory claim.
created: 2026-08-29
key_files: [skyboss/agents.py, tests/test_agents.py, skyboss/__init__.py, skyboss/canvas/static/agents.js, skyboss/canvas/static/app.js, skyboss/canvas/static/sb.css, tests/js/agents.test.js]
---

# Agent sessions — who is running right now

> **Status**: 🟡 In progress — round 3, the `agents` screen
> **Priority**: Medium — the second tower screen
> **Updated**: 2026-10-17

## Why

Several Claude Code sessions run side by side across the sibling repos, each holding a working
tree and each burning a context window nobody can see the bottom of. `ps` finds the processes and
can tell you nothing about them: not which repo, not whether the session is working or waiting,
not when it started, not what it is called.

**This is the tower's subject arriving early, and from outside.** The tower's `IN FLIGHT` band was
drawn for jobs sky.boss started; the jobs the operator actually wants to watch are the ones it did
not. That inversion is the whole reason this is buildable now — sky.boss watching what other tools
do is what sky.boss is, and it needs none of the four primitives the tower is otherwise blocked on.

**And it partly supplies one of them.** *Job identity that outlives a window* (`docs/open.md` item
6) is what the plan and the tower are waiting for, and a session registry hands over most of it for
free: a stable `sessionId`, a derived `name`, and a start time that survives every window sky.boss
ever drew. It does **not** close item 6 — sky.boss's own runs are still anonymous, which is the
harder half — but it means the band can have real rows in it first.

## Shape

**A command the surfaces render, not a panel with a reader inside it.** The surface is a consumer
of the envelope and never a second CLI ([[canvas]]), so this is `sb` returning a `Result` that the
tower draws. Its shape is already in the tree: [[roll-call]] asks every declared project how it is
and folds the answers; this asks every provider who is running and folds the answers. Same fold,
different population.

**Not named `fleet`.** That word is breeze.brain's rental fleet and the collision has already cost
clarity once.

### The adapter seam

**One interface, one adapter, and no speculative second.** The operator's ask is that this not be
Anthropic-shaped in its bones, and the honest position is that exactly one registry has been read.
So the seam is decided now and a second provider is a day of reading rather than a refactor.

An adapter answers one question — *what agent sessions are live* — and returns records in one
vocabulary:

```
provider  id  name  cwd  status  started  pid
```

**Thin, and nothing else** (ruled 2026-08-29). A provider that knows more — context used, model,
token spend, the branch a session sits on — has that dropped rather than half-rendered. The
alternative was a per-provider extras bag, which is useful and is also how a common vocabulary
rots: the first consumer that reads `extras.context` has made it part of the contract without
anyone deciding to. The tower must be able to draw a row from an adapter it has never heard of
without special-casing it, or the modularity was decorative — and that is only true if there is
nothing provider-shaped in a row to special-case.

**An adapter that finds nothing is silent, never an error.** Nobody has five agent CLIs installed
at once, so *not present* is the common case and must print nothing at all. Same rule an absent
`$SB_HOME` already lives under.

**The provider rides on every row**, because a fold that shows five rows without saying which are
whose is worse than one that shows four.

### The Claude adapter

Verified on this machine rather than assumed. `~/.claude/sessions/` holds one JSON file per live
session, `<pid>.json`, written by the session itself, carrying `sessionId`, `cwd`, `name`,
`status`, `kind`, `entrypoint`, `startedAt`, `version`, `procStart`, and a messaging socket path.

**The glob is `*.json` and that is load-bearing**, not incidental: `.key` files sit beside the
records. `startedAt` is **epoch milliseconds**, not a timestamp string — which is why
[[schedule]]'s refusal to normalise a provider's offset does not reach it. There, the offset is
part of what the provider said and rewriting it would erase a disagreement that ought to be
visible; an epoch has no zone to erase.

**`status` is the provider's own word and there may be no word.** Round 1 measured `busy`, `idle`,
`shell`, and `null`. A null draws as an empty cell and raises nothing — an empty cell beside `busy`
already reads as *unknown*, and a warning per invocation about a field the provider chose not to
set is noise. The enum widens by decision; the record does not grow a hole for it.

**Liveness is two fields, not one.** A record outlives the process that wrote it, so a `pid` alone
lies twice — once for a crashed session whose file is still there, once for a PID the kernel has
recycled onto something else. The record pins `procStart` (field 22 of `/proc/<pid>/stat`) for
exactly this, and a row is live only when both agree. A reader that trusts the PID reports dead
sessions as running, which is *worked fine, told nobody* in its most confident form.

**And there is a third answer: *cannot tell*.** No `/proc` on this platform, or a record that
pinned no start tick. Collapsing it into *dead* would report a machine sky.boss cannot inspect as a
machine with nothing running — the same lie the PID-only reader tells, one platform up. So an
unverified session is **drawn and counted**, and the count is said out loud.

**An empty answer says which kind of empty it is.** No registry at all, a registry present and
empty, and records read that had all ended render identically as *no rows*, and a bare empty table
implies the third for all three. A scan therefore carries how hard it looked — whether the registry
was present, and how many records it got through — because a detector that counts only what it
caught answers `0` for *looked and found nobody* and `0` for *never looked*. The adapter stays
silent about not being installed; the **command** states the arithmetic.

**It is an internal format with no contract.** Undocumented, versioned per record, free to change
under a client update. So an absent, renamed or unparseable registry degrades to *nothing declared*
and never to a raised error — and never to an empty band that reads as *nothing is running*, which
is the same lie in the other direction.

**Does not do:**

- **No management.** Not starting sessions, not stopping them, not routing work between them.
  `messagingSocketPath` is a live socket into another agent's session and a stop button would put a
  *write* into a panel built as an observe. Not forbidden forever — [[fundamentals]] would have to
  say so on purpose, the way the clock-source selector crosses the daemon line on purpose — but out
  here.
- **No transcripts.** An agent's transcript is the operator's conversation, and a panel that
  surfaced it would put someone else's prompts onto a canvas that also has an [[mcp]] surface. The
  band shows that a session exists, where, and whether it is working.
- **No extras bag**, per the ruling above. Reopen it as a round when a second adapter exists to
  argue with, not before.
- **No history.** This is *now*, like every other observe here. What ran yesterday is
  `docs/open.md` item 5 and a different question.
- **No speculative adapters.** A provider whose on-disk state nobody here has opened does not get
  a module written against a guess.

## Phases

### Round 1 — the fold, and one adapter (2026-08-29)

- [x] `skyboss/agents.py`: the record dataclass, the adapter protocol, and the fold. Pure enough that
      the fold is testable without a registry on disk.
- [x] The Claude adapter, reading `~/.claude/sessions/*.json`, with liveness on **both** `pid` and
      `procStart` and a test that a stale record with a live recycled PID is not reported.
- [x] Every degrade path silent: absent directory, unreadable file, unparseable JSON, a record
      missing a field. Each named in `warnings`, none raising, and none producing an empty success.
- [x] `sb agents` returns the envelope, ordered — by `started`, oldest first, so the session that
      has been going longest is at the top. That is also the one whose context is nearest the
      bottom, which is the reason the order is worth stating.
- [x] `--only NAMES`, matching [[roll-call]]'s flag rather than inventing a second spelling. It
      names **providers**, because providers are this fold's population the way projects are
      roll-call's.

### Round 2 — where the adapter list lives (not scheduled)

The one genuinely open half. Parsing a format is code, so adapters are modules in `skyboss/`; but
*which are enabled* looks like operator content, and `projects.toml` is the precedent — outside the
repo, never written by sky.boss. Splitting it that way means shipping code for a provider the
operator has turned off, which is fine, and lets a machine with nothing installed stay silent with
no config file existing at all. Round 1 ships one adapter and does not need the answer.

### Round 3 — the `agents` screen (2026-10-17)

~~The tower does not exist. When it does, this is a consumer of the envelope round 1 returns.~~
The tower arrives a screen at a time, and this is the second after `schedule`. Ruled by the
operator 2026-10-17; see Notes.

- [x] A nav entry reading **`agents`**, drawing what `sb agents` returns — its own screen, not a
      band on `schedule`. Named for what it shows, not `in flight`, by the rule that kept `plan` off
      the nav.
- [x] **A claim mark, derived by repository, not directory** — [[open]] item 7. Two live sessions
      whose `cwd`s share a `git rev-parse --git-common-dir` are marked; that catches the jam-sense
      worktrees, which a `cwd` comparison misses. The first command sky.boss runs that nobody
      declared, so **only the derived boolean reaches the envelope** — never git's output. A `cwd`
      that is not in a repository has no claim, and that is not an error.
- [x] Advisory only, per item 7's 2026-09-01 ruling: a mark, never a lock or a refusal.

### Round 4 — the address a name can miss (2026-11-10)

- [x] A row carries `to`: the `uds:` socket from the record's `messagingSocketPath`, hidden in the
      table and present in the envelope. Ruled by the operator 2026-11-10; see Notes.
- [x] The deck's brief tells a tab to send there when ListAgents has no live session by the name.

### Round 5 — Claude Desktop's sidebar (2026-12-07)

- [x] A live Desktop session shows Desktop's own word (`blocked`, `review_ready`, `completed`)
      unless it is `busy`.
- [x] A Desktop session with no process, not archived and active in the last 7 days, follows the
      live rows as `parked`, or `blocked` when it waits on the operator. It holds no claim.
- [x] Both happen in the `agents` command only; the deck still reads the registry's `busy`/`idle`.

## Notes

### Round 1 — drafted, awaiting the word (2026-08-29)

Lifted from `docs/open.md` items 16 and 17, which had accumulated enough measured detail to be a
spec rather than a question. The two rulings taken on the day it was written:

**The record is thin.** Chosen over an extras bag on the argument that a common vocabulary with an
escape hatch is a common vocabulary that will not survive its second provider. The cost is real and
worth stating: `status: busy` is Claude's word and the interface keeps it, so the vocabulary is
already one provider's shape in at least one field. That is a debt, not a refutation — the fix if a
second adapter disagrees is to widen the *enum*, which is a decision, rather than to widen the
*record*, which is a hole.

**Item 6 is partly supplied and not closed.** Worth keeping the distinction visible: the registry
gives identity to sessions sky.boss did not start. Everything sky.boss runs itself is still
anonymous and dies with its window, and no amount of reading someone else's registry fixes that.

### Round 1 — built (2026-09-01)

**The format had already moved, inside three days.** The spec listed ten fields read off the live
registry on 2026-08-29. On 2026-09-01 the same records carried five more — `bridgeSessionId`,
`peerProtocol`, `peerFeatures`, `nameSince`, `statusUpdatedAt` — and `.key` files had appeared
beside the JSON. Nothing broke, because the spec had already ruled *an internal format with no
contract*; what is worth recording is how quickly the prediction paid, and that the narrow
`*.json` glob was the whole defence. A `*` would have read four key files as records.

**`status` is a fourth word and one of five records has none.** The spec named `busy` and `idle`.
The live set answers `busy`, `idle`, `shell`, and `null` — the last from the `sdk-cli` entrypoint.
That is the thin-record debt arriving on the day it shipped rather than at the second adapter, and
it is taken as designed: `null` draws as an empty cell and raises no warning, because an empty cell
beside `busy` and `idle` already reads as *unknown*, and a line per invocation about a field the
provider chose not to set is noise. The enum widens by decision, not by the record growing a hole.

**`startedAt` is epoch milliseconds, not a timestamp string** — so [[schedule]]'s refusal to
normalise does not apply and the doc now says why rather than leaving the next reader to wonder.
There, a provider writes `2026-08-30T05:15:00-05:00` and the offset is part of what it said, so
rewriting it to UTC would erase a disagreement between projects that ought to be visible. An epoch
has no zone to erase. Rendering it as UTC states an instant rather than choosing between readings
of it.

**Liveness got a third answer, and that was not in the spec.** *Live* and *dead* are what two
fields agreeing or disagreeing gives you; the case the spec did not name is **cannot tell** — no
`/proc` on this platform, or a record that pinned no start tick. Collapsing it into *dead* would
report a machine sky.boss cannot inspect as a machine with nothing running, which is the same lie
the PID-only reader tells, one platform up. So `alive()` returns `True | False | None`, an
unverified session is **drawn and counted**, and the count is stated in `warnings`.

**The empty table needed a sentence, and this is the *counting the looking* rule.** `sb agents`
with no rows had three causes that rendered identically: no registry at all, a registry present and
empty, and records read that had all ended. A bare empty table implies the third for all three. So
`Scan` carries `present` and `read` alongside the sessions, and `empty_reason` turns them into one
line. The adapter stays silent about not being installed — that part of the spec is untouched — and
it is the *command* that reports the arithmetic, which is the same split [[schedule]] made when it
counted projects that declare no schedule.

**The fixture and the reader could have agreed with each other by construction**, which is this
workspace's named blind spot, so the `/proc` reader was checked against the real kernel rather than
only against a synthetic tree: all five live records matched field 22 exactly, and PID 1 was
correctly refused. The synthetic `/proc` is still the positive control — it is the only way to
produce a *recycled* PID on purpose — and it deliberately names its process `(claude (worker) x)`,
because a tidy comm would let a naive `split()` pass. The offset was wrong on the first run and the
test caught it.

**Not offered over MCP, deliberately, and this is the one thing round 1 leaves for a ruling.**
`roll-call` and `schedule` carry `sb_mcp` because they take no argv from their caller and read only
what the operator declared. `agents` satisfies that test too — but the *Does not do* list rules
transcripts out by naming the [[mcp]] surface as the hazard, and a row already says where every
session is sitting. Handing an agent the map of every other agent on the machine is an exposure the
spec never asked for, so it is not taken silently. `agents.sb_mcp` is simply absent.

**The command renders on the canvas with no work**, because the catalog walks the real Click tree
and `acts` is `False`, so a window may pin it. Verified by rendering rather than by reasoning: the
authored view survived the `/api/shape` round trip as `5 of 8 columns` instead of being widened
back to eight, which is the exact failure [[schedule]] round 3 found.

**The banner is a screenshot of root help**, so adding a command made `readme-banner.png` stale in
the way no test can see. Re-rendered. See [[header]] round 3.

### 2026-10-17 — round 3 ruled: a screen of its own, and claims by repository

Two rulings from the operator, taken from [[open]] items 7 and 16 with a recommendation each.
**A screen, not a band on `schedule`**: the two answer different tenses from different sources,
and the schedule screen's filter rules would have to reach a population they were not written for.
**Claims by repository**: the same-directory derivation costs nothing and misses the jam-pool
worktrees, which are the case that motivated the item. Both are recorded as round 3's shape rather
than built.

### Round 3 — built (2026-10-17)

**The claim is a letter, not the boolean the ruling named.** A boolean says a session shares a
repository and not with whom; two separate contentions would draw as one. The letter is still
derived — git's `--git-common-dir` is a grouping key and never reaches `data`, which a test holds
with a fake git that prints a token. `A` is the claim held longest, because rows arrive oldest first.

**Three answers again, as liveness had.** In a repository, in none, and *could not ask* (no git, or
it timed out). The third is counted in a warning, because a row with no letter looks the same
whether it is alone or was never asked. `GIT_DIR` and its two siblings are scrubbed from the probe's
environment: inherited, they would have put every session in one repository.

**Checked against real git, with a positive control.** The worktree test builds a repository and a
worktree in `tmp_path`; swapping the probe for a `cwd` comparison fails it, which is the case the
ruling chose repository for. Live, the two jam-sense sessions drew as `A` and the other four as none.

**The screen reuses `Body`**, so the table is a window's table and the claim band is the only new
drawing. Rendered headless at 0.9, 1.15 and 2.4 with `error` and `unhandledrejection` listening and
a re-read after: no errors, nothing past the right edge. A manufactured empty home drew
*registry present and empty* rather than a bare table.

**Found and not fixed: shaped tables clip below their `ch` budget.** `PROVIDER` gets `8.25ch` and
renders `PRO…`, in a canvas window exactly as on this screen, so it predates the round and belongs
to [[table-views]]. Seen in headless Chromium only; the native shell's fonts are unmeasured.

### Round 4 — built (2026-11-10)

**A deck name can reach the wrong session, and the cause is not here.** The jam-sense tab ran
`claude -n jam-sense`, and its record named it so with a live pid and socket. ListAgents left it out
and listed an offline Remote Control session of the same name, so a send by name queued there.
Nothing in this repo decides what ListAgents lists, so the fallback is an address that cannot
resolve elsewhere. `sb agents` already reads the socket to attribute messages; `to` reports it.

**Still an observe.** Reporting a path is a read. Sending stays the agent's own SendMessage.

### 2026-12-07 — round 5 ruled and built: parked Desktop sessions

**The operator ruled both halves** after the start page missed Desktop sessions: parked rows with a
7-day window, and Desktop's status word on its rows. This widens *now* on purpose. Desktop starts a
session's process only while it is in use, so a session in the sidebar is still open work even
when nothing is running. `sb agents` reads `<Desktop config>/claude-code-sessions/*/*/local_*.json`
under the same contract as the registry: internal, every field optional, absent means silent.
The status enum widens by this decision; the record does not grow. Cowork sessions run in a VM
and stay out, as no adapter has a liveness check for them.
