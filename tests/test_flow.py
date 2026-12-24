"""里程碑流程的本機回歸測試。所有模型、tag、遠端操作均以替身模擬。"""

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import autopilot
import lock_acceptance
import spec_check
import write_acceptance


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    tickets = tmp_path / "tickets"
    tickets.mkdir()
    (tmp_path / "verdicts").mkdir()
    cfg = {"spec": {"ticket_path": "tickets/{ticket}.md", "criteria_heading": "## 驗收標準"},
           "verify": {"locked_paths": ["acceptance"], "pythonpath": ["."], "pytest_config": "acceptance/pytest.ini",
                      "timeout_seconds": 10}, "roles": {"verifier": "stub"}}
    monkeypatch.setattr(autopilot, "ROOT", tmp_path)
    monkeypatch.setattr(autopilot, "ticket_path", lambda ticket, _: tickets / f"{ticket}.md")
    monkeypatch.setattr(autopilot, "PROGRESS", tmp_path / ".cache" / "進度.html")
    return tmp_path, cfg


def write_ticket(root, ticket, deps="無"):
    (root / "tickets" / f"{ticket}.md").write_text(
        f"# {ticket} 測試票\n依賴: {deps}\n\n## 背景與目標\n本機模擬。\n"
        "\n## 驗收標準\n1. 第一條\n2. 第二條\n\n## 自行決定\n"
        f"- 選這個做法的理由。重跑票: {ticket}。\n", encoding="utf-8")


def test_preflight_checks_order_and_external_dependencies(workspace, monkeypatch):
    root, cfg = workspace
    write_ticket(root, "T01")
    write_ticket(root, "T02", "T01")
    write_ticket(root, "T03", "T03")
    completed = Mock(return_value=False)
    monkeypatch.setattr(autopilot, "has_feat_commit", completed)
    assert autopilot.preflight(["T01", "T02"], cfg) == {"T01": [], "T02": ["T01"]}
    with pytest.raises(SystemExit, match="排在它之前"):
        autopilot.preflight(["T02", "T01"], cfg)
    with pytest.raises(SystemExit, match="循環依賴"):
        autopilot.preflight(["T03"], cfg)
    with pytest.raises(SystemExit, match="批次外依賴 T01 尚未完成"):
        autopilot.preflight(["T02"], cfg)
    completed.return_value = True
    assert autopilot.preflight(["T02"], cfg) == {"T02": ["T01"]}
    with pytest.raises(SystemExit, match="只能"):
        autopilot.preflight(["T01", "T01"], cfg)


def test_locked_and_unlocked_tickets_use_different_failure_paths(workspace, monkeypatch):
    _, cfg = workspace
    monkeypatch.setattr(autopilot, "update", Mock())
    monkeypatch.setattr(autopilot, "has_feat_commit", Mock(return_value=False))
    locked = Mock(return_value=False)
    monkeypatch.setattr(autopilot, "is_locked", locked)
    runner = Mock(return_value=3)
    audit = Mock()
    monkeypatch.setattr(autopilot, "run", runner)
    monkeypatch.setattr(autopilot, "record", audit)
    assert autopilot.run_ticket_pipeline("T01", cfg)[::2] == ("blocked", 3)
    runner.assert_called_once_with("write_acceptance.py", "T01")
    audit.assert_not_called()
    runner.reset_mock()
    locked.return_value = True
    shelve = Mock(return_value="改動已存到分支 wip/T01")
    monkeypatch.setattr(autopilot, "shelve_attempt", shelve)
    status, note, code = autopilot.run_ticket_pipeline("T01", cfg)
    assert (status, code) == ("blocked", 3) and "wip/T01" in note  # 鎖後規格問題只擋這張
    runner.assert_called_once_with("run_ticket.py", "T01")
    runner.return_value = 4
    assert autopilot.run_ticket_pipeline("T01", cfg)[::2] == ("failed", 1)  # 三輪未通過也只擋這張
    assert shelve.call_count == 2
    runner.return_value = 1
    assert autopilot.run_ticket_pipeline("T01", cfg)[::2] == ("stop", 1)  # 前提不符或腳本出錯仍停批
    assert shelve.call_count == 2
    runner.return_value = 3
    locked.return_value = False
    runner.side_effect = [0, 3]
    assert autopilot.run_ticket_pipeline("T01", cfg)[::2] == ("stop", 1)
    audit.assert_not_called()


def test_blocker_skips_transitive_dependents_keeps_independent_and_writes_reports(workspace, monkeypatch):
    root, cfg = workspace
    deps = {"T01": [], "T02": ["T01"], "T03": ["T02"], "T04": []}
    for ticket, parents in deps.items():
        write_ticket(root, ticket, ", ".join(parents) or "無")
    (root / "verdicts" / "T01.spec.md").write_text(
        "## 必須先處理\n\n- 這是 blocker\n\n## 需要你回答\n\n- 這是參考問題\n\n## 例子表\n",
        encoding="utf-8")
    pipeline = Mock(side_effect=[("blocked", "規格有問題", 3), ("done", "通過", 0)])
    push = Mock()
    monkeypatch.setattr(autopilot, "run_ticket_pipeline", pipeline)
    monkeypatch.setattr(autopilot.subprocess, "run", push)
    assert autopilot.execute(list(deps), deps, cfg, True, "M4") == 3
    assert [call.args[0] for call in pipeline.call_args_list] == ["T01", "T04"]
    assert autopilot.STATE["tickets"]["T02"]["status"] == "dependency"
    assert autopilot.STATE["tickets"]["T03"]["status"] == "dependency"
    push.assert_not_called()
    report = (root / "reports" / "里程碑成果-M4.md").read_text(encoding="utf-8")
    checklist = (root / "reports" / "決定清單-M4.md").read_text(encoding="utf-8")
    assert "完成 1/4" in report and "push 未執行" in report
    assert "這是參考問題" in checklist and "這是 blocker" not in checklist
    assert "重跑票: T01" in checklist and "- [ ] T03" in checklist
    assert 'http-equiv="refresh"' not in autopilot.PROGRESS.read_text(encoding="utf-8")
    decisions = root / "reports" / "決定清單-M4.md"
    decisions.write_text(checklist.replace("- [ ] T03", "- [x] T03"), encoding="utf-8")
    autopilot.write_reports("M4", cfg, elapsed=1)
    assert "- [x] T03" in decisions.read_text(encoding="utf-8")


@pytest.mark.parametrize(("failure", "expected"), [(1, 1), (3, 3)])
def test_fatal_stage_stops_independent_work(workspace, monkeypatch, failure, expected):
    root, cfg = workspace
    deps = {"T01": [], "T02": []}
    for ticket in deps:
        write_ticket(root, ticket)
    pipeline = Mock(return_value=("stop", "鎖後失敗", failure))
    monkeypatch.setattr(autopilot, "run_ticket_pipeline", pipeline)
    push = Mock()
    monkeypatch.setattr(autopilot.subprocess, "run", push)
    assert autopilot.execute(list(deps), deps, cfg, True, "M4") == expected
    pipeline.assert_called_once_with("T01", cfg)
    assert autopilot.STATE["tickets"]["T02"]["status"] == "pending"
    push.assert_not_called()


@pytest.mark.parametrize("push_exit", [0, 1])
def test_success_audit_is_written_after_operation(workspace, monkeypatch, push_exit):
    root, cfg = workspace
    write_ticket(root, "T01")
    monkeypatch.setattr(autopilot, "has_feat_commit", Mock(return_value=False))
    monkeypatch.setattr(autopilot, "is_locked", Mock(return_value=False))
    monkeypatch.setattr(autopilot, "git", Mock(return_value="local-test"))
    operations = Mock()
    operations.stage.return_value = 0
    operations.push.return_value = (not push_exit, "完成" if not push_exit else "失敗")
    monkeypatch.setattr(autopilot, "run", operations.stage)
    monkeypatch.setattr(autopilot, "record", operations.audit)
    monkeypatch.setattr(autopilot, "RECORD", root / "audit.md")
    monkeypatch.setattr(autopilot, "commit_reports", operations.commit)
    monkeypatch.setattr(autopilot, "push_with_catch_up", operations.push)
    assert autopilot.execute(["T01"], {"T01": []}, cfg, True, "M4") == push_exit
    assert [call[0] for call in operations.mock_calls] == (
        ["stage", "stage", "audit", "stage", "commit", "push"] + (["commit", "push"] if push_exit == 0 else []))
    assert operations.mock_calls[1].args[0] == "lock_acceptance.py"
    assert (root / "audit.md").exists() == (push_exit == 0)
    assert operations.commit.call_args_list[0].args[1] == "reports"
    if not push_exit:
        assert operations.commit.call_args_list[1].args[1] == "receipt"


