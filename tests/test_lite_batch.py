"""離線新專案。使用真 Git、pytest、批次入口，模型一律用替身。"""
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from unittest.mock import Mock

import pytest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
import _flow
import autopilot
import lite
import roles

TEMPLATE = BASE / "tests/fixtures/ai-flow.template.toml"  # 不受專案自己的模型設定影響


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lite, "show_quota", lambda names: None)
    for mod in (_flow, autopilot, lite):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
    shutil.copy(TEMPLATE, tmp_path / "ai-flow.toml")
    shutil.copy(BASE / ".gitignore", tmp_path)
    (tmp_path / "tickets").mkdir()
    (tmp_path / "tests").mkdir()
    for n, dep in enumerate(["無", "T01", "T02", "無", "無"], 1):
        (tmp_path / f"tickets/T0{n}.md").write_text(
            f"# T0{n} 範例功能\n依賴: {dep}\n\n## 驗收標準\n1. 回傳 {n}\n", encoding="utf-8")
    _flow.git("init", "-q")
    _flow.git("config", "user.name", "test")
    _flow.git("config", "user.email", "test@example.invalid")
    _flow.git("add", ".")
    _flow.git("commit", "-qm", "base")
    roles.confirm(_flow.load_config(), tmp_path, ["claude", "codex"])
    monkeypatch.setattr(sys, "argv", ["lite.py", "--pending"])
    calls = []
    issues = {}
    def check(ticket, *_):
        calls.append(ticket)
        kind = issues.get(ticket)
        return {"summary": "check", "issues": [dict(severity=kind, type="doc_conflict",
                where="a", detail="b", suggestion="c")] if kind else []}

    def goal(ticket, path, questions, *_):
        assert bool(questions) == (issues.get(ticket) == "question")
        n = int(ticket[1:])
        Path(f"mod{n}.py").write_text(f"value = {n}\n")
        Path(f"tests/test_{n}.py").write_text(f"from mod{n} import value\ndef test_value(): assert value == {n}\n")
        return {"subtype": "success"}, "完成"
    monkeypatch.setattr(lite, "check_spec", check)
    monkeypatch.setattr(lite, "run_goal", goal)
    monkeypatch.setattr(lite, "ask_agent", lambda role, prompt, schema: dict(
        ticket=prompt.split("票號 ")[1].split("，")[0], verdict="pass", summary="OK", issues=[]))
    return calls, issues


def test_batch_resume(project):
    calls, issues = project
    issues.update(T01="blocker", T04="question", T05="blocker")
    assert lite.main() == 3
    assert calls == ["T01", "T04", "T05"]
    assert autopilot.has_feat_commit("T04")
    assert not _flow.flow_worktree_changes()
    calls.clear()
    issues.clear()
    assert lite.main() == 0
    assert calls == ["T01", "T02", "T03", "T05"]
    assert lite.main() == 0
    assert len(calls) == 4
    assert _flow.git("rev-list", "--count", "HEAD") == "6"


def test_dirty_conflict_never_commits(project, monkeypatch):
    def conflict(*args):
        Path("unfinished.py").touch()
        return {"subtype": "success"}, "需要：決定資料來源"
    monkeypatch.setattr(lite, "run_goal", conflict)
    assert lite.main() == 3
    assert project[0] == ["T01", "T04", "T05"]
    assert not Path("unfinished.py").exists()
    assert _flow.git("ls-tree", "--name-only", "wip/T01").splitlines().count("unfinished.py") == 1
    assert not _flow.flow_worktree_changes()
    assert _flow.git("log", "-1", "--format=%s") == "base"


def test_bad_order_before_calls(project, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["lite.py", "T02", "T01"])
    with pytest.raises(SystemExit, match="必須排在"):
        lite.main()
    assert not project[0]


def test_failed_tests_preserve_work(project):
    Path("tests/test_bad.py").write_text("def test_bad(): assert False\n")
    _flow.git("add", "tests/test_bad.py")
    _flow.git("commit", "-qm", "bad test")
    assert lite.main() == 1
    assert not project[0]  # 基準回歸先攔下來，不能白花實作額度
    assert not autopilot.has_feat_commit("T01")


