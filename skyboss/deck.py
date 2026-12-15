"""`sb deck` — a tmux controller over the operator's agents. See [[command-deck]].

**The deck acts, and says so on every subcommand.** It starts the real `claude`
in a window and moves the operator between windows. It never types into an
agent: there is no key injection anywhere in this module, and a test greps for
it, because a deck that could answer a prompt would be a second permission path.

**It never edits the operator's config.** Not `~/.tmux.conf`, not `~/.claude/`.
`window-size` and `allow-passthrough` are window options, so they are set on the
deck's own windows; `extended-keys` is a server option, so it is read and
reported, never set.

**Every tmux call goes through `RUNNER`**, one function the suite replaces, so
no test needs a tmux binary.

**Two sessions, one server.** The outer session's window 0 is the controller;
project agents are windows of an inner session, shown by a nested client in the
middle pane, so the inner status bar is the tab row. Session options (`mouse`,
`status`) are set per session, never with `-g`.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

import rich_click as click

from skyboss import agents as agents_
from skyboss import background
from skyboss import column as column_
from skyboss import deckasks, deckkeys, decklaunch, deckplus, decksave, decksession, decktrust, deckwatch, deckwire
from skyboss import keys as keys_
from skyboss import resident as resident_
from skyboss import shellwatch, theme
from skyboss import todos as todos_
from skyboss.chrome import ago, clock
from skyboss.helpers import PROJECT_ROOT, SB_HOME, child_env, mark, parse_duration

#: The Claude Code plugin every deck tab loads with `--plugin-dir`; see `plugin/` at the repo root.
PLUGIN_DIR = PROJECT_ROOT / "plugin"
from skyboss.messages import message_result, messages_result
from skyboss.messages import view_of as messages_view
from skyboss.output import Result, emit, warn_now
from skyboss.view import describe

DECK_FILE = "deck.toml"
DEFAULT_SESSION = "sb"
TOP_LEVEL_KEYS = frozenset(
    {"session", "pin", "panes", "themes", "theme_base", "roots", "git_roots", "trust", "todo_stale"}
)
TOP_LEVEL_TABLES = frozenset({"agent", "profile"})
AGENT_KEYS = frozenset({"cwd", "args", "role", "colour"})
PROFILE_KEYS = frozenset({"primary", "tabs", "brief", "brief_file", "terminals", "columns", "session"})
#: Set on each deck's tmux sessions, so everything run inside a deck acts on that deck.
DECK_ENV = "SB_DECK"

# tmux rewrites `.` and `:` in a session name, so a name carrying either would
# be a session the deck could create and then never find again.
SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
# A window name is only a label — every lookup goes by window id — so a dot is
# fine here, which `skyrowlabs.com`-shaped project names need.
# No dot: deck.toml would read `[agent.a.b]` as a nested table, and tmux reads `a.b` as a pane.
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
#: Why a name was refused, after the name itself.
NAME_RULE = "use letters, digits, - and _ (a dot nests a table in deck.toml)"

# User options the deck writes on what it starts, and reads back to find it.
# Window: which agent this window was opened for. Pane: what the deck put there.
# Session: which shape the controller window was last arranged in.
AGENT_OPTION = "@sb-agent"
ROLE_OPTION = "@sb-deck"
LAYOUT_OPTION = "@sb-layout"
# Window: the registry's word for the tab's session. Session: when the marks were last
# written (deck, for the footer), and the pid of the one loop that writes them (tabs).
STATE_OPTION = "@sb-state"
COLOUR_OPTION = "@sb-colour"
MARKED_OPTION = "@sb-marked"
MARKS_PID_OPTION = "@sb-marks-pid"
# The folded tool panes, comma-separated, on the deck session: each pane reads it every frame.
FOLDED_OPTION = "@sb-folded"
# The hidden ones: a pane that finds its role here ends its own residency, so no pane is ever killed.
HIDDEN_OPTION = "@sb-hidden"
# How long `arrange` waits for a hidden pane to close itself, polled every `HIDE_POLL` seconds.
HIDE_WAIT = 3.0
HIDE_POLL = 0.2

# Pane roles. `agent` runs claude; `tabs` is the nested client showing the inner
# session; `shell` is the inner session's first window, so it is never empty.
AGENT, TABS, QUEUE, MESSAGES, SHELL = "agent", "tabs", "queue", "messages", "shell"
#: A tab running the operator's shell, kept after the agents; see [[command-deck]] round 16.
TERMINAL = "terminal"
TODOS = "todos"
DECISIONS = "decisions"
#: What agents leave running; see [[command-deck]] round 23.
WATCHERS = "watchers"
# The right column's panes, in their default order; `skyboss/column.py` holds the operator's choice.
TOOL_ROLES = (QUEUE, MESSAGES, TODOS, DECISIONS, WATCHERS)

# The inner session holding one window per project agent. Its status bar is the tab row.
INNER_SUFFIX = "-agents"

# The controller's two shapes, and its sizes. Constants until somebody needs to declare them.
COLUMNS, STACK, GRID = "columns", "stack", "grid"
LAYOUTS = (COLUMNS, STACK, GRID)
TOOLS_WIDTH = "25%"
TOOLS_HEIGHT = "30%"
#: What a grid's columns share, as a percentage of the window: the tabs keep the rest.
GRID_SHARE = 40
GRID_TABS = "60%"
HALF = "50%"
# One cadence for every tool pane, on the clock's multiples of it, so the footer's one countdown is true of all.
TOOLS_REFRESH = 5
# A folded pane's size: one line in columns, a narrow strip in stack.
FOLDED_HEIGHT = "1"
FOLDED_WIDTH = "24"
MARKS_EVERY = 3

# The registry's word for a session held at a permission prompt (measured on Claude
# Code 2.1.318), and sky.boss's word for a deck window whose process has no record.
WAITING = "waiting"
#: A tab's word when its turn ended on a question: idle, with something still to answer.
ASKED_STATE = "asked"
UNREGISTERED = "unregistered"
_S = TypeVar("_S")


# ============================================================================
# Config: $SB_HOME/deck.toml
# ============================================================================


@dataclass
class Agent:
    """One thing the deck can open: a `claude` in a directory."""

    name: str
    cwd: str
    args: list[str] = field(default_factory=list)
    source: str = DECK_FILE
    # One line the operator wrote about this agent, printed beside it in every roster.
    role: str = ""
    # A hue from `theme.hue_names`, chosen over the one the theme would give it.
    colour: str = ""

    @property
    def argv(self) -> list[str]:
        return ["claude", *self.args]

    @property
    def picks_session(self) -> bool:
        """The operator's own args already say which conversation this is, so a save stays out."""
        flags = ("-r", "-c", "--resume", "--continue", "--session-id", "--fork-session")
        return any(a in flags or a.startswith(("--resume=", "--session-id=")) for a in self.args)

    def launch(self, brief: str = "", themed: bool = False, resume: str = "") -> list[str]:
        """What the deck runs: `claude` named after its tab and told it is in a deck.

        The operator's own `-n`/`--name` or appended system prompt wins over the deck's. `themed`
        selects the agent's console theme for this session only, under the operator's own `--settings`.
        `resume` is a session id: Claude Code keeps that session's first brief and ignores this one.
        """
        named = any(a in ("-n", "--name") or a.startswith("--name=") for a in self.args)
        prompted = any(a.startswith("--append-system-prompt") for a in self.args)
        ours = ([] if named else ["-n", self.name]) + (
            [] if prompted or not brief else ["--append-system-prompt", brief]
        )
        # The deck's own plugin, for this session only: its skills ship with this sky.boss, and
        # nothing is installed into the operator's Claude Code configuration.
        ours += ["--plugin-dir", str(PLUGIN_DIR)]
        if resume:
            ours += ["--resume", resume]
        if themed and not any(a == "--settings" or a.startswith("--settings=") for a in self.args):
            ours += ["--settings", json.dumps({"theme": f"custom:{theme_slug(self.name)}"})]
        return ["claude", *ours, *self.args]

    @property
    def directory(self) -> str:
        return os.path.expandvars(os.path.expanduser(self.cwd))


