#!/usr/bin/env python3
"""Rework rate of closed sprints. Read only.

Counting "fix" commits measures how people write commit messages more than how
often work comes back. The unit here is the closed SPRINT. A sprint is reworked
if, within N days (14 by default) after its end, one of three signals appears:

  - fix_commit: a commit that is not the sprint's touches one of its code files,
    and its SUBJECT line holds a correction word (English or French, whole word).
    The fix is charged, file by file, to the LAST closed sprint that touched that
    file: a shared file does not rework all its authors;
  - reopened: a commit carrying the sprint id, dated after its end, touches code;
  - citation: another sprint cites its id near a correction word.

Companion indicator, independent of any message: the share of the code lines
written by the sprint that are rewritten within the window (git blame at the end,
then at end + N days).

Sprints are read from JSON state files (``--state-glob``, default ``**/STATE.json``):
any list under a ``sprints`` key whose items have ``id``, ``status`` ("done"),
``done_at`` (ISO date) and optionally ``mode`` ("vibe" | "spec") or ``gate``
(containing "SPEC"). The project name is the state file's folder name. The folders
holding state files are not code.

    agent-harness-rework --repo <repo> --days 90 [--json]
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

WINDOW = 14
CODE_EXT = {
    ".dart", ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".css", ".html", ".kt", ".kts", ".java",
    ".swift", ".sh", ".ps1", ".cmd", ".bat", ".gradle", ".yaml", ".yml", ".xml", ".toml", ".c", ".cc",
    ".cpp", ".h", ".sql", ".go", ".rs", ".rb", ".cs",
}
EXCLUDED_DIRS = ("docs/", ".claude/")
GENERATED = (".g.dart", ".freezed.dart", ".mocks.dart", "pubspec.lock", "package-lock.json")
CORRECTION = re.compile(
    # whole words: not French "fixe" (fixed rate), not "réparti" (split), not a tool name fix_ticket
    r"\b(fix|fixes|fixed|hotfix|bugfix|bugs?|regress\w*|revert\w*|broken|"
    r"corrig(?:e|é|ée|és|ées|er|ent|eons)|correctifs?|corrections?|"
    r"r[ée]par(?:e|é|ée|és|ées|er|ent|ation|ations)|r[ée]gress\w*|rattrap\w*|cass[ée]s?|rouvr\w*)\b",
    re.IGNORECASE)
NEAR = 80
ISO_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
ID_TOKEN = re.compile(r"(?<![\w.-])([A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+(?:\.\d+)*)(?![\w-])")


def is_code(path, excluded=()):
    c = path.replace("\\", "/")
    if c.startswith(EXCLUDED_DIRS + tuple(excluded)) or c.endswith(GENERATED):
        return False
    return os.path.splitext(c)[1].lower() in CODE_EXT


def _git(repo, *args):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


def _day(s):
    return dt.date.fromisoformat(s)


# --- sprints -----------------------------------------------------------------

def _collect(o, project, out):
    if isinstance(o, dict):
        for k, v in o.items():
            if k == "sprints" and isinstance(v, list):
                out += [(project, s) for s in v if isinstance(s, dict) and isinstance(s.get("id"), str)]
            _collect(v, project, out)
    elif isinstance(o, list):
        for v in o:
            _collect(v, project, out)


def read_sprints(repo, state_glob):
    """[(project, sprint)] and the state folders (relative, ending with /)."""
    out, folders = [], set()
    for f in sorted(Path(repo).glob(state_glob)):
        if ".git" in f.parts:
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        folders.add(f.parent.relative_to(repo).as_posix().rstrip("/") + "/")
        _collect(d, f.parent.name, out)
    return out, tuple(sorted(x for x in folders if x != "./"))


def _texts(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for v in o.values():
            yield from _texts(v)
    elif isinstance(o, list):
        for v in o:
            yield from _texts(v)


def mode_of(s):
    m = str(s.get("mode") or "").strip().lower()
    if m == "vibe":
        return "vibe"
    if m in ("spec", "specified", "specifie", "spécifié"):
        return "spec"
    if "SPEC" in str(s.get("gate") or "").upper() or s.get("spec"):
        return "spec"
    return "unknown"


def id_pattern(sid):
    return re.compile(r"(?<![\w.-])" + re.escape(sid) + r"(?![\w-]|\.\d)")


# --- commits -----------------------------------------------------------------

def read_commits(repo):
    """Non-merge commits of HEAD, newest first: (sha, day, message, [files])."""
    raw = _git(repo, "log", "--no-merges", "--no-renames", "--name-only", "--format=%x1e%H%x1f%cs%x1f%B%x1f")
    out = []
    for block in raw.split("\x1e"):
        if not block.strip():
            continue
        sha, day, msg, files = block.split("\x1f", 3)
        out.append((sha, _day(day), msg.strip(), [ln.strip() for ln in files.splitlines() if ln.strip()]))
    return out


def count_lines(repo, rev, path, shas):
    """Lines of `path` at `rev` whose blame falls in `shas`."""
    p = subprocess.run(["git", "-C", repo, "blame", "--porcelain", rev, "--", path],
                       capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        return 0   # file gone at this revision: no line left
    return sum(1 for ln in p.stdout.splitlines()
               if len(ln) > 40 and ln[40] == " " and re.match(r"^[0-9a-f]{40} \d+ \d+", ln) and ln[:40] in shas)


# --- measure -----------------------------------------------------------------

def _signal(r, signal, sha, msg):
    r["signals"].append(signal)
    r["evidence"].append({"signal": signal, "commit": sha[:10], "subject": (msg.splitlines()[0] if msg else "")[:120]})


def measure(repo, days, today=None, window=WINDOW, lines=True, state_glob="**/STATE.json"):
    now = _day(today) if today else dt.date.today()
    start = now - dt.timedelta(days=days)
    sprints, state_dirs = read_sprints(repo, state_glob)
    commits = read_commits(repo)

    def code(path):
        return is_code(path, state_dirs)

    projects_by_id = collections.defaultdict(set)
    for pr, s in sprints:
        projects_by_id[s["id"]].add(pr)

    def ambiguous(sid):
        return len(projects_by_id[sid]) > 1 or "-" not in sid

    def commits_of(pr, sid):
        rx = id_pattern(sid)
        return [c for c in commits if rx.search(c[2]) and (not ambiguous(sid) or pr.lower() in c[2].lower())]

    # citations: (project, cited id) -> [(citing project, citing id, its end day or None)]
    citations = collections.defaultdict(list)
    for pr, s in sprints:
        m = ISO_DATE.match(str(s.get("done_at") or ""))
        day_b = _day(m.group(1)) if m else None
        seen = set()
        for t in _texts({k: v for k, v in s.items() if k != "id"}):
            if not CORRECTION.search(t):
                continue
            for mm in ID_TOKEN.finditer(t):
                sid = mm.group(1)
                if sid == s["id"] or sid in seen or sid not in projects_by_id:
                    continue
                if not CORRECTION.search(t[max(0, mm.start() - NEAR):mm.end() + NEAR]):
                    continue
                seen.add(sid)
                targets = projects_by_id[sid] if not ambiguous(sid) else ({pr} & projects_by_id[sid])
                for target in targets:
                    citations[(target, sid)].append((pr, s["id"], day_b))

    results = []
    for pr, s in sprints:
        if str(s.get("status")) != "done":
            continue
        sid = s["id"]
        own = commits_of(pr, sid)
        m = ISO_DATE.match(str(s.get("done_at") or ""))
        if m:
            end, source = _day(m.group(1)), "done_at"
        elif own:
            end, source = max(c[1] for c in own), "commit"
        else:
            end, source = None, None
        r = {"project": pr, "id": sid, "end": end.isoformat() if end else None, "end_source": source,
             "mode": mode_of(s), "reworked": False, "signals": [], "evidence": [], "files": [],
             "lines": None, "lines_rewritten": None}
        if end is None:
            r["status"] = "undatable"
            results.append(r)
            continue
        if end < start or end > now:
            continue
        before = [c for c in own if c[1] <= end]
        files = sorted({f for c in before for f in c[3] if code(f)})
        r["files"] = files
        if end + dt.timedelta(days=window) > now:
            r["status"] = "observing"
        elif not files:
            r["status"] = "no_code"
        else:
            r["status"] = "measurable"
        results.append(r)
        if r["status"] != "measurable":
            continue
        bound = end + dt.timedelta(days=window)
        own_shas = {c[0] for c in own}
        r["_shas"] = own_shas
        for sha, day, msg, fs in commits:
            if sha in own_shas and end < day <= bound and any(map(code, fs)):
                _signal(r, "reopened", sha, msg)
                break
        for (pr_b, id_b, day_b) in citations.get((pr, sid), []):
            if day_b is None or end < day_b <= bound:
                r["signals"].append("citation")
                r["evidence"].append({"signal": "citation", "sprint": f"{pr_b}/{id_b}"})
                break
        if lines and before:
            shas_before = {c[0] for c in before}
            last = before[0][0]   # git log: newest first
            after = _git(repo, "rev-list", "-1", "--before=" + bound.isoformat() + "T23:59:59", "HEAD").strip()
            n0 = sum(count_lines(repo, last, f, shas_before) for f in files)
            n1 = sum(count_lines(repo, after, f, shas_before) for f in files) if after else n0
            r["lines"], r["lines_rewritten"] = n0, max(0, n0 - n1)

    measurable = [r for r in results if r["status"] == "measurable"]
    by_file = collections.defaultdict(list)
    for r in measurable:
        for f in r["files"]:
            by_file[f].append(r)
    for sha, day, msg, fs in commits:
        subject = msg.splitlines()[0] if msg else ""
        if not CORRECTION.search(subject):
            continue
        for f in fs:
            cands = [r for r in by_file.get(f, ()) if sha not in r["_shas"]
                     and _day(r["end"]) < day <= _day(r["end"]) + dt.timedelta(days=window)]
            if not cands:
                continue
            latest = max(r["end"] for r in cands)
            for r in cands:
                if r["end"] == latest and "fix_commit" not in r["signals"]:
                    _signal(r, "fix_commit", sha, msg)
    for r in results:
        r.pop("_shas", None)
        r["reworked"] = bool(r["signals"])
    rew = [r for r in measurable if r["reworked"]]

    def rate(a, b):
        return round(a / b, 4) if b else None

    by_mode = {}
    for mode in ("spec", "vibe", "unknown"):
        sub = [r for r in measurable if r["mode"] == mode]
        k = sum(r["reworked"] for r in sub)
        by_mode[mode] = {"measurable": len(sub), "reworked": k, "rate": rate(k, len(sub))}
    l0 = sum(r["lines"] or 0 for r in measurable)
    l1 = sum(r["lines_rewritten"] or 0 for r in measurable)
    count = collections.Counter(r["status"] for r in results)
    return {
        "repo": os.path.abspath(repo), "today": now.isoformat(), "days": days, "window_days": window,
        "observed_ends": [start.isoformat(), (now - dt.timedelta(days=window)).isoformat()],
        "closed_sprints": len(results), "measurable": len(measurable), "observing": count["observing"],
        "no_code": count["no_code"], "undatable": count["undatable"], "reworked": len(rew),
        "rework_rate": rate(len(rew), len(measurable)),
        "by_signal": dict(collections.Counter(x for r in rew for x in r["signals"])),
        "by_mode": by_mode,
        "lines": {"written": l0, "rewritten": l1, "rate": rate(l1, l0)} if lines else None,
        "sprints": results,
    }


def text(r):
    def pc(x):
        return "n/a" if x is None else f"{100 * x:.1f} %"
    out = [f"Rework rate: {r['repo']}",
           f"  ends observed from {r['observed_ends'][0]} to {r['observed_ends'][1]}"
           f" ({r['days']} days, rework window {r['window_days']} days)",
           f"  reworked: {r['reworked']}/{r['measurable']} = {pc(r['rework_rate'])}",
           "  signals: " + (", ".join(f"{k} {v}" for k, v in sorted(r["by_signal"].items())) or "none"),
           f"  not counted: {r['observing']} observing, {r['no_code']} without attributable code,"
           f" {r['undatable']} undatable"]
    out += [f"  {m:8}: {v['reworked']}/{v['measurable']} = {pc(v['rate'])}" for m, v in r["by_mode"].items()]
    if r["lines"]:
        ln = r["lines"]
        out.append(f"  lines rewritten within {r['window_days']} days: {ln['rewritten']}/{ln['written']} = {pc(ln['rate'])}")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--window", type=int, default=WINDOW)
    ap.add_argument("--today", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--state-glob", default="**/STATE.json")
    ap.add_argument("--no-lines", action="store_true", help="skip rewritten lines (git blame)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    r = measure(a.repo, a.days, a.today, a.window, not a.no_lines, a.state_glob)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(r, ensure_ascii=False, indent=1) if a.json else text(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
