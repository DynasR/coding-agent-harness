"""Rework rate: one small git repo with fixed dates, one witness per case of the definition."""
import json
import os
import subprocess
import sys

import pytest

from agent_harness import rework_rate as rr

TODAY = "2026-12-05"


def _git(repo, *args, date=None):
    env = dict(os.environ)
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})
    if date:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date + "T12:00:00"
    subprocess.run(["git", "-C", repo, *args], check=True, env=env, capture_output=True)


def _commit(repo, date, message, files):
    for path, text in files.items():
        p = os.path.join(repo, *path.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, date=date)


SPRINTS_ALPHA = [
    {"id": "AL-01", "status": "done", "done_at": "2026-11-01", "gate": "SPEC"},
    {"id": "AL-02", "status": "done", "done_at": "2026-11-02", "gate": "BUILD", "mode": "vibe"},
    {"id": "AL-03", "status": "done", "done_at": "2026-11-03"},
    {"id": "AL-04", "status": "done", "done_at": "2026-11-08",
     "note": "Regression from AL-03 fixed (the total was wrong)."},
    {"id": "AL-05", "status": "done", "done_at": "2026-11-03"},
    {"id": "AL-06", "status": "done", "done_at": "2026-11-28"},
    {"id": "AL-07", "status": "done", "done_at": "2026-11-04"},
    {"id": "AL-08", "status": "done", "done_at": "closed by an audit pass"},
    {"id": "AL-09", "status": "todo"},
    {"id": "AL-10", "status": "done", "done_at": "2026-11-09"},
    {"id": "AL-11", "status": "done", "done_at": "2026-11-10"},
    {"id": "AL-12", "status": "done", "done_at": "2026-11-10"},
    {"id": "AL-13", "status": "done", "done_at": "2026-11-10"},
]


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    repo = str(tmp_path_factory.mktemp("rework"))
    _git(repo, "init", "-q")
    state = {"project": "alpha", "phases": [{"id": "P1", "status": "done", "sprints": SPRINTS_ALPHA}]}
    beta = {"project": "beta", "sprints": [{"id": "AL-01", "status": "done", "done_at": "2026-11-01"}]}
    _commit(repo, "2026-10-01", "init", {"work/alpha/STATE.json": json.dumps(state),
                                         "work/beta/STATE.json": json.dumps(beta), "README.md": "x\n"})
    # AL-01 is ambiguous (also in beta): the message names the project
    _commit(repo, "2026-11-01", "alpha AL-01: create a", {"lib/a.py": "a = 1\n"})
    _commit(repo, "2026-11-02", "alpha AL-02: create b", {"lib/b.py": "b1\nb2\nb3\nb4\n"})
    _commit(repo, "2026-11-03", "alpha AL-03: create c", {"lib/c.py": "c = 1\n"})
    _commit(repo, "2026-11-03", "alpha AL-05: create e", {"lib/e.py": "e = 1\n"})
    _commit(repo, "2026-11-04", "alpha AL-07: docs", {"docs/x.md": "doc\n"})
    # AL-08 has no ISO date: its end is the day of its last commit
    _commit(repo, "2026-11-04", "alpha AL-08: create f", {"lib/f.py": "f = 1\n"})
    _commit(repo, "2026-11-05", "small fix of the computation", {"lib/a.py": "a = 2\n"})
    # no correction word: AL-02 not reworked, 2 of its 4 lines rewritten
    _commit(repo, "2026-11-06", "add an option", {"lib/b.py": "b1\nB2\nB3\nb4\nb5\n"})
    # AL-05 reopened: its id comes back after its end, on code
    _commit(repo, "2026-11-07", "alpha AL-05: follow-up", {"lib/e.py": "e = 2\n"})
    # a script inside the tracking folder is not product code
    _commit(repo, "2026-11-07", "fix tracking script", {"work/alpha/tool.py": "x = 1\n"})
    _commit(repo, "2026-11-08", "alpha AL-04: create d", {"lib/d.py": "d = 1\n"})
    # correction on b.py 28 days later: outside the window
    _commit(repo, "2026-11-30", "corrige b", {"lib/b.py": "b1\nB2\nB3\nb4\nb6\n"})
    _commit(repo, "2026-11-28", "alpha AL-06: create g", {"lib/g.py": "g = 1\n"})
    # two sprints on one file: the fix goes to the last one that touched it (French word)
    _commit(repo, "2026-11-09", "alpha AL-10: create h", {"lib/h.py": "h = 1\n"})
    _commit(repo, "2026-11-10", "alpha AL-11: extend h", {"lib/h.py": "h = 1\nh2 = 2\n"})
    _commit(repo, "2026-11-12", "corrige h", {"lib/h.py": "h = 1\nh2 = 3\n"})
    # correction word in the body only: prose does not count
    _commit(repo, "2026-11-10", "alpha AL-12: create k", {"lib/k.py": "k = 1\n"})
    _commit(repo, "2026-11-11", "evolve k\n\nAlso fixes a typo.", {"lib/k.py": "k = 2\n"})
    # false friends: French "fixe", "réparti", a tool name fix_ticket
    _commit(repo, "2026-11-10", "alpha AL-13: create m", {"lib/m.py": "m = 1\n"})
    _commit(repo, "2026-11-11", "loyer fixe réparti, see fix_ticket", {"lib/m.py": "m = 2\n"})
    return repo