@dataclass
class Profile:
    """A set of tabs to open together: the primary first, then `tabs` in order."""

    name: str
    primary: str = ""
    tabs: list[str] = field(default_factory=list)
    # The operator's own text, appended to the brief of every agent this profile launches.
    brief: str = ""
    # A file holding that text instead, so it can live in a repo; read each time a brief is built.
    brief_file: str = ""
    # Read once, by the migration to sessions of round 25, and warned about as unused after that.
    session: str = ""
    # A directory per terminal tab to open when the deck starts.
    terminals: list[str] = field(default_factory=list)
    # The grid's columns, as pane names, until the operator moves one.
    columns: list[list[str]] = field(default_factory=list)
    # Read back from a deck's save, so that save's sessions are its own whatever profile wrote it.
    from_save: bool = False

    def order(self) -> tuple[list[str], list[str]]:
        """Each name once, primary first, and a problem per repeat."""
        names: list[str] = []
        problems: list[str] = []
        for name in [self.primary, *self.tabs] if self.primary else self.tabs:
            if name in names:
                problems.append(f"profile {self.name!r}: {name!r} is listed twice — one tab")
                continue
            names.append(name)
        return names, problems

    def told(self) -> str:
        """The text appended to every brief: `brief`, or `brief_file` as it reads now, empty if unreadable."""
        if not self.brief_file:
            return self.brief
        try:
            return brief_path(self.brief_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""


@dataclass
class Config:
    session: str = DEFAULT_SESSION
    pin: str = ""
    agents: dict[str, Agent] = field(default_factory=dict)
    profiles: dict[str, Profile] = field(default_factory=dict)
    panes: list[str] = field(default_factory=list)
    # Each tab's Claude Code takes a theme accented in its agent's deck hue, on `theme_base`.
    themes: bool = True
    theme_base: str = ""
    # A folder the deck opens an agent in is trusted in Claude Code's config first.
    trust: bool = True
    # Seconds an open todo goes unchecked before the deck asks its tab to recheck it; 0 is never.
    todo_stale: int = todos_.STALE_AFTER
    # Directories whose folders the `+` offers.
    roots: list[str] = field(default_factory=list)
    git_roots: list[str] = field(default_factory=list)
    # deck.toml's `session`, the prefix of every new deck session's name; `session` is this process's deck.
    base: str = DEFAULT_SESSION

    def profile(self, name: str | None) -> Profile | None:
        """The named profile, or `pin` as a profile with a primary and no tabs, or none.

        Raises `KeyError` for a name nobody declared.
        """
        if name:
            return self.profiles[name]
        return Profile(name="pin", primary=self.pin) if self.pin else None


def home_file(home: Path | None = None) -> Path:
    return (home or SB_HOME) / DECK_FILE


def brief_path(declared: str, home: Path | None = None) -> Path:
    """A profile's `brief_file`: `~` and `$VARS` expanded, and a relative path read from `$SB_HOME`."""
    path = Path(os.path.expandvars(os.path.expanduser(declared)))
    return path if path.is_absolute() else (home or SB_HOME) / path


def read(home: Path | None = None) -> dict:
    """The raw TOML, or an empty mapping when there is no file — nothing declared."""
    path = home_file(home)
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {"__error__": f"{path}: {exc}"}


def parse(raw: dict) -> tuple[Config, list[str]]:
    """Validate the declaration. Pure, and never raises.

    A typo'd table is named rather than silently ignored — `[agnet.x]` must not
    read the same as a fresh home ([[roll-call]]'s parser set the rule).
    """
    config = Config()
    if "__error__" in raw:
        return config, [raw["__error__"]]
    problems: list[str] = []

    for key in raw:
        if key in TOP_LEVEL_KEYS or key in TOP_LEVEL_TABLES:
            continue
        kind = "table" if isinstance(raw[key], dict) else "key"
        problems.append(f"unknown {kind} {key!r} — ignored")

    if "session" in raw:
        session = raw["session"]
        if isinstance(session, str) and SESSION.match(session):
            config.session = session
        else:
            problems.append(f"session must be letters, digits, '-' or '_' — using {DEFAULT_SESSION!r}")

    if "pin" in raw:
        if isinstance(raw["pin"], str):
            config.pin = raw["pin"]
        else:
            problems.append("pin must be an agent name — ignored")

    if "panes" in raw:
        panes = raw["panes"]
        if isinstance(panes, list) and all(isinstance(p, str) for p in panes):
            unknown = [p for p in panes if p not in TOOL_ROLES]
            if unknown:
                problems.append(
                    f"panes: unknown {', '.join(map(repr, unknown))} — the panes are {', '.join(TOOL_ROLES)}"
                )
            config.panes = [p for p in panes if p in TOOL_ROLES]
        else:
            problems.append("panes must be a list of pane names — ignored")

    if "themes" in raw:
        if isinstance(raw["themes"], bool):
            config.themes = raw["themes"]
        else:
            problems.append("themes must be true or false — ignored")
    if "todo_stale" in raw:
        value = raw["todo_stale"]
        if value is False:
            config.todo_stale = 0
        else:
            try:
                config.todo_stale = parse_duration(str(value))
            except ValueError as exc:
                problems.append(f"todo_stale: {exc} — or false for never; ignored")
    if "trust" in raw:
        if isinstance(raw["trust"], bool):
            config.trust = raw["trust"]
        else:
            problems.append("trust must be true or false — ignored")
    if "theme_base" in raw:
        base = raw["theme_base"]
        if base in THEME_BASES:
            config.theme_base = base
        else:
            problems.append(f"theme_base must be one of {', '.join(THEME_BASES)} — ignored")

    if "git_roots" in raw:
        git_roots = raw["git_roots"]
        if isinstance(git_roots, list) and all(isinstance(root, str) for root in git_roots):
            config.git_roots = git_roots
        else:
            problems.append("git_roots must be a list of directories — ignored")
    if "roots" in raw:
        roots = raw["roots"]
        if isinstance(roots, list) and all(isinstance(root, str) for root in roots):
            config.roots = roots
        else:
            problems.append("roots must be a list of directories — ignored")

    tables = raw.get("agent", {})
    if not isinstance(tables, dict):
        problems.append("agent must be a table of [agent.NAME] tables — ignored")
        tables = {}
    for name, body in tables.items():
        problem = _check(name, body)
        if problem:
            problems.append(f"agent {name!r}: {problem}")
            continue
        for key in body:
            if key not in AGENT_KEYS:
                problems.append(f"agent {name!r}: unknown key {key!r} — ignored")
        colour = body.get("colour", "")
        if colour and colour not in theme.hue_names():
            problems.append(f"agent {name!r}: colour must be one of {', '.join(theme.hue_names())} — ignored")
            colour = ""
        config.agents[name] = Agent(
            name=name,
            cwd=body["cwd"],
            args=list(body.get("args", [])),
            role=body.get("role", "").strip(),
            colour=colour,
        )

    tables = raw.get("profile", {})
    if not isinstance(tables, dict):
        problems.append("profile must be a table of [profile.NAME] tables — ignored")
        tables = {}
    for name, body in tables.items():
        problem = _check_profile(body)
        if problem:
            problems.append(f"profile {name!r}: {problem}")
            continue
        for key in body:
            if key not in PROFILE_KEYS:
                problems.append(f"profile {name!r}: unknown key {key!r} — ignored")
        config.profiles[name] = Profile(
            name=name,
            primary=body.get("primary", ""),
            tabs=list(body.get("tabs", [])),
            brief=body.get("brief", ""),
            brief_file=body.get("brief_file", ""),
            session=body.get("session", ""),
            terminals=list(body.get("terminals", [])),
            columns=[list(column) for column in body.get("columns", [])],
        )
    return config, problems


def _check_profile(body) -> str | None:
    if not isinstance(body, dict):
        return "not a table"
    primary = body.get("primary", "")
    if not isinstance(primary, str):
        return "primary must be an agent name"
    terminals = body.get("terminals", [])
    if not isinstance(terminals, list) or not all(isinstance(t, str) for t in terminals):
        return "terminals must be a list of directories"
    tabs = body.get("tabs", [])
    if not isinstance(tabs, list) or not all(isinstance(t, str) and t for t in tabs):
        return "tabs must be a list of agent names"
    if not primary and not tabs:
        return "names no primary and no tabs"
    columns = body.get("columns", [])
    if not isinstance(columns, list) or not all(
        isinstance(column, list) and all(role in TOOL_ROLES for role in column) for column in columns
    ):
        return f"columns must be lists of pane names — the panes are {', '.join(TOOL_ROLES)}"
    if not isinstance(body.get("brief", ""), str):
        return "brief must be text"
    if not isinstance(body.get("brief_file", ""), str):
        return "brief_file must be a path"
    if body.get("brief") and body.get("brief_file"):
        return "give brief or brief_file, not both"
    session = body.get("session", "")
    if not isinstance(session, str) or (session and not SESSION.match(session)):
        return "session must be letters, digits, '-' or '_'"
    return None


def _check(name: str, body) -> str | None:
    if not isinstance(body, dict):
        return "not a table"
    if not NAME.match(name):
        return "name must be letters, digits, '-' or '_'"
    cwd = body.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return "cwd must be a non-empty string"
    args = body.get("args", [])
    if isinstance(args, str):
        return "args must be a list of strings, not a shell string"
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return "args must be a list of strings"
    role = body.get("role", "")
    if not isinstance(role, str) or "\n" in role.strip():
        return "role must be one line of text"
    return None


def load(home: Path | None = None) -> tuple[Config, list[str]]:
    config, problems = parse(read(home))
    config.base = config.session
    deck_name = os.environ.get(DECK_ENV, "")
    if SESSION.match(deck_name):
        config.session = deck_name
    for profile in config.profiles.values():
        if profile.brief_file and not brief_path(profile.brief_file, home).is_file():
            problems.append(
                f"profile {profile.name!r}: brief_file {profile.brief_file!r} cannot be read — no brief added"
            )
    # Declared here and not in `parse`, which is pure: every reader of an agent's colour comes through this.
    theme.DECLARED_HUES.clear()
    theme.DECLARED_HUES.update({name: agent.colour for name, agent in config.agents.items() if agent.colour})
    return config, problems


def unused_session_keys(config: Config) -> list[str]:
    """A note per profile still naming a `session`: sessions are listed on their own now, and the line is the operator's to remove."""
    return [
        f"profile {name!r}: `session = {profile.session!r}` is no longer used — that deck is one of its sessions;"
        f" remove the line from {DECK_FILE}"
        for name, profile in config.profiles.items()
        if profile.session
    ]


def migrated(config: Config, write: bool = True) -> list[decksession.Record]:
    """A record for each session directory from before round 25, kept under its tmux name."""
    declared = {name: profile.session for name, profile in config.profiles.items()}
    return decksession.migrate(config.base, declared, persist=write)


def resolve(name: str, config: Config, projects: list) -> tuple[Agent | None, str]:
    """`[agent.NAME]` first, then a `projects.toml` project's `cwd`, or why not."""
    if name in config.agents:
        return config.agents[name], ""
    project = next((p for p in projects if p.name == name), None)
    if project is not None:
        if not NAME.match(name):
            return None, "that project's name cannot be a window name"
        if not project.cwd:
            return None, f"project {name!r} in projects.toml declares no cwd"
        return Agent(name=name, cwd=project.cwd, source="projects.toml"), ""
    known = sorted(set(config.agents) | {p.name for p in projects if p.cwd})
    hint = f" (known: {', '.join(known)})" if known else ""
    return None, f"not declared — add [agent.{name}] to {DECK_FILE} or a cwd in projects.toml{hint}"


def _projects() -> list:
    """Declared projects, for the `cwd` fallback. Their problems are roll-call's to report."""
    from skyboss import rollcall

    projects, _ = rollcall.load()
    return projects


# ============================================================================
# The runner — every tmux call goes through here
# ============================================================================


@dataclass
class Answer:
    """What one tmux call said. `asked` is False when tmux could not be run at all."""

    asked: bool
    code: int = 0
    out: str = ""
    err: str = ""

    @property
    def ok(self) -> bool:
        return self.asked and self.code == 0


def system(argv: list[str], replace: bool = False) -> Answer:
    """Run `argv`, or with `replace` become it. The operator's environment, not ours."""
    env = child_env()
    if replace:
        try:
            os.execvpe(argv[0], argv, env)
        except OSError as exc:
            return Answer(asked=False, err=str(exc))
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=10, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return Answer(asked=False, err=str(exc))
    return Answer(asked=True, code=done.returncode, out=done.stdout, err=done.stderr)


#: The one injectable runner. The suite replaces this; nothing else calls `system`.
RUNNER: Callable[..., Answer] = system


def tmux(*args: str, replace: bool = False) -> Answer:
    return RUNNER(["tmux", *args], replace=replace)


class DeckError(Exception):
    """tmux could not do what the deck asked; the message is the sentence to show."""


def _said(answer: Answer) -> str:
    return (answer.err or answer.out).strip() or ("tmux could not be run" if not answer.asked else "no reason given")


# ============================================================================
# Reading the deck back
# ============================================================================


PANE_FORMAT = "\t".join(
    [
        "#{window_id}",
        "#{window_index}",
        "#{window_name}",
        "#{" + AGENT_OPTION + "}",
        "#{pane_id}",
        "#{pane_pid}",
        "#{" + ROLE_OPTION + "}",
    ]
)


@dataclass(frozen=True)
class Pane:
    window_id: str
    window_index: int
    window: str
    agent: str
    pane_id: str
    pid: int
    role: str


def parse_panes(text: str) -> list[Pane]:
    """`list-panes -F PANE_FORMAT` output into panes. A malformed line is skipped."""
    out: list[Pane] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        wid, index, window, agent, pane_id, pid, role = parts
        try:
            out.append(Pane(wid, int(index), window, agent, pane_id, int(pid), role))
        except ValueError:
            continue
    return out


def has_session(session: str) -> bool | None:
    """True, False, or None when tmux could not be asked."""
    answer = tmux("has-session", "-t", f"={session}")
    if not answer.asked:
        return None
    return answer.code == 0


def panes(session: str) -> tuple[list[Pane], Answer]:
    answer = tmux("list-panes", "-s", "-t", f"={session}", "-F", PANE_FORMAT)
    return (parse_panes(answer.out) if answer.ok else []), answer


def find_window(name: str, listed: list[Pane]) -> str | None:
    """The window opened for `name`, else one merely called `name`."""
    for pane in listed:
        if pane.agent == name:
            return pane.window_id
    for pane in listed:
        if pane.window == name:
            return pane.window_id
    return None


def extended_keys_note() -> str | None:
    """A sentence when the server's `extended-keys` is off. Read, never set."""
    answer = tmux("show-options", "-s", "-v", "extended-keys")
    if answer.ok and answer.out.strip() == "off":
        return (
            "tmux extended-keys is off on this server, so modified keys such as Shift+Enter reach claude "
            "unmodified — set it in your own tmux config; sky.boss reads it and never sets it"
        )
    return None


# ============================================================================
# Acting on the deck
# ============================================================================


def dress(window_id: str, *, tab: bool = False) -> list[str]:
    """The deck's window options, on one of its windows. Problems, never raises.

    Window options rather than session ones because tmux has no per-session
    window option: the borders and tab styles are set window by window.
    """
    problems = []
    options = (("window-size", "latest"), ("allow-passthrough", "on"), *window_options(tab))
    for option, value in options:
        answer = tmux("set-option", "-w", "-t", window_id, option, value)
        if not answer.ok:
            problems.append(f"could not set {option} on the deck window — {_said(answer)}")
    return problems


# ============================================================================
# The bars: theme and tab marks
# ============================================================================


TAB_ROWS = 3
#: The `+` box after the tabs.
ADD_WIDTH = 5
#: The tab rows, and one under them: the blank row above `claude`, or the scrollbar on overflow.
BAR_ROWS = TAB_ROWS + 1


def tab_cell(row: int, current: bool) -> str:
    """One row of one tab's box: 0 the top edge, 1 the name, 2 the bottom edge.

    A box is the name's width plus a space each side, so its edges are the name
    with every character replaced. The ground says what the agent is doing:
    `busy` is lit, `waiting` is the warn block, `asked` is warn text, anything else is plain. The
    current tab's edge is drawn in its agent's hue. Every row carries the
    window's range, so a click anywhere on a box selects that tab.
    """
    style = theme.tmux_styles()
    state = "#{" + STATE_OPTION + "}"
    colour = "#{" + COLOUR_OPTION + "}"
    bar = style["bar"]
    edge = f"#{{?{colour},#[fg={colour} bold],#[{style['label']}]}}" if current else f"#[{style['tab-edge']}]"
    plain = f"#{{?{colour},#[fg={colour}],#[{style['tab']}]}}"
    if row == 1:
        quiet = f"#{{?#{{==:{state},{ASKED_STATE}}},#[{style['tab-asked']}],{plain}}}"
        idle = f"#{{?#{{==:{state},{UNREGISTERED}}},#[{style['unregistered']}],{quiet}}}"
        ground = (
            f"#{{?#{{==:{state},busy}},#[{style['tab-working']}],"
            f"#{{?#{{==:{state},{WAITING}}},#[{style['needs-you']}],{idle}}}}}"
        )
        body = f"{edge}│{ground} #W #[{bar}]{edge}│"
    else:
        left, right = ("╭", "╮") if row == 0 else ("╰", "╯")
        body = f"{edge}{left}─#{{s/./─/:window_name}}─{right}"
    return f"#[range=window|#{{window_index}}]{body}#[norange nobold {bar}] "


#: The footer's wordmark: the product, then the company, each name white with its dotted half in brand.
WORDMARK = (("sky", ".boss"), ("skyrow", ".labs"))
WORDMARK_TEXT = "sky.boss from skyrow.labs"
#: What the footer calls a deck opened from no declared profile.
DECK_LABEL = "sky.boss deck"
#: Blank cells before the first tab.
TAB_INSET = 1
#: Drawn in the footer after the wordmark.
SEPARATOR = "│"


def tab_lefts() -> tuple[tuple[str, ...], int]:
    """The tab bar's left end, one format per row, and its visible width: a blank inset.

    The tab row carries no mark since the operator's ruling; the wordmark is the footer's.
    """
    bar = theme.tmux_styles()["bar"]
    return tuple(f"#[{bar}]{' ' * TAB_INSET}" for _ in range(3)), TAB_INSET


def wordmark() -> str:
    """`sky.boss from skyrow.labs` as a tmux format: each name white then brand, both bold; `from` quiet."""
    style = theme.tmux_styles()
    (product, dot), (company, labs) = WORDMARK
    # `nobold`: a colour change does not end tmux's bold, which would run on into what follows.
    name = f"#[{style['wordmark']}]{{}}#[{style['label']}]{{}}#[nobold {style['bar']}]"
    return f"{name.format(product, dot)}#[{style['quiet']}] from {name.format(company, labs)}"


def marks_text() -> str:
    """When the marks loop last wrote, as a tmux format; a dim `not running` if it never has."""
    style = theme.tmux_styles()
    marked = "#{" + MARKED_OPTION + "}"
    return f"#{{?{marked},#[{style['clock']}]{marked},#[{style['quiet']}]not running}}"


def add_cell(row: int) -> str:
    """One row of the `+` box after the tabs. Outside the window list, so it never scrolls away."""
    style = theme.tmux_styles()
    bar = style["bar"]
    body = ("╭───╮", f"│#[{style['label']}] + #[nobold {style['tab-edge']}]│", "╰───╯")[row]
    return f"#[range=user|{ADD_RANGE}]#[{style['tab-edge']}]{body}#[norange nobold {bar}]"


def tab_row(row: int, left: str) -> str:
    """`status-format[row]` for the tab bar: `left`, then the tabs' boxes as a tmux list.

    A list that will not fit is scrolled by tmux to keep the current tab in view. Each row scrolls
    alone, so every `left` is one width to give all three the same room, and so the same scroll.
    """
    current = f"#[list=focus]{tab_cell(row, True)}#[list=on]"
    cells = f"#[list=on]#{{W:{tab_cell(row, False)},{current}}}#[nolist]"
    return f"#[align=left]{left}{cells}{add_cell(row)}"


#: The row under the tabs, drawn only while they overflow; `@sb-scrollbar` holds it.
SCROLLBAR_OPTION = "@sb-scrollbar"


#: The same row while a line runs between two tabs; `@sb-wire` holds the frame, and wins over the scrollbar.
WIRE_OPTION = "@sb-wire"


def tab_width(name: str) -> int:
    """A tab's visible width: its box (`│ name │`) and the space after it."""
    return len(name) + 5


def visible_span(widths: list[int], current: int, room: int) -> tuple[int, int, int] | None:
    """What of the tab list tmux shows in `room` cells: (start, end, total), or None when all fit.

    tmux's own rule (`format_draw_put_list`): centre the focused tab, clamped at either end.
    """
    total = sum(widths)
    if total <= room or room <= 0:
        return None
    focus_start = sum(widths[:current])
    centre = focus_start + widths[current] // 2 if widths else 0
    start = 0 if centre < room // 2 else centre - room // 2
    start = min(start, total - room)
    return start, start + room, total


def scrollbar(span: tuple[int, int, int], room: int, offset: int) -> str:
    """A one-line scrollbar `room` cells long, after `offset` blank cells: the visible span lit."""
    style = theme.tmux_styles()
    start, end, total = span
    lo = start * room // total
    hi = max(lo + 1, -(-end * room // total))
    return (
        f"#[{style['bar']}]{' ' * offset}#[{style['scroll-track']}]{'─' * lo}"
        f"#[{style['scroll-thumb']}]{'━' * (hi - lo)}#[{style['scroll-track']}]{'─' * (room - hi)}"
    )


def border_follows_tab(session: str) -> list[str]:
    """The controller's active border in the current tab's colour, the brand before a tab has one."""
    answer = tmux("display-message", "-p", "-t", f"={inner(session)}:", "#{" + COLOUR_OPTION + "}")
    colour = answer.out.strip() if answer.ok else ""
    style = f"fg={colour}" if colour.startswith("#") else theme.tmux_styles()["border-active"]
    set_ = tmux("set-option", "-w", "-t", f"={session}:", "pane-active-border-style", style)
    return [] if set_.ok else [f"could not colour the deck's border — {_said(set_)}"]


def scroll_once(session: str) -> list[str]:
    """Show the scrollbar row under the tabs if they overflow their client, and hide it if not."""
    name = inner(session)
    colouring = border_follows_tab(session)
    clients = tmux("list-clients", "-t", f"={name}", "-F", "#{client_width}")
    windows = tmux("list-windows", "-t", f"={name}", "-F", "#{window_active}\t#{window_name}")
    if not (clients.ok and windows.ok):
        return [f"could not measure the deck's tab row — {_said(clients if not clients.ok else windows)}"]
    widths = [int(w) for w in clients.out.split() if w.isdigit()]
    if not widths:
        return colouring
    rows = [line.split("\t", 1) for line in windows.out.splitlines() if "\t" in line]
    current = next((n for n, (active, _) in enumerate(rows) if active == "1"), 0)
    _, left = tab_lefts()
    room = min(widths) - left - ADD_WIDTH
    span = visible_span([tab_width(label) for _, label in rows], current, room)
    if span is None:
        return colouring + _session_options(name, ((SCROLLBAR_OPTION, ""),))
    return colouring + _session_options(name, ((SCROLLBAR_OPTION, scrollbar(span, room, left)),))


def tab_centres(session: str, labels: dict[str, str]) -> dict[str, int]:
    """Agent → the column under the middle of its tab, for the tabs tmux is showing now."""
    name = inner(session)
    clients = tmux("list-clients", "-t", f"={name}", "-F", "#{client_width}")
    windows = tmux("list-windows", "-t", f"={name}", "-F", "#{window_active}\t#{window_id}\t#{window_name}")
    widths = [int(w) for w in clients.out.split() if w.isdigit()] if clients.ok else []
    rows = [line.split("\t", 2) for line in windows.out.splitlines() if line.count("\t") >= 2] if windows.ok else []
    if not widths or not rows:
        return {}
    tabs = [tab_width(row[2]) for row in rows]
    current = next((n for n, row in enumerate(rows) if row[0] == "1"), 0)
    _, left = tab_lefts()
    room = min(widths) - left - ADD_WIDTH
    span = visible_span(tabs, current, room)
    start, end = (span[0], span[1]) if span else (0, sum(tabs))
    centres: dict[str, int] = {}
    edge = 0
    for row, width in zip(rows, tabs):
        middle = edge + (width - 1) // 2
        if start <= middle < end:
            centres[labels.get(row[1], row[2])] = left + middle - start
        edge += width
    return centres


@dataclass
class WireTabs:
    """The deck as the marks loop last read it, for the wire's thread to draw from."""

    placed: dict[str, str]
    paths: dict[str, Path]
    centres: dict[str, int]
    hues: dict[str, str]
    index: dict[tuple, str]


class Wires:
    """Lines between tabs. The marks loop reads the deck; a thread follows transcripts and draws."""

    def __init__(self, session: str) -> None:
        self.session = session
        self.tabs: WireTabs | None = None
        self.flights: dict[str, deckwire.Flight] = {}
        self.tail = deckwire.Tail()
        self.asked: dict[str, str] = {}
        self.shown = ""
        self.halt = threading.Event()
        self.thread: threading.Thread | None = None

    def update(self, listed: list[Pane], sessions: list, parent_of: dict[int, int]) -> None:
        """Take in the deck as it stands, and start the thread on the first look."""
        from skyboss import messages as messages_

        labels = {p.window_id: p.agent or p.window for p in listed}
        slots = agent_slots(listed)
        placed: dict[str, str] = {}
        paths: dict[str, Path] = {}
        for _, label, _, found, _ in deck_windows(listed, sessions, parent_of)[0]:
            if found is not None:
                placed[found.id] = label
                # A tab's own session comes first; one it spawned does not speak for the tab.
                if found.provider == messages_.PROVIDER and label not in paths:
                    paths[label] = messages_.transcript(found, messages_.projects_dir())
        hues = {label: theme.agent_colour(label, slots.get(window, 0)) for window, label in labels.items()}
        self.tabs = WireTabs(placed, paths, tab_centres(self.session, labels), hues, agents_.peer_index())
        if self.thread is None:
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def run(self) -> None:
        while not self.halt.is_set():
            now = time.monotonic()
            self.step(now)
            moving = any(flight.moving(now) for flight in self.flights.values())
            self.halt.wait(deckwire.FRAME if moving else deckwire.POLL)

    def stop(self) -> None:
        self.halt.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
        self.write("")

    def receiver_of(self, to: str, tabs: WireTabs) -> str:
        """The tab a SendMessage's `to` names: a `uds:` socket, or a name with an optional ` [ref]`."""
        if to.startswith("uds:"):
            return tabs.placed.get(tabs.index.get(("socket", to[4:]), ""), "")
        name = to.split(" [")[0]
        return name if name in tabs.hues else ""

    def sender_of(self, origin: dict, tabs: WireTabs) -> str:
        from skyboss import messages as messages_

        known = messages_.sender_of(origin, tabs.index, set(tabs.placed))
        name = str(origin.get("name") or "")
        return tabs.placed.get(known) or (name if name in tabs.hues else "")

    def hear(self, owner: str, entry: deckwire.Sent | dict, tabs: WireTabs, now: float) -> None:
        """One transcript entry from `owner`'s tab. A receipt with no line seen leaving still draws one."""
        if isinstance(entry, deckwire.Sent):
            receiver = self.receiver_of(entry.to, tabs)
            if entry.msg_id and receiver and receiver != owner:
                self.flights.setdefault(entry.msg_id, deckwire.Flight(owner, receiver, now))
            return
        msg_id = str(entry.get("msg_id") or "")
        sender = self.sender_of(entry, tabs)
        if msg_id and sender and sender != owner:
            flight = self.flights.setdefault(msg_id, deckwire.Flight(sender, owner, now))
            flight.landed = now if flight.landed is None else flight.landed

    def step(self, now: float) -> None:
        tabs = self.tabs
        if tabs is None:
            return
        for owner, path in tabs.paths.items():
            for line in self.tail.read(path):
                entry = deckwire.read_entry(line, self.asked)
                if entry is not None:
                    self.hear(owner, entry, tabs, now)
        self.flights = {key: flight for key, flight in self.flights.items() if not flight.over(now)}
        live = [f for f in self.flights.values() if f.sender in tabs.hues and f.receiver in tabs.hues]
        self.write(deckwire.compose(live, tabs.centres, tabs.hues, now, theme.tmux_styles()["bar"]))

    def write(self, frame: str) -> None:
        """Set the row; tmux redraws on the write, so an unchanged row is not written."""
        if frame != self.shown:
            self.shown = frame
            _session_options(inner(self.session), ((WIRE_OPTION, frame),))


def window_options(tab: bool) -> tuple[tuple[str, str], ...]:
    style = theme.tmux_styles()
    common = (
        ("pane-border-style", style["border"]),
        ("pane-active-border-style", style["border-active"]),
        ("window-status-style", style["tab"]),
        ("window-status-current-style", style["tab-current"]),
    )
    return common


#: The footer's dial, empty just after the tool panes refresh and full just before the next.
DIAL = ("○", "◔", "◑", "◕", "●")


def shared_dial(every: int = TOOLS_REFRESH) -> str:
    """The tool panes' refresh as a pie, a tmux format: they refresh on the clock's multiples of
    `every`, so the step is `now % every` scaled to the dial. `%s` is strftime's epoch, which
    tmux expands before the arithmetic, and `%%` survives that as the modulus."""
    step = f"#{{e|/:#{{e|*:#{{e|%%:%s,{every}}},{len(DIAL)}}},{every}}}"
    drawn = DIAL[-1]
    for n in range(len(DIAL) - 2, -1, -1):
        drawn = f"#{{?#{{==:{step},{n}}},{DIAL[n]},{drawn}}}"
    return drawn


#: The footer's one row: tmux's default with the window list left out, as the deck has one window.
FOOTER_FORMAT = (
    "#[align=left]#{T;=/#{status-left-length}:status-left}#[norange default]"
    "#[align=right]#{T;=/#{status-right-length}:status-right}"
)


def bar_options(tabs: bool, profile: str = "") -> tuple[tuple[str, str], ...]:
    """Session options for a deck bar. The footer names the deck after `profile`, turns a dial to
    the panes' next refresh, and says when the marks were last written."""
    style = theme.tmux_styles()
    label = profile or DECK_LABEL
    lefts: tuple[str, ...] = ()
    if tabs:
        lefts, width = tab_lefts()
        left = lefts[1]
    else:
        width = len(f" {WORDMARK_TEXT} {SEPARATOR} {label} {DIAL[0]} not running ") + 1
        left = (
            f"#[{style['bar']}] {wordmark()} #[{style['tab-edge']}]{SEPARATOR}"
            f"#[{style['label']}] {label} #[nobold {style['working']}]{shared_dial()} "
            f"#[{style['bar']}]{marks_text()} #[{style['bar']}]"
        )
    options: tuple[tuple[str, str], ...] = (
        ("status-style", style["bar"]),
        ("status-left", left),
        # tmux's default of 10 cut the label to "sky.boo…"; this is the label's visible width.
        ("status-left-length", str(width)),
    )
    if not tabs:
        # The dial is tmux's own arithmetic on the clock, so it has to redraw every second.
        options += (("status-interval", "1"),)
    if tabs:
        options += (("status", str(BAR_ROWS)),)
        options += tuple((f"status-format[{row}]", tab_row(row, lefts[row])) for row in range(TAB_ROWS))
        wire, bar_row = "#{" + WIRE_OPTION + "}", "#{" + SCROLLBAR_OPTION + "}"
        options += ((f"status-format[{TAB_ROWS}]", f"#{{?{wire},{wire},{bar_row}}}"),)
    else:
        options += (("status-right", hints()), ("status-right-length", "140"), ("status-format[0]", FOOTER_FORMAT))
    return options


# ============================================================================
# Keys: a table only the deck uses
# ============================================================================

# Shortcuts in the deck's table, and the status-bar hint for each. None collides
# with Claude Code 2.1.318's own keys or with tmux's root defaults; see [[command-deck]]
# round 4 for the check. Ctrl-C is never bound: it is claude's own.
EXIT_KEY = "C-q"
SHORTCUTS = {
    "outside": "M-h",
    "layout": "M-l",
    "previous": "M-,",
    "next": "M-.",
    "older": "M-u",
    "newest": "M-e",
    "column": "M-s",
    "fold": "M-c",
    "clear": "M-x",
    "add": "M-n",
    "launch": "M-r",
    "watchers": "M-g",
    "shortcuts": "M-/",
}
NEVER_BOUND = frozenset({"C-c"})
#: tmux's own tab editing: its window and session menus, and ctrl-click to swap. A deck's tabs are
#: locked to sky.boss's menu, since a renamed or killed window loses its agent. See [[command-deck]] round 24.
LOCKED = frozenset(
    {"MouseDown3Status", "M-MouseDown3Status", "MouseDown3StatusLeft", "M-MouseDown3StatusLeft", "C-MouseDown1Status"}
)
#: Bindings that open a pane menu in tmux's root, sent on instead when the pane is the tab row.
FORWARDED = frozenset({"MouseDown3Pane", "M-MouseDown3Pane"})
# Session options the panes read each frame, and the marks loop keeps the agent count in.
HIDE_OPTION = "@sb-hide-outside"
#: The pane picked up by a click on its title bar, on its way to another grid column.
MOVING_OPTION = "@sb-moving"
SCROLL_OPTION = "@sb-scroll"
SCROLL_SEQ_OPTION = "@sb-scroll-seq"
AGENT_COUNT_OPTION = "@sb-agent-count"
EXIT_RANGE = "exit"
LAYOUT_RANGE = "layout"
ADD_RANGE = "add"


def key_table(session: str) -> str:
    """One table per deck, so two decks on one server cannot drive each other."""
    return f"sb-deck-{session}"


def mirrored_root(listing: str, table: str) -> str:
    """`list-keys -T root`, rebound into `table`. tmux never falls back to root from a session's
    `key-table`, so without these a deck would lose the mouse: tab clicks, border drags, the wheel.
    A Ctrl-C binding is dropped rather than copied."""
    out = []
    for line in listing.splitlines():
        match = re.match(r"^(bind-key\s+(?:-r\s+)?-T\s+)root(\s+)(\S+)(\s.*)$", line)
        if match is None or match.group(3) in NEVER_BOUND | LOCKED:
            continue
        command = match.group(4)
        if match.group(3) in FORWARDED:
            # The tab row is a nested client: its right-click goes to it, where the tab menu is bound.
            tabs = "#{==:#{" + ROLE_OPTION + "}," + TABS + "}"
            command = f' if-shell -F -t = "{tabs}" {{ send-keys -M -t = }} {{ {command.strip()} }}'
        out.append(f"{match.group(1)}{table}{match.group(2)}{match.group(3)}{command}")
    return "\n".join(out) + ("\n" if out else "")


def quiet(*words: str) -> str:
    """`sb WORDS` for a `run-shell`, exiting 0 always: tmux prints a non-zero exit over the current pane."""
    return f"{shlex.quote(str(PROJECT_ROOT / 'sb'))} {' '.join(words)} >/dev/null 2>&1 || true"


def job(*words: str) -> str:
    return f'run-shell -b "{quiet(*words)}"'


def next_layout() -> str:
    """The layout after this one, as a tmux format: columns, stack, grid, and round."""
    now = "#{" + LAYOUT_OPTION + "}"
    return f"#{{?#{{==:{now},{STACK}}},{GRID},#{{?#{{==:{now},{GRID}}},{COLUMNS},{STACK}}}}}"


def deck_bindings(session: str) -> list[list[str]]:
    """The deck's own bindings, as `bind-key` argv. Pure, so the suite reads exactly what is bound."""
    table = key_table(session)
    outer, tabs = scope(session), scope(inner(session))
    sb = shlex.quote(str(PROJECT_ROOT / "sb"))
    cycle = job("deck", "layout", next_layout())
    clicked = "#{==:#{mouse_status_range}," + LAYOUT_RANGE + "}"
    added = "#{==:#{mouse_status_range}," + ADD_RANGE + "}"
    plus = ["display-popup", "-E", "-w", "96", "-h", "24", f"exec {sb} deck plus"]

    count = "#{" + AGENT_COUNT_OPTION + "}"
    ask = (
        f'confirm-before -p "end the deck {session} and its {count} agent sessions? (y/n)" ' f"'{job('deck', 'exit')}'"
    )
    seq = "#{e|+:#{" + SCROLL_SEQ_OPTION + "},1}"
    hide = "#{" + HIDE_OPTION + "}"

    def scroll(word: str) -> list[str]:
        # `\;` rather than `;`: a bare one would end the bind-key and run the rest at once.
        then = ["\\;", "set-option", "-F", "-t", outer, SCROLL_SEQ_OPTION, seq]
        return ["set-option", "-t", outer, SCROLL_OPTION, word, *then]

    keys = SHORTCUTS
    return [
        ["bind-key", "-T", table, EXIT_KEY, *ask_argv(session, ask)],
        [
            "bind-key",
            "-T",
            table,
            "MouseDown1Status",
            "if-shell",
            "-F",
            "#{==:#{mouse_status_range}," + EXIT_RANGE + "}",
            ask,
            f"if-shell -F '{added}' {{ {shlex.join(plus)} }} "
            f"{{ if-shell -F '{clicked}' '{cycle}' 'switch-client -t =' }}",
        ],
        ["bind-key", "-T", table, keys["add"], *plus],
        # A tab's own menu; on the bar's buttons a right-click does nothing.
        [
            "bind-key",
            "-T",
            table,
            "MouseDown3Status",
            "if-shell",
            "-F",
            "#{==:#{mouse_status_range},window}",
            # tmux draws a menu only for the window in front, so the click brings its tab forward.
            f"select-window -t = ; {shlex.join(tab_menu(str(PROJECT_ROOT / 'sb')))}",
        ],
        [
            "bind-key",
            "-T",
            table,
            keys["launch"],
            "display-popup",
            "-E",
            "-w",
            "100",
            "-h",
            "32",
            f"exec {sb} deck launch --client '#{{client_name}}'",
        ],
        ["bind-key", "-T", table, keys["outside"], "set-option", "-F", "-t", outer, HIDE_OPTION, f"#{{?{hide},,1}}"],
        ["bind-key", "-T", table, keys["layout"], *shlex.split(cycle)],
        ["bind-key", "-T", table, keys["previous"], "previous-window", "-t", tabs],
        ["bind-key", "-T", table, keys["next"], "next-window", "-t", tabs],
        ["bind-key", "-T", table, keys["older"], *scroll("older")],
        ["bind-key", "-T", table, keys["newest"], *scroll("newest")],
        [
            "bind-key",
            "-T",
            table,
            keys["column"],
            "display-popup",
            "-E",
            "-w",
            "72",
            "-h",
            str(len(column_.TOOLS) + 4),
            f"exec {sb} deck column pick",
        ],
        # The focused pane's own role names what folds; anything else says so rather than doing nothing.
        [
            "bind-key",
            "-T",
            table,
            keys["fold"],
            "run-shell",
            "-b",
            f"{sb} deck column fold '#{{{ROLE_OPTION}}}' >/dev/null 2>&1 "
            f"|| tmux display-message '{keys['fold']} folds a right-column pane: focus one first' || true",
        ],
        ["bind-key", "-T", table, keys["watchers"], *watchers_popup_argv()],
        ["bind-key", "-T", table, keys["shortcuts"], *shortcuts_popup_argv()],
        # Both books and the asked rows, and a message that counts what was kept and why.
        [
            "bind-key",
            "-T",
            table,
            keys["clear"],
            "run-shell",
            "-b",
            f"{sb} deck clear --notify >/dev/null 2>&1 || true",
        ],
    ]


def tab_menu(sb: str) -> list[str]:
    """The right-click menu on a tab, as `display-menu` argv: tmux expands each item against that tab."""
    agent = "#{==:#{" + ROLE_OPTION + "},agent}"
    lead = "#{==:#{" + AGENT_OPTION + "},#{" + PRIMARY_OPTION + "}}"
    may_lead = "#{&&:" + agent + ",#{!:" + lead + "}}"
    profiled = "#{&&:" + may_lead + ",#{" + PROFILE_OPTION + "}}"

    def run(verb: str, *more: str) -> str:
        words = " ".join((verb, "#{window_id}", *more))
        return f"run-shell -b '{sb} deck tab {words} --notify >/dev/null 2>&1 || true'"

    return [
        "display-menu",
        # Open after the button comes up: the click is released on the tab, outside the menu.
        "-O",
        "-t",
        "=",
        "-x",
        "W",
        "-y",
        "W",
        "-T",
        "#[align=centre]#{window_name}",
        f"#{{?{may_lead},,-}}Make lead",
        "l",
        run("lead"),
        "#{?" + profiled + ",,-}Make lead in profile #{" + PROFILE_OPTION + "}",
        "p",
        run("lead", "--keep"),
        "",
        f"#{{?{lead},-,}}Move left",
        "<",
        run("move", "left"),
        f"#{{?{lead},-,}}Move right",
        ">",
        run("move", "right"),
    ]


def ask_argv(session: str, ask: str) -> list[str]:
    """The exit prompt as argv for `bind-key`, which takes a command rather than a string."""
    return shlex.split(ask)


def install_keys(session: str) -> list[str]:
    """Mirror root into the deck's table, bind the deck's keys over it, and point both sessions at it."""
    table = key_table(session)
    problems: list[str] = []
    listing = tmux("list-keys", "-T", "root")
    if listing.ok:
        problems += _source(mirrored_root(listing.out, table))
    else:
        problems.append(f"could not read tmux's root keys, so the deck has no mouse bindings — {_said(listing)}")
    for argv in deck_bindings(session):
        answer = tmux(*argv)
        if not answer.ok:
            problems.append(f"could not bind {argv[3]} — {_said(answer)}")
    for name in (session, inner(session)):
        problems += _session_options(name, (("key-table", table),))
    return problems


def _source(text: str) -> list[str]:
    """`source-file` a generated config: bindings as tmux prints them are not argv."""
    if not text:
        return []
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".tmux", prefix="sb-deck-", delete=False) as handle:
        handle.write(text)
        path = handle.name
    try:
        answer = tmux("source-file", path)
    finally:
        Path(path).unlink(missing_ok=True)
    return [] if answer.ok else [f"could not copy tmux's root keys into the deck — {_said(answer)}"]


def hints() -> str:
    """The outer bar's right end: the key to the shortcuts, the ▦ that changes layout, the ✕ that ends the deck."""
    style = theme.tmux_styles()
    return (
        f"#[{style['quiet']}]{SHORTCUTS['shortcuts']} shortcuts "
        f"#[range=user|{LAYOUT_RANGE}]#[{style['label']}] ▦ #[nobold norange]"
        f"#[range=user|{EXIT_RANGE}]#[{style['exit']}] ✕ #[norange]#[{style['bar']}]"
    )


def windows_states(listed: list[Pane], sessions: list, parent_of: dict[int, int]) -> dict[str, str]:
    """Window id → the registry word of the session running there, `unregistered` for a quiet agent pane."""
    states: dict[str, str] = {}
    for window_id, label, status, session, pid in deck_windows(listed, sessions, parent_of)[0]:
        held = states.get(window_id)
        if held is None or (status == WAITING) or (status == "busy" and held != WAITING):
            states[window_id] = status
    return states


def transcript_exists(ident: str) -> bool:
    """Whether Claude Code still holds this session: `--resume` on a lost id ends the tab at once."""
    return any((claude_dir() / "projects").glob(f"*/{ident}.jsonl"))


def resume_lookup(session: str, problems: list[str], fresh: bool = False) -> Callable[[Agent], str]:
    """Which saved session an agent resumes, empty for a new one. A save it cannot use goes in `problems`.

    Only this deck session's own save is read, so a tab never resumes another session's conversation.
    """
    saved, more = (decksave.Saved(), []) if fresh else decksave.load(session)
    problems += more
    tabs = {tab.agent: tab for tab in saved.tabs}
    if not tabs:
        return lambda agent: ""
    live = {s.id for s in agents_.fold(agents_.providers())[0]}

    def resumed(agent: Agent) -> str:
        tab = tabs.get(agent.name)
        if tab is None or agent.picks_session:
            return ""
        if tab.id in live:
            problems.append(f"{agent.name}: its saved session is open elsewhere — this tab started new")
            return ""
        if not transcript_exists(tab.id):
            problems.append(f"{agent.name}: its saved session {tab.id} is gone — this tab started new")
            return ""
        return tab.id

    return resumed


def restored(config: Config, problems: list[str]) -> Profile | None:
    """The saved tabs as a profile, so `sb deck` reopens what was open. None with nothing saved."""
    saved, more = decksave.load(config.session)
    problems += more
    if not saved.tabs:
        return None
    for tab in saved.tabs:
        # A "this deck only" tab has no declaration, so its save is what knows where it lives.
        if tab.cwd and tab.agent not in config.agents:
            config.agents[tab.agent] = Agent(tab.agent, tab.cwd, source=decksave.FILE)
    # The record outranks the save: a renamed profile moves its sessions by their record.
    record = decksession.load(config.session)
    owner = record.profile if record is not None else saved.profile
    declared = config.profiles.get(owner)
    return Profile(
        name=owner or "saved",
        primary=saved.primary,
        tabs=[tab.agent for tab in saved.tabs],
        brief=declared.brief if declared else "",
        brief_file=declared.brief_file if declared else "",
        from_save=True,
    )


def live_tabs(listed: list[Pane], sessions: list, parent_of: dict[int, int]) -> tuple[list[decksave.Tab], list[str]]:
    """Each agent tab's session in tab order, and the agents with no session to save."""
    agents = {p.window_id: p.agent or p.window for p in listed if p.role == AGENT}
    held: dict[str, decksave.Tab] = {}
    for window_id, _, _, session, _ in deck_windows(listed, sessions, parent_of)[0]:
        if window_id in agents and session is not None and window_id not in held:
            held[window_id] = decksave.Tab(agents[window_id], session.id, session.cwd)
    return list(held.values()), [name for window_id, name in agents.items() if window_id not in held]


#: Registry words whose turn is over, so a ruling types straight in.
TELL_AT_ONCE = ("idle", "shell")
#: Seconds a ruling waits on a tab reading `busy` before it is typed in anyway.
BUSY_TELL_AFTER = 120.0


def ruling_line(n: int, item: todos_.Item) -> str:
    """What an agent reads in its tab when the operator rules from the HUMAN DECISIONS pane."""
    if item.kind == todos_.ACTION:
        return f'Your action {n}, "{item.text}", is closed: {item.ruling}'
    return f'The operator ruled on your decision {n}, "{item.text}": {item.ruling}'


def may_tell(state: str, closed: str, now: datetime) -> bool:
    """Whether a tab in `state` takes a ruling closed at `closed`. A prompt is never typed into.

    `shell` is a finished turn with a background job. `busy` also reads through a background
    agent with the tab at its prompt, so it takes a ruling once `BUSY_TELL_AFTER` has passed:
    Claude Code queues the line for its next turn.
    """
    if state in TELL_AT_ONCE:
        return True
    if state != "busy":
        return False
    try:
        return (now - datetime.fromisoformat(closed)).total_seconds() >= BUSY_TELL_AFTER
    except ValueError:
        return True


def tell_rulings(
    session: str,
    listed: list[Pane],
    states: dict[str, str],
    labels: dict[str, str],
    now: datetime | None = None,
    stale_after: int = 0,
) -> list[str]:
    """Type one line into each agent's tab `may_tell` allows: an untold ruling, else a recheck of stale todos.

    Never into a scrolled pane. A recheck waits for an idle tab and for every ruling to be told.
    """
    problems: list[str] = []
    moment = now or datetime.now(timezone.utc)
    for pane in listed:
        agent = labels.get(pane.window_id, "")
        state = states.get(pane.window_id, "")
        if pane.role != AGENT or state not in (*TELL_AT_ONCE, "busy"):
            continue
        try:
            found = todos_.next_untold(session, agent)
            stale = todos_.stale(session, agent, moment, stale_after) if found is None and stale_after else []
        except ValueError as exc:
            problems.append(f"{agent}: {exc}")
            continue
        if found is not None and not may_tell(state, found[1].closed, moment):
            continue
        if found is None and not (stale and state in TELL_AT_ONCE):
            continue
        scrolled = tmux("display-message", "-p", "-t", pane.pane_id, "#{pane_in_mode}")
        if not scrolled.ok or scrolled.out.strip() == "1":
            continue
        line = ruling_line(*found) if found else recheck_line(stale, stale_after)
        typed = tmux("send-keys", "-t", pane.pane_id, "-l", line)
        sent = tmux("send-keys", "-t", pane.pane_id, "Enter") if typed.ok else typed
        if not sent.ok:
            problems.append(
                f"could not tell {agent!r} {'a ruling' if found else 'to recheck its todos'} — {_said(sent)}"
            )
        elif found:
            todos_.told(session, agent, found[0])
        else:
            todos_.rechecked(session, agent, stale, moment)
    return problems


def live_terminals(session: str) -> list[decksave.Terminal]:
    """Each terminal tab, with the directory its shell is in now."""
    fields = "\t".join(("#{" + ROLE_OPTION + "}", "#{window_name}", "#{pane_current_path}"))
    answer = tmux("list-panes", "-s", "-t", scope(inner(session)), "-F", fields)
    rows = [line.split("\t") for line in answer.out.splitlines()] if answer.ok else []
    return [decksave.Terminal(row[1], row[2]) for row in rows if len(row) == 3 and row[0] == TERMINAL]


def write_save(session: str, tabs: list[decksave.Tab], terminals: list[decksave.Terminal] | None = None) -> list[str]:
    """Save `tabs` with the deck's primary and profile. A problem if it could not be written."""
    open_now = live_terminals(session) if terminals is None else terminals
    saved = decksave.Saved(tabs, deck_primary(session), deck_profile(session), terminals=open_now)
    try:
        decksave.save(session, saved)
    except OSError as exc:
        return [f"could not save the deck's tabs — {exc}"]
    return []


def autosave(session: str, tabs: list[decksave.Tab]) -> list[str]:
    """Fold the live tabs into the save when they changed it, so a reboot finds them."""
    saved, problems = decksave.load(session)
    kept = decksave.merged(saved.tabs, tabs)
    live = live_terminals(session)
    terminals = [*live, *(t for t in saved.terminals if t.name not in {held.name for held in live})]
    if problems or (kept == saved.tabs and terminals == saved.terminals):
        return []
    return write_save(session, kept, terminals)


def save_now(session: str, adapters: list | None = None) -> tuple[list[decksave.Tab], list[str]]:
    """Save exactly the open tabs, keeping the last session of one that has none now. Tabs, and problems."""
    listed, answer = panes(inner(session))
    if not answer.ok:
        return [], [f"could not list the deck's tabs — {_said(answer)}"]
    sessions, problems, _ = agents_.fold(adapters if adapters is not None else agents_.providers())
    tabs, missing = live_tabs(listed, sessions, parents())
    saved, more = decksave.load(session)
    problems = [*problems, *more]
    tabs += [tab for tab in saved.tabs if tab.agent in missing]
    unsaved = sorted(set(missing) - {tab.agent for tab in tabs})
    if unsaved:
        problems.append(f"no session to save for {', '.join(unsaved)}")
    return tabs, problems + write_save(session, tabs)


def marks_once(
    session: str,
    written: dict[str, str],
    adapters: list | None = None,
    colours: dict[str, str] | None = None,
    wires: Wires | None = None,
    stale_after: int = 0,
) -> Result:
    """Write each tab's state where it changed, and the time it was written. Acts on tmux only.

    It also types: each untold ruling, and a recheck of todos open over `stale_after` seconds."""
    result = Result()
    name = inner(session)
    present = has_session(name)
    if not present:
        result.ok = False
        result.data = {"error": f"no deck tabs {name!r} — `sb deck` starts them"}
        return result
    listed, answer = panes(name)
    if not answer.ok:
        result.degrade(f"could not list the deck's tabs — {_said(answer)}")
    sessions, problems, _ = agents_.fold(adapters if adapters is not None else agents_.providers())
    for problem in problems:
        result.warn(problem)
    parent_of = parents()
    states = windows_states(listed, sessions, parent_of)
    labels = {p.window_id: p.agent or p.window for p in listed}
    rows = []
    for window_id, word in shown_states(session, states, labels).items():
        changed = written.get(window_id) != word
        if changed:
            set_ = tmux("set-option", "-w", "-t", window_id, STATE_OPTION, word)
            if set_.ok:
                written[window_id] = word
            else:
                result.degrade(f"could not mark {labels.get(window_id, window_id)!r} — {_said(set_)}")
        rows.append({"window": labels.get(window_id, window_id), "state": word, "written": changed})
    for problem in write_colours(session, listed, colours if colours is not None else {}):
        result.degrade(problem)
    for problem in scroll_once(session):
        result.degrade(problem)
    for problem in tell_rulings(session, listed, states, labels, stale_after=stale_after):
        result.degrade(problem)
    if wires is not None:
        wires.update(listed, sessions, parent_of)
    if answer.ok:
        for problem in autosave(session, live_tabs(listed, sessions, parent_of)[0]):
            result.degrade(problem)
    count = str(len({p.window_id for p in listed if p.role == AGENT}))
    for problem in _session_options(session, ((MARKED_OPTION, clock(time.time())), (AGENT_COUNT_OPTION, count))):
        result.degrade(problem)
    result.data = rows
    return result


def shown_states(session: str, states: dict[str, str], labels: dict[str, str]) -> dict[str, str]:
    """Each tab's word for the tab row: settles its hook rows, and marks an idle tab that asked."""
    now = datetime.now(timezone.utc)
    shown = dict(states)
    for window_id, word in states.items():
        agent = labels.get(window_id, "")
        try:
            deckasks.settle(session, agent, word, WAITING, now)
            asks = todos_.load(session, agent, todos_.ASKS)
        except ValueError:
            continue
        if word == "idle" and asks and any(item.kind == todos_.PROSE for item in asks.items):
            shown[window_id] = ASKED_STATE
    return shown


#: How often the deck reads action tests, and how often it reads held state, in seconds.
SWEEP_EVERY = 60.0
HELD_EVERY = 300.0


def sweep_argv() -> list[str]:
    return sb_argv("deck", "decide", "sweep")


def start_sweep(running: subprocess.Popen | None) -> subprocess.Popen | None:
    """Start a sweep off the marks loop, as `gh` must not hold the tab row. One at a time."""
    if running is not None and running.poll() is None:
        return running
    try:
        return subprocess.Popen(
            sweep_argv(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env(),
            start_new_session=True,
        )
    except OSError:
        return None


def marks_argv() -> list[str]:
    return sb_argv("deck", "marks", "--every", str(MARKS_EVERY))


def start_marks(session: str) -> list[str]:
    """Start the one marks loop for this deck unless it is running. A tmux background job, so it ends with the server."""
    if _marks_owner(session) is not None:
        return []
    # Run by the server with no client, so the deck goes in by hand rather than from a session.
    command = shlex.join(["env", f"{DECK_ENV}={session}", *marks_argv()]) + " >/dev/null 2>&1 || true"
    answer = tmux("run-shell", "-b", command)
    return [] if answer.ok else [f"could not start the tab marks — {_said(answer)}"]


def _marks_owner(session: str, proc: Path = Path("/proc")) -> int | None:
    """The pid of a live marks loop recorded on the tabs session, or none."""
    answer = tmux("show-options", "-v", "-t", scope(inner(session)), MARKS_PID_OPTION)
    pid = answer.out.strip() if answer.ok else ""
    if not pid.isdigit():
        return None
    try:
        command = (proc / pid / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    return int(pid) if b"deck" in command and b"marks" in command else None


#: Injectable for the suite, which must never sleep.
SLEEP: Callable[[float], None] = time.sleep


def _ids(answer: Answer) -> tuple[str, str]:
    parts = answer.out.split()
    if not answer.ok or len(parts) != 2:
        raise DeckError(f"tmux did not open the window — {_said(answer)}")
    return parts[0], parts[1]


def inner(session: str) -> str:
    """The session holding the project agents, one window each."""
    return f"{session}{INNER_SUFFIX}"


def new_session(config: Config, profile: str) -> str:
    """A new deck session for `profile`, empty for ad hoc, with its record written. Its tmux name."""
    name, label = decksession.new_name(
        config.base, profile, lambda each: bool(has_session(each)) or bool(has_session(inner(each)))
    )
    decksession.create(name, profile, label)
    return name


def deck_env(session: str) -> list[str]:
    """`-e SB_DECK=<session>` for a `new-session` or `new-window`, which the pane then inherits."""
    return ["-e", f"{DECK_ENV}={session.removesuffix(INNER_SUFFIX)}"]


def mark_session(name: str) -> list[str]:
    """Record the deck on session `name`, so every later window, popup and job there inherits it."""
    answer = tmux("set-environment", "-t", f"={name}", DECK_ENV, name.removesuffix(INNER_SUFFIX))
    return [] if answer.ok else [f"could not mark {name!r} with its deck — {_said(answer)}"]


def start(
    session: str, agent: Agent, *, new_session: bool = False, brief: str = "", resume: str = ""
) -> tuple[str, list[str]]:
    """A window running `claude` in the agent's directory, briefed. Its window id, and problems."""
    directory = agent.directory
    if not Path(directory).is_dir():
        raise DeckError(f"{agent.name}: cwd {directory} is not a directory ({agent.source})")
    trusting = trust_folder(load()[0].trust, directory)
    if shutil.which("claude", path=child_env().get("PATH")) is None:
        raise DeckError("claude is not on PATH")
    where = ["new-session", "-d", "-s", session] if new_session else ["new-window", "-d", "-t", f"={session}:"]
    where += deck_env(session)
    config, _ = load()
    if config.themes:
        # Written before the launch, so the console finds its theme at start; the slot is the next tab's.
        listed, _ = panes(session) if not new_session else ([], None)
        slot = len(agent_slots(listed))
        write_theme(agent.name, theme.agent_colour(agent.name, slot), theme_base(config))
    argv = agent.launch(brief, themed=config.themes, resume=resume)
    answer = tmux(*where, "-P", "-F", "#{window_id} #{pane_id}", "-n", agent.name, "-c", directory, "--", *argv)
    window_id, pane_id = _ids(answer)
    tmux("set-option", "-w", "-t", window_id, AGENT_OPTION, agent.name)
    tmux("set-option", "-p", "-t", pane_id, ROLE_OPTION, AGENT)
    try:
        decksession.join(session.removesuffix(INNER_SUFFIX), agent.name)
    except OSError:
        pass
    return window_id, trusting + dress(window_id, tab=True)


# ============================================================================
# Console themes: each tab's Claude Code accented in its agent's hue
# ============================================================================
#
# On unless `themes = false` in deck.toml (Jeston's ruling, 2026-11-05). One of two places
# sky.boss writes into Claude Code's configuration: `sb-<agent>.json` files in its
# themes directory, and only those. The other is a folder's trust, in `skyboss/decktrust.py`. A tab selects its theme for its own session with
# `--settings`, so Claude Code outside the deck keeps the operator's theme.

#: Claude Code's built-in presets, the only values a custom theme's `base` may take.
THEME_BASES = ("dark", "light", "dark-daltonized", "light-daltonized", "dark-ansi", "light-ansi")
#: The theme tokens that carry the accent: the spinner and assistant label, and the input box border.
THEME_TOKENS = ("claude", "promptBorder")
#: The ground under a sent message. Dark bases only: this ground under a light base's dark text is unreadable.
MESSAGE_GROUND_TOKEN = "userMessageBackground"


def claude_dir() -> Path:
    """Claude Code's configuration directory: `CLAUDE_CONFIG_DIR`, else `~/.claude`. Read at call time."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def theme_slug(agent: str) -> str:
    return f"sb-{agent}"


def theme_base(config: Config) -> str:
    """The declared `theme_base`, else the operator's own theme if it is a preset, else `dark`."""
    if config.theme_base:
        return config.theme_base
    try:
        chosen = json.loads((claude_dir() / "settings.json").read_text()).get("theme")
    except (OSError, ValueError, AttributeError):
        chosen = None
    return chosen if chosen in THEME_BASES else "dark"


def theme_body(agent: str, colour: str, base: str) -> dict:
    overrides = {token: colour for token in THEME_TOKENS}
    if not base.startswith("light"):
        overrides[MESSAGE_GROUND_TOKEN] = theme.HEAD_GROUND
    return {"name": f"sky.boss · {agent}", "base": base, "overrides": overrides}


def write_theme(agent: str, colour: str, base: str) -> list[str]:
    """Write `sb-<agent>.json` if its content would change, through a rename. Problems, never raises."""
    import tempfile

    folder = claude_dir() / "themes"
    path = folder / f"{theme_slug(agent)}.json"
    text = json.dumps(theme_body(agent, colour, base), indent=2) + "\n"
    try:
        if path.is_file() and path.read_text() == text:
            return []
        folder.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=folder, prefix=f".{path.stem}.", suffix=".json")
        with os.fdopen(handle, "w") as out:
            out.write(text)
        os.replace(temp, path)
    except OSError as exc:
        return [f"could not write {agent}'s console theme — {exc}"]
    return []


# ============================================================================
# The brief: what an agent the deck starts is told about the deck
# ============================================================================

# Session option on the tabs session: the agent the operator coordinates from.
PRIMARY_OPTION = "@sb-primary"
#: What follows the primary's name in AGENT LIST and in `sb agents --scope deck`; its column is never cut.
PRIMARY_MARK = " *"


def marked_width(name: str, primary: bool | None) -> int:
    """A name's width as drawn: with the primary's mark when it is the primary."""
    return len(name) + (len(PRIMARY_MARK) if primary else 0)


# The profile the deck was last opened with, so a later tab gets its brief.
PROFILE_OPTION = "@sb-profile"


def roster(config: Config, projects: list, planned: list[Agent], primary: str) -> list[tuple[str, str, str]]:
    """(name, directory, role) for each agent in the deck at a launch, primary first, then tab order.

    Read from tmux and the declarations only; never from a transcript.
    """
    names = [primary] if primary else []
    if has_session(inner(config.session)):
        listed, _ = panes(inner(config.session))
        tabs = {p.window_id: p.agent for p in listed if p.role == AGENT and p.agent}
        names += [tabs[w] for w in _window_order([p for p in listed if p.window_id in tabs])]
    names += [agent.name for agent in planned]
    rows: list[tuple[str, str, str]] = []
    for name in dict.fromkeys(names):
        agent = next((a for a in planned if a.name == name), None) or resolve(name, config, projects)[0]
        rows.append((name, agent.directory if agent else "", agent.role if agent else ""))
    return rows


#: Fixed lines of the brief sky.boss writes. The roster (one line per agent) and a
#: profile's own `brief` are not counted: both grow with what the operator declared.
BRIEF_LIMIT = 12


def brief(name: str, session: str, rows: list[tuple[str, str, str]], primary: str, extra: str = "") -> str:
    """The system prompt appended at launch. Plain, short, and true at the moment it is built.

    What an agent does comes from its `role` in the roster, primary included; a
    profile's `brief` is the operator's own words and follows unedited.
    """

    def entry(who: str, where: str, role: str) -> str:
        parts = [f"{who}{' (primary)' if who == primary else ''}", where, role]
        return "- " + " — ".join(part for part in parts if part)

    lines = [
        f'You are "{name}", started by the operator as an agent in a sky.boss deck (tmux session "{session}").',
        "The deck's other agents are peer Claude Code sessions; message one by its name with SendMessage.",
        "List them with `sb agents --scope deck` (the deck's own view: name, status, repo), or with",
        "ListAgents (every session on this machine, the deck's and others). If ListAgents has no live session by a peer's name,",
        "send to its `to` from `sb --json agents --scope deck` (a `uds:` socket); a bare name may reach an offline namesake.",
        "Agents in the deck at your launch, primary first:",
        *[entry(*row) for row in rows],
        "Tabs open and close, so check the live list before assuming a peer is there; `sb deck brief` reprints this with the deck as it stands now.",
        "The operator sees every message between agents in the deck's AGENT COMMUNICATIONS pane, and answers",
        "an agent's prompts by clicking its tab.",
        'Keep todos with `sb deck todo add "<text>"` / `done <n>` (AGENT TODOs pane). Anything you wait on the operator for goes',
        'through `sb deck decide` (HUMAN DECISIONS pane), never a question in prose: a ruling is `add "<question>" --option "<choice>"`, a command only they may run is `add "<what>" --run "<command>" --until <test>` (a merge: `add "Merge <repo> PR #<n>" --run "gh pr merge <n> --repo <owner/repo> --merge --match-head-commit <sha>" --until pr:<n>@<sha>`), something only they can do with no command is `add "<what>" --action`, and news is `note "<text>"`.',
        "A ruling is typed into your tab. An ask in a report or a message is not enough: each one is also a row, added by the tab that acts on it, and a command they must run is never left only in prose.",
    ]
    text = "\n".join(lines)
    return f"{text}\n\n{extra.strip()}" if extra.strip() else text


def deck_profile(session: str) -> str:
    """The name of the declared profile this deck was opened from, empty if none."""
    answer = tmux("show-options", "-v", "-t", scope(inner(session)), PROFILE_OPTION)
    return answer.out.strip() if answer.ok else ""


def deck_profile_brief(config: Config) -> str:
    profile = config.profiles.get(deck_profile(config.session))
    return profile.told() if profile else ""


def deck_primary(session: str) -> str:
    answer = tmux("show-options", "-v", "-t", scope(inner(session)), PRIMARY_OPTION)
    return answer.out.strip() if answer.ok else ""


def sb_argv(*words: str) -> list[str]:
    """This sky.boss, by absolute path: a pane must not find another `sb` on PATH."""
    return [str(PROJECT_ROOT / "sb"), *words]


def queue_argv() -> list[str]:
    return sb_argv("deck", "queue", "--refresh", str(TOOLS_REFRESH), "--screen")


def todos_argv() -> list[str]:
    return sb_argv("deck", "todo", "list", "--all", "--refresh", str(TOOLS_REFRESH), "--screen")


def decisions_argv() -> list[str]:
    return sb_argv("deck", "decide", "list", "--all", "--refresh", str(TOOLS_REFRESH), "--screen")


def messages_argv() -> list[str]:
    return sb_argv("deck", "messages", "--refresh", str(TOOLS_REFRESH), "--screen")


def watchers_argv() -> list[str]:
    return sb_argv("deck", "watchers", "list", "--refresh", str(TOOLS_REFRESH), "--screen")


def tabs_argv(session: str, socket: str) -> list[str]:
    """A tmux client on the inner session, nested in a pane of the outer one.

    `TMUX` is unset for the child because tmux refuses to nest otherwise, and the
    socket is named because, with `TMUX` unset, a client finds only the default one.
    """
    server = ["-S", socket] if socket else []
    return ["env", "-u", "TMUX", "tmux", *server, "attach-session", "-t", f"={inner(session)}"]


def socket_path(session: str) -> str:
    answer = tmux("display-message", "-p", "-t", f"={session}", "#{socket_path}")
    return answer.out.strip() if answer.ok else ""


def scope(session: str) -> str:
    """A session as an option target. `set-option -t` reads a pane target, which refuses a bare `=name`."""
    return f"={session}:"


def _session_options(session: str, options: tuple[tuple[str, str], ...]) -> list[str]:
    """Session options, set on the deck's own session only — never `-g`."""
    problems = []
    for option, value in options:
        answer = tmux("set-option", "-t", scope(session), option, value)
        if not answer.ok:
            problems.append(f"could not set {option} on {session!r} — {_said(answer)}")
    return problems


def ensure_inner(
    session: str, first: Agent | None = None, first_brief: str = "", first_resume: str = ""
) -> tuple[bool, list[str]]:
    """Create the inner session if it is absent, with a tab row on top and the mouse on.

    Its first window is `first`'s `claude` when there is one, so a profile's
    primary is the first tab; otherwise a shell, because a session cannot be empty.
    """
    name = inner(session)
    present = has_session(name)
    if present is None:
        raise DeckError("tmux could not be run — is it installed?")
    if present:
        return False, []
    problems: list[str] = []
    if first is not None:
        try:
            _, problems = start(name, first, new_session=True, brief=first_brief, resume=first_resume)
            return True, problems + mark_session(name) + _inner_options(name)
        except DeckError as exc:
            problems.append(str(exc))
    answer = tmux(
        "new-session",
        "-d",
        "-s",
        name,
        *deck_env(name),
        "-P",
        "-F",
        "#{window_id} #{pane_id}",
        "-n",
        SHELL,
        "-c",
        str(Path.home()),
    )
    window_id, pane_id = _ids(answer)
    tmux("set-option", "-p", "-t", pane_id, ROLE_OPTION, SHELL)
    return True, problems + mark_session(name) + dress(window_id, tab=True) + _inner_options(name)


#: The smallest window the deck lays its panes out in before a client attaches; tmux scales it then.
LAYOUT_FLOOR = (160, 48)


def detached_size() -> list[str]:
    """`-x`/`-y` for the controller's session: this terminal's size, floored so five tool panes fit.

    A detached session is 80x24 otherwise, where a fifth pane in one column is refused for want of room.
    """
    size = shutil.get_terminal_size()
    return ["-x", str(max(size.columns, LAYOUT_FLOOR[0])), "-y", str(max(size.lines, LAYOUT_FLOOR[1]))]


def _inner_options(name: str) -> list[str]:
    return _session_options(name, (("mouse", "on"), ("status-position", "top"), *bar_options(True)))


def ensure(
    config: Config, projects: list, profile: Profile | None = None, fresh: bool = False
) -> tuple[bool, list[str]]:
    """Create the deck if it is absent, put back a controller pane that has gone, and open the profile's tabs.

    Window 0 is the controller: the tab pane (a client on the inner session)
    beside the queue and the messages. Whether the outer session was created, and problems.
    """
    present = has_session(config.session)
    if present is None:
        raise DeckError("tmux could not be run — is it installed?")
    names, problems = profile.order() if profile else ([], [])
    agents: list[Agent] = []
    for name in names:
        agent, why = resolve(name, config, projects)
        if agent is None:
            label = "pin" if profile and profile.name == "pin" else f"profile {profile.name!r}" if profile else ""
            problems.append(f"{label} {name!r}: {why} — no tab".strip())
            continue
        agents.append(agent)

    primary = profile.primary if profile and profile.primary else deck_primary(config.session)
    rows = roster(config, projects, agents, primary)

    def told(agent: Agent) -> str:
        return brief(agent.name, config.session, rows, primary, profile.told() if profile else "")

    resumed = resume_lookup(config.session, problems, fresh)
    first = agents[0] if agents else None
    created_inner = not has_session(inner(config.session))
    first_resume = resumed(first) if first and created_inner else ""
    _, more = ensure_inner(config.session, first, told(first) if first else "", first_resume)
    problems += more
    if profile and profile.primary:
        problems += _session_options(inner(config.session), ((PRIMARY_OPTION, profile.primary),))
    if profile and profile.name in config.profiles:
        # Read back by `open`, so a tab opened later gets this profile's brief too.
        problems += _session_options(inner(config.session), ((PROFILE_OPTION, profile.name),))
    created = not present
    if present:
        _, more = arrange(config.session, layout_of(config.session), force=False)
        problems += more
    else:
        socket = socket_path(inner(config.session))
        answer = tmux(
            "new-session",
            "-d",
            "-s",
            config.session,
            *deck_env(config.session),
            *detached_size(),
            "-P",
            "-F",
            "#{window_id} #{pane_id}",
            "-n",
            "deck",
            "--",
            *tabs_argv(config.session, socket),
        )
        window_id, pane_id = _ids(answer)
        problems += mark_session(config.session)
        tmux("set-option", "-p", "-t", pane_id, ROLE_OPTION, TABS)
        problems += dress(window_id)
        problems += _session_options(config.session, (("mouse", "on"), *bar_options(False)))
        _, more = arrange(config.session, COLUMNS, force=True, socket=socket)
        problems += more
    problems += open_tabs(config.session, agents, told, resumed)
    problems += dress_sessions(config.session)
    return created, problems


#: The tool panes whose ground the deck paints, so a name may be drawn at full strength.
PAINTED_ROLES = frozenset(TOOL_ROLES)


def paint(pane_id: str) -> list[str]:
    """The theme's ground on one deck pane, focused or not. A pane option, so nothing else changes."""
    ground = theme.tmux_styles()["pane"]
    problems = []
    for option in ("window-style", "window-active-style"):
        answer = tmux("set-option", "-p", "-t", pane_id, option, ground)
        if not answer.ok:
            problems.append(f"could not paint a deck pane — {_said(answer)}")
    return problems


def dress_sessions(session: str) -> list[str]:
    """The bars and the key table, on both deck sessions. Re-applied on every `sb deck`, so an
    older deck picks them up; `mouse` is set only when a session is made, as it is the operator's."""
    problems = _session_options(session, bar_options(False, deck_profile(session)))
    problems += _session_options(inner(session), bar_options(True))
    outer, _ = panes(session)
    for pane in outer:
        if pane.role in PAINTED_ROLES:
            problems += paint(pane.pane_id)
    problems += _session_options(session, ((AGENT_COUNT_OPTION, str(agent_count(session))),))
    listed, _ = panes(inner(session))
    problems += write_colours(session, listed, {})
    return problems + install_keys(session) + install_hooks(session) + scroll_once(session)


#: What changes the tab row's fit: its client's width, which tab is current, and how many there are.
SCROLL_HOOKS = ("client-resized", "session-window-changed", "window-linked", "window-unlinked")


def scroll_hooks(session: str) -> list[list[str]]:
    """The `set-hook` argv that re-measure the tab row when its fit can change. Pure, for the suite."""
    return [["set-hook", "-t", scope(inner(session)), hook, job("deck", "scroll")] for hook in SCROLL_HOOKS]


def install_hooks(session: str) -> list[str]:
    problems = []
    for argv in scroll_hooks(session):
        answer = tmux(*argv)
        if not answer.ok:
            problems.append(f"could not hook {argv[3]} — {_said(answer)}")
    return problems


def agent_count(session: str) -> int:
    listed, _ = panes(inner(session))
    return len({p.window_id for p in listed if p.role == AGENT})


def open_tabs(
    session: str,
    agents: list[Agent],
    told: Callable[[Agent], str] = lambda agent: "",
    resumed: Callable[[Agent], str] = lambda agent: "",
) -> list[str]:
    """A tab for each agent that has none, briefed, then the profile's tabs moved to the front in its order.

    Moving is `swap-window`, which moves a window and restarts nothing.
    """
    problems: list[str] = []
    name = inner(session)
    listed, _ = panes(name)
    for agent in agents:
        if find_window(agent.name, listed) is None:
            try:
                _, more = start(name, agent, brief=told(agent), resume=resumed(agent))
                problems += more
            except DeckError as exc:
                problems.append(str(exc))
    if not agents:
        return problems
    listed, _ = panes(name)
    for position, agent in enumerate(agents):
        windows = _window_order(listed)
        wanted = find_window(agent.name, listed)
        if wanted is None or position >= len(windows) or windows[position] == wanted:
            continue
        answer = tmux("swap-window", "-d", "-s", wanted, "-t", windows[position])
        if not answer.ok:
            problems.append(f"could not put {agent.name!r} in profile order — {_said(answer)}")
            break
        listed, _ = panes(name)
    return problems


def terminal_name(listed: list[Pane]) -> str:
    """`term`, or `term-2` and on: the first a tab does not hold."""
    taken = {pane.window for pane in listed}
    return next(name for name in ("term", *(f"term-{n}" for n in range(2, 10**4))) if name not in taken)


def open_terminal(session: str, directory: str, name: str = "") -> tuple[str, list[str]]:
    """A tab running the operator's shell in `directory`, kept last. Its window id, and problems."""
    if not Path(directory).is_dir():
        raise DeckError(f"terminal: {directory} is not a directory")
    tabs = inner(session)
    listed, _ = panes(tabs)
    label = name if name and find_window(name, listed) is None else terminal_name(listed)
    where = ["new-window", "-d", "-t", f"={tabs}:", *deck_env(tabs), "-P", "-F", "#{window_id} #{pane_id}"]
    window_id, pane_id = _ids(tmux(*where, "-n", label, "-c", directory))
    tmux("set-option", "-p", "-t", pane_id, ROLE_OPTION, TERMINAL)
    return window_id, dress(window_id, tab=True) + terminals_last(session)


def open_terminals(session: str, wanted: list[decksave.Terminal]) -> list[str]:
    """A terminal tab for each of `wanted`. A directory that has gone is named, not skipped quietly."""
    problems: list[str] = []
    for terminal in wanted:
        directory = os.path.expandvars(os.path.expanduser(terminal.cwd)) or str(Path.home())
        try:
            problems += open_terminal(session, directory, terminal.name)[1]
        except DeckError as exc:
            problems.append(str(exc))
    return problems


def terminals_last(session: str) -> list[str]:
    """Move the terminal tabs after the agents with `swap-window`, which restarts nothing."""
    name = inner(session)
    listed, _ = panes(name)
    shells = {pane.window_id for pane in listed if pane.role == TERMINAL}
    order = _window_order(listed)
    wanted = [w for w in order if w not in shells] + [w for w in order if w in shells]
    for position, window_id in enumerate(wanted):
        if order[position] == window_id:
            continue
        answer = tmux("swap-window", "-d", "-s", window_id, "-t", order[position])
        if not answer.ok:
            return [f"could not keep the terminal tabs last — {_said(answer)}"]
        at = order.index(window_id)
        order[position], order[at] = order[at], order[position]
    return []


def _window_order(listed: list[Pane]) -> list[str]:
    seen: dict[str, int] = {}
    for pane in listed:
        seen.setdefault(pane.window_id, pane.window_index)
    return sorted(seen, key=seen.__getitem__)


def layout_of(session: str) -> str:
    answer = tmux("show-options", "-v", "-t", scope(session), LAYOUT_OPTION)
    shape = answer.out.strip() if answer.ok else ""
    return shape if shape in LAYOUTS else COLUMNS


def controller(listed: list[Pane]) -> str | None:
    """The window holding the deck's tool panes, else the lowest-numbered window."""
    for pane in listed:
        if pane.role in (TABS, *TOOL_ROLES):
            return pane.window_id
    ordered = sorted(listed, key=lambda p: p.window_index)
    return ordered[0].window_id if ordered else None


def plan(
    shape: str,
    tabs: str | None,
    tools: list[str],
    folded: frozenset[str] = frozenset(),
    groups: list[list[str]] | None = None,
) -> list[list[str]]:
    """The tmux calls that put the deck's panes in `shape`. Pure, and only ever moves or resizes.

    columns: tabs | the tools stacked.  stack: tabs over the tools side by side.
    grid: tabs | `groups`, each a column of pane ids; with none, four tools or more go in two
    columns, read across, and fewer is columns. One group is columns too.
    `tools` are pane ids in the column's order; a pane in `folded` is drawn as one
    line (columns, grid) or a narrow strip (stack), and the others share the rest.
    """
    calls: list[list[str]] = []

    def join(source: str, target: str, *flags: str) -> None:
        calls.append(["join-pane", "-d", *flags, "-s", source, "-t", target])

    def resize(pane: str, axis: str, size: str) -> None:
        calls.append(["resize-pane", "-t", pane, axis, size])

    if not tools:
        return calls
    laid = groups or ([tools[0::2], tools[1::2]] if len(tools) >= 4 else [])
    if shape == GRID and len(laid) > 1:
        heads = [column[0] for column in laid]
        if tabs:
            join(heads[0], tabs, "-h", "-f")
        for before, after in zip(heads, heads[1:]):
            join(after, before, "-h")
        for column in laid:
            for before, after in zip(column, column[1:]):
                join(after, before, "-v")
        if tabs:
            resize(tabs, "-x", GRID_TABS)
        for head in heads[:-1]:
            resize(head, "-x", f"{GRID_SHARE // len(laid)}%")
        for column in laid:
            open_ = [pane for pane in column if pane not in folded]
            for pane in open_[:-1]:
                resize(pane, "-y", f"{100 // len(open_)}%")
            for pane in column:
                if pane in folded:
                    resize(pane, "-y", FOLDED_HEIGHT)
        return calls
    if shape == GRID:
        shape = COLUMNS
    across, along = ("-h", "-v") if shape == COLUMNS else ("-v", "-h")
    if tabs:
        # Full-window (-f): the tools' column must not inherit the tab pane's share of a stack,
        # or a later join lands in a one-row pane and tmux refuses it.
        join(tools[0], tabs, across, "-f")
    for before, after in zip(tools, tools[1:]):
        join(after, before, along)
    if tabs:
        resize(tools[0], "-x" if shape == COLUMNS else "-y", TOOLS_WIDTH if shape == COLUMNS else TOOLS_HEIGHT)
    axis = "-y" if shape == COLUMNS else "-x"
    open_ = [pane for pane in tools if pane not in folded]
    share = f"{100 // len(open_)}%" if open_ else HALF
    for pane in open_[:-1]:
        resize(pane, axis, share)
    # Folded last, so the room they give up goes to their open neighbours.
    for pane in tools:
        if pane in folded:
            resize(pane, axis, FOLDED_HEIGHT if shape == COLUMNS else FOLDED_WIDTH)
    return calls


def grid_of(session: str, config: Config, chosen: column_.Column) -> list[list[str]]:
    """The grid's columns: the operator's moves, else the deck's profile's `columns`, else two and two."""
    profile = config.profiles.get(deck_profile(session))
    return chosen.groups(profile.columns if profile else None)


def send_pane(session: str, role: str, to: str) -> list[str]:
    """Send `role` to `to`'s column and lay the deck out again. Problems."""
    config, _ = load()
    chosen, problems = column_.load(session, config.panes)
    chosen.columns = column_.send(grid_of(session, config, chosen), role, to)
    column_.save(session, chosen)
    tmux("set-option", "-u", "-t", scope(session), MOVING_OPTION)
    return problems + arrange(session, layout_of(session), force=True)[1]


def arrange(session: str, shape: str, *, force: bool, socket: str | None = None) -> tuple[list[str], list[str]]:
    """Put back any missing tool pane, then lay the controller out — by moving panes only.

    Nothing here restarts a pane, so every `claude` keeps its process. An agent
    pane in the controller (a round 2 deck's pinned agent) moves into the tabs
    with `break-pane`. With `force` off, the shape is redrawn only when a pane
    had to move or be put back, so the operator's own resizing survives a bare
    `sb deck`. The column's choice (`skyboss/column.py`) says which tool panes
    show, in what order, and which are folded. A hidden pane closes itself on
    reading the hidden set, and this waits a bounded time for it before laying
    out. The roles created, and problems.
    """
    config, _ = load()
    chosen, problems = column_.load(session, config.panes)
    listed, answer = panes(session)
    if not answer.ok:
        return [], [f"could not list the deck's panes — {_said(answer)}"]
    window_id = controller(listed)
    if window_id is None:
        return [], [f"deck {session!r} has no window to arrange"]
    here = [p for p in listed if p.window_id == window_id]
    problems += _move_agents_to_tabs(session, [p for p in here if p.role == AGENT])
    roles: dict[str, str] = {}
    for pane in here:
        if pane.role != AGENT:
            roles.setdefault(pane.role, pane.pane_id)

    hidden = [role for role in TOOL_ROLES if role in chosen.hidden]
    folded = [role for role in chosen.shown if chosen.folded(role)]
    problems += _session_options(session, ((HIDDEN_OPTION, ",".join(hidden)), (FOLDED_OPTION, ",".join(folded))))
    closed = [role for role in hidden if role in roles]
    if closed:
        roles, problems = _await_closed(session, window_id, roles, closed, problems)

    created: list[str] = []
    makers = {
        TABS: lambda: tabs_argv(session, socket if socket is not None else socket_path(inner(session))),
        QUEUE: queue_argv,
        MESSAGES: messages_argv,
        TODOS: todos_argv,
        DECISIONS: decisions_argv,
        WATCHERS: watchers_argv,
    }
    for role in (TABS, *chosen.shown):
        argv = makers[role]
        if role in roles:
            continue
        # One row, as the layout sizes it next: halving the tabs pane fits only four in a detached 80x24.
        made = tmux("split-window", "-d", "-l", "1", "-t", window_id, "-P", "-F", "#{pane_id}", "--", *argv())
        pane_id = made.out.strip()
        if not made.ok or not pane_id:
            problems.append(f"could not open the {role} pane — {_said(made)}")
            continue
        tmux("set-option", "-p", "-t", pane_id, ROLE_OPTION, role)
        if role in PAINTED_ROLES:
            problems += paint(pane_id)
        roles[role] = pane_id
        created.append(role)

    moved = any(p.role == AGENT for p in here)
    if not (force or created or closed or moved):
        return created, problems
    tools = [roles[role] for role in chosen.shown if role in roles]
    groups = [[roles[role] for role in column if role in roles] for column in grid_of(session, config, chosen)]
    plain = frozenset(roles[role] for role in folded if role in roles)
    for call in plan(shape, roles.get(TABS), tools, plain, [column for column in groups if column]):
        answer = tmux(*call)
        if not answer.ok:
            problems.append(f"could not arrange the deck ({call[0]}) — {_said(answer)}")
            break
    problems += _session_options(session, ((LAYOUT_OPTION, shape),))
    return created, problems


def _await_closed(
    session: str, window_id: str, roles: dict[str, str], closing: list[str], problems: list[str]
) -> tuple[dict[str, str], list[str]]:
    """Wait, bounded, for each hidden pane to end itself; the roles still standing, and problems."""
    waited = 0.0
    while True:
        listed, answer = panes(session)
        live = {p.pane_id for p in listed if p.window_id == window_id} if answer.ok else set(roles.values())
        left = [role for role in closing if roles.get(role) in live]
        if not left or waited >= HIDE_WAIT:
            break
        _sleep(HIDE_POLL)
        waited += HIDE_POLL
    for role in closing:
        if role in left:
            problems.append(
                f"the hidden {role} pane has not closed itself after {HIDE_WAIT:.0f}s — it is left in place"
            )
        else:
            roles.pop(role, None)
    return roles, problems


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _move_agents_to_tabs(session: str, agents: list[Pane]) -> list[str]:
    """Each agent pane in the controller becomes a tab, process and all."""
    problems: list[str] = []
    for pane in agents:
        name = pane.agent or pane.window
        answer = tmux(
            "break-pane", "-d", "-s", pane.pane_id, "-t", scope(inner(session)), "-n", name, "-P", "-F", "#{window_id}"
        )
        window_id = answer.out.strip()
        if not answer.ok or not window_id:
            problems.append(f"could not move {name!r} into the tabs — {_said(answer)}")
            continue
        tmux("set-option", "-w", "-t", window_id, AGENT_OPTION, name)
        tmux("set-option", "-w", "-u", "-t", pane.window_id, AGENT_OPTION)
        problems += dress(window_id, tab=True)
    return problems


def all_panes(session: str) -> list[Pane]:
    """The controller's panes, then the inner session's: every window the deck may hold an agent in."""
    listed, _ = panes(session)
    if has_session(inner(session)):
        more, _ = panes(inner(session))
        listed = listed + more
    return listed


def locate(name: str, session: str) -> str | None:
    """`name`'s tab in the inner session, or none."""
    if not has_session(inner(session)):
        return None
    tabs, _ = panes(inner(session))
    return find_window(name, tabs)


def focus(session: str, window_id: str) -> None:
    """Bring a tab forward, with the controller in front of the outer session."""
    select(window_id)
    listed, _ = panes(session)
    home = controller(listed)
    if home is not None:
        select(home)


def select(window_id: str) -> None:
    answer = tmux("select-window", "-t", window_id)
    if not answer.ok:
        raise DeckError(f"could not select the window — {_said(answer)}")


def inside_tmux() -> bool:
    return bool(os.environ.get("TMUX"))


def has_terminal() -> bool:
    """A closed stdin (`None`) is no terminal, not a crash."""
    stdin = sys.stdin
    return bool(stdin is not None and stdin.isatty())


def current_session() -> str:
    """The session of the pane this runs in, or empty when tmux will not say."""
    target = ["-t", os.environ["TMUX_PANE"]] if os.environ.get("TMUX_PANE") else []
    answer = tmux("display-message", "-p", *target, "#{session_name}")
    return answer.out.strip() if answer.ok else ""


def switch(session: str) -> bool:
    """Move this tmux client to the deck. False when not inside tmux.

    From inside the deck it moves nothing: switching the nested client in the
    tab pane to the outer session would draw the deck inside itself.
    """
    if not inside_tmux():
        return False
    if current_session() in (session, inner(session)):
        return True
    answer = tmux("switch-client", "-t", f"={session}")
    if not answer.ok:
        raise DeckError(f"could not switch to the deck — {_said(answer)}")
    return True


def _as_json() -> bool:
    return bool((click.get_current_context().find_root().obj or {}).get("as_json"))


# ============================================================================
# Commands
# ============================================================================


@click.group(name="deck", invoke_without_command=True)
@click.option(
    "--profile", "profile_name", metavar="NAME", help="Start a new session of [profile.NAME]: its primary first."
)
@click.option(
    "--session", "session_name", metavar="NAME", help="Attach this deck session, or resume it if it is stopped."
)
@click.option("--fresh", is_flag=True, help="Resuming a session: every tab starts new; its todos and decisions stay.")
@click.pass_context
def deck(ctx: click.Context, profile_name: str | None, session_name: str | None, fresh: bool) -> None:
    """Start or resume a deck session, open its tabs, then attach.

        sb deck
        sb deck --profile core
        sb deck --session sb-core-2
        sb deck open jam-sense
        sb deck layout stack

    **This acts.** Window 0 is the controller: a tab row of live `claude`s (an
    inner session, `<session>-agents`) beside the queue, the messages and the todos. Each
    tab shows its session's state. Declared in `$SB_HOME/deck.toml`: `[agent.NAME]` takes `cwd`,
    `args` and a one-line `role`; `[profile.NAME]` is a set of agents, its `primary` and `tabs`,
    with a `brief` (or a `brief_file`) appended to every agent it launches. A session is one deck,
    running or not: `--profile` always starts a new one, and `--session` attaches or resumes one,
    each tab resuming its own conversation. With neither at a terminal it opens the launcher
    first: sessions, profiles and agents (`sb deck launch`, M-r in a deck). A deck already running is
    reloaded onto this sky.boss's code first, as `sb deck reload` does. Inside tmux it switches this client;
    outside, it becomes `tmux attach`, so it emits no envelope.
    """
    if ctx.invoked_subcommand is not None:
        if profile_name or session_name or fresh:
            raise click.UsageError("--profile, --session and --fresh open a deck — give them to `sb deck` alone")
        return
    if _as_json():
        raise click.UsageError("deck attaches a terminal and emits no envelope — --json has no meaning here")
    if profile_name and session_name:
        raise click.UsageError("give --profile to start a new session, or --session to open one — not both")
    config, problems = load()
    if profile_name and profile_name not in config.profiles:
        known = ", ".join(sorted(config.profiles)) or "none declared"
        raise click.UsageError(f"no profile {profile_name!r} in {DECK_FILE} (profiles: {known})")
    try:
        migrated(config)
    except OSError as exc:
        problems.append(f"could not record the deck sessions from before round 25 — {exc}")
    problems += unused_session_keys(config)
    if session_name:
        _known_session(session_name)
    # With neither, a `pin` is the deck's one tab.
    profile = None if session_name else config.profile(profile_name)
    terminals: list[decksave.Terminal] = []
    chosen_here = False
    if profile_name:
        profile = config.profiles[profile_name]
        config.session = new_session(config, profile_name)
        terminals = [decksave.Terminal("", cwd) for cwd in profile.terminals]
    elif session_name:
        config.session = session_name
    elif not fresh and has_terminal():
        chosen = launcher(running=False)
        if chosen is None:
            return
        config, more = load()
        problems += more
        profile, terminals, fresh = chosen_deck(config, chosen, problems)
        chosen_here = True
    present = has_session(inner(config.session))
    starting = present is False
    if starting and profile is None and not chosen_here:
        profile, terminals = resumed_deck(config, problems, profile, terminals)
    more = open_deck(config, profile, terminals, fresh, starting)
    if present and has_session(config.session):
        more += reload_keeping_sizes(config)
    note = extended_keys_note()
    warn_now(problems + more + ([note] if note else []))

    try:
        if switch(config.session):
            return
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc
    if not has_terminal():
        raise click.ClickException(
            f"deck {config.session!r} is ready, and there is no terminal here to attach it to — "
            f"run `tmux attach -t ={config.session}`"
        )
    answer = tmux("attach-session", "-t", f"={config.session}", replace=True)
    if not answer.ok:
        raise click.ClickException(f"could not attach — {_said(answer)}")


def _known_session(name: str) -> None:
    """Refuse a session name that has no directory and no running deck, naming the ones there are."""
    if name in decksession.names() or name in running_decks():
        return
    known = ", ".join(sorted(set(decksession.names()) | set(running_decks()))) or "none yet"
    raise click.UsageError(f"no deck session {name!r} (sessions: {known}) — `sb deck session list` lists them")


def resumed_deck(
    config: Config, problems: list[str], profile: Profile | None, terminals: list[decksave.Terminal]
) -> tuple[Profile | None, list[decksave.Terminal]]:
    """`config.session`'s save as a profile and its terminals; with nothing saved, its record's profile, or what was given."""
    back = restored(config, problems)
    record = decksession.load(config.session)
    if back is None and profile is None and record is not None:
        profile = config.profiles.get(record.profile)
    saved_shells = decksave.load(config.session)[0].terminals
    return back or profile, saved_shells if back or saved_shells else terminals


def chosen_deck(
    config: Config, chosen: tuple[str, tuple[str, ...]], problems: list[str]
) -> tuple[Profile | None, list[decksave.Terminal], bool]:
    """What the launcher's choice opens, with `config.session` set to the deck it runs as, and whether every tab starts new."""
    kind, names = chosen
    if kind in (decklaunch.SESSION, decklaunch.FRESH):
        config.session = names[0]
        if has_session(inner(names[0])):
            return None, [], False
        profile, terminals = resumed_deck(config, problems, None, [])
        return profile, terminals, kind == decklaunch.FRESH
    if kind == decklaunch.PROFILE:
        profile = config.profiles[names[0]]
        config.session = new_session(config, profile.name)
        return profile, [decksave.Terminal("", cwd) for cwd in profile.terminals], False
    config.session = new_session(config, "")
    return Profile(name="", primary=names[0], tabs=list(names[1:])), [], False


def open_deck(
    config: Config, profile: Profile | None, terminals: list[decksave.Terminal], fresh: bool, starting: bool
) -> list[str]:
    """Create `config.session`'s deck if absent and open `profile`'s tabs in it. Problems."""
    problems = recorded(config, profile)
    try:
        _, more = ensure(config, _projects(), profile, fresh)
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc
    if starting:
        more += open_terminals(config.session, terminals)
    return problems + more + start_marks(config.session)


def recorded(config: Config, profile: Profile | None) -> list[str]:
    """Give `config.session` a record if it has none, and mark it used now. Problems."""
    try:
        if decksession.load(config.session) is None:
            owner = profile.name if profile is not None and profile.name in config.profiles else ""
            decksession.create(config.session, owner, decksession.free_label(owner))
        else:
            decksession.touch(config.session)
    except OSError as exc:
        return [f"could not record deck session {config.session!r} — {exc}"]
    return []


def running_decks() -> list[str]:
    """Each deck running on this tmux server: a session with its `-agents` beside it."""
    answer = tmux("list-sessions", "-F", "#{session_name}")
    names = set(answer.out.split()) if answer.ok else set()
    return sorted(name for name in names if f"{name}{INNER_SUFFIX}" in names)


@deck.command(name="open")
@click.argument("name")
@click.option("--fresh", is_flag=True, help="Start this tab new, even with a saved session.")
@emit
def deck_open(name: str, fresh: bool) -> Result:
    """A tab running `claude` for NAME, or that tab if it is open.

        sb deck open jam-sense

    **This acts.** NAME is an `[agent.NAME]` in `deck.toml`, or a project in
    `projects.toml` that declares a `cwd`. The tab is a window of the inner
    session, `<session>-agents`, drawn in the controller. Creates the deck first
    if needed. The new agent is briefed with the deck as it stands now; agents
    already running are not told about it, so the brief says to check the live list.
    A saved session is resumed, and keeps the brief it started with.
    """
    config, problems = load()
    projects = _projects()
    agent, why = resolve(name, config, projects)
    if agent is None:
        raise click.UsageError(f"no agent {name!r}: {why}")
    return open_agent(config, projects, agent, fresh, problems)


def trust_folder(on: bool, directory: str) -> list[str]:
    """Trust `directory` in Claude Code's config, unless `trust = false`. What to tell the operator."""
    if not on:
        try:
            data = json.loads(decktrust.config_file().read_text())
        except (OSError, ValueError):
            return []
        if decktrust.is_trusted(data, os.path.realpath(directory)):
            return []
        return [f"Claude Code will ask to trust {directory} in the new tab — answer it there"]
    try:
        said = decktrust.trust(directory, backups=home_file().parent / "backups")
    except (OSError, ValueError) as exc:
        return [f"could not trust {directory} for Claude Code — {exc}; answer its prompt in the new tab"]
    return [said] if said else []


def open_agent(config: Config, projects: list, agent: Agent, fresh: bool, problems: list[str]) -> Result:
    """`agent`'s tab, opened if it has none and then focused, with the terminal tabs kept last."""
    result = Result()
    name = agent.name
    for problem in problems:
        result.warn(problem)
    try:
        created, more = ensure(config, projects)
        more += (recorded(config, None) if created else []) + start_marks(config.session)
        window_id = locate(name, config.session)
        opened = window_id is None
        if window_id is None:
            # Briefed with the deck as it stands now; agents already running are not updated.
            primary = deck_primary(config.session)
            rows = roster(config, projects, [agent], primary)
            told = brief(agent.name, config.session, rows, primary, deck_profile_brief(config))
            resume = resume_lookup(config.session, more, fresh)(agent)
            window_id, dressed = start(inner(config.session), agent, brief=told, resume=resume)
            more += dressed + terminals_last(config.session)
        focus(config.session, window_id)
        attached = switch(config.session)
    except DeckError as exc:
        result.ok = False
        result.data = {"error": str(exc)}
        return result

    for problem in more:
        result.warn(problem)
    note = extended_keys_note()
    if note:
        result.warn(note)
    result.data = {
        "session": inner(config.session),
        "window": name,
        "opened": opened,
        "created": created,
        "attached": attached,
        "cwd": agent.directory,
        "argv": shlex.join(agent.argv),
        "from": agent.source,
    }
    return result


def declared_places(config: Config, projects: list) -> list[deckplus.Place]:
    """What the `+` can open: the declared agents, the projects with a `cwd`, and the roots' folders."""
    declared = [(a.name, a.directory, a.source) for a in config.agents.values()]
    declared += [
        (p.name, os.path.expanduser(p.cwd), "projects.toml")
        for p in projects
        if p.cwd and p.name not in config.agents and NAME.match(p.name)
    ]
    return deckplus.places(declared, _expanded(config.roots), NAME, _expanded(config.git_roots))


@deck.command(name="places")
@emit
def deck_places() -> Result:
    """Where a new tab can start: what the `+` in the tab row offers.

        sb deck places

    An observe. Lists the declared agents, the `projects.toml` projects with a
    `cwd`, and each folder under `roots = [...]` in `deck.toml`. A folder that
    cannot be a tab says why.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    found = declared_places(config, _projects())
    result.data = [
        {"name": p.name, "cwd": p.cwd, "from": p.source, "declared": p.declared, "problem": p.problem} for p in found
    ]
    return result


def keep_agent(config: Config, name: str, cwd: str, role: str, profile: str) -> tuple[Config, list[str]]:
    """Write the agent and its place in `profile` into `deck.toml`, and read the file back.

    `cwd` empty means the agent is already declared. Raises `DeckError` when the edit is refused.
    """
    path = home_file()
    text = path.read_text() if path.exists() else ""
    try:
        deckplus.write(path, deckplus.edited(text, name, cwd, role, profile))
    except (OSError, ValueError) as exc:
        raise DeckError(str(exc)) from exc
    return load()


def add_tab(name: str, cwd: str, role: str, keep: bool, fresh: bool = False) -> Result:
    """An agent's tab, declared and in the deck's profile when `keep`, else for this deck only."""
    config, problems = load()
    projects = _projects()
    agent, _ = resolve(name, config, projects)
    if agent is None and not cwd:
        raise click.UsageError(f"no agent {name!r}: give it a directory with --cwd")
    if agent is not None and cwd and os.path.realpath(agent.directory) != os.path.realpath(cwd):
        raise click.UsageError(f"{name!r} is already {agent.directory} — pick another name")
    profile = deck_profile(config.session)
    if keep and profile not in config.profiles:
        raise click.UsageError("this deck has no declared profile to keep the tab in — add it without --keep")
    listed = config.profiles[profile].order()[0] if keep else []
    declare = cwd if name not in config.agents and keep else ""
    if keep and (declare or name not in listed):
        try:
            config, more = keep_agent(config, name, declare, role, "" if name in listed else profile)
        except DeckError as exc:
            raise click.ClickException(str(exc)) from exc
        problems += more
        agent = resolve(name, config, projects)[0]
    if agent is None:
        agent = Agent(name=name, cwd=cwd, source="this deck", role=role)
    return open_agent(config, projects, agent, fresh, problems)


@deck.command(name="add")
@click.argument("name")
@click.option("--cwd", default="", metavar="DIR", help="Where the agent runs. Not needed for a declared agent.")
@click.option("--role", default="", metavar="TEXT", help="One line about this agent, for the roster.")
@click.option("--keep", is_flag=True, help="Write it into deck.toml and the deck's profile, after a backup.")
@emit
def deck_add(name: str, cwd: str, role: str, keep: bool) -> Result:
    """A new agent tab called NAME, for this deck or kept in its profile.

        sb deck add scratch --cwd ~/src/scratch
        sb deck add scratch --cwd ~/src/scratch --role "throwaway work" --keep

    **This acts.** With `--keep` it edits `deck.toml`: an `[agent.NAME]` block and
    one more name in the profile's `tabs`. The file is copied to
    `$SB_HOME/backups/` first and every other line is left alone. Without it the
    tab lasts as long as the deck's save does.
    """
    if not NAME.match(name):
        raise click.UsageError(f"{name!r} cannot be a tab's name — {NAME_RULE}")
    return add_tab(name, os.path.expandvars(os.path.expanduser(cwd)) if cwd else "", role, keep)


@deck.command(name="terminal")
@click.option("--cwd", default="", metavar="DIR", help="Where the shell starts. Home if not given.")
@emit
def deck_terminal(cwd: str) -> Result:
    """A tab running your shell rather than `claude`, listed after the agents.

        sb deck terminal
        sb deck terminal --cwd ~/src/scratch

    **This acts.** Agents are not told of it and it joins no roster. When the deck
    comes back the tab reopens in its last directory with a fresh shell.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    directory = os.path.expandvars(os.path.expanduser(cwd)) if cwd else str(Path.home())
    try:
        _, more = ensure(config, _projects())
        window_id, dressed = open_terminal(config.session, directory)
        focus(config.session, window_id)
    except DeckError as exc:
        result.ok = False
        result.data = {"error": str(exc)}
        return result
    for problem in more + dressed:
        result.warn(problem)
    result.data = {"session": inner(config.session), "window": window_id, "cwd": directory}
    return result


def _popup_key(lines: list[str], lights: Callable[[int], bool], wait_for: Callable[[float], str | None]) -> str | None:
    """Draw a popup's lines and return its next key or click, None after a minute; hovers relight it here."""
    hover = resident_.Hover()
    lit = 0

    def draw() -> None:
        sys.stdout.write(resident_.painted(lines, lit))
        sys.stdout.flush()

    sys.stdout.write("\x1b[2J")
    draw()
    for _ in range(int(POPUP_WAIT / keys_.TICK)):
        key = wait_for(keys_.TICK)
        over = keys_.hovered(key)
        if over is None and key is not None:
            return key
        if over is not None:
            hover.see(over[1] if lights(over[1]) else 0)
        if hover.now() != lit:
            lit = hover.now()
            draw()
    return None


def _pick(title: str, rows: list[str], wait_for: Callable[[float], str | None]) -> int | None:
    """The row chosen by arrows and Enter, or a click; None on q or Esc."""
    size = shutil.get_terminal_size()
    room = max(1, size.lines - 3)
    at = 0
    while True:
        first = deckplus.window(len(rows), at, room)
        drawn = [title, ""] + [
            f"{'>' if n == at else ' '} {row}"[: size.columns - 1]
            for n, row in enumerate(rows[first : first + room], first)
        ]
        key = _popup_key(drawn, lambda y: y >= 3 and first + y - 3 < min(len(rows), first + room), wait_for)
        cell = keys_.clicked(key)
        if cell is not None:
            row = first + cell[1] - 3
            if cell[1] >= 3 and row < min(len(rows), first + room):
                return row
        elif key in ("\r", "\n"):
            return at
        elif keys_.leaves(key):
            return None
        elif key in ("up", "down", "pgup", "pgdn"):
            step = {"up": -1, "down": 1, "pgup": -room, "pgdn": room}[key]
            at = max(0, min(len(rows) - 1, at + step))


def _picked(title: str, rows: list[str]) -> int | None:
    try:
        with keys_.reader() as wait_for:
            return _pick(title, rows, wait_for)
    finally:
        sys.stdout.write(resident_.MOUSE_OFF + "\x1b[2J\x1b[H")
        sys.stdout.flush()


def agent_tab_count(session: str) -> int:
    listed, _ = panes(inner(session))
    return len({p.window_id for p in listed if p.role == AGENT})


def session_records(config: Config) -> dict[str, decksession.Record]:
    """Every deck session: each directory's record, one not yet migrated read as it would be, and a running deck with none."""
    records = {r.name: r for r in (decksession.load(name) for name in decksession.names()) if r is not None}
    records.update({r.name: r for r in migrated(config, write=False)})
    for name in running_decks():
        if name not in records:
            records[name] = decksession.Record(name, deck_profile(name), name)
    return records


def _holds_words(held: decksession.Holds) -> str:
    parts = [(held.todos, "todo"), (held.decisions, "decision")]
    return ", ".join(decksession.counted(n, noun) for n, noun in parts if n)


def session_lines(config: Config, here: str = "") -> list[decklaunch.SessionLine]:
    """Each session as a row says it, running ones first and then newest first."""
    live = set(running_decks())
    now = time.time()
    lines = []
    for name, record in session_records(config).items():
        on = name in live
        held = decksession.holds(name, open_only=True)
        age = f"{ago(now - record.last_used)} ago" if record.last_used else ""
        gone = bool(record.profile) and record.profile not in config.profiles
        tabs = agent_tab_count(name) if on else held.tabs
        line = decklaunch.SessionLine(
            name, record.label or name, record.profile, gone, tabs, on, age, _holds_words(held), name == here
        )
        lines.append((on, record.last_used, line))
    lines.sort(key=lambda each: (each[0], each[1]), reverse=True)
    return [line for _, _, line in lines]


def launch_rows(config: Config, running: bool) -> list[decklaunch.Row]:
    """The launcher's rows: the sessions, the profiles, then the declared agents or the roots' folders."""
    sessions = session_lines(config, config.session if running else "")
    counts: dict[str, int] = {}
    for record in session_records(config).values():
        counts[record.profile] = counts.get(record.profile, 0) + 1
    profiles = [
        decklaunch.ProfileLine(name, tuple(profile.order()[0]), profile.primary, counts.get(name, 0))
        for name, profile in config.profiles.items()
    ]
    folders = [(a.name, a.directory, True) for a in config.agents.values() if a.source == DECK_FILE]
    # `roots` is the first-run list; `git_roots` is asked for, so it is listed beside the declared agents.
    folders += [(p.name, p.cwd, False) for p in undeclared_places(config, use_roots=not folders) if not p.problem]
    return decklaunch.rows_of(sessions, profiles, folders, running)


def _expanded(paths: list[str]) -> list[str]:
    return [os.path.expandvars(os.path.expanduser(path)) for path in paths]


def undeclared_places(config: Config, use_roots: bool) -> list[deckplus.Place]:
    """Each folder under `git_roots`, and `roots` if asked, that no agent holds yet."""
    declared = [(a.name, a.directory, a.source) for a in config.agents.values()]
    roots = _expanded(config.roots) if use_roots else []
    found = deckplus.places(declared, roots, NAME, _expanded(config.git_roots))
    return [place for place in found if not place.declared]


def _launch_once(launch: decklaunch.Launch) -> tuple[decklaunch.Launch, decklaunch.Outcome]:
    """Draw and read keys until the screen has work for its caller."""
    return _tick_once(launch, decklaunch.screen, decklaunch.visible, decklaunch.step)


def _tick_once(state: _S, screen: Callable, visible: Callable, step: Callable) -> tuple[_S, Any]:
    """A tick list's loop, the launcher's and the watcher picker's: draw, read, and `step` until it has work.

    `screen` is `(state, width) -> [(text, row)]`, `visible` picks the lines that fit, and `step` is
    `(state, key, clicked row) -> (state, outcome or None)`.
    """
    with keys_.reader() as wait_for:
        while True:
            size = shutil.get_terminal_size()
            lines = screen(state, size.columns)
            drawn = visible(lines, state, size.lines)
            shown = [lines[n][0] for n in drawn]
            key = _popup_key(shown, lambda y: y <= len(drawn) and lines[drawn[y - 1]][1] is not None, wait_for)
            cell = keys_.clicked(key)
            row = None
            if cell is not None:
                at = cell[1] - 1
                row = lines[drawn[at]][1] if 0 <= at < len(drawn) else None
                if row is None:
                    continue
            state, outcome = step(state, key, row)
            if outcome is not None:
                return state, outcome


def _declare(rows: list[decklaunch.Row], names: tuple[str, ...]) -> list[str]:
    """Write each named folder not yet an agent into `deck.toml`, in one edit. Problems, if refused."""
    new = [row for row in rows if row.kind == decklaunch.FOLDER and row.cwd and row.name in names]
    if not new:
        return []
    path = home_file()
    text = path.read_text() if path.exists() else ""
    try:
        for row in new:
            text = deckplus.edited(text, row.name, row.cwd, "", "")
        deckplus.write(path, text)
    except (OSError, ValueError) as exc:
        return [str(exc)]
    return []


def _write_edit(**change) -> str:
    """Make one `decklaunch.edited` change to `deck.toml`. Empty, or why it was refused."""
    path = home_file()
    try:
        text = path.read_text() if path.exists() else ""
        deckplus.write(path, decklaunch.edited(text, **change))
    except (OSError, ValueError) as exc:
        return str(exc)
    return ""


def _cooked(launch_note: str) -> None:
    sys.stdout.write(resident_.MOUSE_OFF + "\x1b[2J\x1b[H" + launch_note)
    sys.stdout.flush()


def _scan_entry(config: Config, path: str) -> str | None:
    """The `git_roots` entry that names `path`, however it is spelled."""
    return next(
        (
            e
            for e, x in zip(config.git_roots, _expanded(config.git_roots))
            if os.path.realpath(x) == os.path.realpath(path)
        ),
        None,
    )


def _browsed(config: Config) -> tuple[int, str] | None:
    """`(0, folder)` to add it or `(1, folder)` to toggle its scan, walking down from where `sb` was run."""
    try:
        path = os.getcwd()
    except OSError:
        path = os.path.expanduser("~")
    while True:
        rows, targets = deckplus.browse(path, _scan_entry(config, path) is not None)
        chosen = _picked(f"Add a folder: {decklaunch.short(path)}", rows)
        if chosen is None:
            return None
        if chosen < 2:
            return chosen, path
        path = targets[chosen]


def _toggle_scan(config: Config, path: str) -> str:
    """Start or stop listing the git projects under `path`. What to tell the operator."""
    where, entry = decklaunch.short(path), _scan_entry(config, path)
    if entry is not None:
        kept = [each for each in config.git_roots if each != entry]
        return _write_edit(git_roots=kept) or f"no longer listing the git projects under {where}"
    declared = [(a.name, a.directory, a.source) for a in config.agents.values()]
    found = [p for p in deckplus.places(declared, [], NAME, [path]) if not p.declared]
    total = len(deckplus.git_projects(path))
    if not total:
        return f"no git project within {deckplus.GIT_DEPTH} levels of {where}, so nothing was set"
    problem = _write_edit(git_roots=[*config.git_roots, where])
    unlisted = sum(1 for p in found if p.problem)
    listed = len(found) - unlisted
    tail = f"; {unlisted} not listed, their names are invalid or taken" if unlisted else ""
    return problem or f"{total} git project(s) under {where}: {listed} newly listed{tail}"


def _new_folder(config: Config) -> str:
    """Browse to a folder, then declare it or toggle its scan. What to tell the operator."""
    picked = _browsed(config)
    if picked is None:
        return ""
    action, cwd = picked
    if action == 1:
        return _toggle_scan(config, cwd)
    name = deckplus.tab_name(os.path.basename(os.path.normpath(cwd)))
    if not NAME.match(name):
        return f"{name!r} cannot be a tab's name — {NAME_RULE}"
    if name in config.agents:
        return f"there is an agent {name!r} already"
    row = decklaunch.Row(decklaunch.FOLDER, name, "", cwd)
    problems = _declare([row], (name,))
    return problems[0] if problems else f"added {name}"


def _save_deck_prompt(config: Config) -> str:
    """Ask a name for this deck's profile, defaulting to its own, and confirm a replace. What to tell the operator."""
    _cooked("")
    own = deck_profile(config.session)
    name = click.prompt("save this deck as profile", default=own or "", show_default=bool(own)).strip()
    if not NAME.match(name):
        return f"{name!r} cannot be a profile's name — {NAME_RULE}" if name else "not saved"
    replace = name in config.profiles
    if replace and not click.confirm(f"replace profile {name}?", default=False):
        return "not saved"
    try:
        return save_profile(config, name, replace)
    except DeckError as exc:
        return str(exc)


def _ask_yes(question: str) -> bool:
    _cooked(f"{question} (y/n) ")
    with keys_.reader() as wait_for:
        return wait_for(60.0) in ("y", "Y")


def _session_action(config: Config, action: str, row: decklaunch.Row) -> str:
    """Rename or delete a session from the launcher. What to tell the operator."""
    if action == decklaunch.RENAME:
        _cooked("")
        migrated(config)
        record = decksession.load(row.name)
        label = click.prompt("label", default=record.label if record else row.name).strip()
        try:
            return relabel_session(row.name, label)
        except DeckError as exc:
            return str(exc)
    try:
        refuse_running(row.name)
    except DeckError as exc:
        return str(exc)
    held = decksession.holds(row.name)
    if not _ask_yes(f"delete session {row.name}? It takes {decksession.goes(held)}; transcripts stay."):
        return "not deleted"
    try:
        return delete_session(row.name)
    except DeckError as exc:
        return str(exc)


def _profile_action(config: Config, action: str, row: decklaunch.Row | None) -> str:
    """Edit, rename or delete a profile from the launcher. What to tell the operator."""
    if action == decklaunch.EDIT:
        return _edit_profile(config, row.name if row else "")
    assert row is not None
    if action == decklaunch.RENAME:
        _cooked("")
        new = click.prompt(f"rename profile {row.name} to", default="", show_default=False).strip()
        if not new:
            return "not renamed"
        try:
            return rename_profile(config, row.name, new)
        except DeckError as exc:
            return str(exc)
    if not _ask_yes(f"delete profile {row.name}? Its sessions stay, and resume as they were."):
        return "not deleted"
    return _write_edit(drop_profile=row.name) or f"deleted profile {row.name}"


def _edit_profile(config: Config, name: str) -> str:
    """The profile editor, then the write. What to tell the operator."""
    path = home_file()
    body = {}
    if name:
        try:
            body = tomllib.loads(path.read_text()).get("profile", {}).get(name, {})
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return f"could not read {DECK_FILE} — {exc}"
    editor = decklaunch.editor_of(name, list(config.agents), body)
    while True:
        editor, outcome = _tick_once(
            editor, decklaunch.editor_screen, decklaunch.editor_visible, decklaunch.editor_step
        )
        if outcome == decklaunch.QUIT:
            return "not written"
        if outcome in ("brief", "brief_file"):
            _cooked("")
            asked = "brief file (a path; empty for none)" if outcome == "brief_file" else "brief (empty for none)"
            held = editor.brief_file if outcome == "brief_file" else editor.brief
            text = click.prompt(asked, default=held, show_default=bool(held)).strip()
            editor.brief, editor.brief_file = ("", text) if outcome == "brief_file" else (text, "")
            continue
        new = not editor.name
        if new:
            _cooked("")
            editor.name = click.prompt("profile name", default="", show_default=False).strip()
            problem = profile_name_problem(config, editor.name)
            if problem:
                editor.name, editor.note = "", problem
                continue
        try:
            return write_profile(config, editor.name, decklaunch.editor_body(editor), create=new)
        except DeckError as exc:
            editor.note = str(exc)


def launcher(running: bool) -> tuple[str, tuple[str, ...]] | None:
    """The launcher, until it opens something: `(SESSION|FRESH|PROFILE|START, names)`, or None to quit.

    Running, it manages: a started folder opens as a tab and the screen stays.
    """
    ticked: set[str] = set()
    on: tuple[str, str] = ("", "")
    note = ""
    try:
        while True:
            config, _ = load()
            rows = launch_rows(config, running)
            # The cursor follows its row by name, as a save or a delete moves the rows under it.
            at = next((n for n, r in enumerate(rows) if (r.kind, r.name) == on), 0)
            launch = decklaunch.Launch(rows, ticked & {r.name for r in rows}, at, running, note)
            launch, outcome = _launch_once(launch)
            ticked, note = launch.ticked, ""
            on = (rows[launch.at].kind, rows[launch.at].name)
            row = outcome.row
            action = outcome.action
            if action == decklaunch.QUIT:
                return None
            if action == decklaunch.OPEN and row is not None:
                return (row.kind, (row.name,))
            if action == decklaunch.FRESH and row is not None:
                if not row.live:
                    return (decklaunch.FRESH, (row.name,))
                note = f"{row.name} is running — attach it, or `sb deck exit` there first"
            elif row is not None and row.kind == decklaunch.SESSION:
                note = _session_action(config, action, row)
            elif action == decklaunch.EDIT or (row is not None and row.kind == decklaunch.PROFILE):
                note = _profile_action(config, action, row)
            elif action == decklaunch.START:
                problems = _declare(rows, outcome.names)
                if problems:
                    note = problems[0]
                elif not running:
                    return (decklaunch.START, outcome.names)
                else:
                    for name in outcome.names:
                        result = add_tab(name, "", "", keep=False)
                        note = "; ".join(result.warnings) or f"opened {', '.join(outcome.names)}"
                    ticked = set()
            elif action == decklaunch.NEW:
                _cooked("")
                note = _new_folder(config)
            elif action == decklaunch.DELETE and row is not None:
                if _ask_yes(f"delete agent {row.name}?"):
                    note = _write_edit(drop_agent=row.name) or f"deleted {row.name}"
            elif action == decklaunch.SAVE:
                _cooked("")
                name = click.prompt("profile name", default="", show_default=False).strip()
                problem = profile_name_problem(config, name)
                if problem:
                    note = problem
                else:
                    problems = _declare(rows, outcome.names)
                    body = decklaunch.body_of(outcome.names)
                    note = problems[0] if problems else _write_edit(add_profile=(name, body))
                    note = note or f"saved profile {name}"
            elif action == decklaunch.SAVE_DECK:
                note = _save_deck_prompt(config)
    finally:
        _cooked("")


@deck.command(name="launch")
@click.option("--client", default="", metavar="NAME", help="The tmux client to switch when another deck opens.")
def deck_launch(client: str) -> None:
    """The launcher: sessions, profiles and agent folders to open, edit, save or delete. M-r in a deck.

        sb deck launch

    **This acts**, and needs a terminal: it writes `deck.toml` after a backup, and
    in a running deck a folder opens as a tab. A session or a profile opens as a
    deck beside this one. `sb deck` with neither `--profile` nor `--session` opens
    the same screen before any tab starts.
    """
    if not has_terminal():
        raise click.UsageError("the launcher needs a terminal — `sb deck --profile NAME` opens a profile")
    config, problems = load()
    warn_now(problems)
    if not has_session(inner(config.session)):
        raise click.UsageError("no deck is running — `sb deck` opens the launcher before it starts one")
    try:
        migrated(config)
    except OSError as exc:
        warn_now([f"could not record the deck sessions from before round 25 — {exc}"])
    chosen = launcher(running=True)
    if chosen is None:
        return
    config, problems = load()
    profile, terminals, fresh = chosen_deck(config, chosen, problems)
    starting = has_session(inner(config.session)) is False
    if starting:
        problems += open_deck(config, profile, terminals, fresh, starting)
    where = ["-c", client] if client else []
    answer = tmux("switch-client", *where, "-t", f"={config.session}")
    if not answer.ok:
        problems.append(f"could not switch to {config.session!r} — {_said(answer)}")
    if problems:
        click.echo("\n".join(problems))
        time.sleep(3)


def deck_as_profile(config: Config, session: str) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, str]]:
    """This deck's agent tabs in tab order, primary first; its terminals' directories; each saved tab's directory."""
    names = tuple(name for name, _ in tab_order(session))
    terminals = tuple(t.cwd for t in live_terminals(session))
    cwds = {tab.agent: tab.cwd for tab in decksave.load(session)[0].tabs if tab.cwd}
    return names, terminals, cwds


def save_profile(config: Config, name: str, replace: bool = False) -> str:
    """Write this deck's tabs into `[profile.NAME]`, declaring any tab not yet an agent. What it did.

    A replace keeps the profile's other keys: its brief, brief_file and columns. An ad hoc deck
    saved as a profile becomes that profile's session; a profile's session stays its own.
    """
    names, terminals, cwds = deck_as_profile(config, config.session)
    if not names:
        raise DeckError("this deck has no agent tabs to save")
    if name in config.profiles and not replace:
        raise DeckError(f"there is a profile {name!r} already — replace it, or pick another name")
    path = home_file()
    try:
        text = path.read_text() if path.exists() else ""
        for agent in names:
            if agent not in config.agents:
                if agent not in cwds:
                    raise ValueError(f"{agent!r} has no saved folder to declare it with")
                text = deckplus.edited(text, agent, cwds[agent], "", "")
        body = decklaunch.body_of(names, terminals)
        if name in config.profiles:
            drop = ("terminals", *body)
            kept = {k: v for k, v in tomllib.loads(text)["profile"][name].items() if k not in drop}
            text = decklaunch.edited(text, set_profile=(name, {**body, **kept}))
        else:
            text = decklaunch.edited(text, add_profile=(name, body))
        deckplus.write(path, text)
    except (OSError, ValueError) as exc:
        raise DeckError(str(exc)) from exc
    said = f"{'replaced' if replace else 'saved'} profile {name}: {', '.join(names)}"
    record = decksession.load(config.session)
    if record is not None and not record.profile:
        record.profile = name
        decksession.write(record)
    if record is None or record.profile == name:
        _session_options(inner(config.session), ((PROFILE_OPTION, name),))
    return said


def profile_name_problem(config: Config, name: str) -> str:
    """Why `name` cannot be a new profile, or empty."""
    if not name:
        return "not saved"
    if not NAME.match(name):
        return f"{name!r} cannot be a profile's name — {NAME_RULE}"
    if name in config.profiles:
        return f"there is a profile {name!r} already"
    return ""


def write_profile(config: Config, name: str, body: dict, create: bool) -> str:
    """Write `[profile.NAME]`'s agents and brief, keeping its other keys. What it did. `DeckError` if refused."""
    path = home_file()
    try:
        text = path.read_text() if path.exists() else ""
        if create:
            text = decklaunch.edited(text, add_profile=(name, body))
        else:
            ours = ("primary", "tabs", "brief", "brief_file")
            kept = {k: v for k, v in tomllib.loads(text)["profile"][name].items() if k not in ours}
            text = decklaunch.edited(text, set_profile=(name, {**body, **kept}))
        deckplus.write(path, text)
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as exc:
        raise DeckError(str(exc)) from exc
    tabs = [body["primary"], *body.get("tabs", [])] if body.get("primary") else list(body.get("tabs", []))
    return f"{'saved' if create else 'wrote'} profile {name}: {', '.join(tabs)}"


def rename_profile(config: Config, old: str, new: str) -> str:
    """Rename a profile in `deck.toml` and move its sessions by their record. What it did."""
    if old not in config.profiles:
        raise DeckError(f"no profile {old!r} in {DECK_FILE}")
    problem = profile_name_problem(config, new)
    if problem:
        raise DeckError(problem if problem != "not saved" else "a profile needs a name")
    refused = _write_edit(rename_profile=(old, new))
    if refused:
        raise DeckError(refused)
    migrated(config)
    moved = decksession.reassign(old, new)
    live = set(running_decks())
    for name in moved:
        if name in live:
            _session_options(inner(name), ((PROFILE_OPTION, new),))
    return f"renamed profile {old} to {new}; {decksession.counted(len(moved), 'session')} follow it"


def refuse_running(name: str) -> None:
    """Only `sb deck exit` ends a deck, so a running session is never deleted."""
    if has_session(name) or has_session(inner(name)):
        raise DeckError(f"session {name!r} is running — `sb deck exit` there first, then delete it")


def delete_session(name: str) -> str:
    """Delete a stopped session's directory. What went. `DeckError` when it runs or is not there."""
    refuse_running(name)
    held = decksession.holds(name)
    try:
        decksession.delete(name)
    except (OSError, ValueError) as exc:
        raise DeckError(str(exc)) from exc
    return f"deleted session {name}: {decksession.goes(held)}; Claude Code's transcripts stay"


def relabel_session(name: str, label: str) -> str:
    label = " ".join(label.split())
    if not label:
        raise DeckError("a session's label needs some text")
    try:
        decksession.relabel(name, label)
    except (OSError, ValueError) as exc:
        raise DeckError(str(exc)) from exc
    return f"session {name} is labelled {label!r}"


@deck.group(name="profile")
def deck_profile_group() -> None:
    """The declared profiles: each a set of agents, with any number of sessions.

        sb deck profile list
        sb deck profile show core
        sb deck profile new core --primary ws --tab jam-sense
        sb deck profile edit core --add mind-head --brief "ship it"
        sb deck profile rename core main
        sb deck profile save core
        sb deck profile delete core

    `list` and `show` observe; `new`, `edit`, `rename`, `save` and `delete` act on `deck.toml`,
    after a backup. A profile owns no state: its sessions do, and deleting it leaves them.
    """


@deck_profile_group.command(name="list")
@emit
def deck_profile_list() -> Result:
    """Each profile, its agents, and how many sessions it has and how many run.

        sb deck profile list

    An observe.
    """
    result = Result()
    config, problems = load()
    for problem in problems + unused_session_keys(config):
        result.warn(problem)
    if not config.profiles:
        result.warn(
            f"no profiles in {DECK_FILE} — an added folder is an agent, see `sb deck places`; `s` in the launcher saves ticked ones as a profile"
        )
    records = session_records(config).values()
    live = set(running_decks())
    result.data = [
        {
            "profile": name,
            "tabs": ", ".join(profile.order()[0]),
            "sessions": sum(1 for r in records if r.profile == name),
            "running": sum(1 for r in records if r.profile == name and r.name in live),
        }
        for name, profile in config.profiles.items()
    ]
    return result


@deck_profile_group.command(name="show")
@click.argument("name")
@emit
def deck_profile_show(name: str) -> Result:
    """One profile whole: its primary, tabs, terminals, brief and sessions.

        sb deck profile show core

    An observe.
    """
    config, problems = load()
    profile = config.profiles.get(name)
    if profile is None:
        raise click.UsageError(f"no profile {name!r} in {DECK_FILE}")
    result = Result()
    for problem in problems + [p for p in unused_session_keys(config) if p.startswith(f"profile {name!r}")]:
        result.warn(problem)
    result.data = {
        "profile": name,
        "primary": profile.primary,
        "tabs": profile.tabs,
        "terminals": profile.terminals,
        "brief": profile.brief,
        "brief_file": profile.brief_file,
        "sessions": sorted(r.name for r in session_records(config).values() if r.profile == name),
    }
    return result


def _checked_agents(config: Config, names: list[str]) -> None:
    projects = _projects()
    for name in names:
        if resolve(name, config, projects)[0] is None:
            raise click.UsageError(f"no agent {name!r}: {resolve(name, config, projects)[1]}")


@deck_profile_group.command(name="new")
@click.argument("name")
@click.option("--primary", required=True, metavar="AGENT", help="The agent that leads: its tab is first.")
@click.option("--tab", "tabs", multiple=True, metavar="AGENT", help="Another agent's tab, in order. Repeatable.")
@click.option("--brief", default="", metavar="TEXT", help="Appended to the brief of every agent it launches.")
@click.option("--brief-file", default="", metavar="PATH", help="A file holding that text instead.")
@emit
def deck_profile_new(name: str, primary: str, tabs: tuple[str, ...], brief: str, brief_file: str) -> Result:
    """Declare profile NAME: a primary agent and any more tabs.

        sb deck profile new core --primary ws --tab jam-sense --tab mind-head

    **This acts**, on `deck.toml`, after a backup.
    """
    config, problems = load()
    problem = profile_name_problem(config, name)
    if problem:
        raise click.UsageError(problem if problem != "not saved" else "a profile needs a name")
    if brief and brief_file:
        raise click.UsageError("give --brief or --brief-file, not both")
    _checked_agents(config, [primary, *tabs])
    body = {"primary": primary, "tabs": [t for t in dict.fromkeys(tabs) if t != primary]}
    body |= {"brief": brief, "brief_file": brief_file}
    try:
        said = write_profile(config, name, body, create=True)
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc
    result = Result(data={"saved": said})
    for each in problems:
        result.warn(each)
    return result


@deck_profile_group.command(name="edit")
@click.argument("name")
@click.option("--primary", default="", metavar="AGENT", help="The agent that leads; added if it is not a tab.")
@click.option("--add", "added", multiple=True, metavar="AGENT", help="Add a tab at the end. Repeatable.")
@click.option("--remove", "removed", multiple=True, metavar="AGENT", help="Remove a tab. Repeatable.")
@click.option("--brief", default=None, metavar="TEXT", help="Replace the brief; empty removes it.")
@click.option("--brief-file", default=None, metavar="PATH", help="Read the brief from a file instead.")
@emit
def deck_profile_edit(
    name: str, primary: str, added: tuple[str, ...], removed: tuple[str, ...], brief: str | None, brief_file: str | None
) -> Result:
    """Change profile NAME's agents or brief; every other key it has stays.

        sb deck profile edit core --add mind-head --remove jam-sense

    **This acts**, on `deck.toml`, after a backup. A running session of it keeps its tabs.
    """
    config, problems = load()
    profile = config.profiles.get(name)
    if profile is None:
        raise click.UsageError(f"no profile {name!r} in {DECK_FILE}")
    if brief is not None and brief_file is not None:
        raise click.UsageError("give --brief or --brief-file, not both")
    _checked_agents(config, [*added, *([primary] if primary else [])])
    names = [n for n in [*profile.order()[0], *added] if n not in removed]
    names = list(dict.fromkeys(names))
    if not names and not primary:
        raise click.UsageError("that would leave the profile with no agents — `sb deck profile delete` removes it")
    # A removed primary passes the lead to the first tab left, as the editor does.
    lead = primary or (profile.primary if profile.primary in names else names[0] if profile.primary else "")
    if lead and lead not in names:
        names.insert(0, lead)
    if not names:
        raise click.UsageError("that would leave the profile with no agents — `sb deck profile delete` removes it")
    body = {"primary": lead, "tabs": [n for n in names if n != lead]}
    body["brief"] = profile.brief if brief is None and brief_file is None else (brief or "")
    body["brief_file"] = profile.brief_file if brief is None and brief_file is None else (brief_file or "")
    try:
        said = write_profile(config, name, body, create=False)
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc
    result = Result(data={"saved": said})
    for each in problems:
        result.warn(each)
    return result


@deck_profile_group.command(name="rename")
@click.argument("old")
@click.argument("new")
@emit
def deck_profile_rename(old: str, new: str) -> Result:
    """Rename profile OLD to NEW. Its sessions follow by their record; their tmux names stay.

        sb deck profile rename core main

    **This acts**, on `deck.toml` after a backup, and on each of its sessions' records.
    """
    config, problems = load()
    try:
        said = rename_profile(config, old, new)
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc
    result = Result(data={"renamed": said})
    for each in problems:
        result.warn(each)
    return result


@deck_profile_group.command(name="save")
@click.argument("name")
@click.option("--replace", is_flag=True, help="Overwrite a profile of that name, keeping its brief.")
@emit
def deck_profile_save(name: str, replace: bool) -> Result:
    """Save this deck's open tabs as profile NAME: tab order, primary first, terminals included.

        sb deck profile save core --replace

    **This acts**, on `deck.toml`, after a backup. A tab not yet declared is
    declared as an agent from its saved folder.
    """
    if not NAME.match(name):
        raise click.UsageError(f"{name!r} cannot be a profile's name — {NAME_RULE}")
    config, problems = load()
    if not has_session(inner(config.session)):
        raise click.UsageError(f"no deck {config.session!r} is running to save")
    result = Result()
    for problem in problems:
        result.warn(problem)
    try:
        result.data = {"saved": save_profile(config, name, replace)}
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc
    return result


@deck_profile_group.command(name="delete")
@click.argument("name")
@emit
def deck_profile_delete(name: str) -> Result:
    """Delete profile NAME from `deck.toml`. Its sessions stay, and resume as they were.

        sb deck profile delete core

    **This acts**, on `deck.toml`, after a backup.
    """
    config, problems = load()
    if name not in config.profiles:
        raise click.UsageError(f"no profile {name!r} in {DECK_FILE}")
    refused = _write_edit(drop_profile=name)
    if refused:
        raise click.ClickException(refused)
    result = Result()
    for problem in problems:
        result.warn(problem)
    result.data = {"deleted": name}
    return result


@deck.group(name="session")
def deck_session_group() -> None:
    """The deck sessions: each one deck, running or not, with its own todos, decisions and messages.

        sb deck session list
        sb deck session rename sb-core-2 "release week"
        sb deck session delete sb-core-1

    `list` observes; `rename` and `delete` act on `$SB_STATE`. `sb deck --session NAME`
    attaches or resumes one. A running session is never deleted: `sb deck exit` ends it first.
    """


@deck_session_group.command(name="list")
@emit
def deck_session_list() -> Result:
    """Each session, running ones first and then newest first: its label, profile, tabs and what it holds.

        sb deck session list

    An observe.
    """
    result = Result()
    config, problems = load()
    for problem in problems + unused_session_keys(config):
        result.warn(problem)
    lines = session_lines(config)
    if not lines:
        result.warn("no deck sessions yet — `sb deck --profile NAME` or the launcher starts one")
    result.data = [
        {
            "session": line.name,
            "label": line.label,
            "profile": line.profile,
            "profile_gone": line.gone,
            "tabs": line.tabs,
            "running": line.live,
            "used": line.age,
            "holds": line.holds,
        }
        for line in lines
    ]
    return result


@deck_session_group.command(name="rename")
@click.argument("name")
@click.argument("label")
@emit
def deck_session_rename(name: str, label: str) -> Result:
    """Set session NAME's label. Its tmux name stays.

        sb deck session rename sb-core-2 "release week"

    **This acts**, on the session's record in `$SB_STATE`.
    """
    config, _ = load()
    _known_session(name)
    migrated(config)
    if decksession.load(name) is None:
        recorded(replace(config, session=name), None)
    try:
        return Result(data={"renamed": relabel_session(name, label)})
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc


@deck_session_group.command(name="delete")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Delete without asking.")
@emit
def deck_session_delete(name: str, yes: bool) -> Result:
    """Delete stopped session NAME: its tab resume links, todos, decisions, asks and watcher choice.

        sb deck session delete sb-core-1 --yes

    **This acts**, on `$SB_STATE`. Claude Code's transcripts are its own and stay. A running
    session is refused: `sb deck exit` there first. Off a terminal it needs `--yes`.
    """
    _known_session(name)
    try:
        refuse_running(name)
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc
    if not yes:
        if _as_json() or not has_terminal():
            raise click.UsageError("deleting a session asks first — give --yes off a terminal")
        held = decksession.holds(name)
        if not click.confirm(f"delete session {name}? It takes {decksession.goes(held)}", default=False):
            return Result(data={"deleted": ""}, warnings=["not deleted"])
    try:
        return Result(data={"deleted": delete_session(name)})
    except DeckError as exc:
        raise click.ClickException(str(exc)) from exc


@deck.command(name="plus")
def deck_plus() -> None:
    """The prompt behind the `+`: a new agent or terminal tab.

        sb deck plus

    **This acts**, and needs a terminal; the deck opens it in a popup on the `+`
    and on M-n. It asks what to open and where, then a name, a role and whether to
    keep it in the profile. `sb deck add` and `sb deck terminal` do the same by hand.
    """
    if not has_terminal():
        raise click.UsageError("the prompt needs a terminal — use `sb deck add` or `sb deck terminal`")
    config, problems = load()
    warn_now(problems)
    kind = _picked("Open a new tab", ["agent", "terminal"])
    if kind is None:
        return
    found = [place for place in declared_places(config, _projects()) if kind == 1 or not place.problem]
    if not found:
        click.echo("nothing to open — add roots = [...] to deck.toml")
        time.sleep(2)
        return
    width = max(len(place.name) for place in found)
    chosen = _picked("Which folder?", [f"{p.name:<{width}}  {p.cwd}" for p in found])
    if chosen is None:
        return
    place = found[chosen]
    try:
        result = _plus_terminal(config, place) if kind == 1 else _plus_agent(config, place)
    except click.ClickException as exc:
        click.echo(exc.format_message())
        time.sleep(3)
        return
    if not result.ok or result.warnings:
        click.echo("\n".join([*result.warnings, str(result.data.get("error", ""))]))
        time.sleep(3)


def _plus_terminal(config: Config, place: deckplus.Place) -> Result:
    window_id, problems = open_terminal(config.session, place.cwd)
    focus(config.session, window_id)
    result = Result()
    for problem in problems:
        result.warn(problem)
    result.data = {}
    return result


def _plus_agent(config: Config, place: deckplus.Place) -> Result:
    name, role = place.name, ""
    if not place.declared:
        name = click.prompt("name", default=place.name)
        role = click.prompt("role (optional)", default="", show_default=False)
        if not NAME.match(name):
            raise click.ClickException(f"{name!r} cannot be a tab's name — {NAME_RULE}")
    profile = deck_profile(config.session)
    keep = False
    if profile in config.profiles and name not in config.profiles[profile].order()[0]:
        answer = _picked("Keep this tab?", [f"add to profile {profile}", "this deck only"])
        if answer is None:
            return Result(data={})
        keep = answer == 0
    return add_tab(name, "" if place.declared else place.cwd, role, keep)


def shortcut_entries() -> list[deckkeys.Entry]:
    return deckkeys.entries(SHORTCUTS, EXIT_KEY)


def shortcuts_popup_argv() -> list[str]:
    """The shortcuts overlay for M-/: two columns of it where the client has room, else the whole client.

    tmux opens no popup larger than the client, says nothing, and expands no format in `-w`, so
    the size is chosen by an `if-shell` on the client's own width and height.
    """
    sb = shlex.quote(str(PROJECT_ROOT / "sb"))
    command = f"exec {sb} deck keys --screen"
    width, height = deckkeys.size(shortcut_entries(), SHORTCUTS_WIDTH, SHORTCUTS["launch"])
    fits = f"#{{&&:#{{e|>=:#{{client_width}},{width}}},#{{e|>=:#{{client_height}},{height}}}}}"
    sized = popup_argv(" shortcuts ", command, (width, height))
    whole = popup_argv(" shortcuts ", command, ("100%", "100%"))
    return ["if-shell", "-F", fits, shlex.join(sized), shlex.join(whole)]


#: The widest the overlay asks for: two columns side by side.
SHORTCUTS_WIDTH = 140


@deck.command(name="keys")
@click.option("--screen", is_flag=True, help="Draw the overlay on a terminal and close on any key or click.")
@emit
def deck_keys(screen: bool) -> Result:
    """Every deck key and click, grouped as tabs, panes, communications and the deck.

        sb deck keys
        sb deck keys --screen

    An observe. One row per key or click: its group, the key, and what it does.
    The deck opens `--screen` in a popup on M-/, and any key or click closes it.
    """
    found = shortcut_entries()
    if screen:
        if not has_terminal():
            raise click.UsageError("--screen needs a terminal — use `sb deck keys`")
        try:
            with keys_.reader() as wait_for:
                size = shutil.get_terminal_size()
                lines = deckkeys.screen(found, size.columns - 1, SHORTCUTS["launch"])
                _popup_key([line[: size.columns - 1] for line in lines[: size.lines]], lambda y: False, wait_for)
        finally:
            sys.stdout.write(resident_.MOUSE_OFF + "\x1b[2J\x1b[H")
            sys.stdout.flush()
        raise click.exceptions.Exit(0)
    rows = [{"group": e.group, "key": e.key, "does": e.does} for e in found]
    rows += [{"group": "launcher", "key": e.key, "does": e.does} for e in deckkeys.launcher_entries()]
    return Result(data=rows)


@deck.command(name="jump")
@click.argument("name")
@emit
def deck_jump(name: str) -> Result:
    """Select the deck tab for NAME.

        sb deck jump jam-sense

    **This acts** — on the operator, not the agent: it moves which tab is in
    front, and switches this client to the deck when run inside tmux.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    present = has_session(config.session)
    if present is None:
        result.ok = False
        result.data = {"error": "tmux could not be run — is it installed?"}
        return result
    if not present:
        raise click.UsageError(f"no deck session {config.session!r} — `sb deck` starts one")
    window_id = locate(name, config.session)
    if window_id is None:
        names = sorted({p.agent for p in all_panes(config.session) if p.agent})
        raise click.UsageError(f"no agent {name!r} in deck {config.session!r} (agents: {', '.join(names) or 'none'})")
    try:
        focus(config.session, window_id)
        attached = switch(config.session)
    except DeckError as exc:
        result.ok = False
        result.data = {"error": str(exc)}
        return result
    result.data = {"session": inner(config.session), "window": name, "attached": attached}
    return result


TAB_ROLES = (AGENT, TERMINAL)


def tab_ref(session: str, ref: str) -> tuple[Pane, list[Pane]]:
    """The tab `ref` names, by window id, agent or window name, and the deck's tabs in order."""
    listed, answer = panes(inner(session))
    if not answer.ok:
        raise DeckError(f"no deck tabs {inner(session)!r} — {_said(answer)}")
    order = _window_order([p for p in listed if p.role in TAB_ROLES])
    tabs = [next(p for p in listed if p.window_id == w and p.role in TAB_ROLES) for w in order]
    for pick in (lambda p: p.window_id == ref, lambda p: p.agent == ref, lambda p: p.window == ref):
        found = next((p for p in tabs if pick(p)), None)
        if found is not None:
            return found, tabs
    raise DeckError(f"no tab {ref!r} in deck {session!r}")


def tab_name(pane: Pane) -> str:
    return pane.agent or pane.window


def _swap(window_id: str, other: str) -> None:
    answer = tmux("swap-window", "-d", "-s", window_id, "-t", other)
    if not answer.ok:
        raise DeckError(f"could not move the tab — {_said(answer)}")


def move_tab(session: str, ref: str, step: int) -> str:
    """Swap a tab with its neighbour. The lead stays first and the terminals stay after the agents."""
    pane, tabs = tab_ref(session, ref)
    name, primary = tab_name(pane), deck_primary(session)
    if pane.role == AGENT and name == primary:
        raise DeckError(f"{name} leads, so it stays the first tab — make another tab lead to move it")
    at = tabs.index(pane)
    to = at + step
    blocked = not 0 <= to < len(tabs) or tabs[to].role != pane.role or tab_name(tabs[to]) == primary
    if blocked:
        side = "left" if step < 0 else "right"
        raise DeckError(f"{name} is as far {side} as it goes: the lead stays first, the terminals last")
    _swap(pane.window_id, tabs[to].window_id)
    return f"moved {name} {'left' if step < 0 else 'right'}"


def make_lead(session: str, ref: str) -> str:
    """Make an agent tab the deck's lead: the primary every new brief names, and the first tab."""
    pane, tabs = tab_ref(session, ref)
    name = tab_name(pane)
    if pane.role != AGENT:
        raise DeckError(f"{name} is a terminal tab, and only an agent leads")
    if name == deck_primary(session):
        return f"{name} leads already"
    problems = _session_options(inner(session), ((PRIMARY_OPTION, name),))
    if problems:
        raise DeckError(problems[0])
    ids = [t.window_id for t in tabs]
    for at in range(ids.index(pane.window_id), 0, -1):
        _swap(ids[at], ids[at - 1])
        ids[at], ids[at - 1] = ids[at - 1], ids[at]
    saved, unreadable = decksave.load(session)
    if not unreadable and saved.tabs and saved.profile == deck_profile(session):
        write_save(session, saved.tabs, saved.terminals)
    return f"{name} leads this deck; tabs opened, resumed or cleared from now on are told so"


def keep_lead(config: Config, name: str) -> str:
    """Write `name` as the primary of the profile this deck runs, the old primary first of its tabs."""
    profile = deck_profile(config.session)
    if profile not in config.profiles:
        raise DeckError("this deck runs no declared profile — save it as one to keep a lead")
    path = home_file()
    try:
        text = path.read_text()
        body = dict(tomllib.loads(text)["profile"][profile])
        was = str(body.get("primary") or "")
        tabs = [str(t) for t in body.get("tabs", []) if t != name]
        body.update(primary=name, tabs=[was, *tabs] if was and was != name else tabs)
        deckplus.write(path, decklaunch.edited(text, set_profile=(profile, body)))
    except (OSError, ValueError, KeyError) as exc:
        raise DeckError(f"could not keep the lead in profile {profile!r} — {exc}") from exc
    return f"profile {profile!r} now opens with {name} as its lead"


#: Registry words of a tab mid-turn or at a prompt: `close` refuses them without `--force`.
CLOSE_REFUSED = ("busy", WAITING)


def window_state(window_id: str) -> str:
    """The word the marks loop last wrote on this window, empty when it wrote none."""
    answer = tmux("show-options", "-wqv", "-t", window_id, STATE_OPTION)
    return answer.out.strip() if answer.ok else ""


def forget_tab(session: str, name: str, role: str) -> tuple[bool, list[str]]:
    """Drop `name` from the deck's save and its session record. Whether the save held it, and problems."""
    problems: list[str] = []
    try:
        decksession.leave(session, name)
    except OSError as exc:
        problems.append(f"could not update the session record — {exc}")
    saved, unreadable = decksave.load(session)
    if unreadable:
        return False, [*problems, *unreadable]
    tabs = [t for t in saved.tabs if not (role == AGENT and t.agent == name)]
    terminals = [t for t in saved.terminals if not (role == TERMINAL and t.name == name)]
    if tabs == saved.tabs and terminals == saved.terminals:
        return False, problems
    return True, [*problems, *write_save(session, tabs, terminals)]


def close_tab(config: Config, ref: str, force: bool) -> tuple[dict, list[str]]:
    """Kill one tab's window, as `sb deck exit` kills every tab's, and drop it from the save.

    Refuses the lead, and a busy or waiting agent unless `force`. Leaves `deck.toml` alone.
    Never types `/exit`: only `tell_rulings` types into a pane. See [[command-deck]].
    """
    session = config.session
    pane, _ = tab_ref(session, ref)
    name = tab_name(pane)
    if pane.role == AGENT and name == deck_primary(session):
        raise DeckError(f"{name} leads this deck, so it stays — make another tab lead to close it")
    state = window_state(pane.window_id) if pane.role == AGENT else ""
    if state in CLOSE_REFUSED and not force:
        raise DeckError(f"{name} is {state} — wait for its turn to end, or close it with --force")
    # A tab closing itself dies with its window, so it forgets itself first.
    own = os.environ.get("TMUX_PANE") == pane.pane_id
    saved, problems = forget_tab(session, name, pane.role) if own else (False, [])
    answer = tmux("kill-window", "-t", pane.window_id)
    if not answer.ok:
        raise DeckError(f"could not close {name} — {_said(answer)}")
    if not own:
        saved, problems = forget_tab(session, name, pane.role)
    profile = deck_profile(session)
    declared = config.profiles.get(profile)
    if pane.role == AGENT and declared is not None and name in declared.order()[0]:
        problems.append(
            f"profile {profile!r} still lists {name}, so a new session of it opens the tab again — "
            f"`sb deck profile edit {profile} --remove {name}` drops it"
        )
    return {"closed": name, "role": pane.role, "state": state, "dropped_from_save": saved}, problems


def _tab_result(act: Callable[[Config], str], notify: bool) -> Result:
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    try:
        said = act(config)
    except DeckError as exc:
        result.ok = False
        said = str(exc)
        result.data = {"error": said}
    else:
        result.data = {"said": said}
    if notify:
        tmux("display-message", said)
    return result


NOTIFY = click.option("--notify", is_flag=True, help="Also show the sentence in the deck's status line.")


@deck.group(name="tab")
def deck_tab() -> None:
    """A tab in the row: make it lead, move it, or close it. A right-click offers lead and move.

        sb deck tab lead sky-boss --keep
        sb deck tab move sky-vault left
        sb deck tab close scratch

    Each acts. NAME is an agent, a terminal tab's name, or a window id. Tabs are
    otherwise locked: tmux's own tab menu, rename and drag-swap are not bound in a deck.
    """


@deck_tab.command(name="lead")
@click.argument("name")
@click.option("--keep", is_flag=True, help="Also write it as the primary of the profile this deck runs.")
@NOTIFY
@emit
def deck_tab_lead(name: str, keep: bool, notify: bool) -> Result:
    """Make NAME the deck's lead, its primary: first in the row, and named in every new brief.

        sb deck tab lead sky-boss

    **This acts**, on tmux and the deck's save; with `--keep`, on `deck.toml` after a
    backup. Agents already running are not told; a tab is when it opens, resumes,
    clears or compacts.
    """

    def act(config: Config) -> str:
        said = make_lead(config.session, name)
        if not keep:
            return said
        lead = deck_primary(config.session)
        return f"{said}; {keep_lead(config, lead)}"

    return _tab_result(act, notify)


@deck_tab.command(name="move")
@click.argument("name")
@click.argument("direction", type=click.Choice(["left", "right"]))
@NOTIFY
@emit
def deck_tab_move(name: str, direction: str, notify: bool) -> Result:
    """Swap NAME with the tab beside it. The lead stays first, the terminals after the agents.

        sb deck tab move sky-vault left

    **This acts**, on tmux only: `swap-window`, which restarts nothing.
    """
    return _tab_result(lambda config: move_tab(config.session, name, -1 if direction == "left" else 1), notify)


@deck_tab.command(name="close")
@click.argument("name")
@click.option("--force", is_flag=True, help="Close it even while its agent is busy or at a prompt.")
@NOTIFY
@emit
def deck_tab_close(name: str, force: bool, notify: bool) -> Result:
    """End NAME's tab and drop it from the deck's save: the undo of `sb deck add`.

        sb deck tab close job-1734

    **This acts**, on tmux and the deck's save. Its window is killed, which ends
    its `claude` as `sb deck exit` ends every tab's. The lead is refused, and a busy
    or waiting agent without `--force`. It never edits `deck.toml`: a tab kept
    with `--keep` stays in the profile, and a warning names the `profile edit`
    that drops it.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    present = has_session(inner(config.session))
    if present is None:
        result.ok = False
        result.data = {"error": "tmux could not be run — is it installed?"}
        return result
    if not present:
        raise click.UsageError(f"no deck tabs {inner(config.session)!r} — nothing to close")
    try:
        tab_ref(config.session, name)
    except DeckError:
        listed, _ = panes(inner(config.session))
        names = sorted({tab_name(p) for p in listed if p.role in TAB_ROLES})
        raise click.UsageError(f"no tab {name!r} in deck {config.session!r} (tabs: {', '.join(names) or 'none'})")
    try:
        data, more = close_tab(config, name, force)
    except DeckError as exc:
        result.ok = False
        result.data = {"error": str(exc)}
        said = str(exc)
    else:
        for problem in more:
            result.warn(problem)
        result.data = data
        said = f"closed {data['closed']}"
    if notify:
        tmux("display-message", said)
    return result


@deck.command(name="layout")
@click.argument("shape", type=click.Choice(LAYOUTS))
@emit
def deck_layout(shape: str) -> Result:
    """Lay the controller window out as `columns`, `stack` or `grid`.

        sb deck layout stack

    **This acts**, on panes and never on what runs in them: it moves and resizes
    panes, so every `claude` keeps its process. A tool pane that has gone is put
    back first. columns: tabs | the panes stacked. stack: tabs over the panes side
    by side. grid: tabs | the panes in columns, two and two until a pane is moved:
    click a title bar, then a pane in the column to send it to.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    present = has_session(config.session)
    if present is None:
        result.ok = False
        result.data = {"error": "tmux could not be run — is it installed?"}
        return result
    if not present:
        raise click.UsageError(f"no deck session {config.session!r} — `sb deck` starts one")
    try:
        _, more = ensure_inner(config.session)
    except DeckError as exc:
        result.ok = False
        result.data = {"error": str(exc)}
        return result
    more += _session_options(config.session, (("mouse", "on"),))
    more += _session_options(inner(config.session), (("mouse", "on"),))
    created, arranged = arrange(config.session, shape, force=True)
    more += dress_sessions(config.session)
    for problem in more + arranged:
        result.warn(problem)
    if arranged:
        result.partial = True
    result.data = {"session": config.session, "layout": shape, "created": ", ".join(created)}
    return result


@deck.group(name="column")
def deck_column() -> None:
    """The deck's right column: which tool panes show, in what order, and which are folded.

        sb deck column show
        sb deck column fold todos
        sb deck column pick

    `show` observes. `fold` and `pick` act: they save the choice under
    `$SB_STATE` and re-lay the column, moving and resizing panes only (a hidden
    pane is closed; it is a read, and showing it again re-runs it). `pick` is
    the chooser the deck opens on M-s; `fold` is what M-c runs on the focused pane.
    `panes = [...]` in `deck.toml` sets the starting order.
    """


def _column_rows(chosen: column_.Column) -> list[dict]:
    return [
        {
            "pane": role,
            "label": column_.LABELS[role],
            "shown": role not in chosen.hidden,
            "folded": chosen.folded(role),
        }
        for role in chosen.order
    ]


def _apply_column(session: str, chosen: column_.Column) -> Result:
    result = Result()
    column_.save(session, chosen)
    present = has_session(session)
    if present:
        _, problems = arrange(session, layout_of(session), force=True)
        for problem in problems:
            result.warn(problem)
        result.partial = bool(problems)
    elif present is None:
        result.warn("tmux could not be run — the choice is saved and applies when the deck next lays out")
    else:
        result.warn(f"no deck session {session!r} — the choice is saved and applies when `sb deck` starts one")
    result.data = _column_rows(chosen)
    return result


@deck_column.command(name="show")
@emit
def deck_column_show() -> Result:
    """The right column's panes in order, each shown or hidden, folded or open.

        sb deck column show

    An observe: it reads the saved choice and changes nothing.
    """
    result = Result()
    config, problems = load()
    chosen, more = column_.load(config.session, config.panes)
    for problem in problems + more:
        result.warn(problem)
    result.data = _column_rows(chosen)
    return result


@deck_column.command(name="fold")
@click.argument("pane")
@emit
def deck_column_fold(pane: str) -> Result:
    """Fold PANE to one line, or unfold it.

        sb deck column fold todos

    **This acts.** A folded pane draws its label and counts in one line (a
    narrow strip in the stack layout), and its neighbours take the room.
    """
    if pane not in column_.TOOLS:
        raise click.UsageError(f"{pane!r} is not a right-column pane — the panes are {', '.join(column_.TOOLS)}")
    config, _ = load()
    chosen, _ = column_.load(config.session, config.panes)
    chosen.collapsed = column_.toggle(chosen.collapsed, pane)
    return _apply_column(config.session, chosen)


@deck_column.command(name="move")
@click.argument("pane")
@click.argument("number", type=click.IntRange(min=1))
@emit
def deck_column_move(pane: str, number: int) -> Result:
    """Move PANE to the end of grid column NUMBER, counted from the left.

        sb deck column move messages 2

    **This acts.** One past the last column makes a new one. The choice is saved
    and overrides the profile's `columns`. Clicking a title bar in the deck does
    the same with the mouse.
    """
    if pane not in column_.TOOLS:
        raise click.UsageError(f"{pane!r} is not a right-column pane — the panes are {', '.join(column_.TOOLS)}")
    config, _ = load()
    chosen, _ = column_.load(config.session, config.panes)
    try:
        chosen.columns = column_.place(grid_of(config.session, config, chosen), pane, number)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    return _apply_column(config.session, chosen)


@deck_column.command(name="pick")
@emit
def deck_column_pick() -> Result:
    """Choose the right column's panes, their order and their folding, on a terminal.

        sb deck column pick

    **This acts** when you press Enter: the choice is saved and the column re-laid.
    q or Esc leaves with nothing changed. The deck opens this in a popup on M-s.
    """
    from rich.console import Console

    from skyboss import keys
    from skyboss.output import THEME

    if not has_terminal():
        raise click.UsageError("pick needs a terminal — use `sb deck column fold`, or M-s inside the deck")
    config, _ = load()
    chosen, _ = column_.load(config.session, config.panes)
    with keys.reader() as wait_for:
        picked = column_.pick(chosen, Console(theme=THEME, highlight=False), wait_for)
    if picked is None:
        result = Result()
        result.data = _column_rows(chosen)
        result.warn("cancelled — nothing changed")
        return result
    return _apply_column(config.session, picked)


def reload_session(config: Config) -> Result:
    """Dress a running deck again and reopen its tool panes and marks loop. Agent tabs are untouched."""
    result = Result()
    chosen, more = column_.load(config.session, config.panes)
    listed, _ = panes(config.session)
    window_id = controller(listed) or ""
    roles = {p.role: p.pane_id for p in listed if p.window_id == window_id and p.role in TOOL_ROLES}
    cycling = [role for role in chosen.shown if role in roles]
    more += _session_options(config.session, ((HIDDEN_OPTION, ",".join(TOOL_ROLES)),))
    _, waited = _await_closed(config.session, window_id, dict(roles), cycling, [])
    stuck = [role for role in cycling if any(role in line for line in waited)]
    for role in stuck:
        more.append(f"the {role} pane predates reload and kept running — press q in it, then `sb deck reload` again")
    created, arranged = arrange(config.session, layout_of(config.session), force=True)
    marks = restart_marks(config.session)
    more += arranged + dress_sessions(config.session) + marks
    for problem in more:
        result.warn(problem)
    result.partial = bool(stuck or arranged or marks)
    result.data = {"session": config.session, "restarted": ", ".join(created), "kept": ", ".join(stuck)}
    return result


def reload_keeping_sizes(config: Config) -> list[str]:
    """`reload_session` for an attach. It rebuilds the panes, so the sizes dragged before it go back after."""
    window = controller(panes(config.session)[0]) or ""
    before = tmux("display-message", "-p", "-t", window, "#{window_layout}")
    warnings = reload_session(config).warnings
    if before.ok and before.out.strip():
        answer = tmux("select-layout", "-t", window, before.out.strip())
        if not answer.ok:
            warnings.append(f"the deck reloaded but its pane sizes could not be put back — {_said(answer)}")
    return warnings


@deck.command(name="reload")
@emit
def deck_reload() -> Result:
    """Re-apply the deck's settings and restart its tool panes on this sky.boss's code.

        sb deck reload

    **This acts**, and kills nothing: the bars, keys and colours are set again,
    and each tool pane and the marks loop is asked to close itself and is then
    opened fresh. Agent tabs are untouched. A pane from before round 5 of [[command-deck]] cannot be
    asked, so it is named in the result: press q in it, then run this again.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    present = has_session(config.session)
    if present is None:
        result.ok = False
        result.data = {"error": "tmux could not be run — is it installed?"}
        return result
    if not present:
        raise click.UsageError(f"no deck session {config.session!r} — `sb deck` starts one")
    reloaded = reload_session(config)
    for problem in reloaded.warnings:
        result.warn(problem)
    result.partial = reloaded.partial
    result.data = reloaded.data
    return result


@deck.command(name="marks")
@click.option(
    "--every",
    type=click.IntRange(min=1),
    default=None,
    metavar="SECONDS",
    help="Keep writing every N seconds until the deck is gone. The deck starts one such loop itself.",
)
@click.option("--ticks", type=click.IntRange(min=1), default=None, metavar="N", help="With --every: stop after N.")
@emit
def deck_marks(every: int | None, ticks: int | None) -> Result:
    """Write each tab's session state onto its tmux window, for the tab row to draw.

        sb deck marks
        sb deck marks --every 3

    **This acts**: it sets the `@sb-state` window option on the deck's own tabs,
    and nothing else. One loop serves the whole deck and writes only what
    changed; the tab row's right end says when it last wrote.
    """
    if ticks is not None and every is None:
        raise click.UsageError("--ticks needs --every — a single write already stops after one")
    config, problems = load()
    written: dict[str, str] = {}
    if every is None:
        result = marks_once(config.session, written)
        for problem in problems:
            result.warn(problem)
        return result

    coloured: dict[str, str] = {}
    own = str(os.getpid())
    # A loop killed mid-line leaves its last frame behind.
    _session_options(inner(config.session), ((MARKS_PID_OPTION, own), (WIRE_OPTION, "")))
    wires = Wires(config.session)
    count = 0
    try:
        swept = time.monotonic()
        sweep: subprocess.Popen | None = None
        while ticks is None or count < ticks:
            count += 1
            if time.monotonic() - swept >= SWEEP_EVERY:
                swept = time.monotonic()
                sweep = start_sweep(sweep)
            owner = _marks_owner(config.session)
            if not has_session(inner(config.session)) or (owner is not None and str(owner) != own):
                break
            marks_once(config.session, written, colours=coloured, wires=wires, stale_after=config.todo_stale)
            if ticks is not None and count >= ticks:
                break
            SLEEP(every)
    finally:
        wires.stop()
    raise click.exceptions.Exit(0)


@deck.command(name="scroll")
@emit
def deck_scroll() -> Result:
    """Show the tab row's scrollbar if the tabs overflow, and hide it if not.

        sb deck scroll

    **This acts**, on the deck's own tab bar. tmux scrolls the tabs to keep the
    current one in view; this draws where that view sits. The deck runs it on a
    resize or a tab change, so it is rarely typed.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    if not has_session(inner(config.session)):
        result.ok = False
        result.data = {"error": f"no deck tabs {inner(config.session)!r} — `sb deck` starts them"}
        return result
    for problem in scroll_once(config.session):
        result.degrade(problem)
    shown = tmux("show-options", "-v", "-t", scope(inner(config.session)), SCROLLBAR_OPTION)
    result.data = {"overflowing": shown.ok and bool(shown.out.strip())}
    return result


@deck.command(name="save")
@emit
def deck_save() -> Result:
    """Save each open tab's session, so `sb deck --session` resumes this deck's tabs.

        sb deck save

    **This acts**, on sky.boss's own state. The marks loop saves as it goes, so a
    reboot loses nothing, but it never forgets a tab; this writes exactly the open
    tabs, which is how a closed tab leaves the save. `sb deck exit` does the same.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    if not has_session(inner(config.session)):
        raise click.UsageError(f"no deck tabs {inner(config.session)!r} — nothing to save")
    tabs, more = save_now(config.session)
    for problem in more:
        result.degrade(problem)
    result.data = [{"agent": tab.agent, "session": tab.id, "cwd": tab.cwd} for tab in tabs]
    return result


@deck.command(name="exit")
@emit
def deck_exit() -> Result:
    """Save the tabs, then end the deck: stop its marks loop and kill its two tmux sessions.

        sb deck exit

    **This acts, and it kills the whole deck;** `sb deck tab close` kills one tab. Every
    `claude` in a tab ends with its session, and `sb deck --session` resumes it.
    Nothing outside the deck's two sessions is touched. Ctrl-Q or the ✕ in the deck's bar asks first, then runs this.
    """
    config, problems = load()
    result = Result()
    for problem in problems:
        result.warn(problem)
    present = [name for name in (inner(config.session), config.session) if has_session(name)]
    if not present:
        raise click.UsageError(f"no deck session {config.session!r} — nothing to end")
    agents = agent_count(config.session) if inner(config.session) in present else 0
    saved: list[decksave.Tab] = []
    if inner(config.session) in present:
        saved, more = save_now(config.session)
        for problem in more:
            result.warn(problem)
    stopped = stop_marks(config.session)
    ended, failed = end_sessions(present)
    for name, why in failed:
        result.degrade(f"could not end {name!r} — {why}")
    result.data = {"ended": ", ".join(ended), "agents": agents, "marks": stopped, "saved": len(saved)}
    return result


def stop_marks(session: str) -> str:
    """Stop the marks loop, if one is live. Its pid, or empty."""
    import signal

    pid = _marks_owner(session)
    if pid is None:
        return ""
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return ""
    return str(pid)


def restart_marks(session: str) -> list[str]:
    """Put the marks loop on this sky.boss's code, waiting for the old one to leave."""
    stop_marks(session)
    waited = 0.0
    while _marks_owner(session) is not None:
        if waited >= HIDE_WAIT:
            return ["the marks loop kept running on its old code — `sb deck reload` again"]
        _sleep(HIDE_POLL)
        waited += HIDE_POLL
    return start_marks(session)


def end_sessions(names: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Kill exactly these sessions, the tabs first. Only `close_tab` kills less: one window."""
    ended: list[str] = []
    failed: list[tuple[str, str]] = []
    for name in names:
        answer = tmux("kill-session", "-t", f"={name}")
        if answer.ok:
            ended.append(name)
        else:
            failed.append((name, _said(answer)))
    return ended, failed


@deck.command(name="messages")
@click.option(
    "--refresh",
    type=click.IntRange(min=1),
    default=None,
    metavar="SECONDS",
    help="Stay resident and re-read every N seconds. Off a terminal, one NDJSON envelope per tick.",
)
@click.option(
    "--ticks",
    type=click.IntRange(min=1),
    default=None,
    metavar="N",
    help="With --refresh: stop after N refreshes and exit 0.",
)
@click.option(
    "--screen",
    is_flag=True,
    help="With --refresh: redraw on the alternate screen, as the deck's own panes do.",
)
@click.option(
    "--session", "session_name", default="", metavar="NAME", help="Read this deck session, running or stopped."
)
@click.option("--all", "every", is_flag=True, help="Every live session's messages, whichever deck it is in.")
@emit
def deck_messages(refresh: int | None, ticks: int | None, screen: bool, session_name: str, every: bool) -> Result:
    """Messages this deck session's tabs received, newest last.

        sb deck messages
        sb deck messages --session sb-core-2
        sb deck messages --all

    An observe. One row per message a tab of this session received after it joined
    the session: when, sender → receiver, and the first line. The last 50, read from
    each tab's transcript; one that cannot be read is counted in a warning. A message
    to or from another deck is not shown, and is counted.
    """
    config, _ = load()
    session = session_name or config.session
    if session_name:
        _known_session(session_name)
    pane = DeckPane(session, lambda row: bool(row.get("from_agent") or row.get("to_agent")), scroll=True, role=MESSAGES)
    # Colour only where the deck paints the ground: in its pane, not in whatever terminal ran this.
    paint = bool(refresh and screen)
    if every:
        once = functools.partial(messages_result, place=placement, paint=paint)
    else:
        once = functools.partial(session_messages, session, paint=paint, pane=pane if refresh and screen else None)
    return _resident("deck messages", once, refresh, ticks, screen, keep_last("message(s)", pane), pane)


@dataclass
class SavedTabs:
    """A stopped session's saved tabs, answering as the provider `messages` reads, so their transcripts are read."""

    sessions: list
    provider: str = "claude"

    def scan(self) -> agents_.Scan:
        return agents_.Scan(self.provider, list(self.sessions), present=True, read=len(self.sessions))


def _epoch(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp() if stamp else None
    except ValueError:
        return None


def session_messages(session: str, paint: bool = False, pane: DeckPane | None = None) -> Result:
    """The messages SESSION's tabs received after joining it. One to or from another deck is counted, not drawn.

    `pane` takes the count for its last line; anywhere else it is a warning. A stopped session is
    read from its saved tabs, and with no live sender to verify it cannot tell which deck sent one.
    """
    record = decksession.load(session)
    others: set[str] = set()
    if has_session(inner(session)):

        def place(sessions: list) -> dict[str, tuple[str, int]]:
            parent_of = parents()
            for name in running_decks():
                if name != session:
                    others.update(placement_in(name, sessions, parent_of))
            return placement_in(session, sessions, parent_of)

        result = messages_result(place=place, paint=paint)
    else:
        tabs = decksave.load(session)[0].tabs
        found = [agents_.Session("claude", tab.id, tab.agent, tab.cwd) for tab in tabs]
        placed = {tab.id: (tab.agent, n) for n, tab in enumerate(tabs)}
        result = messages_result(adapters=[SavedTabs(found)], place=lambda _: placed, paint=paint)
    rows = result.data if isinstance(result.data, list) else []
    kept, crossed = [], 0
    for row in rows:
        to_here, from_here = bool(row.get("to_agent")), bool(row.get("from_agent"))
        when = _epoch(str(row.get("at") or ""))
        since = decksession.joined_at(record, str(row.get("to_agent") or row.get("from_agent") or ""))
        current = when is None or when >= since
        if to_here and row.get("from_session") not in others and current:
            kept.append(row)
        elif current and (to_here or (from_here and row.get("to_session"))):
            crossed += 1
    if pane is not None:
        pane.crossed = crossed
    elif crossed:
        result.warn(f"{crossed} message(s) to or from another deck not shown — `sb deck messages --all` shows them")
    if rows and not kept:
        result.warn(f"no messages to the tabs of deck session {session!r} since they joined it")
    result.data = kept
    result.view = messages_view(kept) if kept else None
    return result


@deck.command(name="message")
@click.argument("key")
@click.option("--page", is_flag=True, help="On a terminal, read it in a pager (q closes), as the deck's popup does.")
@emit
def deck_message(key: str, page: bool) -> Result:
    """One message whole: who sent it, to whom, when, and the full body.

        sb deck message <key>

    An observe. KEY is the `key` a row of `sb --json deck messages` carries;
    clicking a row in the AGENT COMMUNICATIONS pane opens this in a popup.
    """
    result = message_result(key, place=placement)
    if page and result.ok and has_terminal() and not _as_json():
        _page(result.data)
        raise click.exceptions.Exit(0)
    return result


def _page(data: dict) -> None:
    """The message through `less -R`, or printed and held for a key when there is no less."""
    import io

    from rich.console import Console

    from skyboss import messages as messages_
    from skyboss.output import THEME

    width = shutil.get_terminal_size().columns
    buffer = io.StringIO()
    Console(
        file=buffer, theme=THEME, highlight=False, force_terminal=True, color_system="truecolor", width=width
    ).print(messages_.page(data))
    less = shutil.which("less")
    if less:
        # `-+F`: an operator's LESS may quit at once on a short page, which would close the popup unread.
        subprocess.run([less, "-R", "-c", "-+F", "-Pq closes"], input=buffer.getvalue(), text=True, env=child_env())
        return
    sys.stdout.write(buffer.getvalue() + "\n(any key closes)")
    sys.stdout.flush()
    with keys_.reader() as wait_for:
        while wait_for(60.0) is None:
            pass


def keep_last(noun: str, pane: DeckPane | None = None) -> Callable[[Result, int], tuple[Result, str]]:
    """The newest `keep` rows, or `keep` rows ending `pane.offset` back from them, with a line saying where."""

    def fit(result: Result, keep: int) -> tuple[Result, str]:
        rows = result.data
        offset = pane.within(len(rows), keep) if pane is not None else 0
        end = len(rows) - offset
        start = max(0, end - keep)
        shown = replace(result, data=rows[start:end])
        if pane is not None:
            pane.rows = shown.data
        if pane is None:
            return shown, f"{start} earlier {noun} not shown — the newest {keep} fit"
        if offset:
            return shown, f"↑ {offset} back · {start} earlier"
        return shown, f"{start} earlier" if start else ""

    return fit


class DeckPane(resident_.Control):
    """A deck tool pane's view state: the outside toggle and the scroll, read from the deck session.

    The pane reads its session's options each frame and writes none: a shortcut
    sets an option, and the pane adopts it. Its own keys move only its own offset.
    """

    def __init__(
        self,
        session: str,
        keeps: Callable[[dict], bool],
        *,
        scroll: bool = False,
        top: bool = False,
        role: str = "",
    ) -> None:
        self.session = session
        self.role = role
        self.head = "sb.deck.head"
        # MESSAGES and DECISIONS open a clicked row in a popup, and QUEUE unfolds one; `rows` and
        # `lines` are what the last frame drew, and `open` is the sessions QUEUE has unfolded.
        self.clicks = bool(role)
        self.hover = bool(role)
        self.mouse = resident_.Hover()
        self.moving = ""
        self.hint = ""
        self.open: set[str] = set()
        self.pad = 1
        self.title = column_.LABELS.get(role, "")
        self.rows: list[dict] = []
        self.lines: list[str] = []
        self.fold = False
        self.keeps = keeps
        self.counted = scroll
        self.wheel = scroll
        # A top-anchored pane scrolls by its own keys only; M-u and M-e belong to MESSAGES.
        self.top = top
        self.offset = 0
        self.page = 10
        self.total = 10**6
        self.hide = False
        self.hidden = 0
        # MESSAGES: how many messages crossed to or from another deck, held back from the pane.
        self.crossed = 0
        self.seq: str | None = None

    def poll(self) -> None:
        answer = tmux("show-options", "-t", scope(self.session))
        options = session_options(answer.out) if answer.ok else {}
        self.hide = bool(options.get(HIDE_OPTION))
        self.moving = options.get(MOVING_OPTION, "")
        self.fold = bool(self.role) and self.role in options.get(FOLDED_OPTION, "").split(",")
        if self.role and self.role in options.get(HIDDEN_OPTION, "").split(","):
            raise resident_.Leave
        seq = options.get(SCROLL_SEQ_OPTION, "")
        if self.seq is not None and seq != self.seq and not self.top:
            self.move("pgup" if options.get(SCROLL_OPTION) == "older" else "end")
        self.seq = seq

    def shape(self, result: Result) -> Result:
        self.poll()
        self.hidden = 0
        if not isinstance(result.data, list):
            return result
        shaped = result
        if self.hide:
            kept = [row for row in result.data if self.keeps(row)]
            self.hidden = len(result.data) - len(kept)
            shaped = replace(result, data=kept)
        if self.role == QUEUE:
            rows = unfolded(shaped.data, self.open)
            self.rows = rows
            return replace(shaped, data=rows, view=view_of(rows) if rows else shaped.view)
        if self.role == DECISIONS:
            shaped = replace(shaped, data=held_placed(shaped.data, HELD_FOLD in self.open))
        if self.role in (TODOS, DECISIONS, WATCHERS) and shaped.view:
            # The band names the pane, so its one column needs no heading of its own.
            columns = [{**column, "label": ""} for column in shaped.view["columns"]]
            return replace(shaped, view={**shaped.view, "columns": columns})
        return shaped

    def note(self) -> str:
        # Information, so the footer and not a warning; the count stays so hidden never reads as none.
        notes = [f"{self.hidden} outside hidden · {SHORTCUTS['outside']} shows"] if self.hidden else []
        notes += [f"{self.crossed} to or from another deck, not shown"] if self.crossed else []
        return " · ".join(notes)

    def folded(self) -> bool:
        return self.fold

    def shared_clock(self) -> bool:
        # Every deck pane refreshes together; the outer bar's footer draws the one clock.
        return True

    def summary(self, result: Result | None) -> str:
        if result is None:
            return f"{column_.LABELS.get(self.role, self.role)} · nothing has run yet"
        rows = result.data if isinstance(result.data, list) else []
        return column_.summary(self.role, rows, ok=result.ok, note=self.note())

    def band_place(self) -> str:
        if self.moving:
            return "moving · click a column" if self.moving == self.role else "click to send here"
        if self.role == WATCHERS:
            return " · ".join(word for word in (self.hint or self.place, f"{SHORTCUTS['watchers']} pick") if word)
        return self.hint or self.place

    def picks_watchers(self, x: int, y: int) -> bool:
        """Whether a click opens the watcher picker: WATCHERS' title, past its label in the grid, or a note row."""
        if self.role != WATCHERS or self.moving:
            return False
        if self.on_title(y):
            # In the grid the label itself picks the pane up, as every other title does.
            return layout_of(self.session) != GRID or x > self.pad + len(self.title) + 2
        row = clicked_row(self.lines, self.rows, y)
        return row is not None and row.get("kind") == "note"

    def on_title(self, y: int) -> bool:
        """Whether screen line `y` (one-based) is this pane's title bar."""
        if self.fold:
            return y == 1
        return 1 <= y <= len(self.lines) and self.lines[y - 1].strip().startswith(self.title)

    def picked_up(self) -> bool:
        """Pick this pane up, or put it down if it is up. Outside the grid, say where it works."""
        if layout_of(self.session) != GRID:
            self.hint = f"{SHORTCUTS['layout']} to grid to move"
            return True
        target = ("-t", scope(self.session))
        if self.moving == self.role:
            tmux("set-option", "-u", *target, MOVING_OPTION)
            self.moving = ""
        else:
            tmux("set-option", *target, MOVING_OPTION, self.role)
            self.moving = self.role
        return True

    def lights(self, y: int) -> bool:
        """Whether a click on screen line `y` would do something to a row."""
        row = clicked_row(self.lines, self.rows, y)
        if row is None:
            return False
        if self.role == QUEUE:
            return bool(row.get("id") and row.get("jobs"))
        if self.role == WATCHERS:
            return row.get("kind") == "note"
        return bool(row.get("key")) or (self.role == DECISIONS and row.get("kind") in (todos_.HELD, "ask", "item"))

    def lit(self) -> int:
        y = self.mouse.now()
        return y if y and self.lights(y) else 0

    def on_key(self, key: str) -> bool:
        over = keys_.hovered(key)
        if over is not None:
            return self.mouse.see(over[1] if self.lights(over[1]) else 0)
        cell = keys_.clicked(key)
        if cell is not None:
            self.poll()
            self.hint = ""
            if self.moving and self.moving != self.role:
                send_pane(self.session, self.moving, self.role)
                self.moving = ""
                return True
            if self.picks_watchers(*cell):
                _open_popup(watchers_popup_argv())
                return False
            if self.role and self.title and (self.moving == self.role or self.on_title(cell[1])):
                return self.picked_up()
            row = clicked_row(self.lines, self.rows, cell[1])
            if self.role == QUEUE:
                return row is not None and self.toggle(row)
            if self.clicks and row is not None and row.get("key"):
                open_message(row["key"])
            elif self.role == DECISIONS and row is not None:
                return self.decision_click(row)
            return False
        return self.wheel and self.move(key)

    def decision_click(self, row: dict) -> bool:
        """What a click on a HUMAN DECISIONS row does, by the row's kind. Whether to redraw."""
        kind, ask, agent = row.get("kind"), row.get("ask"), str(row.get("agent") or "")
        if kind == todos_.HELD:
            self.open ^= {HELD_FOLD}
            return True
        if kind == "ask" and ask == todos_.PROSE:
            deckasks.drop(self.session, agent, (todos_.PROSE,))
            return True
        if kind == "ask":
            window_id = locate(agent, self.session)
            if window_id is not None:
                focus(self.session, window_id)
            return False
        if kind != "item":
            return False
        if ask == todos_.NOTICE and not row.get("done"):
            todos_.close_action(self.session, agent, int(row["n"]), "dismissed")
            return True
        opens = open_action if ask == todos_.ACTION and not row.get("done") else open_decision
        opens(agent, int(row["n"]), self.session)
        return False

    def toggle(self, row: dict) -> bool:
        """Unfold a queue row's background jobs, or fold them. Whether anything changed."""
        ident = str(row.get("id") or "")
        if not ident or not row.get("jobs"):
            return False
        self.open ^= {ident}
        return True

    def framed(self, lines: list[str]) -> None:
        self.lines = lines

    def move(self, key: str) -> bool:
        steps = {"up": 1, "down": -1, "wheelup": 3, "wheeldown": -3, "pgup": self.page, "pgdn": -self.page}
        if self.top:
            # Counted from the top: down reveals later rows, Home returns.
            steps = {name: -step for name, step in steps.items()}
        was = self.offset
        if key == ("home" if self.top else "end"):
            self.offset = 0
        elif key == ("end" if self.top else "home"):
            self.offset = 10**6
        elif key in steps:
            self.offset = max(0, self.offset + steps[key])
        # Clamped here, against the last drawing, so `down` at the top moves at once.
        self.offset = min(self.offset, max(0, self.total - self.page))
        return self.offset != was

    def within(self, total: int, keep: int) -> int:
        """The offset to draw with `keep` rows of `total`. Read-only: the fit tries several `keep`s."""
        self.total, self.page = total, max(1, keep)
        return min(self.offset, max(0, total - keep))


def session_options(text: str) -> dict[str, str]:
    """`show-options` output as a mapping, unquoted as tmux quoted it (an empty value prints as `''`)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        try:
            words = shlex.split(value)
        except ValueError:
            words = [value.strip()]
        out[name] = words[0] if words else ""
    return out


def clicked_row(lines: list[str], rows: list[dict], y: int) -> dict | None:
    """The table row drawn on screen line `y` (one-based), or None.

    A deck table is its header, a rule of `─`, then one line per row, so rows count from the line
    after the first all-rule line; the top band starts `┌` and is never taken for it.
    """
    rule = next((i for i, line in enumerate(lines) if line.strip() and set(line.strip()) == {"─"}), None)
    if rule is None:
        return None
    index = y - 1 - (rule + 1)
    return rows[index] if 0 <= index < len(rows) else None


#: How long a popup waits on one draw before its caller gets to look again, seconds.
POPUP_WAIT = 60.0
#: The message popup: room for a message to read, with the deck still in view around it.
POPUP_SIZE = ("60%", "50%")
#: What a DeckPane's `open` holds while HUMAN DECISIONS shows its held rows.
HELD_FOLD = "held"


def message_popup_argv(key: str) -> list[str]:
    """`display-popup` reading one message."""
    sb = shlex.quote(str(PROJECT_ROOT / "sb"))
    return popup_argv(" message ", f"exec {sb} deck message --page {shlex.quote(key)}")


#: A decision or action popup's width in cells, border included; its height fits what it shows.
ASK_POPUP_WIDTH = 64
#: Rows an action popup keeps spare for a note only known once it opens.
ASK_POPUP_SPARE = 4


def ask_popup_size(lines: list[tuple[str, str]], spare: int = 0) -> tuple[str, str]:
    """A popup just big enough for `lines`: the border, the lines, a blank foot row and `spare`."""
    return str(ASK_POPUP_WIDTH), str(len(lines) + 3 + spare)


def decision_popup_argv(agent: str, n: int, item: todos_.Item | None = None) -> list[str]:
    """`display-popup` offering one decision's choices, sized to them when the item is known."""
    sb = shlex.quote(str(PROJECT_ROOT / "sb"))
    size = ask_popup_size(ruling_screen(agent, n, item, ASK_POPUP_WIDTH - 2)) if item else POPUP_SIZE
    return popup_argv(f" decision · {agent} ", f"exec {sb} deck decide rule {shlex.quote(agent)} {n}", size)


def held_placed(rows: list[dict], unfolded_: bool) -> list[dict]:
    """HUMAN DECISIONS' rows: held folds to its one foot line, and unfolded it leads, in reach of a click."""
    rest = [row for row in rows if row.get("kind") not in (todos_.HELD, "held-row")]
    head = [row for row in rows if row.get("kind") == todos_.HELD]
    if not unfolded_:
        return [*rest, *head]
    return [*head, *(row for row in rows if row.get("kind") == "held-row"), *rest]


def action_popup_argv(agent: str, n: int, item: todos_.Item | None = None) -> list[str]:
    """`display-popup` showing one action's exact command, sized to it when the item is known."""
    sb = shlex.quote(str(PROJECT_ROOT / "sb"))
    lines = action_screen(agent, n, item, deckasks.Seen(), ASK_POPUP_WIDTH - 2) if item else []
    size = ask_popup_size(lines, ASK_POPUP_SPARE) if item else POPUP_SIZE
    return popup_argv(f" action · {agent} ", f"exec {sb} deck decide act {shlex.quote(agent)} {n}", size)


def popup_argv(title: str, command: str, size: tuple[str, str] = POPUP_SIZE) -> list[str]:
    """`display-popup` on the void the deck paints, so agent hues stay legible, in a light rounded border."""
    style = theme.tmux_styles()
    width, height = size
    return [
        "display-popup",
        "-E",
        "-b",
        "rounded",
        "-w",
        width,
        "-h",
        height,
        "-s",
        style["pane"],
        "-S",
        style["border"],
        "-T",
        f"#[{style['popup-title']}]{title}",
        command,
    ]


def open_message(key: str) -> None:
    _open_popup(message_popup_argv(key))


def open_decision(agent: str, n: int, session: str = "") -> None:
    _open_popup(decision_popup_argv(agent, n, _ask_item(session, agent, n)))


def open_action(agent: str, n: int, session: str = "") -> None:
    _open_popup(action_popup_argv(agent, n, _ask_item(session, agent, n)))


def _ask_item(session: str, agent: str, n: int) -> todos_.Item | None:
    """Decision or action N on AGENT's list, None when it cannot be read (the popup then takes a default size)."""
    todo = todos_.load(session, agent, todos_.DECISIONS) if session else None
    return todo.items[n - 1] if todo is not None and 1 <= n <= len(todo.items) else None


def _open_popup(argv: list[str]) -> None:
    """Open the popup and return at once: the pane keeps drawing while the operator reads."""
    try:
        subprocess.Popen(
            ["tmux", *argv],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env(),
            start_new_session=True,
        )
    except OSError:
        pass


def keep_first(noun: str) -> Callable[[Result, int], tuple[Result, str]]:
    """The first `keep` rows, with a line counting the rest. The queue sorts `waiting` first."""

    def fit(result: Result, keep: int) -> tuple[Result, str]:
        rows = result.data
        return replace(result, data=rows[:keep]), f"{len(rows) - keep} more {noun}"

    return fit


def keep_from_top(noun: str, pane: DeckPane) -> Callable[[Result, int], tuple[Result, str]]:
    """`keep` rows starting `pane.offset` down from the top, with a line saying where."""

    def fit(result: Result, keep: int) -> tuple[Result, str]:
        rows = result.data
        start = pane.within(len(rows), keep)
        below = max(0, len(rows) - start - keep)
        shown = replace(result, data=rows[start : start + keep])
        # The held line stays at the foot however far the rows run, or a short pane would hide it.
        if below and keep > 1 and isinstance(rows[-1], dict) and rows[-1].get("kind") == todos_.HELD:
            shown = replace(result, data=[*rows[start : start + keep - 1], rows[-1]])
        pane.rows = shown.data
        if start:
            return shown, f"↓ {start} down · {below} below" if below else f"↓ {start} down"
        return shown, f"{below} below" if below else ""

    return fit


def _resident(
    source: str,
    once: Callable[[], Result],
    refresh: int | None,
    ticks: int | None,
    screen: bool,
    fit: Callable[[Result, int], tuple[Result, str]],
    control: resident_.Control | None = None,
) -> Result:
    """One read, or the same read on a cadence — `sb data`'s resident path, shared.

    The deck's panes take `--screen`: a pane the operator drags to a new size
    must redraw whole, not leave the old inline frames above the new one. On
    that screen `fit` trims rows to the height, counting what it left out;
    `--json` and a pipe always carry every row.
    """
    if ticks is not None and refresh is None:
        raise click.UsageError("--ticks needs --refresh — a single read already stops after one")
    if refresh is not None:
        from skyboss import output

        if _as_json() or not output.stdout_is_terminal():
            output.resident_ndjson(once, refresh, runs=ticks)
        else:
            resident_.reside(
                source,
                refresh,
                once,
                screen=screen,
                runs=ticks,
                fit=fit,
                fill=screen,
                control=control if screen else None,
            )
        raise click.exceptions.Exit(0)
    return once()


# ============================================================================
# The queue — who is waiting on the operator
# ============================================================================


def parents(proc: Path = Path("/proc")) -> dict[int, int]:
    """Every process's parent, read from `/proc/<pid>/stat`. Empty when there is no `/proc`."""
    out: dict[int, int] = {}
    try:
        entries = list(proc.iterdir())
    except OSError:
        return out
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        # Field 4, read after the last `)` because the comm may contain one.
        fields = stat[stat.rfind(")") + 2 :].split()
        if len(fields) > 1 and fields[1].isdigit():
            out[int(entry.name)] = int(fields[1])
    return out


def tree(root: int, parent_of: dict[int, int]) -> list[int]:
    """`root` and every descendant, breadth first. A pane may run `claude` through a shell."""
    children: dict[int, list[int]] = {}
    for pid, ppid in parent_of.items():
        children.setdefault(ppid, []).append(pid)
    seen = [root]
    for pid in seen:
        seen.extend(c for c in sorted(children.get(pid, [])) if c not in seen)
    return seen


def _row(
    where: str, window: str, status: str, session, pid: int, now: datetime, colour: str = "", primary: bool = False
) -> dict:
    started = session.started if session else None
    state = STATES.get(status, status)
    return {
        "where": where,
        "window": window,
        "window_parts": [[window, colour or None]] + ([[PRIMARY_MARK, colour or None]] if primary else []),
        "primary": primary,
        "state": state,
        "state_parts": [[state, "sb.warn" if status == WAITING else "sb.accent" if status == "busy" else None]],
        "status": status,
        "for": session.waiting_for if session and status == WAITING else "",
        "name": session.name if session else "",
        "up": ago((now - started).total_seconds()) if started else "",
        "cwd": session.cwd if session else "",
        "pid": pid,
        "id": session.id if session else "",
        "started": started.isoformat() if started else "",
        "bg": "",
        "jobs": [],
    }


def spawned_by(rows: list[dict], parent_of: dict[int, int]) -> dict[str, str]:
    """Session id → the deck tab's session that started it: by process tree, else by a scratch path.

    A new tmux server cuts the process chain, so the path is what links those. A session
    with neither, a scheduler's for one, has no owner and stays where it was.
    """
    tabs = {row["pid"]: row["id"] for row in rows if row["where"] == "deck" and row["id"]}

    def top_tab(pid: int) -> str:
        found, seen = "", {pid}
        while (pid := parent_of.get(pid, 0)) > 1 and pid not in seen:
            seen.add(pid)
            found = tabs.get(pid, found)
        return found

    owners = {ident for pid, ident in tabs.items() if not top_tab(pid)}
    out: dict[str, str] = {}
    for row in rows:
        if row["id"] and row["id"] not in owners:
            named = [ident for ident in background.IDENT.findall(row["cwd"]) if ident in owners]
            owner = top_tab(row["pid"]) or next(iter(named), "")
            if owner:
                out[row["id"]] = owner
    return out


def spawned_jobs(rows: list[dict], spawned: dict[str, str], now: datetime) -> dict[str, list[background.Job]]:
    """Owner id → the sessions it spawned, live first, then those that ended a moment ago."""
    from skyboss import messages as messages_

    jobs: dict[str, list[background.Job]] = {}
    for row in rows:
        if row["id"] in spawned:
            label = f"{row['name'] or row['id'][:8]} · {row['state']}"
            jobs.setdefault(spawned[row["id"]], []).append(background.Job(background.SESSION, label, row["up"]))
    owners = {row["id"] for row in rows if row["where"] == "deck" and row["id"] and row["id"] not in spawned}
    live = {row["id"] for row in rows}
    gone = background.ended(owners, live, messages_.projects_dir(), now.timestamp())
    for owner, found in gone.items():
        jobs.setdefault(owner, []).extend(found)
    return jobs


def with_jobs(
    row: dict, parent_of: dict[int, int], proc: Path, now: datetime, spawned: list[background.Job] | None = None
) -> dict:
    """`row` with what its session has running beside it, which a click on it unfolds."""
    if not row["id"]:
        return row
    from skyboss import messages as messages_

    found = background.subagents(row["cwd"], row["id"], messages_.projects_dir(), now.timestamp())
    found += spawned or []
    found += background.shells(row["pid"], parent_of, proc)
    count = background.counted(found)
    return {**row, "bg": f"▸ {count}" if count else "", "jobs": [job.to_dict() for job in found]}


def unfolded(rows: list[dict], opened: set[str]) -> list[dict]:
    """The queue's rows, each session in `opened` followed by a row per background job."""
    out: list[dict] = []
    for row in rows:
        if row["id"] not in opened or not row["jobs"]:
            out.append(row)
            continue
        out.append({**row, "bg": row["bg"].replace("▸", "▾")})
        out += [_job_row(job) for job in row["jobs"]]
    return out


def _job_row(job: dict) -> dict:
    window = f"  ↳ {job['kind']}"
    blank = {key: "" for key in (*INLINE, *HIDDEN)}
    return {
        **blank,
        "window": window,
        "window_parts": [[window, "sb.muted"]],
        "state_parts": [["", None]],
        "name": job["label"],
        "up": job["age"],
        "jobs": [],
    }


# The deck's word for each registry word, most active first: the order AGENT LIST sorts in.
# `shell` is Claude Code's own word for a session running a shell command; `unregistered`
# is a deck window whose agent pane has no record at all, so it comes last.
STATES = {WAITING: "needs you", "busy": "busy", "shell": "shell", "idle": "idle", UNREGISTERED: UNREGISTERED}


def _by_activity(rows: list[dict]) -> list[dict]:
    """Needs you, busy, shell, idle, unregistered, then any other word; compared literally."""
    rank = {word: n for n, word in enumerate(STATES)}
    return sorted(rows, key=lambda row: rank.get(row["status"], len(rank)))


def deck_windows(listed: list[Pane], sessions: list, parent_of: dict[int, int]) -> tuple[list[tuple], set[str]]:
    """Each deck window's sessions as `(window_id, label, status, session, pid)`, and the ids claimed.

    A window the deck started an agent in whose process has no registry record
    is `unregistered` — Claude Code's trust dialog writes none — rather than left out.
    """
    by_pid = {s.pid: s for s in sessions if s.pid}
    claimed: set[str] = set()
    windows: dict[str, list[Pane]] = {}
    for pane in sorted(listed, key=lambda p: p.window_index):
        windows.setdefault(pane.window_id, []).append(pane)

    entries: list[tuple] = []
    for window_id, group in windows.items():
        label = group[0].agent or group[0].window
        found = False
        for pane in group:
            for pid in tree(pane.pid, parent_of):
                session = by_pid.get(pid)
                if session is not None and session.id not in claimed:
                    claimed.add(session.id)
                    found = True
                    entries.append((window_id, label, session.status, session, session.pid))
        agent = next((p for p in group if p.role == AGENT), None)
        if not found and agent is not None:
            entries.append((window_id, label, UNREGISTERED, None, agent.pid))
    return entries, claimed


def primary_ids(sessions: list) -> set[str]:
    """The ids of the sessions running in this deck's primary tab: none when no primary is set."""
    config, _ = load()
    if not has_session(inner(config.session)):
        return set()
    primary = deck_primary(config.session)
    return {sid for sid, (label, _) in placement(sessions).items() if primary and label == primary}


def placement(sessions: list) -> dict[str, tuple[str, int]]:
    """Session id → the deck agent it runs as and that agent's tab slot, for sessions in a deck tab."""
    return placement_in(load()[0].session, sessions)


def placement_in(session: str, sessions: list, parent_of: dict[int, int] | None = None) -> dict[str, tuple[str, int]]:
    """`placement` for deck SESSION, whichever deck this process is in."""
    if not has_session(inner(session)):
        return {}
    listed, _ = panes(inner(session))
    slots = agent_slots(listed)
    entries, _ = deck_windows(listed, sessions, parent_of if parent_of is not None else parents())
    return {
        session.id: (label, slots[window_id])
        for window_id, label, _, session, _ in entries
        if session is not None and window_id in slots
    }


def agent_slots(listed: list[Pane]) -> dict[str, int]:
    """Window id → colour slot: agent tabs in tab order, so the primary is slot 0."""
    order = _window_order([p for p in listed if p.role == AGENT])
    return {window_id: slot for slot, window_id in enumerate(order)}


def write_colours(session: str, listed: list[Pane], written: dict[str, str]) -> list[str]:
    """Each agent tab's colour as a window option, where it changed. The tab format reads it."""
    problems = []
    labels = {p.window_id: p.agent or p.window for p in listed}
    config, _ = load()
    for window_id, slot in agent_slots(listed).items():
        colour = theme.agent_colour(labels[window_id], slot)
        if written.get(window_id) == colour:
            continue
        if config.themes:
            # Claude Code reloads a changed theme file, so a moved tab's console follows its colour.
            problems += write_theme(labels[window_id], colour, theme_base(config))
        answer = tmux("set-option", "-w", "-t", window_id, COLOUR_OPTION, colour)
        if answer.ok:
            written[window_id] = colour
        else:
            problems.append(f"could not colour a tab — {_said(answer)}")
    return problems


def claimed(sessions: list) -> tuple[set[str] | None, str]:
    """The ids of the sessions running in a deck pane, or None and why the deck could not be read."""
    config, _ = load()
    present = has_session(config.session)
    if present is None:
        return None, "tmux could not be run, so the deck could not be read"
    if not present:
        return set(), ""
    _, ids = deck_windows(all_panes(config.session), sessions, parents())
    return ids, ""


def queue_rows(
    listed: list[Pane],
    sessions: list,
    parent_of: dict[int, int],
    now: datetime,
    paint: bool = False,
    proc: Path = Path("/proc"),
    primary: str = "",
) -> list[dict]:
    """One row per deck window, most active first; then every live session outside the deck, the same way.

    Painted, a window's name takes its tab's colour, as MESSAGES and TODOS draw it.
    The `primary` tab's name is followed by a `*`.
    """
    entries, claimed = deck_windows(listed, sessions, parent_of)
    slots = agent_slots(listed)

    def colour(window_id: str, label: str) -> str:
        return theme.agent_role(label, slots[window_id]) if paint and window_id in slots else ""

    inside = [
        _row("deck", label, status, session, pid, now, colour(window_id, label), bool(primary) and label == primary)
        for window_id, label, status, session, pid in entries
    ]
    outside = [_row("outside", "", s.status, s, s.pid, now) for s in sessions if s.id not in claimed]
    rows = _by_activity(inside) + _by_activity(outside)
    spawned = spawned_by(rows, parent_of)
    jobs = spawned_jobs(rows, spawned, now)
    return [with_jobs(row, parent_of, proc, now, jobs.get(row["id"])) for row in rows if row["id"] not in spawned]


INLINE = ("where", "window", "state", "for", "bg", "name", "up", "cwd")
HIDDEN = ("window_parts", "state_parts", "status", "primary", "pid", "id", "started", "jobs")


def view_of(rows: list[dict]) -> dict:
    """Authored: these keys are sky.boss's own, so there is an order to state and nothing to infer.

    `status` and `window` are floored at their own width: the queue exists to show
    those two words, and `unregister…` would be a different word. The primary's
    `*` is drawn in `window_parts`, so the window column is measured with it.
    """
    # `for` says why a tab waits, so it is drawn only when one does.
    inline = [key for key in INLINE if key != "for" or any(r.get("for") for r in rows)]
    columns = [describe(key, rows) for key in inline]
    for column in columns:
        if column["key"] == "window":
            column["max"] = max([column["max"]] + [marked_width(r["window"], r.get("primary")) for r in rows])
        if column["key"] in ("state", "window"):
            column["min"] = column["max"]
            column["segments"] = f"{column['key']}_parts"
    return {
        "columns": columns,
        "details": [],
        "hidden": list(HIDDEN) + ([] if "for" in inline else ["for"]),
        "authored": True,
    }


def queue_result(
    adapters: list | None = None, proc: Path = Path("/proc"), scope: str = "all", paint: bool = False
) -> Result:
    """The queue's envelope. Every way it could not look is a warning, so empty is never ambiguous."""
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)

    chosen = adapters if adapters is not None else agents_.providers()
    sessions, registry_problems, tally = agents_.fold(chosen)
    for problem in registry_problems:
        result.warn(problem)
    if tally.unverified:
        result.warn(f"{tally.unverified} session(s) drawn unverified — no /proc to confirm the process")

    listed: list[Pane] = []
    present = has_session(config.session)
    if present is None:
        result.degrade("tmux could not be run — no deck windows read, so every session here is listed as outside")
    elif not present:
        result.warn(f"no deck session {config.session!r} — every session here is outside the deck")
    else:
        listed, answer = panes(config.session)
        if not answer.ok:
            result.degrade(f"could not list the deck's windows — {_said(answer)}")
        if has_session(inner(config.session)):
            tabs, answer = panes(inner(config.session))
            listed += tabs
            if not answer.ok:
                result.degrade(f"could not list the deck's tabs — {_said(answer)}")

    primary = deck_primary(config.session) if listed else ""
    rows = queue_rows(listed, sessions, parents(proc), datetime.now(timezone.utc), paint, proc, primary)
    result.data = rows if scope == "all" else [r for r in rows if r["where"] == scope]
    if not result.data:
        result.warn(f"no sessions {agents_.PLACES[scope]}" if rows else agents_.empty_reason(tally, len(chosen)))
        return result
    result.view = view_of(result.data)
    return result


@deck.command(name="queue")
@click.option(
    "--refresh",
    type=click.IntRange(min=1),
    default=None,
    metavar="SECONDS",
    help="Stay resident and re-read every N seconds. Off a terminal, one NDJSON envelope per tick.",
)
@click.option(
    "--ticks",
    type=click.IntRange(min=1),
    default=None,
    metavar="N",
    help="With --refresh: stop after N refreshes and exit 0.",
)
@click.option(
    "--screen",
    is_flag=True,
    help="With --refresh: redraw on the alternate screen, as the deck's own panes do.",
)
@click.option(
    "--scope",
    type=click.Choice(agents_.SCOPES),
    default="all",
    show_default=True,
    help="deck: rows for deck windows. outside: every other live session.",
)
@emit
def deck_queue(refresh: int | None, ticks: int | None, screen: bool, scope: str) -> Result:
    """Which agent sessions are waiting on you, deck windows first.

        sb deck queue
        sb deck queue --refresh 5

    An observe — a window may pin it. One row per deck window with its `claude`
    pid and the registry's `status` word, `waiting` first, and `for` says why it
    waits (`permission prompt`, `input needed`); a window with no
    record reads `unregistered`. Live sessions outside the deck follow. `bg`
    counts a session's sub-agents, the sessions it spawned, its shells and its
    Monitors (`2a 1c 1s 1m`); click a row to unfold them.
    """
    once = functools.partial(queue_result, scope=scope, paint=bool(refresh and screen))
    config, _ = load()
    pane = DeckPane(config.session, lambda row: row.get("where") == "deck", role=QUEUE)
    return _resident("deck queue", once, refresh, ticks, screen, keep_first("row(s)"), pane)


# ============================================================================
# Watchers — what agents leave running; see [[command-deck]] round 23
# ============================================================================

#: The watcher picker's popup, in cells.
WATCHERS_POPUP = ("96", "24")


def watchers_popup_argv() -> list[str]:
    """`display-popup` running the watcher picker, for M-g and a click on WATCHERS' title."""
    sb = shlex.quote(str(PROJECT_ROOT / "sb"))
    return popup_argv(" watchers ", f"exec {sb} deck watchers pick", WATCHERS_POPUP)


def gather_watchers(
    session: str, adapters: list | None = None, proc: Path = Path("/proc"), now: float | None = None
) -> tuple[list[deckwatch.Watcher], list[str], bool]:
    """Every watcher, by tab in tab order then `daemon`; problems; and whether the tabs could all be read.

    A tab's watchers are its session's children, so a detached process, which has no owner, is not one.
    """
    from skyboss import messages as messages_

    now = time.time() if now is None else now
    found: list[deckwatch.Watcher] = []
    problems: list[str] = []
    sure = False
    if has_session(inner(session)):
        listed, answer = panes(inner(session))
        sure = answer.ok
        if not answer.ok:
            problems.append(f"could not list the deck's tabs — {_said(answer)}")
        sessions, more, _ = agents_.fold(adapters if adapters is not None else agents_.providers())
        problems += more
        parent_of = parents(proc)
        slots = agent_slots(listed)
        order = {window_id: n for n, window_id in enumerate(_window_order(listed))}
        entries = sorted(deck_windows(listed, sessions, parent_of)[0], key=lambda entry: order.get(entry[0], 0))
        for window_id, label, _, record, pid in entries:
            if record is None:
                continue
            mine = deckwatch.tab_watchers(
                label, record.id, record.cwd, pid, parent_of, proc, messages_.projects_dir(), now
            )
            found += [replace(watcher, slot=slots.get(window_id, -1)) for watcher in mine]
    else:
        problems.append(f"no deck tabs in {session!r}, so only daemon jobs are listed")
    jobs, more = deckwatch.daemon_jobs(claude_dir() / "jobs", now)
    return found + jobs, problems + more, sure and not more


def watchers_result(session: str, paint: bool = False, every: bool = False) -> Result:
    """WATCHERS' envelope: a block per chosen watcher, or with `every` a row per watcher there is."""
    result = Result()
    listed, problems, _ = gather_watchers(session)
    chosen, dropped, more = deckwatch.load(session)
    for problem in problems + more:
        result.warn(problem)
    if every:
        result.data = [
            {
                "key": w.key,
                "owner": w.owner,
                "kind": w.kind,
                "command": w.label(),
                "age": w.age(),
                "chosen": w.key in chosen,
            }
            for w in listed
        ]
        if not listed:
            result.warn("nothing running to watch")
        return result

    def colour(watcher: deckwatch.Watcher | None) -> str | None:
        return theme.agent_role(watcher.owner, watcher.slot) if paint and watcher and watcher.slot >= 0 else None

    hint = f"{SHORTCUTS['watchers']} or click the title to pick"
    rows = deckwatch.rows_of(listed, chosen, dropped, time.time(), hint, colour)
    result.data = rows
    result.view = deckwatch.view_of(rows)
    return result


def sweep_watchers(session: str) -> int:
    """Drop each chosen watcher that has ended, unless the tabs could not all be read. How many went."""
    listed, _, sure = gather_watchers(session)
    return deckwatch.sweep(session, listed) if sure else 0


def _session_chosen(ctx: click.Context, _param: click.Parameter, value: str) -> str:
    """`--session NAME`: this command reads and writes that deck session, not the one `SB_DECK` names."""
    if not value:
        return value
    if ctx.resilient_parsing:
        return value
    _known_session(value)
    was = os.environ.get(DECK_ENV)
    os.environ[DECK_ENV] = value
    ctx.call_on_close(
        lambda: os.environ.__setitem__(DECK_ENV, was) if was is not None else os.environ.pop(DECK_ENV, None)
    )
    return value


#: On `todo`, `decide` and `watchers`: so a stopped session can be read, and written by the operator.
SESSION_OPTION = click.option(
    "--session",
    default="",
    metavar="NAME",
    expose_value=False,
    callback=_session_chosen,
    help="The deck session to read and write, running or stopped. Default: the one this tab is in.",
)


@deck.group(name="watchers")
@SESSION_OPTION
def deck_watchers() -> None:
    """What the deck's agents leave running: background shells, Monitors, sub-agents, daemon jobs.

        sb deck watchers list
        sb deck watchers list --all
        sb deck watchers pick

    `list` observes, and is the WATCHERS pane: a block per chosen watcher, its
    header then the last lines of its stream. `pick` and `choose` act: they
    save the chosen set in `$SB_STATE`. Nothing here stops, restarts or types
    into a watcher; the tab that started it owns it.
    """


@deck_watchers.command(name="list")
@click.option("--all", "every", is_flag=True, help="Every watcher there is, one row each, with its key.")
@click.option(
    "--refresh",
    type=click.IntRange(min=1),
    default=None,
    metavar="SECONDS",
    help="Stay resident and re-read every N seconds. Off a terminal, one NDJSON envelope per tick.",
)
@click.option(
    "--ticks", type=click.IntRange(min=1), default=None, metavar="N", help="With --refresh: stop after N refreshes."
)
@click.option(
    "--screen", is_flag=True, help="With --refresh: redraw on the alternate screen, as the deck's own panes do."
)
@emit
def deck_watchers_list(every: bool, refresh: int | None, ticks: int | None, screen: bool) -> Result:
    """The chosen watchers, each a header and its stream's last lines; none chosen says how many run.

        sb deck watchers list --refresh 5

    An observe. A stream ends in its own word: `running`, `quiet`, `ended`
    or `gone`. A Monitor and a sub-agent have no stream to read, so each is a
    header alone. `--all` lists every watcher with the key `choose` takes.
    """
    config, _ = load()
    once = functools.partial(watchers_result, config.session, paint=bool(refresh and screen), every=every)
    pane = DeckPane(config.session, lambda row: True, scroll=True, top=True, role=WATCHERS)
    return _resident("deck watchers", once, refresh, ticks, screen, keep_from_top("row(s)", pane), pane)


@deck_watchers.command(name="pick")
@emit
def deck_watchers_pick() -> Result:
    """Tick the watchers WATCHERS shows, any number of them or none, on a terminal.

        sb deck watchers pick

    **This acts** when you press Enter: the choice is saved and the pane draws it
    on its next refresh. q or Esc leaves with nothing changed. The deck opens this
    on M-g, or on a click on WATCHERS' title.
    """
    if not has_terminal():
        raise click.UsageError("pick needs a terminal — use `sb deck watchers choose`, or M-g inside the deck")
    config, _ = load()
    listed, _, _ = gather_watchers(config.session)
    chosen, dropped, _ = deckwatch.load(config.session)
    pick, outcome = _tick_once(
        deckwatch.Pick(listed, ticked=set(chosen)),
        deckwatch.screen,
        lambda lines, state, room: decklaunch.around(lines, state.at, state.note, room),
        deckwatch.step,
    )
    result = Result()
    if outcome == deckwatch.QUIT:
        result.warn("cancelled — nothing changed")
        result.data = {"chosen": len(chosen)}
        return result
    picked = deckwatch.chosen_of(pick, chosen)
    deckwatch.save(config.session, picked)
    result.data = {"chosen": len(picked), "running": len(listed)}
    return result


@deck_watchers.command(name="choose")
@click.argument("keys", nargs=-1)
@emit
def deck_watchers_choose(keys: tuple[str, ...]) -> Result:
    """Choose exactly the watchers KEYS, as `list --all` names them; none clears the choice.

        sb deck watchers choose 6e5d8391-…:bkxihhsn5 job:2a94fd63
        sb deck watchers choose

    **This acts**: the choice is saved, as `pick` saves it. A key nothing is running under is refused.
    """
    config, _ = load()
    listed, _, _ = gather_watchers(config.session)
    by_key = {watcher.key: watcher for watcher in listed}
    unknown = [key for key in keys if key not in by_key]
    if unknown:
        raise click.UsageError(f"nothing running under {', '.join(unknown)} — `sb deck watchers list --all` names them")
    picked = {key: by_key[key].record() for key in dict.fromkeys(keys)}
    deckwatch.save(config.session, picked)
    result = Result()
    result.data = {"chosen": len(picked), "running": len(listed)}
    return result


# ============================================================================
# Todos — each agent's own list, written from its own tab
# ============================================================================


@deck.command(name="brief")
@click.argument("name", required=False)
@emit
def deck_brief(name: str | None) -> Result:
    """The brief a deck agent is given, rebuilt now with the live roster.

        sb deck brief
        sb deck brief stash-flow

    An observe. Inside a tab, that tab's brief; NAME previews another agent's.
    An agent started before the deck briefed it, or before a peer opened, reads
    this to catch up — the deck never types into a running agent.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    present = has_session(inner(config.session))
    if not present:
        result.ok = False
        result.data = {"error": f"no deck session {config.session!r} — start one with `sb deck`"}
        return result
    who = name or caller_tab(config.session)
    if who is None:
        result.ok = False
        result.data = {
            "error": f"not running inside a tab of deck {config.session!r} — name an agent to preview its brief"
        }
        return result
    primary, rows, text = current_brief(config, who)
    if who not in (row[0] for row in rows):
        result.warn(f"{who!r} has no tab in deck {config.session!r}; this is the brief it would get if opened")
    result.data = {
        "agent": who,
        "session": config.session,
        "primary": primary,
        "peers": [{"name": n, "cwd": d, "role": r} for n, d, r in rows if n != who],
        "brief": text,
    }
    return result


def current_brief(config: Config, who: str) -> tuple[str, list[tuple[str, str, str]], str]:
    """The primary, the live roster, and `who`'s brief rebuilt from them now."""
    primary = deck_primary(config.session)
    rows = roster(config, _projects(), [], primary)
    return primary, rows, brief(who, config.session, rows, primary, deck_profile_brief(config))


#: SessionStart sources after which a tab is handed the brief again: its launch brief is a day old by then.
REBRIEF_SOURCES = ("resume", "clear", "compact")


def rebrief(config: Config, agent: str, payload: dict) -> str:
    """The hook's reply to a tab resuming, cleared or compacted: today's brief as context, else nothing."""
    if payload.get("hook_event_name") != "SessionStart" or payload.get("source") not in REBRIEF_SOURCES:
        return ""
    _, _, text = current_brief(config, agent)
    note = "The sky.boss deck's brief as it stands now. Where it differs from the one you were started with, this wins.\n\n"
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": note + text}})


def caller_tab(session: str, pid: int | None = None, parent_of: dict[int, int] | None = None) -> str | None:
    """The deck tab whose pane runs this process, by the process tree; None outside every tab.

    Never by name: a session outside the deck may carry a tab's name, and it is
    not that tab. The walk goes up the parent chain to an agent pane's pid.
    """
    listed, _ = panes(inner(session))
    owners = {p.pid: p.agent for p in listed if p.role == AGENT and p.agent}
    if not owners:
        return None
    parent_of = parents() if parent_of is None else parent_of
    current, seen = os.getpid() if pid is None else pid, set()
    while current and current not in seen:
        if current in owners:
            return owners[current]
        seen.add(current)
        current = parent_of.get(current, 0)
    return None


def tab_order(session: str) -> list[tuple[str, int]]:
    """(agent, colour slot) in tab order with the primary first — the slot is the tab's own colour."""
    listed, _ = panes(inner(session))
    agents = [p for p in listed if p.role == AGENT and p.agent]
    slots = agent_slots(listed)
    order: list[tuple[str, int]] = []
    for window_id in _window_order(agents):
        name = next(p.agent for p in agents if p.window_id == window_id)
        if name not in (n for n, _ in order):
            order.append((name, slots.get(window_id, 0)))
    primary = deck_primary(session)
    return sorted(order, key=lambda pair: pair[0] != primary)


def _todo_owner(session: str) -> tuple[str | None, str]:
    """The calling tab's agent, or None and the sentence saying why it cannot be named."""
    present = has_session(inner(session))
    if present is None:
        return None, "tmux could not be run — is it installed?"
    if not present:
        return None, f"no deck session {session!r} — a todo or decision list belongs to a deck tab, and there is none"
    agent = caller_tab(session)
    if agent is None:
        return None, (
            f"not running inside a tab of deck {session!r} — a list belongs to the tab whose pane runs "
            "the caller, so add, done and rm refuse anywhere else"
        )
    return agent, ""


def _todo_change(change: Callable[[str, str], todos_.TodoList]) -> Result:
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    agent, why = _todo_owner(config.session)
    if agent is None:
        result.ok = False
        result.data = {"error": why}
        return result
    try:
        todo = change(config.session, agent)
    except (IndexError, ValueError) as exc:
        result.ok = False
        result.data = {"error": f"{agent}: {exc}"}
        return result
    result.data = {
        "session": config.session,
        "agent": agent,
        "updated": todo.updated,
        "open": todo.open,
        "items": [
            {"n": n, "text": item.text, "done": item.done, **({"ruling": item.ruling} if item.ruling else {})}
            for n, item in enumerate(todo.items, start=1)
        ],
    }
    return result


@deck.group(name="todo")
@SESSION_OPTION
def deck_todo() -> None:
    """Each deck agent's own todo list, drawn in the deck's AGENT TODOs pane.

        sb deck todo add "write the parser test"
        sb deck todo done 1
        sb deck todo list

    `add`, `done` and `rm` act, on the list of the tab they run in — found
    through the process tree, so they refuse outside a deck tab. `list` observes.
    Lists live under `$SB_STATE`, never in a repo or `$SB_HOME`.
    """


@deck_todo.command(name="add")
@click.argument("text")
@emit
def deck_todo_add(text: str) -> Result:
    """Add TEXT to this tab's list.

        sb deck todo add "write the parser test"

    **This acts**, on the list of the tab it runs in, and refuses anywhere else.
    """
    if not todos_.clean(text):
        raise click.UsageError("a todo needs some text")
    return _todo_change(lambda session, agent: todos_.add(session, agent, text))


@deck_todo.command(name="done")
@click.argument("n", type=click.IntRange(min=1))
@emit
def deck_todo_done(n: int) -> Result:
    """Mark item N of this tab's list done.

        sb deck todo done 1

    **This acts.** The item stays, dimmed and ticked, so the operator sees what moved.
    """
    return _todo_change(lambda session, agent: todos_.done(session, agent, n))


@deck_todo.command(name="rm")
@click.argument("n", type=click.IntRange(min=1))
@emit
def deck_todo_rm(n: int) -> Result:
    """Remove item N from this tab's list.

        sb deck todo rm 2

    **This acts.** Later items renumber.
    """
    return _todo_change(lambda session, agent: todos_.remove(session, agent, n))


@deck_todo.command(name="clear")
@emit
def deck_todo_clear() -> Result:
    """Remove every done item from every agent's list in the deck.

        sb deck todo clear

    **This acts**, on all the deck's lists, from anywhere: it is the operator's
    tidy-up, bound to M-x in the deck with `decide clear`. Open items stay; a list
    with nothing done is untouched.
    """
    return _book_clear(todos_.TODOS, "done item")


def _book_clear(book: str, noun: str) -> Result:
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    cleared, unreadable = todos_.clear_done(config.session, book)
    for problem in unreadable:
        result.warn(problem)
    result.data = [{"agent": agent, "cleared": n} for agent, n in cleared.items()]
    if not cleared:
        result.warn(f"nothing to clear — no {book} list in deck {config.session!r} has a {noun}")
    return result


@deck_todo.command(name="list")
@click.option("--all", "every", is_flag=True, help="Every agent's list, even from inside a tab.")
@click.option(
    "--refresh",
    type=click.IntRange(min=1),
    default=None,
    metavar="SECONDS",
    help="Stay resident and re-read every N seconds. Off a terminal, one NDJSON envelope per tick.",
)
@click.option(
    "--ticks",
    type=click.IntRange(min=1),
    default=None,
    metavar="N",
    help="With --refresh: stop after N refreshes and exit 0.",
)
@click.option(
    "--screen",
    is_flag=True,
    help="With --refresh: redraw on the alternate screen, as the deck's own panes do.",
)
@emit
def deck_todo_list(every: bool, refresh: int | None, ticks: int | None, screen: bool) -> Result:
    """The todo lists, grouped by agent in tab order, primary first.

        sb deck todo list
        sb deck todo list --all

    An observe. Inside a tab, that tab's list; elsewhere, or with `--all`, every
    agent's. Each heading says when its list last changed; an agent that never
    wrote one reads `no list kept`, and one with nothing left reads `nothing open`.
    """
    return _book_list(todos_.TODOS, "deck todo", every, refresh, ticks, screen)


def _book_list(book: str, source: str, every: bool, refresh: int | None, ticks: int | None, screen: bool) -> Result:
    """`todo list` and `decide list`: one book's lists, this tab's alone from inside one."""
    config, _ = load()
    mine = None if every else caller_tab(config.session)

    def once() -> Result:
        order = tab_order(config.session)
        if mine is not None:
            order = [pair for pair in order if pair[0] == mine] or [(mine, 0)]
        held = (deckasks.read_held(config.session) or {}) if book == todos_.DECISIONS else None
        return todos_.result_of(
            config.session,
            order,
            paint=bool(refresh and screen),
            only=mine,
            book=book,
            held=held,
            stale_after=config.todo_stale,
        )

    pane = DeckPane(config.session, lambda row: True, scroll=True, top=True, role=book)
    return _resident(source, once, refresh, ticks, screen, keep_from_top("row(s)", pane), pane)


LIST_OPTIONS = (
    click.option("--all", "every", is_flag=True, help="Every agent's list, even from inside a tab."),
    click.option(
        "--refresh",
        type=click.IntRange(min=1),
        default=None,
        metavar="SECONDS",
        help="Stay resident and re-read every N seconds. Off a terminal, one NDJSON envelope per tick.",
    ),
    click.option(
        "--ticks",
        type=click.IntRange(min=1),
        default=None,
        metavar="N",
        help="With --refresh: stop after N refreshes and exit 0.",
    ),
    click.option(
        "--screen",
        is_flag=True,
        help="With --refresh: redraw on the alternate screen, as the deck's own panes do.",
    ),
)


def _list_options(command: Callable) -> Callable:
    for option in reversed(LIST_OPTIONS):
        command = option(command)
    return command


@deck.group(name="decide")
@SESSION_OPTION
def deck_decide() -> None:
    """Each deck agent's open decisions for the operator, drawn in the HUMAN DECISIONS pane.

        sb deck decide add "take the template's ci.yml step, or hold ours?" \\
            --option "take it" --option "hold ours"
        sb deck decide done 1 "take it"
        sb deck decide list

    Record one wherever you would otherwise write a question for the operator
    into a report. `add`, `done` and `rm` act, on the list of the tab they run
    in, and refuse anywhere else. `list` observes. Nothing is inferred: a
    decision exists because an agent recorded it. The operator rules by clicking
    one in the pane, which opens `rule`, and the marks loop types the ruling into
    the agent's tab once it is idle.
    """


@deck_decide.command(name="add")
@click.argument("question")
@click.option("--option", "options", multiple=True, metavar="CHOICE", help="A choice to offer. Give one per choice.")
@click.option("--action", "action", is_flag=True, help="Something only the operator can do, with no command to run.")
@click.option(
    "--run", "command", default="", metavar="COMMAND", help="The exact command, for the operator to run with a click."
)
@click.option("--cwd", "folder", default="", metavar="DIR", help="Where --run runs. Defaults to this tab's folder.")
@click.option(
    "--until",
    "until",
    default="",
    metavar="TEST",
    help="What closes it: pr:<n>, pr:<n>@<sha>, pushed:<sha> or gone:<branch>.",
)
@emit
def deck_decide_add(
    question: str, options: tuple[str, ...], action: bool, command: str, folder: str, until: str
) -> Result:
    """Record QUESTION as open, on this tab's list, with the choices to offer.

        sb deck decide add "take the template's ci.yml step, or hold ours?" \\
            --option "take it" --option "hold ours"

        sb deck decide add "merge the round" --run "gh pr merge 49 --merge" --until pr:49@a1b2c3d

        sb deck decide add "renew the signing certificate" --action

    **This acts**, on the list of the tab it runs in, and refuses anywhere else.
    With no `--option` the operator types the ruling. `--run`, `--action` and
    `--until` make it an action: the operator clicks it, sees the exact command
    and folder, and runs it once they say so. `--run` is one command with no
    shell. An action with `--until` closes when that state is observed. Pin a
    merge to its head with `pr:<n>@<sha>`, so a moved head reads as stale.
    """
    if not todos_.clean(question):
        raise click.UsageError("a decision needs a question")
    if action or command or until or folder:
        if options:
            raise click.UsageError("an action has no choices, so --option cannot go with it")
        try:
            argv = deckasks.parse_run(command) if command else []
            test = deckasks.check_until(until) if until else ""
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
        where = str(Path(folder).expanduser().resolve()) if folder else os.getcwd()
        return _todo_change(
            lambda session, agent: todos_.add(
                session, agent, question, todos_.DECISIONS, kind=todos_.ACTION, run=argv, cwd=where, until=test
            )
        )
    if not all(todos_.clean(option) for option in options):
        raise click.UsageError("an --option needs words")
    if len(options) > len(RULING_KEYS):
        raise click.UsageError(f"a decision offers at most {len(RULING_KEYS)} choices")
    return _todo_change(lambda session, agent: todos_.add(session, agent, question, todos_.DECISIONS, options))


#: The keys that pick a choice; `t` types a ruling instead and `q` closes without one.
RULING_KEYS = "123456789"


#: Left margin of every popup line, inside the border.
POPUP_MARGIN = "  "


def popup_section(title: str, body: list[tuple[str, str]], room: int) -> list[tuple[str, str]]:
    """A titled popup section: a blank row, its heading, then its lines, each indented by the margin."""
    return [("", ""), (POPUP_MARGIN + theme.popup_heading(title, room), ""), *((POPUP_MARGIN + t, k) for t, k in body)]


def wrapped_rows(text: str, room: int) -> list[tuple[str, str]]:
    return [(line, "") for line in textwrap.wrap(text, room)]


def ruling_screen(agent: str, n: int, item: todos_.Item, width: int) -> list[tuple[str, str]]:
    """The popup's lines, each with the key a click on it stands for, empty for none. Pure."""
    room = max(10, width - 6)
    lines = popup_section(f"{agent} asks · {n}", wrapped_rows(item.text, room), room)
    if item.done:
        lines += popup_section("Ruled", wrapped_rows(item.ruling or "closed", room), room)
        return [*lines, *popup_section("Close", [("[q] close", "q")], room)]
    choices: list[tuple[str, str]] = []
    for key, option in zip(RULING_KEYS, item.options):
        wrapped = textwrap.wrap(option, room - 4) or [""]
        choices += [(f"[{key}] {wrapped[0]}", key), *((f"    {more}", key) for more in wrapped[1:])]
    if choices:
        lines += popup_section("Choose", choices, room)
    other = [("[t] type a ruling", "t"), ("[q] close without ruling", "q")]
    return [*lines, *popup_section("Or", other, room)]


def chosen_key(key: str | None, lines: list[tuple[str, str]]) -> str:
    """The action a keypress or a click stands for, empty if it stands for none."""
    cell = keys_.clicked(key)
    if cell is not None:
        return lines[cell[1] - 1][1] if 1 <= cell[1] <= len(lines) else ""
    offered = {action for _, action in lines if action}
    if keys_.leaves(key):
        return "q"
    return key if key in offered else ""


def _chosen(lines: list[tuple[str, str]]) -> str:
    """What the operator picks on a popup whose lines carry the action a click on them stands for."""
    shown = [line for line, _ in lines]
    action = ""
    try:
        with keys_.reader() as wait_for:
            while not action:
                action = chosen_key(
                    _popup_key(shown, lambda y: bool(y <= len(lines) and lines[y - 1][1]), wait_for), lines
                )
    finally:
        sys.stdout.write(resident_.MOUSE_OFF)
        sys.stdout.flush()
    return action


def _ask_ruling(agent: str, n: int, item: todos_.Item) -> str:
    """The operator's ruling from the popup, empty if they closed it without one."""
    lines = ruling_screen(agent, n, item, shutil.get_terminal_size().columns)
    action = _chosen(lines)
    if action == "t":
        return todos_.clean(click.prompt("\nruling", default="", show_default=False))
    return item.options[RULING_KEYS.index(action)] if action in RULING_KEYS else ""


@deck_decide.command(name="rule")
@click.argument("agent")
@click.argument("n", type=click.IntRange(min=1))
def deck_decide_rule(agent: str, n: int) -> None:
    """Rule on AGENT's decision N: what a click in the HUMAN DECISIONS pane opens.

        sb deck decide rule skeletor 2

    **This acts**, and only for the operator: it needs a terminal, and refuses
    inside a tab, as an agent does not rule. Offers the decision's choices, or a
    typed ruling. The agent is told in its tab once its turn is over, or after
    two minutes of reading busy, and never at a prompt.
    """
    config, problems = load()
    warn_now(problems)
    if not has_terminal():
        raise click.ClickException("a ruling is the operator's, and there is no terminal here to ask on")
    if caller_tab(config.session) is not None:
        raise click.ClickException("a ruling is the operator's, so this refuses inside a deck tab")
    todo = todos_.load(config.session, agent, todos_.DECISIONS)
    if todo is None or not 1 <= n <= len(todo.items):
        raise click.ClickException(f"{agent} has no decision {n}")
    ruling = _ask_ruling(agent, n, todo.items[n - 1])
    if ruling:
        todos_.rule(config.session, agent, n, ruling)


def action_screen(agent: str, n: int, item: todos_.Item, seen: deckasks.Seen, width: int) -> list[tuple[str, str]]:
    """The action popup's lines, each with the key a click on it stands for. Pure."""
    room = max(10, width - 6)
    lines = popup_section(f"{agent} needs · {n}", wrapped_rows(item.text, room), room)
    command = shlex.join(item.run)
    runnable = bool(item.run) and not seen.stale and all(deckasks.printable(word) for word in item.run)
    if item.run:
        shown = wrapped_rows(command.encode("unicode_escape").decode(), room)
        lines += popup_section(
            "Runs, with no shell", [*shown, ("", ""), *wrapped_rows(f"in {item.cwd or '?'}", room)], room
        )
    if seen.note:
        lines += popup_section("Note", wrapped_rows(seen.note, room), room)
    keys = [("[r] run it", "r")] if runnable else []
    keys += [("[d] mark it done, nothing checked", "d"), ("[q] close", "q")]
    return [*lines, *popup_section("Do", keys, room)]


def _ask_action(lines: list[tuple[str, str]]) -> str:
    action = _chosen(lines)
    sys.stdout.write("\r\n")
    return action


def run_action(item: todos_.Item, wait: float = keys_.TICK) -> tuple[int, str]:
    """Run the command in this popup while q stops it. Its exit code, and how it ended in words.

    The popup is modal, so the command must not be the only way out (#128): it runs in a
    process group of its own with no stdin, and the popup keeps the keys.
    """
    try:
        child = subprocess.Popen(
            item.run, cwd=item.cwd or None, env=child_env(), stdin=subprocess.DEVNULL, process_group=0
        )
    except OSError as exc:
        return 127, str(exc)
    click.echo("running · q stops it\n")
    try:
        with keys_.reader() as wait_for:
            while child.poll() is None:
                if keys_.leaves(wait_for(wait)):
                    return _stop(child), "stopped by the operator"
    except KeyboardInterrupt:
        return _stop(child), "stopped by the operator"
    return child.returncode, f"exit {child.returncode}"


def _stop(child: subprocess.Popen) -> int:
    """End `child`'s whole group, which a command's own children share: TERM, then KILL."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
            return child.wait(timeout=5)
        except ProcessLookupError:
            return child.wait()
        except subprocess.TimeoutExpired:
            continue
    return child.wait()


@deck_decide.command(name="act", hidden=True)
@click.argument("agent")
@click.argument("n", type=click.IntRange(min=1))
def deck_decide_act(agent: str, n: int) -> None:
    """Show AGENT's action N and run it if the operator says so: what a click on the row opens.

        sb deck decide act skeletor 2

    **This acts**, and only for the operator: it needs a terminal, and refuses
    inside a tab, as an agent's command must not reach the operator's authority
    without the operator. It runs the command it showed, and a stale row cannot run.
    """
    config, problems = load()
    warn_now(problems)
    if not has_terminal():
        raise click.ClickException("an action is the operator's, and there is no terminal here to ask on")
    if caller_tab(config.session) is not None:
        raise click.ClickException("an action is the operator's, so this refuses inside a deck tab")
    todo = todos_.load(config.session, agent, todos_.DECISIONS)
    if todo is None or not 1 <= n <= len(todo.items):
        raise click.ClickException(f"{agent} has no action {n}")
    item = todo.items[n - 1]
    if item.done or item.kind != todos_.ACTION:
        raise click.ClickException(f"{agent}'s item {n} is not an open action")
    seen = deckasks.observe(item.until, item.cwd, run=item.run) if item.until else deckasks.Seen()
    if seen.closed:
        deckasks.sweep_actions(config.session, agent)
        click.echo(f"already done: {seen.closed}")
        return
    choice = _ask_action(action_screen(agent, n, item, seen, shutil.get_terminal_size().columns))
    if choice == "d":
        todos_.close_action(config.session, agent, n, "marked done by the operator, nothing checked it")
    if choice != "r":
        return
    code, ended = run_action(item)
    after = deckasks.observe(item.until, item.cwd, run=item.run) if item.until else deckasks.Seen()
    if after.closed or (code == 0 and not item.until):
        how = after.closed or f"ran, {ended}, nothing checked it"
        todos_.close_action(config.session, agent, n, how)
    click.echo(f"\n{ended}. Press a key to close.")
    with keys_.reader() as wait_for:
        wait_for(600.0)


@deck_decide.command(name="note")
@click.argument("text")
@emit
def deck_decide_note(text: str) -> Result:
    """Record TEXT as worth knowing, with nothing to do. A click dismisses it.

        sb deck decide note "dependabot alert #36 is open on this repo"

    **This acts**, on the list of the tab it runs in. A notice sorts below every
    choice and action.
    """
    if not todos_.clean(text):
        raise click.UsageError("a notice needs words")
    return _todo_change(lambda session, agent: todos_.add(session, agent, text, todos_.DECISIONS, kind=todos_.NOTICE))


def deck_repos(session: str) -> list[str]:
    """Each deck agent's repository, once, by the folder its tab runs in."""
    fields = "\t".join(("#{" + ROLE_OPTION + "}", "#{pane_current_path}"))
    answer = tmux("list-panes", "-s", "-t", scope(inner(session)), "-F", fields)
    repos: list[str] = []
    for line in answer.out.splitlines() if answer.ok else []:
        role, _, path = line.partition("\t")
        if role != AGENT:
            continue
        top = deckasks.read(["git", "rev-parse", "--show-toplevel"], path)
        if top.returncode == 0 and top.stdout.strip() not in repos:
            repos.append(top.stdout.strip())
    return repos


@deck_decide.command(name="sweep", hidden=True)
def deck_decide_sweep() -> None:
    """Read each open action's test, and held state when it is due. Started by the marks loop.

        sb deck decide sweep

    **This acts**, on the deck's own lists: an observed action closes here.
    """
    config, _ = load()
    for agent in todos_.stored(config.session, todos_.DECISIONS):
        try:
            deckasks.sweep_actions(config.session, agent)
        except ValueError:
            continue
    held = deckasks.read_held(config.session) or {}
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(held.get("checked")))).total_seconds()
    except ValueError:
        age = HELD_EVERY
    if age >= HELD_EVERY:
        deckasks.write_held(config.session, [deckasks.held_of(repo) for repo in deck_repos(config.session)])
    watch_shells(config.session)
    sweep_watchers(config.session)


