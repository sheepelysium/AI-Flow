"""Offline guardrails for risk-based acceptance."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import acceptance_policy as policy
import acceptance_patch as patch
import flow_history as hist
import _flow


def review(*levels, verdict="fail"):
    return dict(
        ticket="T01",
        summary="ok",
        verdict=verdict,
        fingerprint="fake",
        issues=[
            dict(
                type="test_vs_criterion",
                id=str(i),
                severity=level,
                where="tests",
                detail="rounding changed amount",
                suggestion="check",
                evidence="line 1",
            )
            for i, level in enumerate(levels)
        ],
        examples=[dict(criterion="1", input="x", expected="y", test="test_c1_amount")],
    )


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_risk_and_no_implicit_downgrade(level):
    assert policy.risk("old") == dict(level="medium", source="default", reason="未指定")
    assert policy.risk(f"risk: {level}\n## body\nrisk: low")["level"] == level
    with pytest.raises(ValueError):
        policy.risk("risk: high\nrisk: low")
    with pytest.raises(ValueError):
        policy.risk("risk: invalid")


def test_python_verdict():
    ok = review("warning", "suggestion", "question")
    policy.validate(ok, "T01")
    assert not policy.reasons(ok) and not _flow.rewrite_feedback(ok)
    assert policy.reasons(review("blocker", verdict="pass"))
    for result in [review("core_question"), review("blocker", "core_question")]:
        assert policy.reasons(result)
        assert not _flow.rewrite_feedback(result) and not _flow.criteria_fix_issues(
            result
        )
    ok["examples"][0]["test"] = ""
    assert policy.reasons(ok)
    with pytest.raises(ValueError):
        policy.validate(review("unknown"), "T01")
    with pytest.raises(ValueError):
        policy.validate(review(), "T02")


def test_rounds_survive_interrupt_and_race(tmp_path):
    rev = hist.version("goal\nstatus: open\n## AC\n1", "## AC")
    assert rev == hist.version("goal\nstatus: done\n## AC\n2", "## AC")
    assert hist.reserve(tmp_path, "T01", rev, "patch") == 1
    with pytest.raises(SystemExit):
        hist.reserve(tmp_path, "T01", rev, "patch")
    hist.finish(tmp_path, "T01", rev, 1, "applied")

    def attempt(_):
        try:
            return hist.reserve(tmp_path, "T01", rev, "patch")
        except SystemExit as error:
            assert error.code == 3
            return 0

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(pool.map(attempt, range(3))) == [0, 0, 2]
    hist.finish(tmp_path, "T01", rev, 2, "applied")
    assert attempt(3) == 0
    assert (
        hist.reserve(tmp_path, "T01", hist.version("changed goal", "## AC"), "patch")
        == 1
    )


OLD = "import pytest\n@pytest.mark.parametrize('x', [1,2])\ndef test_c1_fee(x):\n    assert x >= 0.90\n"
NEW = "def test_c1_more():\n    assert fee(3) == 6"


def edit(anchor="", insert=NEW, **kw):
    data = dict(
        ticket="T01",
        path="tests.py",
        base=policy.digest(OLD),
        edits=[dict(id="1", reason="fee", anchor=anchor, insert=insert)],
    )
    data.update(kw)
    return patch.apply(data, "T01", "tests.py", OLD, ["1"])


def test_insertions():
    assert NEW in edit()
    assert "[1,2,3]" in edit("])", ",3")
    for args in [
        dict(path="../tests.py"),
        dict(base="stale"),
        dict(anchor="missing"),
        dict(insert=NEW.replace("more", "fee")),
        dict(insert="pytestmark = pytest.mark.skip"),
        dict(insert="@pytest.mark.xfail\n" + NEW),
        dict(insert="def setup_module(): pass"),
    ]:
        with pytest.raises(ValueError):
            edit(**args)


@pytest.mark.parametrize(
    "change",
    [
        OLD.replace("0.90", "0.50"),
        OLD.replace("[1,2]", "[1]"),
        "@pytest.mark.skip\n" + OLD[14:],
        OLD.replace("assert", "return"),
    ],
)
def test_existing_logic_is_protected(change):
    with pytest.raises(ValueError):
        patch.protect(OLD, change)


def test_history_and_cost_have_no_vote(tmp_path):
    first = review("blocker")
    hist.remember(tmp_path, first, "v", 5, "a")
    second = review("blocker", "blocker")
    hist.remember(tmp_path, second, "v", 11, "b")
    assert second["progress"]["repeated"] == ["0"]
    assert second["progress"]["new"] == ["1"]
    assert len(second["progress"]["warnings"]) == 2
    ok = review("suggestion")
    hist.remember(tmp_path, ok, "v", 11, "c")
    assert ok["progress"]["resolved"] == ["0", "1"]
    assert not policy.reasons(ok)
    assert hist.previous(tmp_path, "T01", "v")["revision"] == "c"


def test_usage_dedup_missing_cache_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FLOW_TICKET", "T01")
    event = json.dumps(
        dict(
            type="result",
            usage=dict(input_tokens=100, cached_input_tokens=80, output_tokens=10),
        )
    )
    text = event + "\n" + event
    assert hist.usage(text) == dict(input=100, cached=80, output=10, total=110)
    child = json.dumps(dict(type="result", parent_tool_use_id="sub", usage=dict(total_tokens=4)))
    assert hist.usage(child)["total"] is None
    assert hist.usage(text + "\n" + child)["total"] == 110
    assert hist.usage("plain text")["total"] is None
    assert (
        hist.usage(
            '{"usage":{"input_tokens":20,"cache_read_input_tokens":80,"output_tokens":10}}'
        )["total"]
        == 110
    )
    for code, call_id in (
        (0, "1"),
        (0, "1"),
        (124, "2"),
        (70, "3"),
        ("interrupted", "4"),
    ):
        hist.log_call(
            tmp_path,
            {},
            "review",
            datetime.now(timezone.utc),
            code,
            text if not code else "",
            call_id,
        )
    with hist.database(tmp_path) as db:
        data = dict(db.execute("SELECT id,data FROM calls"))
        assert json.loads(data["1"])["uncached"] == 20
        assert json.loads(data["2"])["uncached"] is None
    assert (
        hist.totals(tmp_path, "T01", "other") == "CLI 用量覆蓋 0/0，已知 Token 無資料"
    )
    assert hist.totals(tmp_path, "T01") == "CLI 用量覆蓋 1/4，已知 Token 110"


def test_codex_usage_is_not_the_reply():
    events = [
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "summary"},
        },
        {
            "type": "item.completed",
            "item": {"type": "command_execution", "text": "private"},
        },
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 100,
                "cached_input_tokens": 80,
                "output_tokens": 10,
            },
        },
    ]
    text = "\n".join(map(json.dumps, events))
    assert hist.codex_message(text) == "summary"
    assert hist.usage(text)["total"] == 110


def test_cancel_stops_exactly_one_cli(monkeypatch, tmp_path):
    import runtime

    calls = []

    class Process:
        def communicate(self, payload, timeout):
            calls.append((payload, timeout))
            raise KeyboardInterrupt

    proc = Process()
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(runtime, "terminate", calls.append)
    with pytest.raises(KeyboardInterrupt):
        runtime.invoke(["mock"], tmp_path, "request", 45)
    assert calls == [("request", 45), proc]


def test_stale_reply_never_rewrites(tmp_path, monkeypatch):
    import write_acceptance as writer

    monkeypatch.setattr(writer, "ROOT", tmp_path)
    target = tmp_path / "tests.py"
    target.write_text(OLD, encoding="utf8")
    calls = []

    def stale(*args):
        calls.append(args[-1])
        return dict(ticket="T01", path="tests.py", base="wrong", edits=[{}])

    monkeypatch.setattr(writer, "ask_agent", stale)
    with pytest.raises(ValueError, match="Patch"):
        writer.repair("T01", "## Ticket", "tests.py", {}, [1], review("blocker"))
    assert calls == ["prompts/acceptance_patch.schema.json"]
    assert target.read_text(encoding="utf8") == OLD


@pytest.mark.parametrize("wrapper", [dict(response="OK"), dict(response=None), dict(), dict(response={})])
def test_agy_usage_outside_response(wrapper):
    u = dict(input_tokens=100, output_tokens=9, cache_read_tokens=40, total_tokens=109)
    assert hist.usage(json.dumps(wrapper | dict(usage=u))) == dict(input=100, cached=40, output=9, total=109)


def test_usage_inside_response_and_missing_values():
    inner = dict(response=dict(usage=dict(input_tokens=5, output_tokens=1)))
    assert hist.usage(json.dumps(inner)) == dict(input=5, cached=None, output=1, total=6)
    unknown = dict(input=None, cached=None, output=None, total=None)
    for text in ('{"response":"OK"}', '{"response":"OK","usage":null}', '{"usage":{}}', "not json"):
        assert hist.usage(text) == unknown  # 未知不可當成 0


def _spec(*issues):
    base = dict(type="ambiguous", where="w", detail="d", suggestion="", evidence="")
    return dict(ticket="T01", verdict="pass", summary="s", issues=[base | i for i in issues], examples=[])


@pytest.mark.parametrize("lite", [False, True])
@pytest.mark.parametrize("severity", ["question", "warning", "suggestion", "core_question"])
def test_blank_optional_id_is_treated_as_missing(severity, lite):
    for blank in ("", "  "):
        result = _spec(dict(severity=severity, id=blank))
        policy.validate(result, "T01", lite)
        assert "id" not in result["issues"][0]


def test_blocker_ids_stay_strict():
    missing = _spec(dict(severity="blocker"))
    policy.validate(missing, "T01")
    assert len(policy.issue_ids(missing)) == 1
    padded = _spec(dict(severity="blocker", id=" a "))
    policy.validate(padded, "T01")
    assert policy.issue_ids(padded) == ["a"]
    for bad in ([dict(severity="blocker", id=" ")], [dict(severity="question", id=3)],
                [dict(severity="blocker", id="a"), dict(severity="blocker", id=" a ")]):
        with pytest.raises(ValueError):
            policy.validate(_spec(*bad), "T01")


@pytest.mark.parametrize("cached", [40, 120])
def test_agy_cache_not_subtracted_twice(tmp_path, cached):
    payload = json.dumps(dict(response="done", usage=dict(input_tokens=100, cache_read_tokens=cached,
                                                         output_tokens=9, thinking_tokens=7, total_tokens=109)))
    hist.log_call(tmp_path, dict(family="google"), "spec_check", datetime.now(timezone.utc), 0, payload)
    with hist.database(tmp_path) as db:
        row = json.loads(db.execute("SELECT data FROM calls").fetchone()[0])
        assert (row["input"], row["cached"], row["uncached"], row["total"]) == (100, cached, 100, 109)