def test_earlier_request_survives_success(tmp_path, monkeypatch):
    lines = [json.dumps({"type":"assistant","message":{"content":[{"type":"text","text":txt}]}})
             for txt in ["需要: 選擇格式", "結束"]]
    lines.append(json.dumps({"type":"result", "subtype":"success"}))
    _, reply = lite.parse_claude("\n".join(lines))
    assert reply.startswith("需要:")


def test_change_next_ticket(project, monkeypatch):
    history = []
    def one(ticket, cfg, turns):
        history.append(cfg["roles"]["implementer"])
        assert cfg["roles"]["checker"] == cfg["roles"]["verifier"] == "gemini"
        _flow.git("config", "--local", "aiFlow.worker", "codex")
        assert _flow.load_config()["roles"] == cfg["roles"]
        return "done", "ok", []
    monkeypatch.setattr(lite, "run_one", one)
    assert lite.main() == 0
    assert history == ["claude"] + ["codex"] * 4
    history.clear()
    monkeypatch.setattr(sys, "argv", ["lite.py", "--pending", "--worker", "claude"])
    assert lite.main() == 0
    assert history == ["claude"] * 5


@pytest.mark.parametrize("mode", ["fail", "bad_json", "changed", "unavailable"])
def test_review_blocks_commit(project, monkeypatch, mode):
    def review(role, prompt, schema):
        assert role == "verifier" and schema.endswith("lite_review.schema.json")
        if mode == "bad_json":
            return {}
        if mode == "unavailable":
            raise SystemExit("offline")
        ticket = prompt.split("票號 ")[1].split("，")[0]
        if ticket != "T01":
            return dict(ticket=ticket, verdict="pass", summary="OK", issues=[])
        if mode == "changed":
            Path("mod1.py").write_text("value = 666")
        return dict(ticket="T01", verdict="fail" if mode == "fail" else "pass", summary="review", issues=[])
    monkeypatch.setattr(lite, "ask_agent", review)
    assert lite.main() == (70 if mode == "bad_json" else 1)
    if mode in ("fail", "changed"):
        assert project[0] == ["T01", "T04", "T05"]
        assert _flow.git("branch", "--list", "wip/T01")
        assert autopilot.has_feat_commit("T04") and autopilot.has_feat_commit("T05")
        assert not _flow.flow_worktree_changes()
    else:
        assert project[0] == ["T01"]
    assert not autopilot.has_feat_commit("T01")


@pytest.mark.parametrize("code,reply,ok", [(0, "完成", True), (0, "", False), (1, "失敗", False)])
def test_codex_command(tmp_path, monkeypatch, code, reply, ok):
    cfg = tomllib.loads(TEMPLATE.read_text(encoding="utf-8"))
    cfg["roles"]["implementer"] = "codex"
    monkeypatch.setattr(lite, "ROOT", tmp_path)  # 假呼叫不可寫進專案的用量紀錄
    def run(cmd, cwd, payload, timeout):
        assert cmd == ["codex", "exec", "--json", "-", "--sandbox", "workspace-write"]
        assert not payload.startswith("/goal")
        assert "T01" in payload
        return code, json.dumps(dict(type="item.completed",item=dict(type="agent_message",text=reply))), "log"
    monkeypatch.setattr(lite, "find_executable", lambda x: x)
    monkeypatch.setattr(lite, "invoke", run)
    args = ("T01", lite.ROOT / "tickets/T01.md", [], 10, cfg, tmp_path / "log")
    if ok:
        result, response = lite.run_goal(*args)
        assert result["subtype"] == "success" and response == reply
    else:
        with pytest.raises(SystemExit) as exc:
            lite.run_goal(*args)
        assert exc.value.code == 70