def recheck_line(numbers: list[int], after: int) -> str:
    """What the sweep types into a tab whose todos `numbers` are stale."""
    which = f"todo {numbers[0]} has" if len(numbers) == 1 else f"todos {', '.join(map(str, numbers))} have"
    return (
        f"Your AGENT TODOs: {which} been open over {ago(after)} without a check. Is each still valid? "
        "Close what is done with `sb deck todo done <n>`, drop what no longer applies with "
        "`sb deck todo rm <n>`, and leave the rest."
    )


def watch_shells(session: str, adapters: list | None = None, proc: Path = Path("/proc")) -> list[str]:
    """Note each stuck or long shell in its tab's DECISIONS, once, and close the note when it ends.

    Never stops a shell: the tab owns it. Problems, for a caller that reads them.
    """
    listed, answer = panes(inner(session))
    if not answer.ok:
        return [f"could not list the deck's tabs — {_said(answer)}"]
    sessions, problems, _ = agents_.fold(adapters if adapters is not None else agents_.providers())
    parent_of = parents(proc)
    lines = shellwatch.command_lines(proc)
    seen = shellwatch.read_seen(session)
    live: set[str] = set()
    for _, label, status, _, pid in deck_windows(listed, sessions, parent_of)[0]:
        for shell in shellwatch.shells_of(pid, parent_of, proc):
            live.add(shell.key)
            found = None if shell.key in seen else shellwatch.verdict(shell, status, parent_of, lines)
            if found is None:
                continue
            text = todos_.clean(shellwatch.notice(shell, *found))
            todos_.add(session, label, text, todos_.DECISIONS, kind=todos_.NOTICE)
            seen[shell.key] = {"agent": label, "text": text}
    for key in [key for key in seen if key not in live]:
        problems += _close_shell_notice(session, seen.pop(key))
    shellwatch.write_seen(session, seen)
    return problems


