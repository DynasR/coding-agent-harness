"""Command guard: refuse what the rules forbid, let everything else through.

A guard that blocks a clean commit or a `git stash list` would be switched off
within a day, so both halves are tested.
"""
import json
import subprocess
import sys

import pytest

from agent_harness import command_guard as g

CONFIG = {"block_ai_attribution": True, "protected_filters": ["keepdata"]}


def entry(cmd, cwd):
    return {"tool_input": {"command": cmd}, "cwd": str(cwd)}


def verdict(cmd, cwd, config=CONFIG):
    return g.verdict(entry(cmd, cwd), config)


@pytest.fixture
def repos(tmp_path):
    prot = tmp_path / "prot"
    (prot / ".git").mkdir(parents=True)
    (prot / ".gitattributes").write_text("data/report.html filter=keepdata text eol=lf\n")
    (prot / "app").mkdir()
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    return prot, other, tmp_path


# --- AI attribution ---------------------------------------------------------

def test_commit_with_co_authored_by_is_refused(repos):
    _, other, _ = repos
    co = 'git commit -m "fix: x\n\nCo-Authored-By: Claude <noreply@anthropic.com>"'
    assert verdict(co, other) is not None


def test_clean_commit_passes(repos):
    _, other, _ = repos
    assert verdict('git commit -m "fix: x"', other) is None


def test_message_file_is_read(repos):
    _, other, tmp = repos
    msg = tmp / "msg.txt"
    msg.write_text("feat: y\n\nGenerated with [Claude Code](https://claude.com/claude-code)\n", encoding="utf-8")
    assert verdict(f'git commit -F "{msg}"', other) is not None
    msg.write_text("feat: y\n", encoding="utf-8")
    assert verdict(f'git commit -F "{msg}"', other) is None


def test_pull_request_body_is_checked(repos):
    _, other, _ = repos
    assert verdict('gh pr create --body "x\n\nGenerated with Claude Code"', other) is not None


def test_not_a_commit_is_not_concerned(repos):
    _, other, _ = repos
    assert verdict('echo "Co-Authored-By: Claude"', other) is None


def test_attribution_rule_can_be_switched_off(repos):
    _, other, _ = repos
    co = 'git commit -m "x\n\nCo-Authored-By: Claude <noreply@anthropic.com>"'
    assert verdict(co, other, {"block_ai_attribution": False, "protected_filters": []}) is None


# --- protected files ----------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "git stash",
    "git stash push -- tools/x.py",
    "git reset --hard HEAD",
    "git checkout -- data/report.html",
    "git restore data/report.html",
    'git restore "data/report.html"',
])
def test_destructive_gestures_refused_in_protected_repo(repos, cmd):
    prot, _, _ = repos
    assert verdict(cmd, prot) is not None


@pytest.mark.parametrize("cmd", [
    "git stash list",
    "git checkout main",
    "git show HEAD:data/report.html > /tmp/x",
    "printf '\\nnever run `git stash` or reset --hard\\n' >> note.md",
    'echo "do not run git reset --hard"',
])
def test_harmless_commands_pass_in_protected_repo(repos, cmd):
    prot, _, _ = repos
    assert verdict(cmd, prot) is None


def test_same_gesture_passes_in_unprotected_repo(repos):
    _, other, _ = repos
    assert verdict("git stash", other) is None


def test_subfolder_cd_and_dash_c_are_followed(repos):
    prot, other, _ = repos
    assert verdict("git stash", prot / "app") is not None
    assert verdict(f'cd "{prot}"; git stash', other) is not None
    assert verdict(f'git -C "{prot}" stash', other) is not None


def test_no_protected_filter_configured_means_rule_off(repos):
    prot, _, _ = repos
    assert verdict("git stash", prot, {"block_ai_attribution": True, "protected_filters": []}) is None


def test_protected_paths_are_read_from_gitattributes(repos):
    prot, _, _ = repos
    assert g.protected_paths(prot, ["keepdata"]) == ["data/report.html"]
    assert verdict("git restore src/other.py", prot) is None


# --- the real process ---------------------------------------------------------

def test_process_exits_2_with_reason_on_stderr(repos, tmp_path, src_env):
    prot, _, _ = repos
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps(CONFIG))
    env = {**src_env, "AGENT_HARNESS_CONFIG": str(cfg)}
    r = subprocess.run([sys.executable, "-m", "agent_harness.command_guard"],
                       input=json.dumps(entry("git stash", prot)), capture_output=True,
                       text=True, encoding="utf-8", env=env)
    assert r.returncode == 2 and "keepdata" in r.stderr


def test_unreadable_input_lets_through(src_env):
    r = subprocess.run([sys.executable, "-m", "agent_harness.command_guard"],
                       input="not json", capture_output=True, text=True, env=src_env)
    assert r.returncode == 0
