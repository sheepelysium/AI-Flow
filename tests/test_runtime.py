import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import autopilot
import runtime
import run_ticket


@pytest.mark.parametrize("msg,expected", [("network", 73), ("401", 71), ("quota", 72), ("unknown", 70)])
def test_errors(msg, expected):
    assert runtime.classify(1, msg) == expected


def test_timeout(tmp_path):
    assert runtime.invoke([sys.executable, "-c", "import time;time.sleep(20)"], tmp_path, "", .3)[0] == 124
    code, out, _ = runtime.invoke([sys.executable, "-c", "print(input())"], tmp_path, "abc", 10)
    assert code == 0 and out.strip() == "abc"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 程序群組")
def test_stream_timeout_when_tool_keeps_pipes_after_cli_exit(tmp_path):
    import time
    script = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)'])"
    start = time.monotonic()
    code, _, _ = runtime.invoke([sys.executable, "-c", script], tmp_path, "", .4, stop_when=lambda _: False)
    assert code == 124 and time.monotonic() - start < 4


def test_heartbeat_and_ticket_counts(tmp_path, monkeypatch, capsys):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "fake.py").write_text(
        "import time\ntime.sleep(.25)\nprint('T01: pass  (22/22 個測試)')\n"
        "print('--- 跨票回歸 ---')\nprint('T02: pass  (4/4 個測試)')", encoding="utf-8")
    monkeypatch.setattr(autopilot, "ROOT", tmp_path)
    monkeypatch.setattr(autopilot, "STATE", {"current":"T01", "heartbeat":.05, "tickets":{"T01":{"stage":"實作"}}})
    monkeypatch.setattr(autopilot, "write_progress", Mock())
    assert autopilot.run("fake.py") == 0
    assert "心跳" in capsys.readouterr().out
    assert autopilot.STATE["tickets"]["T01"]["tests"] == "22/22（通過）"