def test_generated_checks_actual_criterion_names_and_parametrized_passes(workspace, monkeypatch):
    root, cfg = workspace
    monkeypatch.setattr(write_acceptance, "ROOT", root)
    monkeypatch.setattr(write_acceptance, "copy_worktree", lambda target: prepare_pytest_files(target))
    path = "acceptance/test_t16.py"
    bad = {"test_code": "import pytest\n\n@pytest.mark.parametrize('value', [1, 2])\n"
           "def test_c1_case(value):\n    assert value == 1\n\ndef test_c20_wrong():\n    assert False\n"
           "def test_c2_unused():\n    assert False\ntest_c2_unused.__test__ = False\n", "shells": []}
    error, total = write_acceptance.try_generated(bad, path, cfg, ["1", "2"])
    assert total == 3
    assert "test_c1_case[1]" in error
    assert "test_c1_case[2]" not in error
    assert "缺少實際執行的驗收測試：test_c2_" in error
    good = {"test_code": "from feature import result\n\ndef test_c1_missing():\n    assert result(1) == 'a'\n"
            "\ndef test_c2_missing():\n    assert result(2) == 'b'\n",
            "shells": [{"path": "src/feature.py", "code": "def result(value):\n    raise NotImplementedError\n"}]}
    cfg["verify"]["pythonpath"].append("src")
    assert write_acceptance.try_generated(good, path, cfg, ["1", "2"]) == (None, 2)


