"""流程測試共用設定。只作用於 AI-Flow 自己的測試，複製到其他專案時不影響業務測試。"""

import os
from pathlib import Path

import pytest

FLOW_TESTS = {"test_flow", "test_lite_batch", "test_review_limits", "test_risk", "test_roles", "test_runtime"}


@pytest.fixture(autouse=True)
def isolated_flow_environment(request, monkeypatch):
    """清掉外層批次的 AI_FLOW_* 變數，測試結束後由 monkeypatch 還原。"""
    if Path(str(request.node.path)).stem in FLOW_TESTS:
        for name in [n for n in os.environ if n.startswith("AI_FLOW_")]:
            monkeypatch.delenv(name)