def _close_shell_notice(session: str, noted: dict) -> list[str]:
    """Close the open notice a shell that has ended raised, if it is still there."""
    agent, text = str(noted.get("agent", "")), noted.get("text")
    try:
        todo = todos_.load(session, agent, todos_.DECISIONS)
    except ValueError as exc:
        return [f"{agent}: {exc}"]
    for n, item in enumerate(todo.items if todo else [], start=1):
        if item.kind == todos_.NOTICE and not item.done and item.text == text:
            todos_.close_action(session, agent, n, "the shell ended")
            break
    return []


@deck.command(name="ask", hidden=True)
def deck_ask() -> None:
    """Take one Claude Code hook event on stdin into the queue. What the deck's plugin hooks run.

        sb deck ask

    **This acts**, on the calling tab's rows. It never fails the hook: an agent's
    turn must not stop because a row could not be written. On a SessionStart
    after a resume, a /clear or a compaction it prints today's brief as context.
    """
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        config, _ = load()
        agent = caller_tab(config.session)
        if agent is not None and isinstance(payload, dict):
            deckasks.on_hook(config.session, agent, payload)
            reply = rebrief(config, agent, payload)
            if reply:
                click.echo(reply)
    except (OSError, ValueError, DeckError):
        pass


@deck_decide.command(name="done")
@click.argument("n", type=click.IntRange(min=1))
@click.argument("ruling", required=False, default="")
@emit
def deck_decide_done(n: int, ruling: str) -> Result:
    """Close decision N with the operator's RULING.

        sb deck decide done 1 "take it"

    **This acts.** The decision stays, ticked, with its ruling beside it.
    """
    return _todo_change(lambda session, agent: todos_.done(session, agent, n, book=todos_.DECISIONS, ruling=ruling))