@pytest.fixture(scope="module")
def r(repo):
    return rr.measure(repo, days=60, today=TODAY)


@pytest.fixture(scope="module")
def s(r):
    by = {(x["project"], x["id"]): x for x in r["sprints"]}
    return lambda sid, project="alpha": by[(project, sid)]


def test_fix_commit_on_the_same_files(s):
    assert s("AL-01")["reworked"] and "fix_commit" in s("AL-01")["signals"]


def test_touch_up_without_correction_word_is_not_rework(s):
    assert not s("AL-02")["reworked"]


def test_fix_outside_the_window_does_not_count(s):
    assert s("AL-02")["signals"] == []


def test_citation_by_another_sprint(s):
    assert s("AL-03")["reworked"] and "citation" in s("AL-03")["signals"]
    assert not s("AL-04")["reworked"]


def test_id_coming_back_after_the_end_reopens(s):
    assert "reopened" in s("AL-05")["signals"]


def test_incomplete_window_is_observing(s):
    assert s("AL-06")["status"] == "observing"


def test_no_code_is_not_measurable(s):
    assert s("AL-07")["status"] == "no_code"


def test_end_date_from_last_commit(s):
    assert (s("AL-08")["end"], s("AL-08")["end_source"]) == ("2026-11-04", "commit")
    assert not s("AL-08")["reworked"]


def test_ambiguous_id_without_project_name_is_not_attributed(s):
    assert s("AL-01", "beta")["status"] == "no_code"
    assert s("AL-01")["files"] == ["lib/a.py"]


def test_open_sprint_is_ignored(r):
    assert ("alpha", "AL-09") not in {(x["project"], x["id"]) for x in r["sprints"]}


def test_fix_goes_to_the_last_sprint_of_the_file(s):
    assert "fix_commit" in s("AL-11")["signals"] and not s("AL-10")["reworked"]


def test_correction_word_in_the_body_does_not_count(s):
    assert not s("AL-12")["reworked"]


def test_false_friends_do_not_count(s):
    assert not s("AL-13")["reworked"]


def test_tracking_folder_is_not_code():
    assert not rr.is_code("work/alpha/tool.py", ("work/alpha/",))
    assert rr.is_code("lib/a.py", ("work/alpha/",))


def test_named_evidence(s):
    assert s("AL-01")["evidence"][0]["subject"] == "small fix of the computation"


def test_global_rate(r):
    # measurable: AL-01 02 03 04 05 08 10 11 12 13; reworked: 01 03 05 11
    assert (r["measurable"], r["reworked"]) == (10, 4)
    assert r["rework_rate"] == pytest.approx(0.4)


def test_modes(r, s):
    assert (s("AL-01")["mode"], s("AL-02")["mode"], s("AL-03")["mode"]) == ("spec", "vibe", "unknown")
    bm = r["by_mode"]
    assert (bm["spec"]["measurable"], bm["spec"]["reworked"]) == (1, 1)
    assert (bm["vibe"]["measurable"], bm["vibe"]["reworked"]) == (1, 0)


def test_lines_rewritten_in_the_window(s):
    assert (s("AL-02")["lines"], s("AL-02")["lines_rewritten"]) == (4, 2)


def test_days_filter(repo):
    r30 = rr.measure(repo, days=30, today=TODAY)
    ids = {x["id"] for x in r30["sprints"] if x["status"] == "measurable"}
    assert ids == {"AL-04", "AL-10", "AL-11", "AL-12", "AL-13"}


def test_cli_json_and_text(repo, src_env):
    base = [sys.executable, "-m", "agent_harness.rework_rate", "--repo", repo, "--days", "60", "--today", TODAY]
    p = subprocess.run(base + ["--json"], capture_output=True, text=True, encoding="utf-8", env=src_env)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["reworked"] == 4
    p = subprocess.run(base, capture_output=True, text=True, encoding="utf-8", env=src_env)
    assert p.returncode == 0 and "4/10" in p.stdout