@pytest.mark.parametrize(("text", "expected"), [
    ("Warning: this sign-in may have ended between dates. Run claude auth login", 71),
    ("HTTP 403 RESOURCE_EXHAUSTED: quota exceeded", 72),
    ("ECONNRESET", 73),
    ("unrecognized flag", 70),
])
def test_failed_model_cli(tmp_path, text, expected):
    # Invoke the production wrapper in a disposable project with only a fake CLI.
    root = Path(__file__).resolve().parents[1]
    shutil.copytree(root/"scripts", tmp_path/"scripts", ignore=shutil.ignore_patterns("__pycache__"))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path/"prompt.md").write_text("hello")
    cmd = [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(1)", text]
    (tmp_path/"ai-flow.toml").write_text(
        '[roles]\nimplementer="fake"\nverifier="stub"\n[agents.fake]\nfamily="a"\n'
        'prompt_via="stdin"\ncmd=' + json.dumps(cmd) + '\n[agents.stub]\nfamily="b"\n')
    subprocess.run([sys.executable, "scripts/init_flow.py", "--yes"], cwd=tmp_path, check=True, capture_output=True,
                   env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    proc = subprocess.run([sys.executable, "scripts/run_agent.py", "implementer", "prompt.md"],
                          cwd=tmp_path, capture_output=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING":"utf-8"}, timeout=15)
    assert proc.returncode == expected, proc.stderr
    assert runtime.ERRORS[expected] in proc.stderr
    assert proc.stdout == ""


def test_quota_parser_and_unknown(monkeypatch):
    payload = {"command":{"data":{"groups":[
        {"name":"Gemini Models","buckets":[{"window":"weekly","remaining_fraction":.218}]},
        {"name":"Other","buckets":[{"window":"weekly","remaining_fraction":.9}]}]}}}
    monkeypatch.setattr(runtime, "invoke", Mock(return_value=(0, json.dumps(payload), "")))
    line = runtime.quota_line("gemini")
    assert "21.8%" in line and "90.0%" not in line
    monkeypatch.setattr(runtime, "codex_limits", Mock(side_effect=FileNotFoundError))
    assert "未知" in runtime.quota_line("codex")
    assert "未知" in runtime.quota_line("claude")


@pytest.mark.parametrize("code", [70, 71, 72, 73, 124])
def test_service_errors_stop_batch(monkeypatch, code):
    monkeypatch.setattr(autopilot, "has_feat_commit", lambda t: False)
    monkeypatch.setattr(autopilot, "is_locked", lambda t: True)
    runner = Mock(return_value=code)
    monkeypatch.setattr(autopilot, "run", runner)
    cfg = {"verify":{"locked_paths":["acceptance"]}}
    assert autopilot.run_ticket_pipeline("T01", cfg) == ("stop", runtime.ERRORS[code], code)
    runner.assert_called_once_with("run_ticket.py", "T01")
    monkeypatch.setattr(run_ticket.subprocess, "run",
                        Mock(return_value=subprocess.CompletedProcess([], code, "", "")))
    with pytest.raises(SystemExit) as error:
        run_ticket.run_script("review.py", "T01")
    assert error.value.code == code


@pytest.mark.parametrize("key", ["heartbeat_seconds", "timeout_seconds"])
def test_invalid_time(key):
    with pytest.raises(SystemExit):
        runtime.seconds({"runtime":{key:0}}, key, 10)


@pytest.mark.parametrize("native", [True, False])
def test_schema_transmitted_once(tmp_path, monkeypatch, native):
    import _flow
    import run_agent

    schema = tmp_path / "shape.json"
    schema.write_text('{"type":"object","description":"unique_marker"}')
    template = ["agy", "-p", "{prompt}", "--json-schema", "{schema}"] if native else ["codex", "exec", "-"]
    monkeypatch.setattr(_flow, "ROOT", tmp_path)

    def intercept(cmd, **kwargs):
        prompt = Path(cmd[3]).read_text(encoding="utf-8")
        assert "unique_marker" not in prompt
        path = cmd[cmd.index("--schema") + 1]
        built = run_agent.prepare_prompt(template, prompt, path)
        args = run_agent.build_command(template, built, path)
        if native:
            assert args == ["agy", "-p", "check task", "--json-schema", str(schema)]
        else:
            assert built.count("unique_marker") == 1 and "check task" in built
        return subprocess.CompletedProcess(cmd, 0, '{"structured_output":{"ok":1}}', "")

    monkeypatch.setattr(_flow.subprocess, "run", intercept)
    assert _flow.ask_agent("verifier", "check task", "shape.json") == {"ok": 1}


def test_full_claude_usage_keeps_original_reply(tmp_path, monkeypatch, capsys):
    import flow_history
    import run_agent
    agent = dict(family="anthropic", cmd=["claude", "-p"], prompt_via="stdin")
    cfg = dict(roles=dict(implementer="claude"), agents=dict(claude=agent))
    p = tmp_path / "prompt.md"
    p.write_text("task")
    event = dict(type="result", subtype="success", result="規格問題：請確認",
                 usage=dict(input_tokens=20, cache_read_input_tokens=80, cache_creation_input_tokens=5,
                            output_tokens=10))
    invoke = Mock(return_value=(0, json.dumps(event), ""))
    monkeypatch.setattr(run_agent, "ROOT", tmp_path)
    monkeypatch.setattr(run_agent, "load_config", lambda: cfg)
    monkeypatch.setattr(run_agent.roles, "require", Mock())
    monkeypatch.setattr(run_agent, "find_executable", lambda x: x)
    monkeypatch.setattr(run_agent, "invoke", invoke)
    monkeypatch.setattr(sys, "argv", ["run_agent.py", "implementer", str(p)])
    run_agent.main()
    assert invoke.call_args.args[0] == ["claude", "-p", "--output-format", "json"]
    assert capsys.readouterr().out == event["result"]
    with flow_history.database(tmp_path) as db:
        row = json.loads(db.execute("SELECT data FROM calls").fetchone()[0])
        assert (row["input"], row["cached"], row["uncached"], row["total"]) == (105, 80, 25, 115)
    with pytest.raises(SystemExit) as error:
        run_agent.claude_reply(json.dumps(event | {"is_error": True, "result": "quota exhausted"}))
    assert error.value.code == 72
