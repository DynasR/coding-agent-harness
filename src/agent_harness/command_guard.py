#!/usr/bin/env python3
"""PreToolUse hook (Bash | PowerShell): refuse the commands a written rule used to forbid.

A rule written in CLAUDE.md is re-read at every answer and is still not a
guarantee. A check a machine can make belongs in a hook, and exits with code 2
so that the agent corrects itself instead of going through.

Two rules, both configurable (JSON file named by AGENT_HARNESS_CONFIG):

1. ``block_ai_attribution`` (default true): a commit, merge or pull request whose
   message carries an AI attribution (Co-Authored-By Claude, noreply@anthropic.com,
   "Generated with Claude Code"). The message is read in the command and in the
   file given by -F / --file / --body-file.
2. ``protected_filters`` (default empty): in a repository whose .gitattributes
   routes files through one of these git filters, refuse the gestures that would
   rewrite those files from the index: ``git stash`` (creation), ``git reset --hard``,
   ``git checkout|restore <protected path>``. Origin: a clean filter that strips
   private values before they reach git. A file restored from the index comes back
   stripped, and the values are gone.

Exit 0: let through. Exit 2: refuse, the reason goes to stderr for the agent.
Any internal error lets the command through: a broken guard must not block the machine.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

DEFAULT_CONFIG = {"block_ai_attribution": True, "protected_filters": []}

AI_MARKERS = [
    re.compile(r"co-authored-by:[^\n]*(claude|anthropic)", re.I),
    re.compile(r"noreply@anthropic\.com", re.I),
    re.compile(r"generated with \[?claude code", re.I),
]
RE_COMMIT = re.compile(r"\bgit\b[^\n|;&]*\bcommit\b|\bgh\s+pr\s+(create|edit)\b|\bgit\b[^\n|;&]*\bmerge\b")
RE_MESSAGE_FILE = re.compile(r"(?:-F|--file|--body-file)(?:\s+|=)(\"[^\"]+\"|'[^']+'|\S+)")
RE_STASH = re.compile(r"\bgit\b(?:\s+-C\s+\S+)?\s+stash\b(?!\s+(list|show|drop|clear|pop|apply|branch)\b)")
RE_RESET_HARD = re.compile(r"\bgit\b[^\n|;&]*\breset\b[^\n|;&]*--hard\b")
RE_CHECKOUT = re.compile(r"\bgit\b[^\n|;&]*\b(checkout|restore)\b([^\n|;&]*)")
RE_DASH_C = re.compile(r"\bgit\s+-C\s+(\"[^\"]+\"|'[^']+'|\S+)")
RE_CD = re.compile(r"(?:^|[;&|]\s*)(?:cd|Set-Location|pushd)\s+(\"[^\"]+\"|'[^']+'|\S+)")
RE_STRING = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")


def load_config() -> dict:
    path = os.environ.get("AGENT_HARNESS_CONFIG")
    cfg = dict(DEFAULT_CONFIG)
    if path:
        try:
            cfg.update(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return cfg


def _unquote(s: str) -> str:
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'" else s


def ai_attribution(command: str, cwd: Path) -> bool:
    if not RE_COMMIT.search(command):
        return False
    texts = [command]
    for m in RE_MESSAGE_FILE.finditer(command):
        p = Path(_unquote(m.group(1)))
        if not p.is_absolute():
            p = cwd / p
        try:
            texts.append(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return any(r.search(t) for t in texts for r in AI_MARKERS)


def protected_paths(folder: Path, filters) -> list[str]:
    """Paths routed through one of `filters` by the .gitattributes of the repository holding `folder`."""
    if not filters:
        return []
    wanted = {f"filter={f}" for f in filters}
    for d in [folder, *folder.parents]:
        ga = d / ".gitattributes"
        if ga.is_file():
            try:
                lines = ga.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            out = [ln.split()[0] for ln in lines
                   if ln.strip() and not ln.lstrip().startswith("#") and wanted & set(ln.split()[1:])]
            if out:
                return out
        if (d / ".git").exists():
            return []
    return []


def targeted_folders(command: str, cwd: Path) -> list[Path]:
    """The cwd, plus any folder given to `git -C` or `cd`."""
    out = [cwd]
    for m in RE_DASH_C.finditer(command):
        out.append(Path(_unquote(m.group(1))))
    for m in RE_CD.finditer(command):
        p = Path(_unquote(m.group(1)))
        out.append(p if p.is_absolute() else cwd / p)
    return out


def outside_text(command: str) -> str:
    """Blank out quoted strings that TALK about git (an echo, a note); a quoted path stays readable.

    Without this, `printf '... git stash ...' >> note.md` was refused (a real false positive)."""
    return RE_STRING.sub(lambda m: '""' if re.search(r"\bgit\s", m.group(0)) else m.group(0), command)


def risky_gesture(command: str, paths: list[str]) -> str | None:
    command = outside_text(command)
    if RE_STASH.search(command):
        return "git stash"
    if RE_RESET_HARD.search(command):
        return "git reset --hard"
    for m in RE_CHECKOUT.finditer(command):
        args = m.group(2)
        for p in paths:
            if p in args or Path(p).name in args:
                return f"git {m.group(1)} on {p}"
    return None


def verdict(entry: dict, config: dict | None = None) -> str | None:
    """The reason for refusing, or None if the command goes through."""
    config = config if config is not None else load_config()
    command = str((entry.get("tool_input") or {}).get("command") or "")
    if not command:
        return None
    cwd = Path(entry.get("cwd") or ".")
    if config.get("block_ai_attribution", True) and ai_attribution(command, cwd):
        return ("Refused: the commit or PR message carries an AI attribution (Co-Authored-By Claude, "
                "noreply@anthropic.com or 'Generated with Claude Code'). This repository's rule: no AI "
                "attribution, even if a tool instruction asks for one. Remove the line and run again.")
    filters = config.get("protected_filters") or []
    for folder in targeted_folders(command, cwd):
        paths = protected_paths(folder, filters)
        if not paths:
            continue
        gesture = risky_gesture(command, paths)
        if gesture:
            return (f"Refused: {gesture} in a repository where {', '.join(paths)} goes through the git "
                    f"filter {', '.join(filters)}. Restoring from the index brings the file back stripped "
                    "by the clean filter: its private values would be lost. To compare with HEAD, copy the "
                    "file elsewhere and use `git show HEAD:<path> > other_file`. To set other files aside, "
                    "make a work commit or a copy (`git stash push -- <files>` is refused too).")
    return None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    try:
        reason = verdict(json.load(sys.stdin))
    except Exception:
        return 0
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
