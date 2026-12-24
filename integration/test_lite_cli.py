"""在拋棄式 Git 專案使用本機 CLI 替身。驗證真正的子程序、pytest、提交與恢復，不呼叫模型。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]

STUB = r'''
import json, os, re, subprocess, sys, time
from pathlib import Path
role = sys.argv[1]
prompt = sys.stdin.read()
ticket = re.search(r"T\d+", prompt)[0]
scenario = os.getenv("SCENARIO", "")
with Path(".cache/calls").open("a", encoding="utf-8") as calls:
    print(ticket, role, file=calls)

if role == "gemini":
    check = "lite_check.schema.json" in sys.argv[-1]
    issues = []
    if scenario == "mixed" and check and ticket == "T07":
        issues = [dict(severity="blocker", type="doc_conflict", where="spec",
                       detail="conflict", suggestion="clarify")]
    if scenario == "mixed" and not check and ticket == "T02":
        issues = ["rejected"]
    print(json.dumps(dict(ticket=ticket, verdict="fail" if issues else "pass",
                          summary="offline", issues=issues)))
    sys.exit(0)

assert role in ("claude", "codex") and os.environ["AI_FLOW_TICKET_WORKER"] == role
assert prompt.startswith("/goal ") == (role == "claude")
if scenario == "timeout":
    time.sleep(25)
if scenario == "quota":
    print("HTTP 429 quota exhausted", file=sys.stderr)
    sys.exit(1)
if scenario == "mixed" and ticket == "T01":
    subprocess.run(["git", "config", "--local", "aiFlow.worker", "codex"], check=True)

Path(ticket + ".py").write_text("ok=True\n")
if scenario in ("blocked_live", "maxed") and ticket == "T01":
    assert sys.argv[sys.argv.index("--max-turns")+1] == "7"
    if scenario == "maxed":
        print(json.dumps(dict(type="result", subtype="error_max_turns", is_error=True, num_turns=7)))
        sys.exit(1)
    print("x" * 100000, file=sys.stderr, flush=True)
    print(json.dumps(dict(type="assistant", message=dict(stop_reason="end_turn", content=[
        dict(type="text", text="需要：決定金額單位")]))), flush=True)
    time.sleep(20)  # 超過 CLI 逾時前應已阻塞並保留成果
    sys.exit(1)
wrong = scenario == "mixed" and ticket == "T04"
Path(f"tests/test_{ticket}.py").write_text(
    f"from {ticket} import ok\ndef test_ok(): assert ok is {not wrong}\n")
msg = "需要: pending" if scenario == "mixed" and ticket == "T06" else "done"
if role == "claude":
    print(json.dumps(dict(type="result", subtype="success", result=msg)))
else:
    print(msg)
'''


@pytest.fixture
def cli(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, encoding="utf-8").strip()

    def run(scenario, *args):
        env = {**os.environ, "SCENARIO": scenario, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        for name in ("AI_FLOW_TICKET_WORKER", "PYTHONPATH", "PYTEST_ADDOPTS"):
            env.pop(name, None)
        p = subprocess.run([sys.executable, "scripts/lite.py", *args], env=env, cwd=tmp_path,
                           capture_output=True, encoding="utf-8", timeout=150)
        print(scenario, p.returncode, p.stdout, p.stderr)
        return p

    for folder in ("scripts", "prompts"):
        shutil.copytree(ROOT / folder, tmp_path / folder, ignore=shutil.ignore_patterns("__pycache__"))
    for folder in ("tickets", "tests", ".cache"):
        (tmp_path / folder).mkdir()
    (tmp_path / ".gitignore").write_text(".cache/\n__pycache__/\n")
    (tmp_path / ".cache" / "fake.py").write_text(STUB, encoding="utf-8")
    for n in range(1, 11):
        dep = "T02" if n == 3 else "無"
        (tmp_path / "tickets" / f"T{n:02}.md").write_text(
            f"# T{n:02} offline\n依賴: {dep}\n\n## 驗收標準\n1. ok\n", encoding="utf-8")
    cfg = ('[roles]\nimplementer="claude"\nverifier="gemini"\nchecker="gemini"\n'
           '[spec]\nticket_path="tickets/{ticket}.md"\ncriteria_heading="## 驗收標準"\nreference_docs=[]\n'
           '[verify]\nlocked_paths=["acceptance"]\n[runtime]\nheartbeat_seconds=1\n'
           'timeout_seconds=12\nshow_quota=false\n')
    for role in ("claude", "gemini", "codex"):
        cmd = [sys.executable, ".cache/fake.py", role]
        if role == "gemini":
            cmd += ["--schema", "{schema}"]
        cfg += f'[agents.{role}]\nfamily="{role}"\ncmd={json.dumps(cmd)}\nprompt_via="stdin"\n'
    (tmp_path / "ai-flow.toml").write_text(cfg, encoding="utf-8")
    git("init", "-q")
    git("config", "user.name", "offline")
    git("config", "user.email", "offline@example.invalid")
    git("add", "--", ".gitignore", "scripts", "prompts", "tickets", "ai-flow.toml")
    git("commit", "-qm", "base")
    subprocess.run([sys.executable, "scripts/init_flow.py", "--workers", "claude,codex", "--yes"], cwd=tmp_path,
                   check=True, capture_output=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    return git, run


def test_ten_tickets_switch_isolate_and_resume(cli, tmp_path):
    git, run = cli
    first = run("mixed", "--pending")
    assert first.returncode == 1
    assert git("rev-list", "--count", "HEAD") == "6"
    assert git("branch", "--list", "wip/*", "--format=%(refname:short)").split() == [
        "wip/T02", "wip/T04", "wip/T06"]
    assert "T06.py" in git("ls-tree", "--name-only", "wip/T06")
    assert "T02.py" not in git("ls-tree", "--name-only", "HEAD")
    assert "reports/lite-T10.md" in git("show", "--pretty=", "--name-only", "HEAD")
    calls = tmp_path / ".cache" / "calls"
    log = calls.read_text(encoding="utf-8")
    assert "T03" not in log and "T07 codex" not in log
    assert "T01 claude" in log and "T02 codex" in log and "T10 codex" in log
    assert log.count("T04 gemini") == 1  # pytest 失敗就不浪費審查
    report = (tmp_path / "reports/待決定.md").read_text(encoding="utf-8")
    assert all(s in report for s in ("wip/T02", "等待 T02", "clarify", "需要: pending"))
    again = run("fixed", "--worker", "claude", "--pending")
    assert again.returncode == 0
    assert git("rev-list", "--count", "HEAD") == "11"
    assert set(calls.read_text(encoding="utf-8")[len(log):].splitlines()) == {
        f"{ticket} {role}" for ticket in ("T02", "T03", "T04", "T06", "T07") for role in ("claude", "gemini")}
    assert run("empty", "--pending").returncode == 0
    assert git("rev-list", "--count", "HEAD") == "11"


@pytest.mark.parametrize(("scenario", "worker", "status"), [("quota", "codex", 72), ("timeout", "claude", 124)])
def test_service_failure_no_next_ticket(cli, tmp_path, scenario, worker, status):
    git, run = cli
    config = tmp_path / "ai-flow.toml"
    config.write_text(config.read_text(encoding="utf-8").replace("timeout_seconds=12", "timeout_seconds=3"),
                      encoding="utf-8")
    git("commit", "-qm", "short timeout", "--", "ai-flow.toml")
    result = run(scenario, "--pending", "--worker", worker)
    assert result.returncode == status
    assert "T02" not in (tmp_path / ".cache/calls").read_text(encoding="utf-8")
    assert git("log", "-1", "--format=%s") == "short timeout"
    if scenario == "timeout":
        assert "心跳" in result.stdout


def test_completed_batch_retries_push_without_worker_calls(cli, tmp_path):
    git, run = cli
    remote = tmp_path.parent / (tmp_path.name + "-bare.git")
    git("init", "--bare", "-q", str(remote))
    git("remote", "add", "origin", str(remote))
    branch = git("branch", "--show-current")
    git("push", "-qu", "origin", branch)
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert run("fixed", "T01", "--push").returncode == 1
    head = git("rev-parse", "HEAD")
    assert git("log", "-1", "--format=%s").startswith("feat: T01 ")
    calls = tmp_path / ".cache/calls"
    before = calls.read_bytes()
    hook.unlink()
    assert run("fixed", "T01", "--push").returncode == 0
    assert git("ls-remote", "origin", f"refs/heads/{branch}").split()[0] == head
    assert git("rev-parse", "HEAD") == head
    assert git("--git-dir", str(remote), "show", f"{branch}:reports/lite-T01.md")
    assert calls.read_bytes() == before


@pytest.mark.parametrize("scenario,expected", [("blocked_live", 3), ("maxed", 1)])
def test_lite_stops_without_review_and_preserves_wip(cli, tmp_path, scenario, expected):
    git, run = cli
    result = run(scenario, "T01", "T04", "--max-turns", "7")
    assert result.returncode == expected
    assert git("show", "wip/T01:T01.py") == "ok=True"
    assert not git("log", "--oneline", "--grep=^feat: T01 ")
    assert git("log", "--oneline", "--grep=^feat: T04 ")
    assert (tmp_path / ".cache/calls").read_text().count("T01 gemini") == 1
    if scenario == "blocked_live":
        assert "需要：決定金額單位" in (tmp_path / "reports/待決定.md").read_text(encoding="utf-8")
        log = json.loads((tmp_path / ".cache/lite/T01.jsonl").read_text())
        assert log["exit"] == "blocked" and log["usage"]["total"] is None