def test_full_child_inherits_worker(project, monkeypatch):
    cfg = _flow.load_config()
    cfg["_worker_override"] = "codex"
    with _flow.ticket_worker(cfg):
        out = subprocess.check_output([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import _flow; print(_flow.load_config()['roles']['implementer'])",
            str(BASE / "scripts")], text=True)
    assert out.strip() == "codex"
    assert _flow.load_config()["roles"]["implementer"] == "claude"


def test_changed_config_cannot_redirect_review(project, monkeypatch):
    def change(*args):
        Path("ai-flow.toml").write_text("unexpected change")
        return {"subtype": "success"}, "完成"
    monkeypatch.setattr(lite, "run_goal", change)
    monkeypatch.setattr(lite, "ask_agent", lambda *args: pytest.fail("unexpected call"))
    assert lite.main() == 1
    assert not autopilot.has_feat_commit("T01")


def test_wip_saved_again_preserves_first_and_blocks_push(project, monkeypatch):
    push = Mock(return_value=(True, "OK"))
    monkeypatch.setattr(autopilot, "push_with_catch_up", push)
    monkeypatch.setattr(sys, "argv", ["lite.py", "T01", "T04", "--push"])
    original = lite.run_goal
    attempts = iter(["first", "second"])

    def conflict(ticket, *args):
        if ticket == "T01":
            Path("unfinished.py").write_text(next(attempts), encoding="utf-8")
            return {"subtype": "success"}, "需要: answer"
        return original(ticket, *args)

    monkeypatch.setattr(lite, "run_goal", conflict)
    for _ in range(2):
        assert lite.main() == 3
        assert not _flow.flow_worktree_changes()
    assert _flow.git("show", "wip/T01:unfinished.py") == "first"
    assert _flow.git("show", "wip/T01-2:unfinished.py") == "second"
    assert autopilot.has_feat_commit("T04")
    push.assert_not_called()


def test_locked_ticket_and_dependency_stay_in_full_flow(project, monkeypatch):
    monkeypatch.setattr(autopilot, "is_locked", lambda t: t == "T01")
    monkeypatch.setattr(sys, "argv", ["lite.py", "T01", "T02", "T04"])
    assert lite.main() == 3
    assert project[0] == ["T04"]
    assert not autopilot.has_feat_commit("T01")


def test_dirty_start_prevents_wip_or_model(project):
    Path("personal.py").write_text("untouched", encoding="utf-8")
    with pytest.raises(SystemExit, match="未 commit"):
        lite.main()
    assert not project[0]
    assert not _flow.git("branch", "--list", "wip/*")
    assert Path("personal.py").read_text(encoding="utf-8") == "untouched"


def test_push_only_on_clean_explicit_batch(project, monkeypatch):
    push = Mock(return_value=(True, "OK"))
    monkeypatch.setattr(autopilot, "push_with_catch_up", push)
    cfg = _flow.load_config()
    cfg["policy"] = {"push": "auto"}
    monkeypatch.setattr(lite, "load_config", lambda: cfg)
    monkeypatch.setattr(sys, "argv", ["lite.py", "T01"])
    assert lite.main() == 0
    push.assert_not_called()
    monkeypatch.setattr(sys, "argv", ["lite.py", "T02", "--push"])
    assert lite.main() == 0
    push.assert_called_once_with(["T02"])
    assert lite.main() == 0
    assert push.call_count == 2  # 已完成時也要核對是否已同步
    push.assert_called_with(["T02"], full=False)


def test_old_tests_cannot_be_rewritten(project, monkeypatch):
    original = Path("tests/test_existing.py")
    original.write_text("def test_v(): assert 1\n", encoding="utf-8")
    _flow.git("add", "--", original.as_posix())
    _flow.git("commit", "-qm", "existing test")

    def change(*args):
        original.write_text("def test_v(): pass\n", encoding="utf-8")
        return {"subtype": "success"}, "completed"
    monkeypatch.setattr(lite, "run_goal", change)
    monkeypatch.setattr(sys, "argv", ["lite.py", "T01"])
    assert lite.main() == 1
    assert not autopilot.has_feat_commit("T01")
    assert "assert 1" in original.read_text(encoding="utf-8")


