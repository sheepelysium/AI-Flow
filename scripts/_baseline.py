"""Classify only a learner's exact placeholder exception, without modifying pytest results."""
from pathlib import Path
import sys
import tomllib

import pytest

MARKER = "TODO" + "(human)"


class Exercises:
    def __init__(self, cfg):
        self.sources = {}
        for rule in cfg["learning"].values():
            source = Path(rule["file"]).resolve()
            test = Path(rule["test"]).resolve()
            if source.is_file() and MARKER in source.read_text(encoding="utf-8"):
                self.sources[test] = source
        self.waiting = set()
        self.unexpected = False

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = (yield).get_result()
        if not report.failed:
            return
        exc = call.excinfo
        if (call.when == "call" and exc and exc.type is NotImplementedError
                and str(exc.value).startswith(MARKER)
                and self.sources.get(item.path.resolve()) == Path(exc.traceback[-1].path).resolve()):
            self.waiting.add(item.nodeid)
        else:
            self.unexpected = True

    def pytest_collectreport(self, report):
        if report.failed:
            self.unexpected = True

    def pytest_sessionfinish(self, session):
        self.total = session.testsfailed


if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))
    plugin = Exercises(tomllib.loads(Path("ai-flow.toml").read_text(encoding="utf-8")))
    code = pytest.main(["tests", "-q", "-p", "no:cacheprovider", "--tb=line"], plugins=[plugin])
    if (code == pytest.ExitCode.TESTS_FAILED and not plugin.unexpected and plugin.waiting
            and plugin.total == len(plugin.waiting)):
        print(f"WAITING_FOR_LEARNER={len(plugin.waiting)}")
        sys.exit(0)
    sys.exit(code)
