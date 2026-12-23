"""Offline adoption, human gates and job lifecycle using actual Git and child processes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest


@pytest.fixture
def lab(tmp_path):
    def run(*args, ok=True):
        p = subprocess.run(args, cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=45,
                           env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        assert (p.returncode == 0) == ok, (p.stdout, p.stderr)
        return p.stdout + p.stderr

    def put(name, text):
        (tmp_path / name).write_text(text, encoding="utf8")

    root = Path(__file__).resolve().parents[1]
    shutil.copytree(root / "scripts", tmp_path / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ["tickets", "tests"]:
        (tmp_path / name).mkdir()
    run("git", "init", "-q")
    run("git", "config", "user.name", "test")
    run("git", "config", "user.email", "test@example.invalid")
    put(".gitignore", ".cache/\n__pycache__/\n.pytest_cache/\n")
    put("split", "locked")
    run("git", "add", "split")
    run("git", "commit", "-qm", "M1")
    sha = run("git", "rev-parse", "HEAD").strip()
    put("work.py", "def exercise(): raise NotImplementedError('TODO(human): work')\n")
    put("tests/test_work.py", "from work import exercise\ndef test_it(): assert exercise() == 1\n")
    put("tests/test_other.py", "def test_ok(): assert True\n")
    for t, header in [("T01", "無\n需要練習: one"), ("T02", "T01"), ("T03", "無")]:
        put(f"tickets/{t}.md", f"# {t}\n依賴: {header}\n## 驗收標準\n1. ok\n")
    config = (root / "ai-flow.toml").read_text(encoding="utf8") + f'''
[handoff]
revision="{sha}"
evidence=["split"]
[learning.one]
file="work.py"
test="tests/test_work.py"
[jobs.train]
script="train.py"
requires=["one"]
heartbeat_seconds=1
timeout_seconds=10
outputs=[".cache/result"]
checkpoint=".cache/step"
resume_args=["resume"]
'''
    put("train.py", """import sys,time
from pathlib import Path
if 'resume' in sys.argv:
    assert Path('.cache/step').read_text() == '42'
    Path('.cache/result').write_text('ok')
else:
    Path('.cache/step').write_text('42')
    print('epoch 1')
    time.sleep(15)
""")
    put("ai-flow.toml", config)
    run("git", "add", "--", ".gitignore", "work.py", "train.py", "scripts", "tests", "tickets", "ai-flow.toml")
    run("git", "commit", "-qm", "adopt")
    run(sys.executable, "scripts/init_flow.py", "--yes")
    return tmp_path, run, put


def test_handoff(lab):
    root, run, put = lab
    cmd = [sys.executable, "scripts/handoff.py"]
    result = json.loads(run(*cmd))
    assert result["independent"] == ["T03"] and set(result["waiting"]) == {"T01", "T02"}
    assert "人工練習" in run(*cmd, "--check")
    put("tests/test_other.py", "def test_bad(): assert False\n")
    assert "test_bad" in run(*cmd, "--check", ok=False)
    put("split", "changed")
    assert "基準證據" in run(*cmd, ok=False)


@pytest.mark.parametrize("script", ["autopilot", "lite"])
def test_no_model_for_waiting_batch(lab, script):
    root, run, put = lab
    head = run("git", "rev-parse", "HEAD")
    run(sys.executable, f"scripts/{script}.py", "T01", "T02", "--push", ok=False)
    text = "".join(p.read_text(encoding="utf8") for p in (root / "reports").glob("*.md"))
    dependency = "等待 T01" if script == "lite" else "依賴未通過：T01"
    assert "待本人實作" in text and dependency in text
    assert head == run("git", "rev-parse", "HEAD")


def test_independent_continues(lab):
    root, run, put = lab
    run(sys.executable, "-c", """import sys
sys.path.insert(0, 'scripts')
import lite,autopilot as a
cfg=a.load_config()
cfg['runtime']['show_quota']=False
seen=[]
lite.run_one=lambda t,*args: (seen.append(t) or 'done','ok',[])
assert lite.run_batch(['T01','T02','T03'],cfg,3)==3
assert seen==['T03']
a.run_ticket_pipeline=lambda t,c: (seen.append(t) or 'done','ok',0)
assert a.execute(['T01','T02','T03'],{'T01':[],'T02':['T01'],'T03':[]},cfg,False,'M2')==3
assert seen==['T03','T03']
""")


def test_guard(lab):
    _, run, _ = lab
    run(sys.executable, "-c", """import sys
sys.path.insert(0,'scripts')
from _flow import ROOT,load_config
from _project import guard
for name in ['split','work.py','tests/test_work.py','ai-flow.toml']:
    try: guard(ROOT,load_config(),[name])
    except SystemExit: continue
    raise AssertionError(name)
""")


def test_job(lab):
    root, run, put = lab

    def job(action, ok=True):
        return run(sys.executable, "scripts/jobs.py", action, "train", ok=ok)

    def wait(state):
        for _ in range(35):
            info = json.loads(job("status"))
            if info["state"] == state:
                return info
            time.sleep(.1)
        pytest.fail(str(info))

    assert "待本人實作" in job("run", False)
    assert not (root / ".cache/step").exists()
    put("work.py", "def exercise(): return 1\n")
    assert "通過" in job("check")
    job("start")
    try:
        first = wait("running")
        job("start", False)
        time.sleep(1.2)
        assert wait("running")["heartbeat"] > first["heartbeat"]
    finally:
        job("stop")
    wait("stopped")
    job("resume")
    wait("success")
    assert (root / ".cache/result").read_text() == "ok"
    job("start", False)


def test_timeout(lab):
    root, run, put = lab
    put("work.py", "def exercise(): return 1\n")
    put("ai-flow.toml", (root / "ai-flow.toml").read_text(encoding="utf8").replace(
        "timeout_seconds=10", "timeout_seconds=1"))
    run(sys.executable, "scripts/jobs.py", "run", "train", ok=False)
    assert json.loads((root / ".cache/jobs/train/state.json").read_text())["state"] == "timeout"
