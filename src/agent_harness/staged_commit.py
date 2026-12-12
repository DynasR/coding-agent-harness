#!/usr/bin/env python3
"""Staged commits: the agent prepares, the human commits with one click, without calling the agent back.

Before: the agent asked "shall I commit?" and the human had to answer. Now the
agent PREPARES a commit (message + named files, frozen by a SHA-256 fingerprint
of their content) and the human runs one command. If a file changed since the
preparation, the commit is REFUSED and the gap is shown: what gets committed is
exactly what was reviewed.

    agent-harness-commit prepare <repo> -m "message" <file>...    # agent: add a commit to the queue
    agent-harness-commit prepare <repo> -F msg.txt <file>...      # multi-line message from a file
    agent-harness-commit prepare <repo> --replace 002 -m ... <f>  # redo pending commit 002 (same slot)
    agent-harness-commit show [<repo>]                            # the queue, and the gap of each entry
    agent-harness-commit commit [<repo>] [--id 002]               # human: commit the queue (no repo: all)
    agent-harness-commit cancel <repo> [<id>]                     # drop the queue, or one entry
    agent-harness-commit status --json                            # for a dashboard

Queue: several sessions can work in the same repository. Each preparation ADDS a
commit to the repository's queue; a file is never in two pending commits (the
second preparation is refused, or the first commit would carry the work of the
second). `commit` writes the queue in order, one commit per topic; a refusal does
not stop the next ones. HEAD moving on (a queued commit, a commit by hand) is a
gap only if a file of THIS commit was committed meanwhile.

Where: ``$AGENT_HARNESS_HOME/staged/<name>-<hash>/<NNN>.json`` (default
``~/.agent-harness``), outside the repositories: nothing to ignore, nothing versioned.

Guards (at preparation AND at commit): message not empty and without AI
attribution; files named one by one (never "everything"); no secret or private
path; each file carries a change; nothing ignored by git. At commit only: same
branch, files not committed meanwhile, same content as prepared.
The commit runs ``git add -- <files>`` then ``git commit -F <message> -- <files>``:
only these files leave, whatever else was staged stays staged; hooks run (never --no-verify).

Exit codes: 0 ok, 1 refusal (gap, guard, git), 2 usage or nothing ready.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from agent_harness.command_guard import AI_MARKERS

VERSION = 1
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

FORBIDDEN_SEGMENTS = {"private-data", "secrets"}
RE_FORBIDDEN_NAME = re.compile(r"^(\.env(\..*)?|settings\.local\.json|credentials.*\.json|id_(rsa|ed25519).*"
                               r"|.*\.(pem|key|p12|pfx|keystore|jks))$", re.I)


class Refusal(Exception):
    pass


def home() -> Path:
    return Path(os.environ.get("AGENT_HARNESS_HOME") or (Path.home() / ".agent-harness"))


def staged_dir() -> Path:
    return home() / "staged"


# ---------------------------------------------------------------- git

def git(repo: Path, *args: str, ok=(0,)) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    out = r.stdout.decode("utf-8", "replace")
    if r.returncode not in ok:
        raise Refusal(f"git {' '.join(args)}: {r.stderr.decode('utf-8', 'replace').strip() or out.strip()}")
    return out


def root(path) -> Path:
    p = Path(path).resolve()
    if not p.exists():
        raise Refusal(f"folder not found: {p}")
    return Path(git(p, "rev-parse", "--show-toplevel").strip()).resolve()


def key(repo: Path) -> str:
    h = hashlib.sha1(os.path.normcase(str(repo)).encode("utf-8")).hexdigest()[:8]
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", repo.name).strip("-") or "repo"
    return f"{name}-{h}"


def fingerprint(repo: Path, rel: str):
    f = repo / rel
    return hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else None


def branch(repo: Path) -> str:
    # --show-current also answers on a branch without any commit
    return git(repo, "branch", "--show-current").strip() or "HEAD"


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "--verify", "-q", "HEAD", ok=(0, 1)).strip()   # empty: no commit yet


def changed(repo: Path) -> set:
    """Paths (relative, /) that differ from HEAD in the index or the tree, untracked included (not ignored)."""
    out = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    seen, parts, i = set(), out.split("\0"), 0
    while i < len(parts):
        m = parts[i]
        if len(m) > 3:
            seen.add(m[3:])
            if m[0] in "RC":          # rename: the original path follows
                i += 1
                if i < len(parts) and parts[i]:
                    seen.add(parts[i])
        i += 1
    return seen


# ---------------------------------------------------------------- guards

def forbidden_path(rel: str) -> str | None:
    parts = rel.replace("\\", "/").split("/")
    if FORBIDDEN_SEGMENTS & {p.lower() for p in parts}:
        return "private data"
    if RE_FORBIDDEN_NAME.match(parts[-1]):
        return "secret"
    return None


def guard_message(message: str) -> None:
    if not message.strip():
        raise Refusal("empty message")
    if any(r.search(message) for r in AI_MARKERS):
        raise Refusal("the message carries an AI attribution (Co-Authored-By, Claude...): forbidden")


def normalize(repo: Path, files) -> list[str]:
    rels = []
    for f in files:
        p = Path(f)
        p = p if p.is_absolute() else repo / p
        try:
            rel = p.resolve().relative_to(repo).as_posix()
        except ValueError:
            raise Refusal(f"outside the repository: {f}")
        if rel in ("", "."):
            raise Refusal("name the files one by one (never the whole repository)")
        if rel not in rels:
            rels.append(rel)
    if not rels:
        raise Refusal("no file: name the files of the commit")
    return rels


def guard_files(repo: Path, rels: list[str]) -> None:
    for rel in rels:
        why = forbidden_path(rel)
        if why:
            raise Refusal(f"{rel}: {why}, never committed this way")
        if (repo / rel).is_dir():
            raise Refusal(f"{rel} is a folder: name the files one by one")
    ch = changed(repo)
    unchanged = [r for r in rels if r not in ch]
    if unchanged:
        ignored = git(repo, "check-ignore", "--", *unchanged, ok=(0, 1)).split()
        if ignored:
            raise Refusal("ignored by git: " + ", ".join(ignored))
        raise Refusal("nothing to commit for: " + ", ".join(unchanged))


# ---------------------------------------------------------------- the queue of a repository

def queue_dir(repo: Path) -> Path:
    return staged_dir() / key(repo)


def entries(repo: Path) -> list[Path]:
    d = queue_dir(repo)
    return sorted(d.glob("[0-9][0-9][0-9].json")) if d.is_dir() else []


def pending_repos() -> list[Path]:
    d = staged_dir()
    if not d.is_dir():
        return []
    out, seen = [], set()
    for sub in sorted(x for x in d.iterdir() if x.is_dir()):
        for f in sorted(sub.glob("[0-9][0-9][0-9].json")):
            try:
                repo = Path(json.loads(f.read_text(encoding="utf-8"))["repo"])
            except (OSError, ValueError, KeyError):
                continue
            k = os.path.normcase(str(repo))
            if k not in seen:
                seen.add(k)
                out.append(repo)
            break
    return out


def ident(f: Path) -> str:
    return f.stem


def title(obj: dict) -> str:
    return obj["message"].strip().splitlines()[0]


def read(f: Path) -> dict:
    obj = json.loads(f.read_text(encoding="utf-8"))
    if obj.get("version") != VERSION:
        raise Refusal(f"{f.name}: unknown version {obj.get('version')}")
    return obj


# ---------------------------------------------------------------- prepare / show / commit

def prepare(repo_arg, message: str, files, replace: str | None = None) -> Path:
    repo = root(repo_arg)
    guard_message(message)
    rels = normalize(repo, files)
    guard_files(repo, rels)
    queue = entries(repo)
    if replace is not None and not any(ident(f) == replace for f in queue):
        raise Refusal(f"no pending commit {replace} in {repo.name}")
    for f in queue:
        if ident(f) == replace:
            continue
        other = read(f)
        common = sorted(set(rels) & {x["path"] for x in other["files"]})
        if common:
            raise Refusal(f"already in pending commit {ident(f)} '{title(other)}': {', '.join(common)}\n"
                          f"  a file is in ONE pending commit only. Replace that one: --replace {ident(f)}; "
                          f"or drop it: cancel <repo> {ident(f)}")
    obj = {"version": VERSION, "repo": str(repo), "branch": branch(repo), "head": head(repo),
           "message": message.strip() + "\n",
           "files": [{"path": r, "sha256": fingerprint(repo, r)} for r in rels],
           "prepared_at": dt.datetime.now().isoformat(timespec="seconds")}
    if replace is not None:
        f = queue_dir(repo) / f"{replace}.json"
    else:
        n = max((int(ident(x)) for x in queue), default=0) + 1
        f = queue_dir(repo) / f"{n:03d}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, f)
    return f


def gap(obj: dict) -> list[str]:
    """What moved since the preparation; empty means it can be committed as is."""
    repo = Path(obj["repo"])
    if not repo.is_dir():
        return [f"repository not found: {repo}"]
    out = []
    b = branch(repo)
    if b != obj["branch"]:
        out.append(f"branch: prepared on {obj['branch']}, now on {b}")
    h = head(repo)
    rels = [e["path"] for e in obj["files"]]
    if h and h != obj["head"]:
        r = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", obj["head"] or EMPTY_TREE, "HEAD",
                            "--", *rels], capture_output=True)
        if r.returncode != 0:
            out.append(f"start commit {obj['head'][:7]} not found (history rewritten?)")
        else:
            out += [f"{n.strip()}: committed meanwhile"
                    for n in r.stdout.decode("utf-8", "replace").split("\n") if n.strip()]
    for e in obj["files"]:
        now = fingerprint(repo, e["path"])
        if now != e["sha256"]:
            what = "deleted since" if now is None else ("recreated since" if e["sha256"] is None else "modified since")
            out.append(f"{e['path']}: {what} the preparation")
    return out


def commit_one(f: Path) -> str:
    obj = read(f)
    repo = Path(obj["repo"])
    g = gap(obj)
    if g:
        raise Refusal("files changed since the preparation, nothing is committed:\n  - " + "\n  - ".join(g)
                      + "\n  ask the agent to prepare again (--replace), or cancel and commit by hand.")
    guard_message(obj["message"])
    rels = [x["path"] for x in obj["files"]]
    guard_files(repo, rels)
    git(repo, "add", "-A", "--", *rels)
    fd, msg = tempfile.mkstemp(prefix="staged-commit-", suffix=".txt")
    try:
        with os.fdopen(fd, "wb") as w:
            w.write(obj["message"].encode("utf-8"))
        git(repo, "commit", "-F", msg, "--", *rels)
    finally:
        os.unlink(msg)
    sha = git(repo, "rev-parse", "--short", "HEAD").strip()
    f.unlink()
    return f"{repo.name}: commit {sha} - {title(obj)} ({len(rels)} file(s))"


def commit_repo(repo: Path, only: str | None = None) -> tuple[int, int]:
    """Commit the queue in order (or the single entry `only`). Returns (done, refused)."""
    done = refused = 0
    for f in entries(repo):
        if only is not None and ident(f) != only:
            continue
        try:
            print(commit_one(f))
            done += 1
        except Refusal as e:
            print(f"REFUSED - {repo.name} #{ident(f)}: {e}")
            refused += 1
    return done, refused


def describe(f: Path) -> str:
    obj = read(f)
    lines = [f"  #{ident(f)}  [{obj['branch']}]  prepared {obj['prepared_at']}",
             "    message: " + obj["message"].strip().replace("\n", "\n             "),
             "    files: " + ", ".join(x["path"] for x in obj["files"])]
    g = gap(obj)
    lines.append("    GAP:\n      - " + "\n      - ".join(g) if g else "    ready: nothing moved since the preparation")
    return "\n".join(lines)


def status() -> list[dict]:
    out = []
    for repo in pending_repos():
        x = {"repo": str(repo), "pending": []}
        for f in entries(repo):
            try:
                obj = read(f)
                x["pending"].append({"id": ident(f), "message": obj["message"].strip(),
                                     "files": [y["path"] for y in obj["files"]], "gap": gap(obj),
                                     "prepared_at": obj["prepared_at"]})
            except (Refusal, OSError, ValueError, KeyError) as err:
                x["pending"].append({"id": ident(f), "message": f"unreadable: {err}", "files": [],
                                     "gap": [f"{f.name} unreadable"], "prepared_at": None})
        out.append(x)
    return out


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    p = argparse.ArgumentParser(description="Commits prepared by an agent, run by a human.")
    sp = p.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("prepare")
    a.add_argument("repo")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("-m", dest="message")
    g.add_argument("-F", dest="message_file")
    a.add_argument("--replace", metavar="N", help="replace pending commit N (same slot in the queue)")
    a.add_argument("files", nargs="+")
    v = sp.add_parser("show")
    v.add_argument("repo", nargs="?")
    c = sp.add_parser("commit")
    c.add_argument("repo", nargs="?")
    c.add_argument("--id", help="only this entry of the queue (needs a repo)")
    n = sp.add_parser("cancel")
    n.add_argument("repo")
    n.add_argument("id", nargs="?", help="a single entry (default: the whole queue)")
    s = sp.add_parser("status")
    s.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    try:
        if a.cmd == "status":
            rows = status()
            if a.json:
                print(json.dumps(rows, ensure_ascii=False))
            else:
                for x in rows:
                    print(f"{x['repo']}: {len(x['pending'])} pending"
                          + "".join(f"\n  {y['id']} {y['message'].splitlines()[0]}"
                                    + (" (GAP)" if y["gap"] else "") for y in x["pending"]))
            return 0
        if a.cmd == "prepare":
            msg = a.message if a.message is not None else Path(a.message_file).read_text(encoding="utf-8")
            f = prepare(a.repo, msg, a.files, a.replace)
            print(f"Pending commit: {f}")
            print(describe(f))
            return 0
        if a.cmd == "cancel":
            fs = [f for f in entries(root(a.repo)) if a.id is None or ident(f) == a.id]
            for f in fs:
                f.unlink()
            print(f"{len(fs)} pending commit(s) dropped." if fs else "Nothing pending for this repository.")
            return 0
        only = getattr(a, "id", None)
        if only and not a.repo:
            raise Refusal("--id needs a repository")
        repos = [root(a.repo)] if a.repo else pending_repos()
        repos = [r for r in repos if entries(r)]
        if not repos:
            print("No pending commit" + (f" for {a.repo}" if a.repo else "") + ".")
            return 2
        if a.cmd == "show":
            for r in repos:
                print(r)
                print("\n".join(describe(f) for f in entries(r)))
            return 0
        code = 0
        for r in repos:
            done, refused = commit_repo(r, only)
            if refused or (only and not done):
                code = 1
        return code
    except Refusal as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
