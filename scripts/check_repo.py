#!/usr/bin/env python3
"""Check the conventions this repo cannot express as a test of the skill itself.

The skill's own suite proves the scripts behave. This proves the REPO still holds together: that
the plugin manifests agree with the directory they describe, that the skill's frontmatter is the
shape the router needs, that every shipped script has tests, and that nothing arrived with CRLF or
a typographic character the house style bans.

Every check returns a list of failures rather than raising, so one run reports everything wrong at
once instead of stopping at the first thing.

    python scripts/check_repo.py
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import cast

ROOT = pathlib.Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
DESCRIPTION_MAX = 1024
# Built from CODE POINTS, never from the characters themselves: a literal list here would make
# this file fail its own check, which is exactly what happened the first time it ran.
TELLS = frozenset(chr(c) for c in (0x2014, 0x2013, 0x2018, 0x2019, 0x201C, 0x201D, 0x2026,
                                   0x00A0, 0x200B, 0xFEFF))
TEXT_SUFFIXES = (".md", ".py", ".json", ".yml", ".yaml", ".toml", ".txt", ".gitignore")

__all__ = ["check_manifests", "check_skill", "check_tests_exist", "check_line_endings",
           "check_no_typographic_tells", "run_checks", "main"]


@dataclass(frozen=True)
class PluginManifest:
    """The two plugin.json fields the checks read; `None` marks an absent key.

    Values stay `object` because the checks report whatever the file held, wrong types included.
    """

    name: object
    version: object


@dataclass(frozen=True)
class MarketplaceManifest:
    """The plugin names marketplace.json lists, in file order (`None` for a nameless entry)."""

    plugin_names: tuple[object, ...]


@dataclass(frozen=True)
class Frontmatter:
    """The SKILL.md frontmatter fields the router needs; `name` is None when the key is absent."""

    name: str | None
    description: str


def _read_json(path: pathlib.Path, root: pathlib.Path) -> tuple[object, list[str]]:
    """Parse a manifest, reporting a bad one as a failure rather than a traceback.

    The root is passed rather than read from the module constant so the message names a path under
    the tree actually being checked; using the constant raised ValueError on any other tree, which
    turned a reportable failure into a crash.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8")), []
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f"{path.relative_to(root)}: {exc}"]


def _as_object(raw: object) -> dict[str, object]:
    """A parsed JSON document as a mapping; any other top-level shape reads as having no keys."""
    if not isinstance(raw, dict):
        return {}
    return cast("dict[str, object]", raw)


def _load_plugin(path: pathlib.Path, root: pathlib.Path) -> tuple[PluginManifest | None, list[str]]:
    """Parse plugin.json once into a model, or None plus the failure."""
    raw, fails = _read_json(path, root)
    if fails:
        return None, fails
    data = _as_object(raw)
    return PluginManifest(name=data.get("name"), version=data.get("version")), []


def _load_marketplace(
    path: pathlib.Path, root: pathlib.Path
) -> tuple[MarketplaceManifest | None, list[str]]:
    """Parse marketplace.json once into a model, or None plus the failure."""
    raw, fails = _read_json(path, root)
    if fails:
        return None, fails
    plugins = _as_object(raw).get("plugins", [])
    entries = cast("list[object]", plugins) if isinstance(plugins, list) else []
    return MarketplaceManifest(
        plugin_names=tuple(_as_object(entry).get("name") for entry in entries)), []


def check_manifests(root: pathlib.Path) -> list[str]:
    """The two manifests must agree with each other and with the directory they ship."""
    plugin, fails = _load_plugin(root / ".claude-plugin" / "plugin.json", root)
    market, more = _load_marketplace(root / ".claude-plugin" / "marketplace.json", root)
    fails += more
    if plugin is None or market is None:
        return fails
    if not SEMVER.match(str(plugin.version if plugin.version is not None else "")):
        fails.append(f"plugin.json version {plugin.version!r} is not X.Y.Z")
    listed = list(market.plugin_names)
    if listed != [plugin.name]:
        fails.append(f"marketplace.json lists {listed}, plugin.json is {plugin.name!r}")
    if plugin.name not in (root.name, _origin_repo_name(root)):
        fails.append(f"plugin.json name {plugin.name!r} is not the repo dir {root.name!r}")
    return fails