@deck_decide.command(name="rm")
@click.argument("n", type=click.IntRange(min=1))
@emit
def deck_decide_rm(n: int) -> Result:
    """Remove decision N, one recorded by mistake. Later ones renumber.

        sb deck decide rm 2

    **This acts.**
    """
    return _todo_change(lambda session, agent: todos_.remove(session, agent, n, book=todos_.DECISIONS))


def clear_sentence(todos: int, decided: int, asked: int, untold: int, waiting: int) -> str:
    """What M-x says: what went, then what stayed and why."""

    def n(count: int, one: str, many: str) -> str:
        return f"{count} {one if count == 1 else many}"

    said = (
        f"cleared {n(todos, 'done todo', 'done todos')}, {n(decided, 'decided item', 'decided items')}"
        f" and {n(asked, 'asked row', 'asked rows')}"
    )
    kept = [
        *([n(untold, "ruling not yet typed into its tab", "rulings not yet typed into their tabs")] if untold else []),
        *([n(waiting, "prompt a tab is waiting at", "prompts tabs are waiting at")] if waiting else []),
    ]
    return said + (f"; kept {' and '.join(kept)}" if kept else "")


@deck.command(name="clear")
@click.option("--notify", is_flag=True, help="Also show the sentence in the deck's status line.")
@emit
def deck_clear(notify: bool) -> Result:
    """Clear done todos, decided items and asked rows across the deck, and say what stayed.

        sb deck clear

    **This acts**, on every list in the deck; M-x runs it. A ruling not yet typed into
    its tab stays, and so does a prompt a tab is waiting at.
    """
    result = Result()
    config, problems = load()
    for problem in problems:
        result.warn(problem)
    todos, unreadable = todos_.clear_done(config.session, todos_.TODOS)
    decided, more = todos_.clear_done(config.session, todos_.DECISIONS)
    for problem in unreadable + more:
        result.warn(problem)
    asked = todos_.clear_asked(config.session)
    untold, waiting = todos_.kept_by_clear(config.session)
    counts = (sum(todos.values()), sum(decided.values()), sum(asked.values()), untold, waiting)
    said = clear_sentence(*counts)
    result.data = dict(zip(("todos", "decided", "asked", "kept_untold", "kept_waiting"), counts)) | {"said": said}
    if notify:
        tmux("display-message", said)
    return result


