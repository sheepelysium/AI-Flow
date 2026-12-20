"""鎖後 Review 分級、重啟、競爭與舊用量相容。"""

import sys
from datetime import datetime, timezone
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import flow_history as h
from review import classify_review, focus


def result(summary):
    return dict(
        ticket="T01",
        verdict="pass",
        summary=summary,
        criteria=[
            dict(
                criterion="1. 實際行為",
                command="pytest",
                exit_code=0,
                status="pass",
                output_summary="1 passed",
            )
        ],
    )


@pytest.mark.parametrize(
    ("summary", "code"),
    [
        ("提醒：另可增加排列", 0),
        ("建議：簡化文字", 0),
        ("實作缺陷：左上角落在極窄框內卻漏判", 1),
        ("規格問題：必要副作用無驗證", 3),
    ],
)
def test_review_classification(summary, code):
    assert classify_review(result(summary), "T01", ["1"]) == code


def test_warning_cannot_override_failed_checks():
    data = result("提醒：額外排列")
    assert classify_review(data, "T01", ["1", "2"]) == 70
    for key, value in [("status", "not_verified"), ("exit_code", 1), ("command", "")]:
        data = result("提醒：可精簡")
        data["criteria"][0][key] = value
        assert classify_review(data, "T01", ["1"]) != 0


def test_persistent_review_limit(tmp_path):
    def call():
        return h.review_slot(tmp_path, "T01", "lock", "v", reserve=True)

    for n in (1, 2, 3):
        number, previous = call()
        assert number == n
        if n > 1:
            assert "重大證據" in focus(previous) and "漏判" in focus(previous)
        with pytest.raises(SystemExit):
            call()
        h.finish_review(tmp_path, "T01", "lock", n, {"summary": "漏判"})
    with pytest.raises(SystemExit) as exc:
        h.review_slot(tmp_path, "T01", "lock", "edited", reserve=True)
    assert exc.value.code == 3
    assert h.review_slot(tmp_path, "T02", "other", "v")[0] == 1


def test_previous_version_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FLOW_TICKET", "T01")
    monkeypatch.setenv("AI_FLOW_VERSION", "v")
    for stage in ("spec_check", "verdict", "verdict"):
        h.log_call(tmp_path, {}, stage, datetime.now(timezone.utc), 0, "")
    assert h.review_slot(tmp_path, "T01", "lock", "v", reserve=True)[0] == 3
    h.finish_review(tmp_path, "T01", "lock", 3, {"code": 1})
    with pytest.raises(SystemExit):
        h.review_slot(tmp_path, "T01", "lock", "v")


def test_concurrent_reservation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    def reserve(_):
        try:
            return h.review_slot(tmp_path, "T01", "revision", "v", reserve=True)[0]
        except SystemExit as exc:
            assert exc.code == 3
            return 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(reserve, range(4))) == [0, 0, 0, 1]