def _git_env() -> dict[str, str]:
    """The environment for a git call that must answer about `root`: no GIT_* variable, since a
    hook or a linked worktree exports GIT_DIR and the like, which would point git elsewhere."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["LC_ALL"] = "C"
    return env


def _origin_repo_name(root: pathlib.Path) -> str | None:
    """The repository name origin's URL ends in, or None without git or an origin.

    A clone in a folder of another name, or a worktree under .claude/worktrees/<name>, is still
    the repository its origin names; the folder alone would call it a mismatch. A checkout whose
    folder IS the repo name never needs this, so the check stays as strict there.
    """
    try:
        url = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                             capture_output=True, check=True, env=_git_env()).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    tail = url.decode("utf-8", "replace").strip().rstrip("/").replace(":", "/").rsplit("/", 1)[-1]
    return tail.removesuffix(".git") or None


def _frontmatter(text: str) -> Frontmatter:
    """The YAML-ish frontmatter reduced to the `name` and `description` the checks use."""
    fields: dict[str, str] = {}
    if text.startswith("---\n"):
        body = text.split("---\n", 2)[1]
        fields = {k.strip(): v.strip()
                  for k, _, v in (line.partition(":") for line in body.splitlines()) if k.strip()}
    return Frontmatter(name=fields.get("name"), description=fields.get("description", ""))


def check_skill(root: pathlib.Path) -> list[str]:
    """The skill's frontmatter has to be what the router reads, and match its own directory."""
    skills = sorted((root / "skills").glob("*/SKILL.md"))
    if len(skills) != 1:
        return [f"expected exactly one skills/*/SKILL.md, found {len(skills)}"]
    skill = skills[0]
    front = _frontmatter(skill.read_text(encoding="utf-8"))
    fails: list[str] = []
    if front.name != skill.parent.name:
        fails.append(f"SKILL.md name {front.name!r} is not its dir {skill.parent.name!r}")
    description = front.description
    if not description.startswith("Use when"):
        fails.append("SKILL.md description must start with 'Use when' so the router can match it")
    if len(description) > DESCRIPTION_MAX:
        # Over the cap is TRUNCATED silently, not refused, so every trigger past the cut simply
        # stops reaching the router while the file still reads perfectly.
        fails.append(f"SKILL.md description is {len(description)} chars, over {DESCRIPTION_MAX}")
    return fails


def check_tests_exist(root: pathlib.Path) -> list[str]:
    """Every shipped script needs a test that actually names it."""
    fails: list[str] = []
    for skill in sorted((root / "skills").glob("*/SKILL.md")):
        tests = list(skill.parent.glob("tests/test_*.py"))
        corpus = "\n".join(t.read_text(encoding="utf-8") for t in tests)
        for script in sorted(skill.parent.glob("scripts/*.py")):
            if script.stem not in corpus:
                fails.append(f"{script.relative_to(root)} is named by no test")
    return fails


def _repo_files(root: pathlib.Path) -> list[pathlib.Path] | None:
    """The files git would ship from this tree - tracked, plus new ones not ignored - or None.

    Asked of git rather than walked, because a walk also reads what .gitignore keeps out: a local
    tool's buffer or a scratch file then fails the gate on one machine and never in CI. -z keeps a
    non-ASCII path unquoted, where the default output quotes it into a name that opens nothing.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, check=True, env=_git_env()).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return [root / name for name in out.decode("utf-8").split("\0") if name]


def _tracked_text_files(root: pathlib.Path) -> list[pathlib.Path]:
    """Text files worth checking: what git would ship, or every file outside a git work tree."""
    files = _repo_files(root)
    if files is None:
        skip = {".git", "__pycache__", ".venv"}
        files = [p for p in root.rglob("*") if not skip & set(p.relative_to(root).parts)]
    return sorted(p for p in files if p.is_file() and p.suffix in TEXT_SUFFIXES)


def check_line_endings(root: pathlib.Path) -> list[str]:
    """A CRLF here makes a shipped script unrunnable on the machine that installs it."""
    return [f"{p.relative_to(root)} contains CRLF"
            for p in _tracked_text_files(root) if b"\r\n" in p.read_bytes()]


def check_no_typographic_tells(root: pathlib.Path) -> list[str]:
    """House style is ASCII: no em-dash, curly quote, ellipsis, non-breaking space or BOM."""
    fails: list[str] = []
    for path in _tracked_text_files(root):
        found = sorted({c for c in path.read_text(encoding="utf-8") if c in TELLS})
        if found:
            names = ", ".join(f"U+{ord(c):04X}" for c in found)
            fails.append(f"{path.relative_to(root)} contains {names}")
    return fails


def run_checks(root: pathlib.Path) -> list[str]:
    """Every check, so one run reports everything rather than the first thing."""
    fails: list[str] = []
    for check in (check_manifests, check_skill, check_tests_exist, check_line_endings,
                  check_no_typographic_tells):
        fails += check(root)
    return fails


def main(argv: list[str] | None = None) -> int:
    root = pathlib.Path(argv[0]).resolve() if argv else ROOT
    fails = run_checks(root)
    for failure in fails:
        print(f"  FAIL {failure}")
    print(f"check_repo: {len(fails)} problem(s)" if fails else "check_repo: all checks passed.")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
