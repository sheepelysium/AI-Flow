"""真實 local bare upstream；只在暫存專案提交與推送。"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    remote = tmp_path / "remote.git"

    def git(*args, cwd=work):
        return subprocess.check_output(["git", *args], cwd=cwd, encoding="utf-8").strip()

    git("init", "-q", "--bare", "-b", "main", str(remote))
    git("init", "-q", "-b", "main")
    git("config", "user.name", "offline")
    git("config", "user.email", "offline@example.invalid")
    git("remote", "add", "origin", str(remote))
    shutil.copytree(ROOT / "scripts", work / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("ai-flow.toml", ".gitignore"):
        shutil.copy(ROOT / name, work)
    (work / "tickets").mkdir()
    (work / "docs").mkdir()
    (work / "docs/授權紀錄.md").write_text("# record\n")
    (work / "tickets/T01.md").write_text("# T01 demo\n依賴: 無\n", encoding="utf-8")
    git("add", "--", "scripts", "tickets", "docs", "ai-flow.toml", ".gitignore")
    git("commit", "-qm", "base")
    git("push", "-qu", "origin", "main")
    git("commit", "--allow-empty", "-qm", "feat: T01 demo")
    subprocess.run([sys.executable, "scripts/init_flow.py", "--yes"], cwd=work, check=True, capture_output=True,
                   env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def run(*args):
        p = subprocess.run([sys.executable, *args], cwd=work, encoding="utf-8", capture_output=True,
                           timeout=60, env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        print(p.stdout, p.stderr)
        return p.returncode
    return work, remote, git, run


@pytest.mark.parametrize("ticket", ["T01", "--pending"])
def test_lite_retry_skipped(repo, ticket):
    work, remote, git, run = repo
    assert run("scripts/lite.py", ticket, "--push") == 0
    assert git("rev-parse", "main", cwd=remote) == git("rev-parse", "HEAD")
    head = git("rev-parse", "HEAD")
    assert run("scripts/lite.py", ticket, "--push") == 0
    assert head == git("rev-parse", "HEAD")


def test_retry_rejects_unrelated_commit(repo):
    work, remote, git, run = repo
    before = git("rev-parse", "main", cwd=remote)
    git("commit", "--allow-empty", "-qm", "private notes")
    assert run("scripts/lite.py", "T01", "--push") != 0
    assert git("rev-parse", "main", cwd=remote) == before


FULL = ("-c", "import sys;sys.path.insert(0,'scripts');import autopilot as a;"
        "sys.exit(a.execute(['T01'],{'T01':[]},a.load_config(),True,'M1'))")


def test_full_reports_reach_fresh_clone(repo):
    work, remote, git, run = repo
    assert run(*FULL) == 0
    fresh = remote.parent / "fresh"
    git("clone", "-q", str(remote), str(fresh))
    assert git("rev-parse", "HEAD", cwd=fresh) == git("rev-parse", "HEAD")
    assert (fresh / "reports/決定清單-M1.md").exists()
    assert "完成" in (fresh / "reports/里程碑成果-M1.md").read_text(encoding="utf-8")
    assert "push 到 main" in (fresh / "docs/授權紀錄.md").read_text(encoding="utf-8")
    assert not git("status", "--porcelain")


def test_full_retry_only_final_commit(repo):
    work, remote, git, run = repo
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nif test -f accepted; then exit 1; fi\ntouch accepted\n")
    hook.chmod(0o755)
    assert run(*FULL) != 0
    assert git("rev-parse", "main", cwd=remote) != git("rev-parse", "HEAD")
    hook.unlink()
    before = git("rev-parse", "HEAD")
    assert run("scripts/autopilot.py", "--pending", "--push") == 0
    assert git("rev-parse", "main", cwd=remote) == before == git("rev-parse", "HEAD")
    assert not git("status", "--porcelain")


def test_remote_mismatch_after_success(repo):
    work, remote, git, run = repo
    hook = remote / "hooks/post-receive"
    hook.write_text('#!/bin/sh\nread old new ref\ngit update-ref "$ref" "$old" "$new"\n')
    hook.chmod(0o755)
    assert run(*FULL) != 0
    assert "push 到" not in (work / "docs/授權紀錄.md").read_text(encoding="utf-8")


def test_first_push_refused_then_resume(repo):
    work, remote, git, run = repo
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    # Include the same audit and test commit types produced by the full pipeline.
    audit = work / "docs/授權紀錄.md"
    with audit.open("a", encoding="utf-8") as stream:
        stream.write("| 2026-12-17 | T01 | autopilot 開始 | 全部通過後 push |\n")
    git("commit", "-qm", "docs: 授權紀錄 autopilot 開始", "--", "docs/授權紀錄.md")
    git("commit", "--allow-empty", "-qm", "test: T01 驗收測試與空殼")
    assert run(*FULL) != 0
    assert "push 到" not in audit.read_text(encoding="utf-8")
    hook.unlink()
    assert run("scripts/autopilot.py", "T01", "--milestone", "M1", "--push") == 0
    sha = git("rev-parse", "HEAD")
    assert git("rev-parse", "main", cwd=remote) == sha
    assert run("scripts/autopilot.py", "--pending", "--push") == 0
    assert git("rev-parse", "HEAD") == sha
    assert audit.read_text(encoding="utf-8").count("push 到") == 1


def test_push_requires_matching_ticket(repo):
    work, remote, git, run = repo
    git("commit", "--allow-empty", "-qm", "feat: T02 other")
    assert run("scripts/lite.py", "T01", "--push") != 0
    assert git("log", "-1", "--format=%s", cwd=remote) == "base"


def test_retry_keeps_lite_report_details(repo):
    work, remote, git, run = repo
    (work / "reports").mkdir()
    report = work / "reports/待決定.md"
    body = "## T01　完成\n\n耗時 1 分鐘\n"
    report.write_text("# 待決定\n\n2026-12-17 09:00 · Push 失敗\n\n" + body, encoding="utf-8")
    assert run("scripts/lite.py", "--pending", "--push") == 0
    content = report.read_text(encoding="utf-8")
    assert "Push 完成" in content and body in content
    assert run("scripts/lite.py", "--pending", "--push") == 0
    assert report.read_text(encoding="utf-8") == content


def test_dirty_or_failed_regression_does_not_publish(repo):
    work, remote, git, run = repo
    (work / "tests").mkdir()
    (work / "tests/test_fail.py").write_text("def test_fails(): assert False\n")
    assert run("scripts/lite.py", "--pending", "--push") != 0
    git("add", "--", "tests/test_fail.py")
    git("commit", "-qm", "feat: T01 regression")
    assert run("scripts/lite.py", "--pending", "--push") != 0
    assert git("log", "-1", "--format=%s", cwd=remote) == "base"
