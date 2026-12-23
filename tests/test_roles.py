"""角色解析、衝突、一次性確認與環境隔離。不呼叫模型。"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import pytest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
import _flow
import autopilot
import roles

TEMPLATE = (BASE / "tests/fixtures/ai-flow.template.toml").read_text(encoding="utf-8")


def config(solo="", **changes):
    cfg = tomllib.loads(TEMPLATE)
    cfg["roles"].update(changes)
    for role in [r for r, name in cfg["roles"].items() if name is None]:
        del cfg["roles"][role]
    cfg["_roles"], cfg["_solo"] = dict(cfg["roles"]), solo
    cfg["roles"], cfg["_notes"] = roles.resolve(cfg, solo)
    return cfg


@pytest.fixture
def repo(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "ai-flow.toml").write_text(TEMPLATE, encoding="utf-8")
    monkeypatch.setattr(_flow, "ROOT", tmp_path)
    return tmp_path


@pytest.mark.parametrize("implementer,tester", [
    ("claude", "gemini"), ("codex", "gemini"), ("claude", "codex"), ("codex", "claude")])
def test_two_and_three_model_roles(implementer, tester):
    cfg = config(implementer=implementer, tester=tester)
    assert roles.problems(cfg, lite=True) == [] and cfg["roles"]["tester"] == tester and not cfg["_notes"]


def test_old_config_without_tester():
    cfg = config(tester=None)
    assert "tester" not in cfg["roles"] and roles.problems(cfg) == []


def test_tester_conflict_falls_back_with_reason():
    cfg = config(implementer="codex", tester="codex_review")
    assert cfg["roles"]["tester"] == "gemini" and "codex_review" in cfg["_notes"][0]
    assert roles.problems(cfg) == []


def test_verifier_conflict_is_never_replaced():
    cfg = config(implementer="codex", verifier="codex_review", tester="codex_review")
    assert any("verifier" in p for p in roles.problems(cfg))


def test_checker_conflict_only_blocks_lite():
    cfg = config(checker="claude_review")
    assert roles.problems(cfg) == [] and "checker" in roles.problems(cfg, lite=True)[0]


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_solo_uses_one_family_for_every_role(name):
    cfg = config(solo=name)
    assert cfg["roles"] == dict(implementer=name, tester=f"{name}_review", verifier=f"{name}_review",
                                checker=f"{name}_review")
    assert roles.problems(cfg, name, lite=True) == []
    assert roles.problems(config(), "gemini")


def test_confirmation_is_required_and_bound_to_models(repo, capsys):
    cfg = _flow.load_config()
    with pytest.raises(SystemExit) as stopped:
        roles.require(cfg, repo)
    assert stopped.value.code == 74 and "init_flow.py" in capsys.readouterr().err
    roles.confirm(cfg, repo, ["claude"])
    roles.require(_flow.load_config(), repo)
    path = repo / "ai-flow.toml"
    path.write_text(TEMPLATE.replace("timeout_seconds = 900", "timeout_seconds = 800"), encoding="utf-8")
    roles.require(_flow.load_config(), repo)  # 無關設定不必重新確認
    path.write_text(TEMPLATE.replace('cmd        = ["claude", "-p"]', 'cmd        = ["claude", "-p", "--model", "x"]'),
                    encoding="utf-8")
    with pytest.raises(SystemExit):
        roles.require(_flow.load_config(), repo)


def test_confirmation_does_not_travel_with_a_copied_repo(repo, tmp_path_factory):
    roles.confirm(_flow.load_config(), repo, ["claude"])
    other = tmp_path_factory.mktemp("copy") / "project"
    shutil.copytree(repo, other)
    cfg = tomllib.loads(TEMPLATE)
    with pytest.raises(SystemExit):
        roles.require(roles.apply(cfg, other), other)


def test_worker_switch_needs_authorization_not_environment(repo, monkeypatch):
    roles.confirm(_flow.load_config(), repo, ["claude"])
    monkeypatch.setenv("AI_FLOW_TICKET_WORKER", "codex")
    with pytest.raises(SystemExit) as stopped:
        roles.require(_flow.load_config(), repo)
    assert stopped.value.code == 74
    monkeypatch.delenv("AI_FLOW_TICKET_WORKER")
    roles.confirm(_flow.load_config(), repo, ["claude", "codex"])
    for worker in ("claude", "codex"):
        with _flow.ticket_worker(dict(_flow.load_config(), _worker_override=worker)) as current:
            assert current["roles"]["implementer"] == worker
            assert _flow.load_config()["roles"] == current["roles"]


def test_worker_switch_recalculates_from_original_roles(repo, capsys):
    path = repo / "ai-flow.toml"
    path.write_text(TEMPLATE.replace('tester      = "gemini"', 'tester      = "codex_review"'), encoding="utf-8")
    roles.confirm(_flow.load_config(), repo, ["claude", "codex"])
    cfg = _flow.load_config()
    for worker, tester in (("codex", "gemini"), ("claude", "codex_review")):
        with _flow.ticket_worker(dict(cfg, _worker_override=worker)) as current:
            assert current["roles"]["tester"] == tester
    assert "改由 verifier" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_solo_switch_and_back(repo, name):
    roles.confirm(_flow.load_config(), repo, ["claude", "codex"])
    roles.confirm(_flow.load_config(), repo, [name], name)
    cfg = dict(_flow.load_config(), _worker_override=None)
    with _flow.ticket_worker(cfg) as current:
        assert current["_solo"] == current["roles"]["implementer"] == name
    other = {"claude": "codex", "codex": "claude"}[name]
    with pytest.raises(SystemExit), _flow.ticket_worker(dict(cfg, _worker_override=other)):
        pass
    subprocess.run(["git", "config", "--local", "--unset", "aiFlow.solo"], cwd=repo, check=True)
    with pytest.raises(SystemExit):  # 不經確認就關閉也會擋下
        roles.require(_flow.load_config(), repo)
    assert roles.allowed_workers(repo) == ["claude", "codex"]


def test_init_command_without_terminal(repo):
    shutil.copytree(BASE / "scripts", repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))

    def run(*args):
        return subprocess.run([sys.executable, "scripts/init_flow.py", *args], cwd=repo, capture_output=True,
                              stdin=subprocess.DEVNULL, encoding="utf-8", timeout=30,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    shown = run()
    assert shown.returncode == 74 and "CLI 預設模型" in shown.stdout and not roles.setting(repo, "confirmed")
    assert run("--workers", "gemini", "--yes").returncode == 74  # 會變成自己驗收自己
    assert run("--workers", "claude,codex", "--yes").returncode == 0
    assert roles.setting(repo, "workers") == "claude,codex"
    assert run("--solo", "codex", "--yes").returncode == 0 and roles.setting(repo, "solo") == "codex"
    assert run("--solo", "off", "--yes").returncode == 0
    assert not roles.setting(repo, "solo") and roles.setting(repo, "workers") == "claude,codex"


def test_probe_each_agent_once(monkeypatch):
    seen = []

    def fake(cmd, **kwargs):
        seen.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 0, autopilot.PROBE_TOKEN, "")
    monkeypatch.setattr(autopilot.subprocess, "run", fake)
    assert autopilot.agent_failures(config()) == [] and seen == ["implementer", "tester"]
    seen.clear()
    autopilot.agent_failures(config(tester="codex"))
    assert seen == ["implementer", "tester", "verifier"]


def test_default_commands_start_new_conversations():
    """-c 在 codex 是設定參數，所以逐一列出各家會延續對話的寫法。"""
    resume = {"claude": {"-c", "--continue", "-r", "--resume", "--session-id"}, "codex": {"resume", "fork"},
              "agy": {"-c", "--continue", "-r", "--resume", "--conversation"}}
    for agent in tomllib.loads((BASE / "ai-flow.toml").read_text(encoding="utf-8"))["agents"].values():
        assert not resume.get(agent["cmd"][0], set()) & {*agent["cmd"], *agent.get("implement_args", [])}


def test_outer_environment_is_isolated_and_restored():
    """在帶有外層變數的子程序跑流程測試，結果要和沒有變數時相同。"""
    if os.environ.get("NESTED_FLOW_TEST"):
        return
    env = {**os.environ, "NESTED_FLOW_TEST": "1", "AI_FLOW_TICKET_WORKER": "codex", "AI_FLOW_JOBS": "9",
           "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run([sys.executable, "-m", "pytest", "tests/test_runtime.py", "-q", "-p", "no:cacheprovider"],
                            cwd=BASE, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    assert result.returncode == 0, result.stdout[-1500:]