@pytest.mark.parametrize("persistent", [False, True])
def test_shared_repair_budget(project, monkeypatch, persistent):
    monkeypatch.setattr(sys, "argv", ["lite.py", "T01"])
    worker = Mock(wraps=lite.run_goal)
    monkeypatch.setattr(lite, "run_goal", worker)
    error = "tests/ 沒有全部通過（exit 1）\nFAILED tests/test_1.py::test_value - assert 0 == 1"
    checks = Mock(side_effect=[[error], [], []])
    monkeypatch.setattr(lite, "post_checks", checks)
    bad = dict(ticket="T01", verdict="fail", summary="bug", issues=["可修復：mod1.py 回傳錯誤"])
    good = dict(ticket="T01", verdict="pass", summary="ok", issues=[])
    reviewer = Mock(side_effect=[bad, bad if persistent else good])
    monkeypatch.setattr(lite, "ask_agent", reviewer)
    assert lite.main() == int(persistent)
    assert project[0] == ["T01"]
    assert worker.call_count == checks.call_count == 3
    assert reviewer.call_count == 2
    assert worker.call_args_list[1].args[-1] == error
    assert worker.call_args_list[2].args[-1] == bad["issues"][0]
    assert autopilot.has_feat_commit("T01") == (not persistent)
    assert bool(_flow.git("branch", "--list", "wip/T01")) == persistent


def test_stop_signal_only_from_main_assistant_after_tool_finishes():
    stop = lite.stop_on_request()

    def line(*blocks, role="assistant", parent=None, reason=None):
        return json.dumps(dict(type=role, parent_tool_use_id=parent, message=dict(
            role=role, stop_reason=reason, content=list(blocks))))

    signal = dict(type="text", text="需要: 等待選擇")
    assert not stop("需要: 這不是 JSON")
    assert not stop(line(signal, parent="agent-1"))
    assert not stop(line(signal, role="user"))
    assert not stop(line(signal, reason="max_tokens"))
    assert not stop(line(dict(type="text", text="日誌中顯示需要: 決定")))
    assert not stop(line(dict(type="text", text="需要：  ")))
    assert not stop(line(signal, dict(type="tool_use", id="w")))
    assert not stop(line(signal))
    assert not stop(line(dict(type="tool_result", tool_use_id="w", content="需要: 來自工具"), role="user"))
    assert stop(line(signal, reason="end_turn"))

    stream = [
        line(dict(type="tool_use", id="w")),
        line(signal),
        line(dict(type="tool_result", tool_use_id="w", content="需要: 來自工具"), role="user"),
        line(signal, reason="max_tokens"),
        line(signal, parent="child"),
        line(dict(type="text", text="完成"), reason="end_turn"),
        json.dumps(dict(type="result", subtype="success", result="完成")),
    ]
    assert lite.parse_claude("\n".join(stream))[1] == "完成"


def test_lite_report_counts_only_current_version(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(lite, "ROOT", tmp_path)
    monkeypatch.setenv("AI_FLOW_TICKET", "T01")
    for version, total in (("before", 123), ("current", 15), ("current", None)):
        monkeypatch.setenv("AI_FLOW_VERSION", version)
        data = json.dumps(dict(type="result", usage=dict(total_tokens=total))) if total else ""
        lite.history.log_call(tmp_path, {}, "lite", datetime.now(timezone.utc), 0, data)
    report = lite.write_report("T01", []).read_text(encoding="utf-8")
    assert "CLI 用量覆蓋 1/2，已知 Token 15" in report


@pytest.mark.parametrize("configured", [["--max-turns", "5"], ["--max-turns=5"], ["--max-turns", "100"], []])
def test_turn_cap_respects_stricter_limit(configured):
    expected = "5" if configured and "5" in configured[-1] else "30"
    assert lite.limit_turns(["claude", "-p", *configured], 30) == ["claude", "-p", "--max-turns", expected]
