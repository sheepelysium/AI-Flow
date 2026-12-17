"""Opt-in rules for adopting an existing project and reserving learner work."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


def local(root, name):
    path = (root / name).resolve()
    if not name or Path(name).is_absolute() or not path.is_relative_to(root.resolve()):
        raise SystemExit(f"需提供專案內相對路徑：{name}")
    return path


def evidence(root, cfg):
    from _flow import git

    base = cfg.get("handoff", {})
    rev = base.get("revision")
    files = base.get("evidence", [])
    if not rev and not files:
        return
    if not re.fullmatch("[0-9a-f]{40,64}", rev or "") or not files:
        raise SystemExit("接管基準須指定完整 commit 與證據檔")
    if subprocess.run(["git", "merge-base", "--is-ancestor", rev, "HEAD"], cwd=root).returncode:
        raise SystemExit(f"接管基準不在目前歷史：{rev}")
    for name in files:
        if not local(root, name).is_file() or git("diff", "--name-only", rev, "--", name, cwd=root):
            raise SystemExit(f"基準證據有異動或遺失：{name}")
        git("ls-files", "--error-unmatch", "--", name, cwd=root)


def learning_state(root, cfg, name, *, verify=False):
    rule = cfg.get("learning", {}).get(name)
    if not rule:
        raise SystemExit(f"未設定練習：{name}")
    source, test = (local(root, rule[k]) for k in ("file", "test"))
    if not source.is_file() or not test.is_file():
        return "未建立" if not source.exists() and not test.exists() else "缺少作業或測試"
    if ("TODO" + "(human)") in source.read_text(encoding="utf-8"):
        return "待本人實作"
    if not verify:
        return "待驗證"
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "results.xml"
        result = subprocess.run(
            [sys.executable, "-m", "pytest", str(test), "-q", "-p", "no:cacheprovider",
             f"--junitxml={report}"], cwd=root, capture_output=True, timeout=600)
        if result.returncode or not report.exists():
            return "測試未通過"
        cases = ET.parse(report).findall(".//testcase")
        if not any(c.find("skipped") is None for c in cases):
            return "無實際通過測試"
    return "通過"


def protected(cfg):
    names = set(cfg.get("handoff", {}).get("evidence", []))
    names.update(cfg.get("handoff", {}).get("protected", []))
    for rule in cfg.get("learning", {}).values():
        names.update((rule["file"], rule["test"]))
    return names


def guard(root, cfg, changes):
    if not any(k in cfg for k in ("handoff", "learning", "jobs")):
        return
    names = protected(cfg) | {"ai-flow.toml", "AGENTS.md", "CLAUDE.md"}
    forbidden = {p.casefold() for p in names}
    for p in changes:
        if p.casefold() in forbidden or p.startswith(("prompts/", "scripts/")):
            raise SystemExit(f"保留現場，禁止代寫練習或變更受保護檔案：{p}")
    evidence(root, cfg)


def instructions(cfg):
    if not protected(cfg) and not cfg.get("jobs"):
        return ""
    names = "、".join(sorted(protected(cfg)))
    return (f"\n保留給本人或已鎖定，禁止新增、修改或刪除：{names}。"
            "不可代寫練習、啟動長任務或訓練。使用 python scripts/handoff.py --check 驗證一般回歸。")


def job_signature(root, rule):
    h = hashlib.sha256(json.dumps(rule, sort_keys=True).encode())
    for rel in [rule["script"], *rule.get("inputs", [])]:
        h.update(local(root, rel).read_bytes())
    return h.hexdigest()


def gates(root, cfg, tickets, completed, *, verify=True):
    """Check requirements before model calls. The scheduler propagates dependency waits."""
    from _flow import ticket_path

    if not any(k in cfg for k in ("handoff", "learning", "jobs")):
        return {}
    evidence(root, cfg)
    waits = {}
    cache = {}
    for ticket in tickets:
        if completed(ticket):
            continue
        header = ticket_path(ticket, cfg).read_text(encoding="utf-8").split("\n## ", 1)[0]
        for kind, key in (("練習", "learning"), ("任務", "jobs")):
            lines = [s.strip() for s in header.splitlines() if s.strip().startswith("需要" + kind)]
            if not lines:
                continue
            match = re.fullmatch("需要" + kind + r"[：:]\s*([\w-]+(?:\s*[,，]\s*[\w-]+)*)", lines[0])
            if not match or len(lines) != 1:
                raise SystemExit(f"{ticket} 需要{kind} 欄位格式錯誤")
            for name in re.split(r"\s*[,，]\s*", match[1]):
                if name not in cfg.get(key, {}):
                    raise SystemExit(f"{ticket} 未設定的{kind}：{name}")
                if (key, name) not in cache:
                    if key == "learning":
                        state = learning_state(root, cfg, name, verify=verify)
                    else:
                        from jobs import outcome
                        state = outcome(root, name, cfg[key][name])
                    cache[key, name] = state
                state = cache[key, name]
                if state != "通過":
                    waits.setdefault(ticket, []).append(f"{kind} {name} {state}")
    return {t: "、".join(notes) for t, notes in waits.items()}
