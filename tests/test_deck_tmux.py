"""`sb deck` against a real tmux server, which every other deck test replaces with `FakeTmux`.

Skipped without tmux. The server is the test's own: a short `TMUX_TMPDIR` under /tmp
(a socket path has a length limit) and `TMUX` unset, so a run inside a deck never reaches it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile

import pytest

from skyboss import deck as deck_
from skyboss.helpers import child_env

pytestmark = [pytest.mark.unit]


@pytest.fixture
def server(monkeypatch):
    """A private tmux server for the test, killed afterwards."""
    sockets = tempfile.mkdtemp(prefix="sbt", dir="/tmp")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", sockets)
    yield sockets
    subprocess.run(["tmux", "kill-server"], env=child_env(), capture_output=True, check=False)
    shutil.rmtree(sockets, ignore_errors=True)


def layout(window: str) -> str:
    answer = deck_.tmux("display-message", "-p", "-t", window, "#{window_layout}")
    assert answer.ok, deck_._said(answer)
    return answer.out.strip()


def geometry(shape: str) -> object:
    """A `window_layout` without the pane ids a rebuilt pane changes. tmux prints it as JSON or as the classic string."""
    if shape.startswith("{"):

        def drop(node):
            return {k: [drop(c) for c in v] if k == "c" else v for k, v in node.items() if k != "I"}

        return drop(json.loads(shape)["L"])
    return re.sub(r"(\d+x\d+,\d+,\d+),\d+", r"\1", shape.split(",", 1)[1])


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not on PATH")
@pytest.mark.usefixtures("server")
def test_reload_keeping_sizes_puts_a_dragged_layout_back():
    config, _ = deck_.load()
    deck_.ensure(config, [])
    window = deck_.controller(deck_.panes(config.session)[0]) or ""
    laid = layout(window)
    tabs = next(p.pane_id for p in deck_.panes(config.session)[0] if p.role == deck_.TABS)
    assert deck_.tmux("resize-pane", "-t", tabs, "-x", "90").ok
    before = layout(window)
    assert geometry(before) != geometry(laid)

    warnings = deck_.reload_keeping_sizes(config)

    assert not [w for w in warnings if "could not be put back" in w]
    assert layout(window) != before, "the tool panes were not rebuilt"
    assert geometry(layout(window)) == geometry(before)
