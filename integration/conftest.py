"""整合測試不受外層批次的 AI_FLOW_* 變數影響。"""

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_flow_environment(monkeypatch):
    for name in [n for n in os.environ if n.startswith("AI_FLOW_")]:
        monkeypatch.delenv(name)
