"""Staged commits: what gets committed is exactly what was prepared, or nothing."""
import json
import os
import subprocess

import pytest

from agent_harness import staged_commit as sc


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    h = tmp_path / "harness-home"
    monkeypatch.setenv("AGENT_HARNESS_HOME", str(h))
    return h


def new_repo(path, first_commit=True):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "test")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    if first_commit:
        (path / "a.txt").write_text("a\n")
        (path / "b.txt").write_text("b\n")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture
def repo(tmp_path):
    return new_repo(tmp_path / "repo")


def log_subjects(repo):
    return git(repo, "log", "--format=%s").split("\n")[:-1]


def files_of_head(repo):
    return git(repo, "show", "--name-only", "--format=", "HEAD").split()


# --- prepare then commit --------------------------------------------------------

def test_only_named_files_are_committed(repo):
    (repo / "a.txt").write_text("a2\n")
    (repo / "b.txt").write_text("b2\n")
    sc.prepare(repo, "change a", ["a.txt"])
    assert sc.main(["commit", str(repo)]) == 0
    assert files_of_head(repo) == ["a.txt"]
    assert "b.txt" in git(repo, "status", "--porcelain")


def test_repo_without_any_commit(tmp_path):
    r = new_repo(tmp_path / "empty", first_commit=False)
    (r / "x.txt").write_text("x\n")
    sc.prepare(r, "first", ["x.txt"])
    assert sc.main(["commit", str(r)]) == 0
    assert log_subjects(r) == ["first"]


def test_file_changed_after_preparation_is_refused_with_the_gap(repo, capsys):
    (repo / "a.txt").write_text("a2\n")
    sc.prepare(repo, "change a", ["a.txt"])
    (repo / "a.txt").write_text("a3\n")
    assert sc.main(["commit", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "a.txt" in out and "modified since" in out
    assert log_subjects(repo) == ["init"]


def test_head_moving_on_other_files_does_not_block(repo):
    (repo / "a.txt").write_text("a2\n")
    sc.prepare(repo, "change a", ["a.txt"])
    (repo / "b.txt").write_text("b2\n")
    git(repo, "commit", "-q", "-m", "by hand", "--", "b.txt")
    assert sc.main(["commit", str(repo)]) == 0
    assert log_subjects(repo)[0] == "change a"


def test_file_committed_meanwhile_is_refused(repo):
    (repo / "a.txt").write_text("a2\n")
    sc.prepare(repo, "change a", ["a.txt"])
    git(repo, "commit", "-q", "-m", "by hand", "--", "a.txt")
    (repo / "a.txt").write_text("a2\n")
    assert sc.main(["commit", str(repo)]) == 1


def test_prepared_deletion_is_committed(repo):
    (repo / "b.txt").unlink()
    sc.prepare(repo, "drop b", ["b.txt"])
    assert sc.main(["commit", str(repo)]) == 0
    assert "b.txt" not in git(repo, "ls-files")


def test_ai_attribution_refused(repo):
    (repo / "a.txt").write_text("a2\n")
    with pytest.raises(sc.Refusal):
        sc.prepare(repo, "x\n\nCo-Authored-By: Claude <noreply@anthropic.com>", ["a.txt"])


@pytest.mark.parametrize("rel", [".env", "config/id_ed25519", "private-data/accounts.csv",
                                 "deploy/server.pem", "settings.local.json"])
def test_secrets_and_private_paths_refused(repo, rel):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("secret\n")
    with pytest.raises(sc.Refusal):
        sc.prepare(repo, "x", [rel])


def test_unchanged_file_folder_or_whole_repo_refused(repo):
    (repo / "dir").mkdir()
    (repo / "dir" / "f.txt").write_text("f\n")
    for files in (["a.txt"], ["dir"], ["."], []):
        with pytest.raises(sc.Refusal):
            sc.prepare(repo, "x", files)


def test_nothing_ready_exits_2(repo):
    assert sc.main(["commit", str(repo)]) == 2


def test_multiline_utf8_message_is_kept(repo):
    (repo / "a.txt").write_text("a2\n")
    msg = "Résumé : déjà vu\n\nCorps sur deux lignes,\navec accents é à ü."
    sc.prepare(repo, msg, ["a.txt"])
    assert sc.main(["commit", str(repo)]) == 0
    assert git(repo, "log", "-1", "--format=%B").strip() == msg


# --- the queue ------------------------------------------------------------------

def test_two_topics_two_commits_in_order(repo):
    (repo / "a.txt").write_text("a2\n")
    (repo / "b.txt").write_text("b2\n")
    sc.prepare(repo, "topic one", ["a.txt"])
    sc.prepare(repo, "topic two", ["b.txt"])
    assert sc.main(["commit", str(repo)]) == 0
    assert log_subjects(repo)[:2] == ["topic two", "topic one"]


def test_a_file_in_two_pending_commits_is_refused(repo):
    (repo / "a.txt").write_text("a2\n")
    sc.prepare(repo, "topic one", ["a.txt"])
    with pytest.raises(sc.Refusal, match="001"):
        sc.prepare(repo, "topic two", ["a.txt"])


def test_replace_keeps_the_slot(repo):
    (repo / "a.txt").write_text("a2\n")
    (repo / "b.txt").write_text("b2\n")
    sc.prepare(repo, "one", ["a.txt"])
    sc.prepare(repo, "two", ["b.txt"])
    f = sc.prepare(repo, "one, reworded", ["a.txt"], replace="001")
    assert f.name == "001.json"
    assert json.loads(f.read_text(encoding="utf-8"))["message"].startswith("one, reworded")


def test_a_refusal_does_not_stop_the_next_ones(repo):
    (repo / "a.txt").write_text("a2\n")
    (repo / "b.txt").write_text("b2\n")
    sc.prepare(repo, "one", ["a.txt"])
    sc.prepare(repo, "two", ["b.txt"])
    (repo / "a.txt").write_text("a3\n")
    assert sc.main(["commit", str(repo)]) == 1
    assert log_subjects(repo)[0] == "two"


def test_commit_one_and_cancel_one(repo):
    (repo / "a.txt").write_text("a2\n")
    (repo / "b.txt").write_text("b2\n")
    sc.prepare(repo, "one", ["a.txt"])
    sc.prepare(repo, "two", ["b.txt"])
    assert sc.main(["commit", str(repo), "--id", "002"]) == 0
    assert log_subjects(repo)[0] == "two"
    assert sc.main(["cancel", str(repo), "001"]) == 0
    assert sc.main(["commit", str(repo)]) == 2


def test_status_json_reports_ready_and_gap(repo, capsys):
    (repo / "a.txt").write_text("a2\n")
    (repo / "b.txt").write_text("b2\n")
    sc.prepare(repo, "one", ["a.txt"])
    sc.prepare(repo, "two", ["b.txt"])
    (repo / "b.txt").write_text("b3\n")
    capsys.readouterr()
    assert sc.main(["status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert len(st) == 1 and os.path.samefile(st[0]["repo"], repo)
    gaps = {x["id"]: x["gap"] for x in st[0]["pending"]}
    assert gaps["001"] == [] and gaps["002"]