def prepare_pytest_files(target):
    (target / "acceptance").mkdir()
    (target / "acceptance" / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")


def test_retries_send_failed_case_names_and_preserve_previous_test(workspace, monkeypatch):
    root, cfg = workspace
    write_ticket(root, "T16")
    monkeypatch.setattr(write_acceptance, "ROOT", root)
    monkeypatch.setattr(write_acceptance, "load_config", lambda: cfg)
    monkeypatch.setattr(write_acceptance, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(write_acceptance, "git", Mock(return_value=""))
    monkeypatch.setattr(spec_check, "run_blind", Mock(return_value={}))
    prepare_pytest_files(root)
    test_path = root / "acceptance" / "test_t16.py"
    test_path.write_text("# 既有測試\n", encoding="utf-8")
    prompts = root / "prompts"
    prompts.mkdir()
    (prompts / "write_acceptance.md").write_text("fixture", encoding="utf-8")
    reply = Mock(return_value={"ticket": "T16", "test_code": "def test_c1_pass():\n    pass\n", "shells": []})
    monkeypatch.setattr(write_acceptance, "ask_agent", reply)
    monkeypatch.setattr(write_acceptance, "copy_worktree", prepare_pytest_files)
    monkeypatch.setattr(sys, "argv", ["write_acceptance.py", "T16", "--force"])
    monkeypatch.setattr(sys.stdout, "reconfigure", Mock())
    with pytest.raises(SystemExit) as exc:
        write_acceptance.main()
    assert exc.value.code == 1
    assert reply.call_count == write_acceptance.MAX_ATTEMPTS
    assert "test_c1_pass" in reply.call_args.args[1] and "test_c2_" in reply.call_args.args[1]
    assert test_path.read_text(encoding="utf-8") == "# 既有測試\n"
    write_acceptance.git.assert_called_once_with("tag", "-l", "accept/T16", cwd=root)


def test_lock_rejects_spec_bypass(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["lock_acceptance.py", "T16", "--no-spec-check"])
    monkeypatch.setattr(lock_acceptance, "git", Mock())
    with pytest.raises(SystemExit, match="必須先通過規格檢查"):
        lock_acceptance.main()
    lock_acceptance.git.assert_not_called()


def test_missing_dependency_field_is_rejected_unless_ticket_is_done(workspace, monkeypatch):
    root, cfg = workspace
    (root / "tickets" / "T05.md").write_text("# T05 沒寫依賴\n\n## 驗收標準\n1. 一條\n", encoding="utf-8")
    done = Mock(return_value=False)
    monkeypatch.setattr(autopilot, "has_feat_commit", done)
    with pytest.raises(SystemExit, match="缺少依賴欄"):
        autopilot.preflight(["T05"], cfg)
    done.return_value = True
    assert autopilot.preflight(["T05"], cfg) == {"T05": []}


def test_blocked_ticket_reports_kept_test_commit(workspace, monkeypatch):
    _, cfg = workspace
    monkeypatch.setattr(autopilot, "update", Mock())
    monkeypatch.setattr(autopilot, "has_feat_commit", Mock(return_value=False))
    monkeypatch.setattr(autopilot, "is_locked", Mock(return_value=False))
    monkeypatch.setattr(autopilot, "run", Mock(return_value=3))
    log = Mock(return_value="abc1234")
    monkeypatch.setattr(autopilot, "git", log)
    status, note, code = autopilot.run_ticket_pipeline("T01", cfg)
    assert (status, code) == ("blocked", 3)
    assert "abc1234" in note and "保留未還原" in note
    assert "--grep=^test: T01 " in log.call_args.args


def test_reports_separate_test_scope_and_keep_manual_files(workspace, monkeypatch):
    root, cfg = workspace
    write_ticket(root, "T01")
    reports = root / "reports"
    reports.mkdir()
    (reports / "里程碑成果-M4.md").write_text("# 手寫成果\n", encoding="utf-8")
    (reports / "決定清單-M4.md").write_text("# 手寫清單\n- [x] T01\n", encoding="utf-8")
    autopilot.STATE.update(order=["T01"], push="未授權",
                           tickets={"T01": {"status": "done", "secs": 1.0, "note": "通過", "tests": "12/12（通過）"}})
    summary, decisions = autopilot.write_reports("M4", cfg, elapsed=1)
    assert (reports / "里程碑成果-M4-先前.md").read_text(encoding="utf-8") == "# 手寫成果\n"
    assert (reports / "決定清單-M4-先前.md").read_text(encoding="utf-8") == "# 手寫清單\n- [x] T01\n"
    text = summary.read_text(encoding="utf-8")
    assert text.startswith(autopilot.REPORT_MARK)
    assert "| 12/12（通過） |" in text and "跨票回歸：" in text
    assert "里程碑成果-M4-先前.md" in text
    assert "- [x] T01" in decisions.read_text(encoding="utf-8")
    autopilot.write_reports("M4", cfg, elapsed=1)
    assert not (reports / "里程碑成果-M4-先前2.md").exists()


# ---- 鎖定這一關：測試檔不管怎麼來的，都要過實作前的機械檢查 ----

import _flow


def lock_fixture(root, cfg, monkeypatch, test_code, feature_code):
    """讓 lock_acceptance.main() 在暫存目錄真的跑 pytest；git 與規格檢查用替身。"""
    write_ticket(root, "T16")

    def copy(target):
        prepare_pytest_files(target)
        (target / "acceptance" / "test_t16.py").write_text(test_code, encoding="utf-8")
        (target / "acceptance" / "test_t01.py").write_text("def test_c1_old_ticket():\n    pass\n", encoding="utf-8")
        (target / "feature.py").write_text(feature_code, encoding="utf-8")

    prepare_pytest_files(root)
    calls = Mock(return_value="")
    monkeypatch.setattr(lock_acceptance, "ROOT", root)
    monkeypatch.setattr(lock_acceptance, "load_config", lambda: cfg)
    monkeypatch.setattr(lock_acceptance, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(lock_acceptance, "spec_check_status", lambda *_: (True, "規格檢查通過"))
    monkeypatch.setattr(lock_acceptance, "copy_worktree", copy)
    monkeypatch.setattr(lock_acceptance, "export_from_ref", lambda *_: None)
    monkeypatch.setattr(lock_acceptance, "git", calls)
    monkeypatch.setattr(sys, "argv", ["lock_acceptance.py", "T16", "acceptance"])
    return calls


def tag_created(calls):
    return any(call.args[:2] == ("tag", "-a") for call in calls.call_args_list)


STUB = "def result(value):\n    raise NotImplementedError\n"
GOOD_TESTS = ("from feature import result\n\ndef test_c1_a():\n    assert result(1) == 'a'\n"
              "\ndef test_c2_b():\n    assert result(2) == 'b'\n")


def test_lock_refuses_tests_that_already_pass(workspace, monkeypatch):
    root, cfg = workspace
    calls = lock_fixture(root, cfg, monkeypatch, GOOD_TESTS.replace("assert result(2) == 'b'", "assert True"), STUB)
    with pytest.raises(SystemExit, match="機械檢查沒過") as exc:
        lock_acceptance.main()
    assert "test_c2_b" in str(exc.value) and "test_c1_a" not in str(exc.value)
    assert "test_c1_old_ticket" not in str(exc.value)  # 一起鎖定的舊票測試不算在這張票頭上
    assert not tag_created(calls)


def test_lock_refuses_criterion_without_test(workspace, monkeypatch):
    root, cfg = workspace
    only_first = "from feature import result\n\ndef test_c1_a():\n    assert result(1) == 'a'\n"
    calls = lock_fixture(root, cfg, monkeypatch, only_first, STUB)
    with pytest.raises(SystemExit, match="缺少實際執行的驗收測試：test_c2_"):
        lock_acceptance.main()
    assert not tag_created(calls)


def test_lock_creates_tag_when_every_test_fails_before_implementation(workspace, monkeypatch):
    root, cfg = workspace
    calls = lock_fixture(root, cfg, monkeypatch, GOOD_TESTS, STUB)
    lock_acceptance.main()
    assert tag_created(calls)


def test_lock_refuses_to_recreate_existing_tag(workspace, monkeypatch):
    root, cfg = workspace
    calls = lock_fixture(root, cfg, monkeypatch, GOOD_TESTS, STUB)
    calls.side_effect = lambda *args, **_: "accept/T16" if args[:2] == ("tag", "-l") else ""
    with pytest.raises(SystemExit, match="已存在"):
        lock_acceptance.main()
    assert not tag_created(calls)
    assert all("-f" not in call.args for call in calls.call_args_list)


# ---- 其他把關 ----

def test_write_acceptance_refuses_locked_ticket(workspace, monkeypatch):
    root, cfg = workspace
    write_ticket(root, "T16")
    monkeypatch.setattr(write_acceptance, "ROOT", root)
    monkeypatch.setattr(write_acceptance, "load_config", lambda: cfg)
    monkeypatch.setattr(write_acceptance, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(write_acceptance, "git", Mock(return_value="accept/T16"))
    verifier = Mock()
    monkeypatch.setattr(write_acceptance, "ask_agent", verifier)
    monkeypatch.setattr(sys, "argv", ["write_acceptance.py", "T16", "--force"])
    monkeypatch.setattr(sys.stdout, "reconfigure", Mock())
    with pytest.raises(SystemExit, match="已鎖定"):
        write_acceptance.main()
    verifier.assert_not_called()


def test_spec_check_is_void_when_sources_change_during_check(workspace, monkeypatch):
    root, cfg = workspace
    write_ticket(root, "T16")
    cfg["spec"]["reference_docs"] = []
    prepare_pytest_files(root)
    (root / "acceptance" / "test_t16.py").write_text("def test_c1_a():\n    assert False\n", encoding="utf-8")
    (root / "prompts").mkdir()
    (root / "prompts" / "spec_check.md").write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(spec_check, "ROOT", root)
    monkeypatch.setattr(spec_check, "load_config", lambda: cfg)
    monkeypatch.setattr(spec_check, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(spec_check, "run_blind", Mock(return_value={}))
    monkeypatch.setattr(spec_check, "ask_agent", Mock(return_value={
        "ticket": "T16", "verdict": "pass", "summary": "ok", "issues": [],
        "examples": [{"criterion": "1", "test": "test_c1_a"}]}))
    monkeypatch.setattr(spec_check, "spec_fingerprint", Mock(side_effect=["before", "after"]))
    monkeypatch.setattr(sys, "argv", ["spec_check.py", "T16", "acceptance/test_t16.py"])
    monkeypatch.setattr(sys.stdout, "reconfigure", Mock())
    with pytest.raises(SystemExit) as exc:
        spec_check.main()
    assert "被改動" in str(exc.value.code)  # 字串訊息 → 行程 exit 1，不是 0 也不是 3
    assert not (root / "verdicts" / "T16.spec.json").exists()  # 不留下可拿去鎖定的通過紀錄


def test_worktree_filter_only_exempts_verdicts_and_generated_reports(monkeypatch):
    status = "\0".join([
        "?? verdicts/T16.json",
        "?? reports/決定清單-M4.md",
        " M reports/里程碑成果-M4-先前.md",
        "M  reports/決定清單-M4.md",          # 已 staged：不放行
        "?? reports/eval3.json",              # 其他報告：不放行
        "?? reports/lite-T30.md",             # lite.py 被擋時留下的報告：放行，重跑才不會卡住
        "?? reports/sub/決定清單-M4.md",       # 子資料夾：不放行
        " M scripts/verify.py",
        " M acceptance/test_t01.py",
        "R  src/new.py", "src/old.py",
        "",
    ]).encode("utf-8")
    monkeypatch.setattr(_flow, "git_bytes", lambda *_, **__: status)
    assert _flow.flow_worktree_changes() == [
        "reports/決定清單-M4.md", "reports/eval3.json", "reports/sub/決定清單-M4.md",
        "scripts/verify.py", "acceptance/test_t01.py", "src/new.py", "src/old.py"]


def test_regression_runs_other_finished_locks_without_writing_verdicts(monkeypatch):
    import run_ticket
    tags = "accept/T01\naccept/T02\naccept/T03\naccept/T05"
    finished = {"T01", "T02", "T05"}

    def fake_git(*args, cwd=None, check=True):
        if args[:2] == ("tag", "-l"):
            return tags
        grep = next(a for a in args if a.startswith("--grep="))
        return "abc" if grep.split()[1] in finished else ""

    calls = []

    def fake_script(name, *args):
        calls.append((name, *args))
        return (1, "T02: fail") if args[0] == "T02" else (0, "pass")

    monkeypatch.setattr(run_ticket, "git", fake_git)
    monkeypatch.setattr(run_ticket, "run_script", fake_script)
    assert run_ticket.regression_tickets("T05") == ["T01", "T02"]
    feedback = run_ticket.run_regression("T05")
    assert calls == [("verify.py", "T01", "--no-write"), ("verify.py", "T02", "--no-write")]
    assert "跨票回歸失敗" in feedback and "### T02" in feedback and "### T01" not in feedback
    finished.discard("T02")
    calls.clear()
    assert run_ticket.run_regression("T05") == ""


def test_same_failure_twice_nudges_the_next_round_to_change_direction(monkeypatch):
    import run_ticket
    monkeypatch.setattr(run_ticket, "load_config", lambda: {"roles": {"implementer": "stub"}})
    monkeypatch.setattr(run_ticket, "read_lock", lambda _: {"tests": ["acceptance/test_t05.py"]})
    monkeypatch.setattr(run_ticket, "flow_worktree_changes", lambda: [])
    monkeypatch.setattr(run_ticket, "ticket_path", lambda *_: Path(__file__))
    monkeypatch.setattr(run_ticket, "git", Mock(return_value=""))
    monkeypatch.setattr(sys, "argv", ["run_ticket.py", "T05"])
    monkeypatch.setattr(sys.stdout, "reconfigure", Mock())
    implementer = Mock(return_value=(0, "改好了"))
    monkeypatch.setattr(run_ticket, "run_implementer", implementer)
    rounds = iter([
        "T05: fail  (3/4 個測試)\n  - test_c2_limit 失敗（0.31s，/tmp/a1）",
        "T05: fail  (3/4 個測試)\n  - test_c2_limit 失敗（0.47s，/tmp/b9）",   # 同一個測試，耗時與路徑不同
        "T05: fail  (2/4 個測試)\n  - test_c2_limit 失敗\n  - test_c3_empty 失敗",
    ])
    monkeypatch.setattr(run_ticket, "run_script", lambda name, *a: (1, next(rounds)))
    with pytest.raises(SystemExit) as exc:
        run_ticket.main()
    assert exc.value.code == run_ticket.ROUNDS_EXHAUSTED
    feedbacks = [call.args[3] for call in implementer.call_args_list]
    assert feedbacks[0] == "" and "失敗在同樣的地方" not in feedbacks[1]
    assert "失敗在同樣的地方" in feedbacks[2] and "test_c2_limit" in feedbacks[2].split("同樣的地方")[1]
    assert feedbacks[2].rstrip().endswith("不要重複上一輪的做法。")     # 放在最後，截斷時不會被切掉


def test_failure_signature_ignores_noise_and_unknown_failures():
    import run_ticket
    assert run_ticket.failure_signature("verify", "test_c1_a 失敗 0.1s") == ("verify", ("test_c1_a",))
    assert run_ticket.failure_signature("review", "  - 未驗證：2. 第二條\n") == ("review", ("未驗證：2. 第二條",))
    assert run_ticket.failure_signature("implementer", "exit 1：timeout") is None   # 看不出具體項目就不提醒


# ---- 規格檢查只擋在測試本身時，退回 verifier 修正，不停下來等人 ----

def issue(kind, severity="blocker"):
    return {"type": kind, "severity": severity, "where": "acceptance/test_t16.py:10",
            "detail": f"{kind} 的說明", "suggestion": "補上斷言"}


def spec_record(issues, verdict="fail", examples=None, fingerprint="fp"):
    return {"ticket": "T16", "verdict": verdict, "issues": issues, "tests": ["acceptance/test_t16.py"],
            "fingerprint": fingerprint, "blind": {"examples": [], "open_questions": []},
            "examples": [{"criterion": "1. 第一條", "test": "test_c1_a"}] if examples is None else examples}


def test_only_test_side_blockers_go_back_to_verifier():
    assert "test_vs_criterion 的說明" in _flow.rewrite_feedback(spec_record([issue("test_vs_criterion")]))
    assert "補上斷言" in _flow.rewrite_feedback(spec_record([issue("untested_criterion")]))
    # 待回答的問題不擋；例子表有標準沒對到測試也算測試的問題
    with_question = spec_record([issue("test_vs_criterion"), issue("ambiguous", "question")])
    assert "ambiguous" not in _flow.rewrite_feedback(with_question)
    untested = spec_record([], examples=[{"criterion": "2. 第二條", "test": " "}])
    assert "2. 第二條" in _flow.rewrite_feedback(untested)
    # 只要有一個 blocker 牽涉 ticket，就整張交給使用者
    for kind in ("goal_vs_criterion", "criterion_vs_criterion", "doc_conflict", "blind_mismatch"):
        assert _flow.rewrite_feedback(spec_record([issue("test_vs_criterion"), issue(kind)])) == ""
    assert _flow.rewrite_feedback(spec_record([], verdict="pass")) == ""
    assert _flow.rewrite_feedback(spec_record([])) == ""               # verifier 判 fail 卻沒列 blocker
    assert _flow.rewrite_feedback(spec_record([issue("test_vs_criterion")], examples=[])) == ""


FAILING_TESTS = ("from feature import result\n\ndef test_c1_a():\n    assert result(1) == 'a'\n"
                 "\ndef test_c2_b():\n    assert result(2) == 'b'\n")


def patch_reply(prompt):
    import json
    import re
    base = re.search(r"^base=(\w+)", prompt, re.M)[1]
    issue_id = json.loads(re.search(r"^ids=(.*)", prompt, re.M)[1])[0]
    extra = f"def test_c3_extra_{base[:8]}():\n    assert result(3) == 'c'\n"
    if "補上目標要求的檢查" not in prompt:
        extra = extra.replace("c3_", "c1_")
    return dict(ticket="T16", path="acceptance/test_t16.py", base=base,
                edits=[dict(id=issue_id, reason="補上斷言", anchor="", insert=extra)])


def rewrite_fixture(root, cfg, monkeypatch, spec_results, argv):
    """write_acceptance.main() 真的跑機械檢查；verifier、git 與規格檢查用替身。

    spec_results 是每次規格檢查留下的 (exit code, 問題清單)。
    """
    write_ticket(root, "T16")
    prepare_pytest_files(root)
    (root / "prompts").mkdir()
    (root / "prompts" / "write_acceptance.md").write_text("fixture", encoding="utf-8")
    (root / "feature.py").write_text(STUB, encoding="utf-8")

    def copy(target):
        prepare_pytest_files(target)
        (target / "feature.py").write_text(STUB, encoding="utf-8")

    def answer(role, prompt, schema):
        if schema.endswith("acceptance_patch.schema.json"):
            return patch_reply(prompt)
        return {"ticket": "T16", "test_code": FAILING_TESTS, "shells": []}
    verifier = Mock(side_effect=answer)
    commits = []

    def fake_git(*args, **_):
        if args[0] == "commit":
            commits.append(args[args.index("-m") + 1])
        return "changed" if args[0] == "diff" else ""

    pending = list(spec_results)

    def fake_spec_check(*_, **__):
        code, issues = pending.pop(0)
        record = spec_record(issues, verdict="pass" if code == 0 else "fail")
        (root / "verdicts" / "T16.spec.json").write_text(
            write_acceptance.json.dumps(record, ensure_ascii=False), encoding="utf-8")
        return code

    monkeypatch.setattr(write_acceptance, "ROOT", root)
    monkeypatch.setattr(write_acceptance, "load_config", lambda: cfg)
    monkeypatch.setattr(write_acceptance, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(write_acceptance, "git", fake_git)
    monkeypatch.setattr(write_acceptance, "ask_agent", verifier)
    monkeypatch.setattr(write_acceptance, "copy_worktree", copy)
    monkeypatch.setattr(write_acceptance, "spec_fingerprint", lambda *_: "fp")
    monkeypatch.setattr(write_acceptance, "run_spec_check", fake_spec_check)
    blind = Mock(return_value={"examples": [], "open_questions": []})
    monkeypatch.setattr(spec_check, "run_blind", blind)
    monkeypatch.setattr(sys, "argv", ["write_acceptance.py", "T16", *argv])
    monkeypatch.setattr(sys.stdout, "reconfigure", Mock())
    return verifier, commits, blind


def run_write_acceptance():
    with pytest.raises(SystemExit) as exc:
        write_acceptance.main()
    return exc.value.code


def test_test_side_blocker_is_rewritten_by_verifier_then_passes(workspace, monkeypatch):
    root, cfg = workspace
    verifier, commits, blind = rewrite_fixture(
        root, cfg, monkeypatch, [(3, [issue("test_vs_criterion")]), (0, [])], [])
    assert run_write_acceptance() == 0
    assert verifier.call_count == 2
    first, second = (call.args[1] for call in verifier.call_args_list)
    assert "規格檢查退回的問題" not in first
    assert "test_vs_criterion 的說明" in second and "其他測試函式原樣保留" in second
    assert commits == ["test: T16 驗收測試與空殼", "test: T16 驗收測試依規格檢查修正（第 1 次）"]
    blind.assert_called_once()  # ticket 沒變，盲寫不重跑


def test_blocker_outside_the_ticket_is_not_retried(workspace, monkeypatch):
    root, cfg = workspace
    verifier, commits, _ = rewrite_fixture(
        root, cfg, monkeypatch, [(3, [issue("goal_vs_criterion"), issue("doc_conflict")])], [])
    assert run_write_acceptance() == 3
    assert verifier.call_count == 1 and len(commits) == 1


def test_criteria_fix_issues_only_when_every_blocker_is_on_the_criteria_side():
    import _flow
    for kind in ("goal_vs_criterion", "criterion_vs_criterion", "blind_mismatch"):
        assert kind in _flow.criteria_fix_issues(spec_record([issue(kind), issue("test_vs_criterion")]))
    assert _flow.criteria_fix_issues(spec_record([issue("test_vs_criterion")])) == ""     # 交給退回 verifier 修測試
    assert _flow.criteria_fix_issues(spec_record([issue("goal_vs_criterion"), issue("doc_conflict")])) == ""
    assert _flow.criteria_fix_issues(spec_record([issue("goal_vs_criterion", "question")])) == ""


def criteria_fixer(fix):
    """verifier 替身：修驗收標準時回 fix，寫測試時回測試。"""
    def answer(role, prompt, schema, **_):
        if schema.endswith("spec_fix.schema.json"):
            return {"ticket": "T16", **fix}
        if schema.endswith("acceptance_patch.schema.json"):
            return patch_reply(prompt)
        extra = "\ndef test_c3_c():\n    assert result(3) == 'c'\n" if "\n3. " in prompt else ""
        return {"ticket": "T16", "test_code": FAILING_TESTS + extra, "shells": []}
    return answer


FIX = {"decision": "fix", "reason": "標準 2 和目標方向相反",
       "criteria": "1. 第一條\n2. 第二條（依目標改正）\n3. 補上目標要求的檢查",
       "changes": [{"criterion": "2", "before": "2. 第二條", "after": "2. 第二條（依目標改正）", "why": "目標第 1 句"},
                   {"criterion": "3", "before": "", "after": "3. 補上目標要求的檢查", "why": "目標第 2 句"}]}


def test_criteria_side_blocker_fixes_only_the_criteria_then_rewrites_tests(workspace, monkeypatch):
    root, cfg = workspace
    verifier, commits, blind = rewrite_fixture(
        root, cfg, monkeypatch, [(3, [issue("goal_vs_criterion")]), (0, [])], [])
    (root / "prompts" / "spec_fix.md").write_text(
        (Path(__file__).resolve().parents[1] / "prompts" / "spec_fix.md").read_text(encoding="utf-8"), encoding="utf-8")
    before = (root / "tickets" / "T16.md").read_text(encoding="utf-8")
    verifier.side_effect = criteria_fixer(FIX)
    assert run_write_acceptance() == 0
    after = (root / "tickets" / "T16.md").read_text(encoding="utf-8")
    goal = before.partition("## 驗收標準")[0]
    assert after.startswith(goal + "## 驗收標準\n1. 第一條\n2. 第二條（依目標改正）\n3. 補上目標要求的檢查\n\n## 自行決定")
    assert "重跑票: T16" in after                                          # 其他段落原樣保留
    log = after.partition("## 規格修正紀錄")[2]
    assert "標準 2：2. 第二條 → 2. 第二條（依目標改正）。依據：目標第 1 句" in log
    assert "標準 3：（新增） → 3. 補上目標要求的檢查" in log
    fix_prompt = verifier.call_args_list[1].args[1]
    assert "goal_vs_criterion 的說明" in fix_prompt and "背景與目標是使用者確認過的" in fix_prompt
    third = verifier.call_args_list[2].args[1]
    assert "補上目標要求的檢查" in third and "規格檢查退回的問題" not in third    # 依新標準整份重寫
    assert commits == ["test: T16 驗收測試與空殼", "test: T16 依規格檢查修正驗收標準，補強驗收測試"]
    blind.assert_called_once()                                             # 背景與目標沒變，盲寫不重跑


@pytest.mark.parametrize("fix", [
    {**FIX, "decision": "ask", "criteria": ""},                                              # verifier 認為要問人
    {**FIX, "criteria": "1. 第一條（只剩一條）"},                                             # 刪了標準 2
    {**FIX, "criteria": "1. 第一條\n2. 第二條\n\n## 背景與目標\n偷改目標"},                  # 夾帶新段落
    {**FIX, "changes": []},                                                                  # 沒交代改了什麼
])
def test_unusable_criteria_fix_leaves_ticket_for_user(workspace, monkeypatch, fix):
    root, cfg = workspace
    verifier, commits, _ = rewrite_fixture(root, cfg, monkeypatch, [(3, [issue("blind_mismatch")])], [])
    (root / "prompts" / "spec_fix.md").write_text("fixture", encoding="utf-8")
    before = (root / "tickets" / "T16.md").read_text(encoding="utf-8")
    verifier.side_effect = criteria_fixer(fix)
    assert run_write_acceptance() == 3
    assert (root / "tickets" / "T16.md").read_text(encoding="utf-8") == before
    assert len(commits) == 1


def test_apply_criteria_fix_keeps_everything_outside_the_criteria():
    ticket = "# T1\n\n## 背景與目標\n\n目標。\n\n## 驗收標準\n\n1. 舊\n\n## 自行決定\n\n- 決定\n"
    fixed = write_acceptance.apply_criteria_fix(ticket, "## 驗收標準", "1. 新\n2. 補", "- 第一次")
    assert fixed == ("# T1\n\n## 背景與目標\n\n目標。\n\n## 驗收標準\n\n1. 新\n2. 補\n\n## 自行決定\n\n- 決定"
                     "\n\n## 規格修正紀錄\n\n- 第一次\n")
    again = write_acceptance.apply_criteria_fix(fixed + "\n## assumptions\n\n- 假設\n", "## 驗收標準", "1. 新", "- 第二次")
    assert "## 規格修正紀錄\n\n- 第一次\n- 第二次\n\n## assumptions" in again   # 紀錄累加在原段落


def test_criteria_are_fixed_at_most_once_per_run(workspace, monkeypatch):
    root, cfg = workspace
    still_bad = (3, [issue("goal_vs_criterion")])
    verifier, commits, _ = rewrite_fixture(root, cfg, monkeypatch, [still_bad, still_bad], [])
    (root / "prompts" / "spec_fix.md").write_text("fixture", encoding="utf-8")
    verifier.side_effect = criteria_fixer(FIX)
    assert run_write_acceptance() == 3
    assert [c.args[2] for c in verifier.call_args_list].count("prompts/spec_fix.schema.json") == 1
    assert len(commits) == 2


def test_reports_list_auto_fixed_criteria_for_review(workspace):
    root, cfg = workspace
    write_ticket(root, "T01")
    with open(root / "tickets" / "T01.md", "a", encoding="utf-8") as f:
        f.write("\n## 規格修正紀錄\n\n- 2026-12-16 流程自動修正：標準 2 方向相反\n")
    autopilot.STATE.update(order=["T01"], push="未授權", tickets={
        "T01": {"status": "done", "stage": "完成", "secs": 1.0, "tests": "2/2（通過）"}})
    summary, decisions = autopilot.write_reports("M4", cfg, elapsed=1)
    assert "待你過目：T01（驗收標準已自動修正）" in summary.read_text(encoding="utf-8")
    checklist = decisions.read_text(encoding="utf-8")
    assert "- [ ] T01 的規格自動修正已過目" in checklist and "標準 2 方向相反" in checklist
    decisions.write_text(checklist.replace("- [ ] T01 的規格自動修正", "- [x] T01 的規格自動修正"), encoding="utf-8")
    autopilot.write_reports("M4", cfg, elapsed=1)
    assert "- [x] T01 的規格自動修正已過目" in decisions.read_text(encoding="utf-8")


def test_rewrites_stop_at_limit_and_hand_over_to_user(workspace, monkeypatch):
    root, cfg = workspace
    still_bad = (3, [issue("test_vs_criterion")])
    verifier, _, _ = rewrite_fixture(root, cfg, monkeypatch, [still_bad] * 5, [])
    assert run_write_acceptance() == 3
    assert verifier.call_count == 1 + write_acceptance.MAX_REWRITES


def test_fix_resumes_from_saved_spec_check_without_new_blind(workspace, monkeypatch):
    root, cfg = workspace
    verifier, commits, blind = rewrite_fixture(root, cfg, monkeypatch, [(0, [])], ["--fix"])
    (root / "acceptance" / "test_t16.py").write_text(FAILING_TESTS, encoding="utf-8")
    saved = root / "verdicts" / "T16.spec.json"
    saved.write_text(write_acceptance.json.dumps(spec_record([issue("goal_vs_criterion")])), encoding="utf-8")
    with pytest.raises(SystemExit, match="要由使用者決定"):
        write_acceptance.main()
    verifier.assert_not_called()
    saved.write_text(write_acceptance.json.dumps(spec_record([issue("untested_criterion")])), encoding="utf-8")
    assert run_write_acceptance() == 0
    assert "untested_criterion 的說明" in verifier.call_args.args[1]
    assert commits == ["test: T16 驗收測試依規格檢查修正（第 1 次）"]
    blind.assert_not_called()


def test_autopilot_picks_resume_action_for_existing_unlocked_test(workspace, monkeypatch):
    root, cfg = workspace
    write_ticket(root, "T16")
    test_path = "acceptance/test_t16.py"
    saved = root / "verdicts" / "T16.spec.json"
    log = Mock(return_value="abc123 feat: 手寫測試")
    monkeypatch.setattr(autopilot, "git", log)
    monkeypatch.setattr(autopilot, "spec_fingerprint", lambda *_: "fp")
    assert autopilot.pending_test_action("T16", test_path, cfg) == "check"      # 沒做過規格檢查、不是流程產生
    saved.write_text(autopilot.json.dumps(spec_record([], verdict="pass")), encoding="utf-8")
    assert autopilot.pending_test_action("T16", test_path, cfg) == "lock"
    saved.write_text(autopilot.json.dumps(spec_record([issue("test_vs_criterion")])), encoding="utf-8")
    assert autopilot.pending_test_action("T16", test_path, cfg) == "--fix"
    saved.write_text(autopilot.json.dumps(spec_record([issue("goal_vs_criterion")])), encoding="utf-8")
    assert autopilot.pending_test_action("T16", test_path, cfg) == "check"
    # 檢查之後有人改過：即使票券改變也不得自動覆蓋既有測試
    saved.write_text(autopilot.json.dumps(spec_record([], fingerprint="舊的")), encoding="utf-8")
    assert autopilot.pending_test_action("T16", test_path, cfg) == "check"
    log.side_effect = lambda *args, **_: "abc123 test: T16 驗收測試與空殼" if args[0] == "log" else "tickets/T16.md"
    assert autopilot.pending_test_action("T16", test_path, cfg) == "check"
    log.side_effect = lambda *args, **_: "abc123 test: T16 驗收測試與空殼" if args[0] == "log" else ""
    assert autopilot.pending_test_action("T16", test_path, cfg) == "check"

    monkeypatch.setattr(autopilot, "update", Mock())
    monkeypatch.setattr(autopilot, "has_feat_commit", Mock(return_value=False))
    monkeypatch.setattr(autopilot, "is_locked", Mock(return_value=False))
    monkeypatch.setattr(autopilot, "record", Mock())
    (root / "acceptance").mkdir()
    (root / test_path).write_text("# 測試\n", encoding="utf-8")
    for action, first_call in [("--fix", ("write_acceptance.py", "T16", "--fix")),
                               ("--force", ("write_acceptance.py", "T16", "--force")),
                               ("check", ("spec_check.py", "T16", test_path)),
                               ("lock", ("lock_acceptance.py", "T16", test_path))]:
        runner = Mock(return_value=0)
        monkeypatch.setattr(autopilot, "run", runner)
        monkeypatch.setattr(autopilot, "pending_test_action", lambda *_, action=action: action)
        assert autopilot.run_ticket_pipeline("T16", cfg)[0] == "done"
        assert runner.call_args_list[0].args == first_call


def test_baseline_regression_lists_finished_tickets_that_fail(monkeypatch):
    monkeypatch.setattr(autopilot, "git", Mock(return_value="accept/T01\naccept/T02\naccept/T03"))
    monkeypatch.setattr(autopilot, "has_feat_commit", lambda ticket: ticket != "T03")  # T03 鎖了還沒完成
    runner = Mock(side_effect=lambda _, ticket, flag: 1 if ticket == "T02" else 0)
    monkeypatch.setattr(autopilot, "run", runner)
    assert autopilot.baseline_failures() == ["T02"]
    assert [call.args for call in runner.call_args_list] == [
        ("verify.py", "T01", "--no-write"), ("verify.py", "T02", "--no-write")]


def test_report_test_count_ignores_other_tickets_regression_lines():
    assert autopilot.tests_note("T20: pass  (5/5 個測試)\n", "T20") == "5/5（通過）"
    assert autopilot.tests_note("T20: fail  (3/5 個測試)\n", "T20") == "3/5（未通過）"
    assert autopilot.tests_note("T19: pass  (12/12 個測試)\n", "T20") is None     # 跨票回歸印的是別張票
    assert autopilot.tests_note("跨票回歸通過（19 張）\n", "T20") is None


def test_pending_adds_unfinished_tickets_in_number_order(workspace, monkeypatch):
    root, cfg = workspace
    for ticket in ("T10", "T2", "T9", "T11"):
        write_ticket(root, ticket)
    (root / "tickets" / "README.md").write_text("不是票", encoding="utf-8")
    monkeypatch.setattr(autopilot, "has_feat_commit", lambda ticket: ticket == "T9")
    assert autopilot.pending_tickets(cfg) == ["T2", "T10", "T11"]
    assert autopilot.selected_tickets(["T11"], True, cfg) == ["T11", "T2", "T10"]
    assert autopilot.selected_tickets(["T11"], False, cfg) == ["T11"]
    monkeypatch.setattr(autopilot, "has_feat_commit", lambda ticket: True)
    assert autopilot.selected_tickets([], True, cfg) == []


def test_agent_probe_reports_each_unusable_cli(workspace, monkeypatch):
    root, cfg = workspace
    cfg["roles"] = {"implementer": "claude", "verifier": "gemini"}
    replies = {}

    def fake_run(cmd, **kwargs):
        role = cmd[2]
        if replies[role] == "timeout":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        code, out = replies[role]
        return subprocess.CompletedProcess(cmd, code, stdout=out, stderr="")

    monkeypatch.setattr(autopilot.subprocess, "run", fake_run)
    token = autopilot.PROBE_TOKEN
    replies.update(implementer=(0, f"{token}\n"), verifier=(0, '{"response": "%s"}' % token))
    assert autopilot.agent_failures(cfg) == []                    # 包成 JSON 也算通過

    replies.update(implementer=(1, "Failed to authenticate: login expired"), verifier=(0, "好"))
    failures = autopilot.agent_failures(cfg)
    assert [name for name, _ in failures] == ["implementer（claude）", "verifier（gemini）"]
    assert "Failed to authenticate" in failures[0][1]             # 原因要看得出是登入問題
    assert token in failures[1][1]                                # 回了話但不是要的字串

    replies.update(implementer=(0, token), verifier="timeout")
    assert [name for name, _ in autopilot.agent_failures(cfg)] == ["verifier（gemini）"]


def test_reports_flag_open_spec_questions_and_show_assumptions(workspace):
    root, cfg = workspace
    for ticket in ("T01", "T02", "T03"):
        write_ticket(root, ticket)
    with open(root / "tickets" / "T01.md", "a", encoding="utf-8") as f:
        f.write("\n## assumptions\n\n- 快取壞掉時重算。\n")
    with open(root / "tickets" / "T02.md", "a", encoding="utf-8") as f:
        f.write("\n## assumptions\n\n（實作的 agent 遇到歧義時填）\n")
    questions = "## 需要你回答\n\n- 問題甲\n  - 建議：補一句\n- 問題乙\n\n## 例子表\n"
    for ticket in ("T01", "T02"):
        (root / "verdicts" / f"{ticket}.spec.md").write_text(questions, encoding="utf-8")
    (root / "verdicts" / "T03.spec.md").write_text("## 需要你回答\n\n\n## 例子表\n", encoding="utf-8")
    autopilot.STATE.update(order=["T01", "T02", "T03"], push="未授權", tickets={
        t: {"status": "done", "stage": "完成", "secs": 1.0, "tests": "2/2（通過）"} for t in ("T01", "T02", "T03")})
    summary, decisions = autopilot.write_reports("M4", cfg, elapsed=1)
    report = summary.read_text(encoding="utf-8")
    checklist = decisions.read_text(encoding="utf-8")
    assert "待你過目：T01（2 個待回答問題）、T02（2 個待回答問題）" in report   # 子項目「建議」不算問題
    assert "T03（" not in report
    assert "- [ ] T01 的待回答問題（2 個）已過目" in checklist
    assert checklist.index("## 待你過目") < checklist.index("## 重跑勾選") < checklist.index("- [ ] T01\n")
    assert "- 快取壞掉時重算。" in checklist                                 # 問題旁邊看得到實作的做法
    assert "實作沒有在 ticket 的 assumptions 記下做法。" in checklist          # 只有範本提示文字算沒填
    decisions.write_text(checklist.replace("- [ ] T01 的待回答", "- [x] T01 的待回答")
                         .replace("- [ ] T02\n", "- [x] T02\n"), encoding="utf-8")
    autopilot.write_reports("M4", cfg, elapsed=1)
    again = decisions.read_text(encoding="utf-8")
    assert "- [x] T01 的待回答問題（2 個）已過目" in again                     # 重跑報告不洗掉勾選
    assert "- [ ] T02 的待回答問題（2 個）已過目" in again
    assert "- [x] T02\n" in again and "- [ ] T01\n" in again                 # 重跑勾選互不影響


def mismatch(evidence, severity="blocker", kind="blind_mismatch"):
    return {"type": kind, "severity": severity, "where": "tickets/T25.md:20", "detail": "盲寫預期不同",
            "suggestion": "改 ticket", "evidence": evidence}


def test_blind_mismatch_blocker_needs_verbatim_quote_from_goal():
    goal = "# T25\n## 背景與目標\n\n每次 **push** 都要跑測試，\n`pyproject.toml` 的設定不改。\n"
    issues = [mismatch("每次 push 都要跑測試，"),            # 原文換了行、拿掉粗體也算對得上
              mismatch("pyproject 要改成 package = true"),    # 原文沒有這句（T25 的情況）
              mismatch(""),                                   # 沒附引文
              mismatch("測試"),                               # 太短，幾乎任何 ticket 都有
              mismatch("", kind="goal_vs_criterion")]         # 其他類型不受影響
    assert spec_check.downgrade_unsupported(issues, goal) == 3
    assert [i["severity"] for i in issues] == ["blocker", "question", "question", "question", "blocker"]
    assert "腳本降級" in issues[1]["detail"]


def test_spec_check_passes_when_only_blocker_was_downgraded(workspace, monkeypatch):
    root, cfg = workspace
    write_ticket(root, "T25")
    cfg["spec"]["reference_docs"] = []
    prepare_pytest_files(root)
    (root / "acceptance" / "test_t25.py").write_text("def test_c1_a():\n    assert False\n", encoding="utf-8")
    (root / "prompts").mkdir()
    (root / "prompts" / "spec_check.md").write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(spec_check, "ROOT", root)
    monkeypatch.setattr(spec_check, "load_config", lambda: cfg)
    monkeypatch.setattr(spec_check, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(spec_check, "run_blind", Mock(return_value={"examples": [], "open_questions": []}))
    monkeypatch.setattr(spec_check, "ask_agent", Mock(return_value={
        "ticket": "T25", "verdict": "fail", "summary": "盲寫不同", "issues": [mismatch("改成 package = true")],
        "examples": [{"criterion": "1", "input": "x", "expected": "y", "test": "test_c1_a"}]}))
    monkeypatch.setattr(spec_check, "spec_fingerprint", Mock(return_value="same"))
    monkeypatch.setattr(sys, "argv", ["spec_check.py", "T25", "acceptance/test_t25.py"])
    monkeypatch.setattr(sys.stdout, "reconfigure", Mock())
    with pytest.raises(SystemExit) as exc:
        spec_check.main()
    assert exc.value.code == 0                                  # verifier 寫 fail，但唯一的 blocker 沒有證據
    saved = autopilot.json.loads((root / "verdicts" / "T25.spec.json").read_text(encoding="utf-8"))
    assert saved["verdict"] == "pass" and saved["downgraded"] == 1
    assert "需要你回答" in (root / "verdicts" / "T25.spec.md").read_text(encoding="utf-8")


def test_post_lock_failures_only_block_the_ticket_and_its_dependents(workspace, monkeypatch):
    root, cfg = workspace
    deps = {"T01": [], "T02": ["T01"], "T03": [], "T04": []}
    for ticket, parents in deps.items():
        write_ticket(root, ticket, ", ".join(parents) or "無")
    pipeline = Mock(side_effect=[("failed", "3 輪實作都沒通過；改動已存到分支 wip/T01", 1),
                                 ("blocked", "鎖定後實作或審查回報規格問題", 3), ("done", "通過", 0)])
    push = Mock()
    monkeypatch.setattr(autopilot, "run_ticket_pipeline", pipeline)
    monkeypatch.setattr(autopilot.subprocess, "run", push)
    assert autopilot.execute(list(deps), deps, cfg, True, "M4") == 1
    assert [call.args[0] for call in pipeline.call_args_list] == ["T01", "T03", "T04"]
    assert [autopilot.STATE["tickets"][t]["status"] for t in deps] == ["failed", "dependency", "blocked", "done"]
    push.assert_not_called()
    report = (root / "reports" / "里程碑成果-M4.md").read_text(encoding="utf-8")
    assert "驗收未通過" in report and "wip/T01" in report
    assert "- [ ] T01（驗收未通過）" in (root / "reports" / "決定清單-M4.md").read_text(encoding="utf-8")


def test_shelve_attempt_saves_changes_to_wip_branch_and_cleans_worktree(tmp_path, monkeypatch):
    import _flow

    def sh(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True,
                              encoding="utf-8").stdout.strip()
    sh("init", "-q")
    sh("config", "user.email", "t@example.com")
    sh("config", "user.name", "t")
    (tmp_path / "src").mkdir()
    for name in ("kept.py", "edited.py", "removed.py"):
        (tmp_path / "src" / name).write_text(f"# {name}\n", encoding="utf-8")
    sh("add", ".")
    sh("commit", "-q", "-m", "init")
    head = sh("rev-parse", "HEAD")
    (tmp_path / "src" / "edited.py").write_text("# 實作改了\n", encoding="utf-8")
    (tmp_path / "src" / "removed.py").unlink()
    (tmp_path / "src" / "new.py").write_text("# 新檔\n", encoding="utf-8")
    (tmp_path / "src" / "marked.py").write_text("# run_ticket 用 add -N 標記的新檔\n", encoding="utf-8")
    sh("add", "-N", "src/marked.py")
    (tmp_path / "verdicts").mkdir()
    (tmp_path / "verdicts" / "T01.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(autopilot, "ROOT", tmp_path)
    monkeypatch.setattr(_flow, "ROOT", tmp_path)

    note = autopilot.shelve_attempt("T01")
    assert "wip/T01" in note and "4 個檔案" in note
    assert _flow.flow_worktree_changes() == []                        # 下一張票可以開始
    assert sh("rev-parse", "HEAD") == head and sh("diff", "--cached", "--name-only") == ""
    assert (tmp_path / "src" / "edited.py").read_text(encoding="utf-8") == "# edited.py\n"
    assert (tmp_path / "src" / "removed.py").exists() and not (tmp_path / "src" / "new.py").exists()
    assert (tmp_path / "verdicts" / "T01.json").exists()               # verdict 留給使用者看
    assert sh("rev-parse", "wip/T01^") == head
    assert sh("show", "wip/T01:src/edited.py") == "# 實作改了"
    assert sh("show", "wip/T01:src/new.py") == "# 新檔"
    assert "marked.py" in sh("ls-tree", "--name-only", "wip/T01", "src/")
    assert "removed.py" not in sh("ls-tree", "--name-only", "wip/T01", "src/")
    assert autopilot.shelve_attempt("T01") == "工作區沒有留下改動"


@pytest.fixture
def pushed_clone(tmp_path, monkeypatch):
    """真的 git：一個 bare 遠端、本機 clone（autopilot 的 ROOT），和另一個 clone 代表別的 session。"""
    def sh(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                              encoding="utf-8").stdout.strip()

    remote, local, other = tmp_path / "remote.git", tmp_path / "local", tmp_path / "other"
    sh(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    for clone in (local, other):
        sh(tmp_path, "clone", "-q", str(remote), str(clone))
        sh(clone, "config", "user.email", "t@example.com")
        sh(clone, "config", "user.name", "t")
        sh(clone, "checkout", "-q", "-b", "main")
    (local / "shared.txt").write_text("base\n", encoding="utf-8")
    sh(local, "add", ".")
    sh(local, "commit", "-q", "-m", "base")
    sh(local, "push", "-q", "-u", "origin", "main")
    sh(other, "pull", "-q", "origin", "main")
    sh(other, "branch", "-q", "--set-upstream-to=origin/main")

    def commit(clone, name, text):
        (clone / name).write_text(text, encoding="utf-8")
        sh(clone, "add", name)
        sh(clone, "commit", "-q", "-m", f"edit {name}")

    monkeypatch.setattr(autopilot, "ROOT", local)
    monkeypatch.setattr(autopilot, "baseline_failures", Mock(return_value=[]))
    commit(local, "batch.txt", "這批的成果\n")
    return local, other, commit, lambda *args: sh(local, *args), lambda *args: sh(remote, *args)


def test_push_catches_up_with_unrelated_remote_commits(pushed_clone):
    local, other, commit, sh_local, sh_remote = pushed_clone
    commit(other, "flow.py", "別的 session 推的流程同步\n")
    subprocess.run(["git", "push", "-q"], cwd=other, check=True)
    batch = sh_local("rev-parse", "HEAD")
    ok, note = autopilot.push_with_catch_up()
    assert ok and note == "完成（先接上 origin/main 的 1 個新 commit）"
    assert sh_remote("rev-parse", "main") == sh_local("rev-parse", "HEAD")
    assert sh_local("merge-base", "--is-ancestor", batch, "HEAD") == ""   # 這批的 commit 沒被改寫，tag 仍在歷史上
    assert (local / "flow.py").exists()
    autopilot.baseline_failures.assert_called_once()


def test_push_stops_on_conflict_or_regression_without_pushing(pushed_clone):
    local, other, commit, sh_local, sh_remote = pushed_clone
    commit(other, "batch.txt", "別人也改了同一行\n")
    subprocess.run(["git", "push", "-q"], cwd=other, check=True)
    before, remote_before = sh_local("rev-parse", "HEAD"), sh_remote("rev-parse", "main")
    ok, note = autopilot.push_with_catch_up()
    assert not ok and "衝突" in note and "需要你處理" in note
    assert sh_local("rev-parse", "HEAD") == before and sh_local("status", "--porcelain") == ""
    assert sh_remote("rev-parse", "main") == remote_before

    sh_local("reset", "-q", "--hard", "HEAD~1")
    commit(local, "mine.txt", "這批改別的檔案\n")
    before = sh_local("rev-parse", "HEAD")
    autopilot.baseline_failures.return_value = ["T05"]                    # 合併乾淨，但既有功能退步
    ok, note = autopilot.push_with_catch_up()
    assert not ok and "T05 的鎖定測試沒過" in note and "已退回合併前" in note
    assert sh_local("rev-parse", "HEAD") == before and sh_local("status", "--porcelain") == ""
    assert sh_remote("rev-parse", "main") == remote_before


def test_lite_stops_before_implementation_when_spec_has_blocker(workspace, monkeypatch):
    import lite
    root, cfg = workspace
    write_ticket(root, "T30")
    cfg["spec"]["reference_docs"] = []
    cfg["roles"]["checker"] = "codex"
    (root / "prompts").mkdir()
    (root / "prompts" / "lite_check.md").write_text("<ticket> <locked>", encoding="utf-8")
    checker = Mock(return_value={"ticket": "T30", "verdict": "fail", "summary": "httpx 和 T25 衝突", "issues": [
        {"type": "doc_conflict", "severity": "blocker", "where": "tickets/T30.md:20",
         "detail": "T25 鎖定相依套件只有 networkx", "suggestion": "改用標準函式庫"}]})
    goal = Mock()
    monkeypatch.setattr(lite, "ROOT", root)
    monkeypatch.setattr(lite, "load_config", lambda: cfg)
    monkeypatch.setattr(lite, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(lite, "flow_worktree_changes", lambda: [])
    monkeypatch.setattr(lite, "ask_agent", checker)
    monkeypatch.setattr(lite, "run_goal", goal)
    monkeypatch.setattr(_flow.roles, "require", lambda *args, **kwargs: None)  # 配置確認由 test_roles.py 驗證
    monkeypatch.setattr(sys, "argv", ["lite.py", "T30"])
    monkeypatch.setattr(sys.stdout, "reconfigure", Mock())
    monkeypatch.setattr(autopilot, "checked_baseline", lambda: [])
    monkeypatch.setattr(autopilot, "has_feat_commit", lambda t: False)
    monkeypatch.setattr(autopilot, "is_locked", lambda t: False)
    monkeypatch.setattr(lite, "git", Mock(return_value="head"))
    assert lite.main() == 3
    goal.assert_not_called()                                            # 有 blocker 就不動工
    assert checker.call_args.args[0] == "checker" and "T30 acceptance" in checker.call_args.args[1]
    report = (root / "reports" / "lite-T30.md").read_text(encoding="utf-8")
    assert "T25 鎖定相依套件只有 networkx" in report and "沒有動工" in report


def test_lite_keeps_last_text_reply_when_goal_ends_on_an_empty_turn(tmp_path, monkeypatch):
    import json as _json
    import lite
    events = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "需要: 你的決定。我維持停止。"}]}},
              {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
              {"type": "result", "subtype": "success", "num_turns": 30, "result": ""}]

    def fake_invoke(cmd, root, payload, timeout, *, stop_when):
        assert payload.startswith("/goal ")
        assert cmd[cmd.index("--max-turns") + 1] == "30"
        assert stop_when(_json.dumps(events[0]))
        return 0, "\n".join(_json.dumps(e, ensure_ascii=False) for e in events), ""

    monkeypatch.setattr(lite, "ROOT", tmp_path)
    monkeypatch.setattr(lite, "find_executable", lambda name: name)
    monkeypatch.setattr(lite, "invoke", fake_invoke)
    (tmp_path / "tickets").mkdir()
    cfg = {"verify": {"locked_paths": ["acceptance"]},
           "agents": {"claude": {"cmd": ["claude", "-p"], "prompt_via": "stdin"}}}
    result, reply = lite.run_goal("T30", tmp_path / "tickets" / "T30.md", [], 30, cfg, tmp_path / "log.jsonl")
    assert result["num_turns"] == 30
    assert reply == "需要: 你的決定。我維持停止。"     # 最後一輪是空的，仍要拿到更早的回報


# 跨票回歸與 Lite 停止條件。模型與 Git 提交均用替身。
def test_parallel_regression_keeps_ticket_order_and_errors(monkeypatch):
    from _flow import map_checks
    from threading import Barrier
    monkeypatch.setenv("AI_FLOW_JOBS", "2")
    barrier = Barrier(2, timeout=5)

    def check(t):
        barrier.wait()
        return 1 if t == "T02" else 0

    assert map_checks(check, ["T01", "T02"]) == [0, 1]
    monkeypatch.setenv("AI_FLOW_JOBS", "0")
    with pytest.raises(SystemExit):
        map_checks(check, [])


def test_project_failure_stops_before_slow_checks(workspace, monkeypatch):
    import lite
    root, cfg = workspace
    fail = Mock(return_value="tests/ failed")
    monkeypatch.setattr(autopilot, "project_test_error", fail)
    baseline = Mock(side_effect=AssertionError("unneeded locked checks"))
    monkeypatch.setattr(autopilot, "baseline_failures", baseline)
    assert autopilot.checked_baseline() == ["tests/"]
    monkeypatch.setattr(lite, "ROOT", root)
    monkeypatch.setattr(lite, "project_test_error", fail)
    monkeypatch.setattr(lite, "flow_worktree_changes", lambda: [])
    monkeypatch.setattr(lite, "finished_tickets", baseline)
    assert lite.post_checks("T03", cfg) == ["tests/ failed"]


@pytest.mark.parametrize("result, reply, status", [
    ({"subtype": "success"}, "需要: 方案衝突", "blocked"),
    ({"subtype": "success", "result": "  需要：決定"}, "", "blocked"),
    ({"subtype": "error_max_turns"}, "", "failed"),
    ({"subtype": "success", "is_error": True}, "有錯", "failed"),
    ({"subtype": "success"}, "完成", "done"),
])
def test_lite_decision_before_checks(workspace, monkeypatch, result, reply, status):
    import lite
    root, cfg = workspace
    cfg["roles"].update(checker="stub", implementer="claude")
    write_ticket(root, "T35")
    monkeypatch.setattr(lite, "ROOT", root)
    monkeypatch.setattr(lite, "ticket_path", autopilot.ticket_path)
    monkeypatch.setattr(lite, "check_spec", lambda *a: {"issues": [], "summary": "OK"})
    monkeypatch.setattr(lite, "run_goal", lambda *a: (result, reply))
    monkeypatch.setattr(lite, "review_changes", lambda *a: {"summary":"OK", "verdict":"pass","issues":[]})
    changes = iter([[], ["src/a.py"], ["src/a.py"], ["src/a.py"]])
    monkeypatch.setattr(lite, "flow_worktree_changes", lambda: next(changes))
    checks, git = Mock(return_value=[]), Mock(return_value="head")
    monkeypatch.setattr(lite, "post_checks", checks)
    monkeypatch.setattr(lite, "git", git)
    assert lite.run_one("T35", cfg, 30)[0] == status
    assert checks.call_count == (1 if status == "done" else 0)
    writes = [c.args[0] for c in git.call_args_list if c.args[0] in ("add", "commit")]
    assert writes == (["add", "commit"] if status == "done" else [])


def test_failure_ids_and_feedback_from_actual_locked_pytest(workspace, monkeypatch, capsys):
    import json
    import run_ticket
    import verify

    root, cfg = workspace
    cfg["roles"]["implementer"] = "stub"
    hidden = root / "private"
    hidden.mkdir()
    (hidden / "test_hidden.py").write_text("def test_secret_marker(): assert False, 'hidden_marker'\n")
    cfg["verify"]["hidden_tests_dir"] = str(hidden)
    cfg["verify"]["watch_paths"] = []
    lock = dict(tests=["acceptance/test_t01.py"], expected=2, tag="accept/T01", commit="abc")
    monkeypatch.setattr(verify, "ROOT", root)
    monkeypatch.setattr(verify, "load_config", lambda: cfg)
    monkeypatch.setattr(verify, "read_lock", lambda _: lock)
    monkeypatch.setattr(verify, "locked_changes", lambda *_: ([], [], []))
    monkeypatch.setattr(verify, "changed_since", lambda *_: [])
    monkeypatch.setattr(verify, "copy_worktree", lambda work: None)

    def export(tag, paths, work):
        folder = work / "acceptance"
        folder.mkdir()
        (folder / "pytest.ini").write_text("[pytest]\n")
        (folder / "test_t01.py").write_text(
            "import pytest\n@pytest.mark.parametrize('x', [1,2])\n"
            f"def test_c1_case(x):\n    assert x != {bad}\n")

    monkeypatch.setattr(verify, "export_from_ref", export)
    monkeypatch.setattr(sys, "argv", ["verify.py", "T01"])
    signatures = []
    for bad in (1, 2):
        with pytest.raises(SystemExit) as exc:
            verify.main()
        assert exc.value.code == 1
        output = capsys.readouterr().out
        record = (root / "verdicts/T01.machine.json").read_text(encoding="utf-8")
        assert "secret_marker" not in output + record and "hidden_marker" not in output + record
        assert json.loads(record)["hidden"]["failures"] == 1
        assert f"test_c1_case[{bad}]" in output and "test_t01.py:4" in output
        assert f"assert {bad} != {bad}" in output
        signatures.append(run_ticket.failure_signature("verify", output))
    assert signatures[0] and signatures[1] and signatures[0] != signatures[1]
    assert run_ticket.failure_signature("verify", "T01: fail  (2/2 個測試)\n  - pytest exit code 1") is None
    a = "FAILED test_t01.py::test_c1_fee[card - a] - assert 2 == 3"
    b = a.replace("card - a", "card - b")
    assert run_ticket.failure_signature("verify", a) != run_ticket.failure_signature("verify", b)


def test_project_regression_summary_keeps_mixed_failure_types(tmp_path):
    import _flow
    folder = tmp_path / "tests"
    folder.mkdir()
    (folder / "test_amount.py").write_text(
        "def test_fee(): assert 3 == 2\ndef test_rate(): raise ValueError('invalid')\n")
    summary = _flow.project_test_error(tmp_path)
    assert "FAILED tests/test_amount.py::test_fee - assert 3 == 2" in summary
    assert "FAILED tests/test_amount.py::test_rate - ValueError" in summary