@deck_decide.command(name="clear")
@emit
def deck_decide_clear() -> Result:
    """Remove every decided item and every notice from every agent's decisions in the deck.

        sb deck decide clear

    **This acts**, on all the deck's decision lists, from anywhere. Open questions
    and actions stay; a notice needs no ruling, so a clear takes it as read. M-x
    in the deck runs this with `todo clear`.
    """
    return _book_clear(todos_.DECISIONS, "decided item")


@deck_decide.command(name="list")
@_list_options
@emit
def deck_decide_list(every: bool, refresh: int | None, ticks: int | None, screen: bool) -> Result:
    """The open decisions, grouped by agent, the most recently changed list first.

        sb deck decide list --all

    An observe. Inside a tab, that tab's list; elsewhere, or with `--all`, every
    agent that has recorded one. When none has, it says so in a row.
    """
    return _book_list(todos_.DECISIONS, "deck decide", every, refresh, ticks, screen)


# **The act/observe bit, asserted on every subcommand** — a nested command that
# never chose inherits observe, and an observe may be given a cadence. See
# [[jobs]] round 1; `tests/test_deck.py` fails on a subcommand that did not choose.
mark(deck, sb_acts=True)
mark(deck_open, sb_acts=True)
mark(deck_column_move, sb_acts=True)
mark(deck_add, sb_acts=True)
mark(deck_terminal, sb_acts=True)
mark(deck_launch, sb_acts=True)
mark(deck_profile_group, sb_acts=True)
mark(deck_profile_list, sb_acts=False)
mark(deck_profile_save, sb_acts=True)
mark(deck_profile_delete, sb_acts=True)
mark(deck_profile_show, sb_acts=False)
mark(deck_profile_new, sb_acts=True)
mark(deck_profile_edit, sb_acts=True)
mark(deck_profile_rename, sb_acts=True)
mark(deck_session_group, sb_acts=True)
mark(deck_session_list, sb_acts=False)
mark(deck_session_rename, sb_acts=True)
mark(deck_session_delete, sb_acts=True)
mark(deck_plus, sb_acts=True)
mark(deck_places, sb_acts=False)
mark(deck_keys, sb_acts=False)
mark(deck_jump, sb_acts=True)
mark(deck_tab, sb_acts=True)
mark(deck_tab_lead, sb_acts=True)
mark(deck_tab_move, sb_acts=True)
mark(deck_layout, sb_acts=True)
mark(deck_marks, sb_acts=True)
mark(deck_exit, sb_acts=True)
mark(deck_decide_rule, sb_acts=True)
mark(deck_save, sb_acts=True)
mark(deck_scroll, sb_acts=True)
mark(deck_queue, sb_acts=False)
mark(deck_messages, sb_acts=False)
mark(deck_message, sb_acts=False)
mark(deck_brief, sb_acts=False)
mark(deck_todo, sb_acts=True)
mark(deck_todo_add, sb_acts=True)
mark(deck_todo_done, sb_acts=True)
mark(deck_todo_rm, sb_acts=True)
mark(deck_todo_clear, sb_acts=True)
mark(deck_reload, sb_acts=True)
mark(deck_column, sb_acts=True)
mark(deck_column_show, sb_acts=False)
mark(deck_column_fold, sb_acts=True)
mark(deck_column_pick, sb_acts=True)
mark(deck_decide, sb_acts=True)
mark(deck_decide_add, sb_acts=True)
mark(deck_decide_done, sb_acts=True)
mark(deck_decide_act, sb_acts=True)
mark(deck_decide_note, sb_acts=True)
mark(deck_decide_sweep, sb_acts=True)
mark(deck_ask, sb_acts=True)
mark(deck_decide_rm, sb_acts=True)
mark(deck_decide_clear, sb_acts=True)
mark(deck_clear, sb_acts=True)
mark(deck_decide_list, sb_acts=False)
mark(deck_todo_list, sb_acts=False)
mark(deck_watchers, sb_acts=True)
mark(deck_watchers_list, sb_acts=False)
mark(deck_watchers_pick, sb_acts=True)
mark(deck_watchers_choose, sb_acts=True)
