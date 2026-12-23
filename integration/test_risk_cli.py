"""Full local CLI pipeline with fake, separate agent executables."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

BASE = Path(__file__).resolve().parents[1]
FAKE = r"""
import json, sys, re
from pathlib import Path
s = sys.stdin.read()
if "連線測試" in s:
    print(s)
    sys.exit()
name = Path(sys.argv[-1]).name
reply = dict(ticket="T01")
if name == "spec_blind.schema.json":
    assert not Path("tickets").exists()
    reply = dict(examples=[], open_questions=[])
elif name == "write_acceptance.schema.json":
    assert "共同驗收清單" in s and '"level": "high"' in s
    reply.update(test_code="from amount import fee\ndef test_c1_first():\n    assert fee(2) == 4\n",
        shells=[dict(path="src/amount.py", code="def fee(x): raise NotImplementedError")])
elif name == "spec_check.schema.json":
    assert "共同驗收清單" in s and '"level": "high"' in s
    patched = "test_c1_more" in Path("acceptance/test_t01.py").read_text()
    assert patched == ("原阻塞 " in s)
    issue = dict(type="test_vs_criterion", severity="warning" if patched else "blocker",
                 id="fixed",where="test_c1_first",detail="fixed output",suggestion="check 3",evidence="fee")
    reply.update(verdict="fail", issues=[issue], summary="ok",examples=[
        dict(criterion="1. double", input="2", expected="4",test="test_c1_first")])
elif name == "acceptance_patch.schema.json":
    reply.update(path="acceptance/test_t01.py", base=re.search(r"base=(\w+)",s)[1],
                 edits=[dict(id="fixed",reason="contrast",anchor="",
                             insert="def test_c1_more():\n    assert fee(3) == 6")])
elif name == "verdict.schema.json":
    reply.update(verdict="pass",summary="checked",criteria=[dict(criterion="1",status="pass",
        command="pytest",exit_code=0,output_summary="ok")])
else:
    assert sys.argv[1] == "worker"
    Path("src/amount.py").write_text("def fee(x): return x * 2\n")
    print("done")
    sys.exit()
print(json.dumps(dict(usage=dict(input_tokens=100,cached_input_tokens=80,output_tokens=10),structured_output=reply)))
"""


def test_full_patch_and_review(tmp_path):
    def run(*args):
        env = dict(
            os.environ,
            PYTHONIOENCODING="utf-8",
            PYTHONUTF8="1",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        )
        for key in ("AI_FLOW_TICKET_WORKER", "PYTHONPATH", "PYTEST_ADDOPTS"):
            env.pop(key, None)
        result = subprocess.run(
            args,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            timeout=120,
            encoding="utf8",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    for path in ("scripts", "prompts", "acceptance"):
        shutil.copytree(
            BASE / path, tmp_path / path, ignore=shutil.ignore_patterns("__pycache__")
        )
    for path in ("docs", "tickets", "tests", "src", ".cache"):
        (tmp_path / path).mkdir()
    shutil.copy(BASE / ".gitignore", tmp_path)
    (tmp_path / "tests/test_ok.py").write_text("def test_ok(): assert True\n")
    fake = tmp_path / ".cache/fake.py"
    fake.write_text(FAKE, encoding="utf8")
    (tmp_path / "tickets/T01.md").write_text(
        "# T01 fee\nrisk: high\n依賴: 無\n## 驗收標準\n1. double\n", encoding="utf8"
    )
    cfg = (BASE / "tests/fixtures/ai-flow.template.toml").read_text(encoding="utf8").split("[agents.")[0]
    for role, name in (("claude", "worker"), ("gemini", "check")):
        cmd = [sys.executable, str(fake), name, "--schema", "{schema}"]
        cfg += f'\n[agents.{role}]\nfamily="{role}"\ncmd={json.dumps(cmd)}\nprompt_via="stdin"\n'
    (tmp_path / "ai-flow.toml").write_text(
        cfg + "\n[runtime]\nshow_quota=false\n", encoding="utf8"
    )
    run("git", "init", "-q")
    run("git", "config", "user.name", "offline")
    run("git", "config", "user.email", "offline@example.invalid")
    run("git", "add", ".")
    run("git", "commit", "-qm", "base")
    run(sys.executable, "scripts/init_flow.py", "--yes")
    run(sys.executable, "scripts/autopilot.py", "T01")
    assert run("git", "tag", "-l", "accept/T01").strip() == "accept/T01"
    assert "feat: T01" in run("git", "log", "--oneline")
    assert run("git", "status", "--porcelain") == ""
    with sqlite3.connect(tmp_path / ".cache/ai-flow/history.sqlite3") as db:
        assert db.execute("select status from repairs").fetchall() == [("applied",)]
        assert db.execute("select count(*) from reviews").fetchone() == (2,)
        calls = [
            json.loads(x[0])
            for x in db.execute("select data from calls where ticket='T01'")
        ]
        assert [x["stage"] for x in calls].count("spec_blind") == 1
        assert any(x["stage"] == "verdict" for x in calls)
