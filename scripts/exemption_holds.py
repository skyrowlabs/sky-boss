"""Every exemption in a declared config section is a hold, and no hold outlives its exemption.

`EXEMPTION_SECTIONS` in `scripts/paths.py` names the sections; a hold in
`scripts/holds_allowlist.yaml` keyed `file:section:entry` records why each entry
is there, and may carry a `releases_when` that `dev doctor` asks. This
checks only that the two agree, both ways; whether an exemption is still
needed is the condition's question. TOML only (mind-head's mypy overrides).
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from scripts.allowlist import conditions, read
from scripts.paths import EXEMPTION_SECTIONS, PROJECT_ROOT, SCRIPTS_DIR

HOLDS = SCRIPTS_DIR / "holds_allowlist.yaml"
#: Names, not parenthesised tuples: at a 3.14 target black rewrites `except (A, B):`.
_UNREADABLE = (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError)


def entries(root: Path, file: str, section: str, field: str) -> set[str] | None:
    """The exemptions a section holds; `None` when the file is missing or does not parse."""
    try:
        data = tomllib.loads((root / file).read_text(encoding="utf-8"))
    except _UNREADABLE:
        return None
    node: object = data
    for part in section.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    if isinstance(node, dict) and not field:
        return set(node)
    found: set[str] = set()
    for table in node if isinstance(node, list) else []:
        value = table.get(field) if isinstance(table, dict) else None
        found.update([value] if isinstance(value, str) else [v for v in value or [] if isinstance(v, str)])
    return found


def disagreements(root: Path = PROJECT_ROOT, declared: tuple = EXEMPTION_SECTIONS) -> list[str]:
    """One line per exemption with no hold, hold with no exemption, or declared file that cannot be read."""
    holds, _ = conditions(read(root / HOLDS.relative_to(PROJECT_ROOT)))
    found: list[str] = []
    for file, section, field in declared:
        prefix = f"{file}:{section}:"
        present = entries(root, file, section, field)
        if present is None:
            found.append(f"{file}: declared in EXEMPTION_SECTIONS, but missing or unreadable")
            continue
        held = {key[len(prefix) :] for key in holds if key.startswith(prefix)}
        found += [f"{prefix}{entry}: an exemption with no hold" for entry in sorted(present - held)]
        found += [f"{prefix}{entry}: a hold whose exemption is gone" for entry in sorted(held - present)]
    return found
