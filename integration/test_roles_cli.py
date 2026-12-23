"""用替身 CLI 跑完整流程：雙模型、三模型、單一 AI、補審與未確認阻擋。不呼叫模型。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

BASE = Path(__file__).resolve().parents[1]
FAKE = r'''
import json, os, sys, time
from pathlib import Path
s = sys.stdin.read()
name = sys.argv[1]
schema = Path(sys.argv[-1]).name.split(".")[0] if len(sys.argv) > 3 and "schema" in sys.argv[-1] else "implement"
stage = "probe" if "連線測試" in s else schema
# 盲寫與寫測試會同時執行，各寫一個檔才不會互相覆蓋
with open(f"{CALLS}/{time.time_ns()}-{os.getpid()}", "w", encoding="utf-8") as f:
    f.write(json.dumps(dict(agent=name, stage=stage, pid=os.getpid(), empty=not any(Path(".").iterdir()),
                            leaked="PRIVATE-" in s.replace("PRIVATE-" + name, ""))) + "\n")
if stage == "probe":
    print(s); sys.exit()
reply = dict(ticket="T01")
if stage == "spec_blind":
    reply = dict(examples=[], open_questions=[])
elif stage == "write_acceptance":
    reply.update(test_code="from amount import fee\ndef test_c1_fee():\n    assert fee(2) == 4\n", notes=[],
                 shells=[dict(path="src/amount.py", code="def fee(x): raise NotImplementedError")])
elif stage == "spec_check":
    reply.update(verdict="pass", summary="ok", issues=[dict(id="", type="ambiguous", severity="question",
        where="x", detail="y", suggestion="z", evidence="")],
        examples=[dict(criterion="1. double", input="2", expected="4", test="test_c1_fee")])
elif stage == "verdict":
    if Path(".cache/touch").exists():
        Path("src/amount.py").write_text("changed by reviewer\n")
    reply.update(verdict="pass", summary="ok", criteria=[dict(criterion="1", status="pass", command="pytest",
                                                              exit_code=0, output_summary="ok")])
else:
    Path("src/amount.py").write_text("def fee(x): return x * 2\n")
    print("PRIVATE-" + name + " transcript"); sys.exit()
print(json.dumps(reply))
'''


@pytest.fixture
def project(tmp_path):
    def run(*args, code=0):
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        for key in ("PYTHONPATH", "PYTEST_ADDOPTS"):
            env.pop(key, None)
        p = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=120)
        assert p.returncode == code, p.stdout + p.stderr
        return p.stdout + p.stderr

    def setup(risk="medium", **chosen):
        for path in ("scripts", "prompts", "acceptance"):
            shutil.copytree(BASE / path, tmp_path / path, ignore=shutil.ignore_patterns("__pycache__"))
        for path in ("docs", "tickets", "tests", "src", ".cache"):
            (tmp_path / path).mkdir()
        shutil.copy(BASE / ".gitignore", tmp_path)
        (tmp_path / "tests/test_ok.py").write_text("def test_ok(): assert True\n")
        (tmp_path / ".cache/calls").mkdir()
        fake = tmp_path / ".cache/fake.py"
        fake.write_text(f"CALLS = {str(tmp_path / '.cache/calls')!r}\n" + FAKE, encoding="utf-8")
        (tmp_path / "tickets/T01.md").write_text(
            f"# T01 fee\nrisk: {risk}\n依賴: 無\n\n目標\n\n## 驗收標準\n1. double\n", encoding="utf-8")
        text = (BASE / "tests/fixtures/ai-flow.template.toml").read_text(encoding="utf-8")
        body = "[verify]" + text.split("[verify]")[1].split("\n[agents.")[0]
        picked = dict(implementer="claude", tester="gemini", verifier="gemini", checker="gemini") | chosen
        cfg = "[roles]\n" + "".join(f'{k}="{v}"\n' for k, v in picked.items()) + body + "\n"
        for name, family in (("claude", "a"), ("claude_review", "a"), ("codex", "o"), ("codex_review", "o"),
                             ("gemini", "g")):
            cmd = [sys.executable, str(fake), name, "--schema", "{schema}"]
            cfg += f'[agents.{name}]\nfamily="{family}"\ncmd={json.dumps(cmd)}\nprompt_via="stdin"\n'
        for name in ("claude", "codex"):
            cfg += f"[solo.{name}]\n" + "".join(f'{r}="{name}_review"\n' for r in ("tester", "verifier", "checker"))
        (tmp_path / "ai-flow.toml").write_text(cfg + "[runtime]\nshow_quota=false\n", encoding="utf-8")
        for args in (["init", "-q"], ["config", "user.name", "offline"],
                     ["config", "user.email", "offline@example.invalid"], ["add", "."], ["commit", "-qm", "base"]):
            run("git", *args)

    def calls():
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((tmp_path / ".cache/calls").iterdir())]
    return tmp_path, setup, run, calls


def init(run, *args):
    return run(sys.executable, "scripts/init_flow.py", "--yes", *args)


@pytest.mark.parametrize("implementer,tester", [
    ("claude", "gemini"), ("codex", "gemini"), ("claude", "codex_review"), ("codex", "claude_review")])
def test_model_combinations_complete_with_five_calls(project, implementer, tester):
    root, setup, run, calls = project
    setup(implementer=implementer, tester=tester)
    init(run)
    run(sys.executable, "scripts/autopilot.py", "T01")
    work = [c for c in calls() if c["stage"] != "probe"]
    assert {c["stage"]: c["agent"] for c in work} == dict(
        write_acceptance=tester, spec_blind="gemini", spec_check="gemini", implement=implementer, verdict="gemini")
    assert len(work) == 5  # 正常票不增加呼叫
    assert len(calls()) - len(work) == len({implementer, tester, "gemini"})
    assert len({c["pid"] for c in calls()}) == len(calls()) and not any(c["leaked"] for c in calls())
    assert [c["stage"] for c in calls() if c["empty"]] == ["spec_blind"]
    assert "feat: T01" in run("git", "log", "--oneline") and run("git", "status", "--porcelain") == ""


@pytest.mark.parametrize("script,args", [
    ("autopilot.py", ["T01"]), ("lite.py", ["T01"]), ("write_acceptance.py", ["T01"]),
    ("spec_check.py", ["T01"]), ("review.py", ["T01"]), ("run_ticket.py", ["T01"]),
    ("run_agent.py", ["verifier", "tickets/T01.md"])])
def test_unconfirmed_project_never_calls_or_commits(project, script, args):
    root, setup, run, calls = project
    setup()
    assert "init_flow.py" in run(sys.executable, f"scripts/{script}", *args, code=74)
    assert calls() == [] and run("git", "rev-list", "--count", "HEAD").strip() == "1"
    assert run("git", "tag").strip() == "" and run("git", "status", "--porcelain") == ""


def test_unauthorized_worker_is_refused(project):
    root, setup, run, calls = project
    setup()
    init(run)
    assert "不在已授權清單" in run(sys.executable, "scripts/autopilot.py", "T01", "--worker", "codex", code=74)
    assert calls() == []


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_solo_completes_medium_ticket_and_marks_it(project, name):
    root, setup, run, calls = project
    setup()
    init(run, "--solo", name)
    run(sys.executable, "scripts/autopilot.py", "T01", "--milestone", "M1")
    assert {c["agent"] for c in calls()} == {name, f"{name}_review"}
    assert f"同一家 AI（{name}）" in run("git", "log", "--format=%B")
    assert "同一家 AI 審查" in (root / "reports/里程碑成果-M1.md").read_text(encoding="utf-8")


def test_solo_holds_high_risk_until_another_family_reviews(project):
    root, setup, run, calls = project
    setup(risk="high")
    init(run, "--solo", "codex")
    assert "待跨家補審" in run(sys.executable, "scripts/autopilot.py", "T01", code=3)
    assert "verdict" not in [c["stage"] for c in calls()]
    assert "feat: T01" not in run("git", "log", "--oneline")
    assert run("git", "branch", "--list", "wip/T01").strip()
    run("git", "add", "docs")  # 授權紀錄由使用者決定是否保留；測試先提交讓工作區乾淨
    run("git", "commit", "-q", "--allow-empty", "-m", "records")
    before = len(calls())
    run(sys.executable, "scripts/autopilot.py", "T01", code=3)  # 還是單一 AI 時重跑，不重複實作
    assert {c["stage"] for c in calls()[before:]} == {"probe"}
    assert run("git", "branch", "--list", "wip/*").split() == ["wip/T01"]
    run("git", "add", "docs")
    run("git", "commit", "-q", "--allow-empty", "-m", "records")
    before = len(calls())
    init(run, "--solo", "off", "--workers", "claude")
    run(sys.executable, "scripts/autopilot.py", "T01")
    later = [(c["stage"], c["agent"]) for c in calls()[before:] if c["stage"] != "probe"]
    assert later == [("verdict", "gemini")]  # 只補審，不重做
    assert "feat: T01" in run("git", "log", "--oneline")
    assert (root / "src/amount.py").read_text() == "def fee(x): return x * 2\n"


def test_solo_lite_refuses_high_risk(project):
    root, setup, run, calls = project
    setup(risk="high")
    init(run, "--solo", "claude")
    assert "改用完整流程" in run(sys.executable, "scripts/lite.py", "T01", code=3)
    assert calls() == []


def test_reviewer_edits_are_never_committed(project):
    root, setup, run, calls = project
    setup()
    init(run)
    (root / ".cache/touch").touch()
    assert "審查期間工作區改變" in run(sys.executable, "scripts/autopilot.py", "T01", code=1)
    assert "feat: T01" not in run("git", "log", "--oneline")
