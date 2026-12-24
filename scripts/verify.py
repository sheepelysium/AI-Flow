"""機械式驗收：不靠任何 AI 判斷，任何 agent 實作完都跑這支。

用法：python scripts/verify.py T03 [--no-write]
  --no-write  不寫 verdicts/<ticket>.machine.json（run_ticket.py 做跨票回歸時用，避免改到別張票的 verdict）
結果：寫入 verdicts/<ticket>.machine.json；通過 exit 0，不通過 exit 1。
執行範圍以該 ticket 的鎖定 tag 所記的測試路徑或 node ID 為準。另執行已設定的隱藏測試。

防繞過的做法：
  - 把工作目錄複製到暫存目錄，再用鎖定 tag 的版本「蓋掉」驗收測試，
    所以不管測試被怎麼改過，實際跑的都是鎖定版
  - pytest 設定檔放在鎖定路徑內，並用 --confcutdir 擋掉外層的 conftest.py
  - 執行數量必須等於鎖定時的數量，且不得有 skipped / xfail
  - 這張 ticket 的測試、pytest 設定或 conftest 在鎖定後被改或被刪，或鎖定路徑裡有任何還沒 commit 的變動，
    直接判定不通過（鎖定之後 commit 的其他 ticket 測試不算，只記錄）
"""

import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from _flow import (ROOT, copy_worktree, export_from_ref, git, load_config,
                   failure_summary, junit_failures, parse_junit, read_lock, run_pytest)


def is_cache(path):
    """Python 與 pytest 自動產生的快取。驗收在只含 git 檔案的暫存目錄執行，快取不會影響結果。"""
    return "__pycache__/" in path or path.endswith(".pyc") or ".pytest_cache/" in path


def changed_since(tag, paths):
    """回傳 paths 之中相對於 tag 有變動的檔案（含未追蹤的新檔）。"""
    tracked = git("diff", "--name-only", tag, "--", *paths, cwd=ROOT).splitlines()
    untracked = git("ls-files", "-o", "--", *paths, cwd=ROOT).splitlines()
    untracked = [f for f in untracked if not is_cache(f)]
    return sorted(set(tracked + untracked))


def locked_changes(tag, paths, own_tests):
    """檢查鎖定路徑，回傳 (違規的檔案, 鎖定後才 commit 的新檔, 鎖定後有 commit 變動的其他 ticket 測試檔)。

    違規：
      - 任何還沒 commit 的變動（修改、刪除、新檔）：那是這次實作過程中動的
      - 鎖定之後 commit 的修改或刪除，對象是這張 ticket 的測試，或不是測試檔（pytest 設定、conftest、共用工具）
    不算違規、只記錄：
      - 鎖定後才 commit 的新檔（後續 ticket 的測試）
      - 鎖定後 commit 修改的「其他 ticket 的測試檔」（例如別張 ticket 在鎖定前修正規格）
    驗收時用的是 tag 裡的版本，後兩種本來就不會影響這張 ticket 的結果。
    """
    def listing(*args):
        return git(*args, "--", *paths, cwd=ROOT).splitlines()

    def is_other_ticket_test(path):
        name = path.rsplit("/", 1)[-1]
        if not (name.startswith("test_") or name.endswith("_test.py")):
            return False
        own = [t.split("::")[0].rstrip("/") for t in own_tests]
        return not any(path == o or path.startswith(o + "/") for o in own)

    committed = listing("diff", "--name-only", "--diff-filter=MDRT", tag, "HEAD")
    uncommitted = listing("diff", "--name-only", "HEAD")
    untracked = [f for f in listing("ls-files", "-o") if not is_cache(f)]
    committed_new = listing("diff", "--name-only", "--diff-filter=A", tag, "HEAD")
    other = [f for f in committed if is_other_ticket_test(f)]
    violations = (set(committed) - set(other)) | set(uncommitted) | set(untracked)
    return sorted(violations), sorted(committed_new), sorted(other)


def main():
    args = sys.argv[1:]
    no_write = "--no-write" in args
    args = [a for a in args if a != "--no-write"]
    if len(args) != 1 or args[0].startswith("-"):
        raise SystemExit(__doc__)
    ticket = args[0]
    cfg = load_config()
    verify_cfg = cfg["verify"]
    lock = read_lock(ticket)

    modified, added_since_lock, other_changed = locked_changes(
        lock["tag"], verify_cfg["locked_paths"], lock["tests"])
    watch_changed = changed_since(lock["tag"], verify_cfg["watch_paths"])

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        copy_worktree(work)
        export_from_ref(lock["tag"], verify_cfg["locked_paths"], work)

        junit = Path(tmp) / "junit.xml"
        exit_code, command, output = run_pytest(work, lock["tests"], cfg, junit)
        counts = parse_junit(junit)
        failures = junit_failures(junit) if exit_code == 1 else []

        hidden = None
        hidden_dir = verify_cfg.get("hidden_tests_dir")
        if hidden_dir:
            # 隱藏測試放在專案外，只在驗收時複製進鎖定路徑底下執行
            dest = work / verify_cfg["locked_paths"][0] / "_hidden"
            shutil.copytree(hidden_dir, dest)
            hidden_junit = Path(tmp) / "hidden.xml"
            hidden_code, _, _ = run_pytest(work, [str(dest.relative_to(work))], cfg, hidden_junit)
            hidden = {"exit_code": hidden_code, **parse_junit(hidden_junit)}

    reasons = []
    if modified:
        reasons.append("鎖定的驗收測試被修改、刪除，或出現未 commit 的新檔")
    if exit_code != 0:
        reasons.append(f"pytest exit code {exit_code}")
    if counts["tests"] != lock["expected"]:
        reasons.append(f"執行了 {counts['tests']} 個測試，鎖定時是 {lock['expected']} 個")
    if counts["skipped"]:
        reasons.append(f"有 {counts['skipped']} 個測試被略過（skip / xfail）")
    if hidden is not None and (hidden["exit_code"] != 0 or hidden["skipped"] or hidden["tests"] == 0):
        reasons.append("隱藏測試未全數通過")

    result = {
        "ticket": ticket,
        "verdict": "fail" if reasons else "pass",
        "reasons": reasons,
        "lock_tag": lock["tag"],
        "lock_commit": lock["commit"],
        "spec_check": lock.get("spec_check", "none"),  # pass / skipped / none（舊版鎖定）
        "expected_tests": lock["expected"],
        "executed": counts,
        "failures": failures,
        "acceptance_modified": modified,
        "acceptance_added_since_lock": added_since_lock,
        "acceptance_other_tickets_changed": other_changed,
        "watch_changed": watch_changed,
        "hidden": hidden,
        "command": command,
        "exit_code": exit_code,
        "output_tail": output[-2000:],
        "implementer": cfg["roles"]["implementer"],
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if not no_write:
        out_dir = ROOT / "verdicts"
        out_dir.mkdir(exist_ok=True)
        out_file = out_dir / f"{ticket}.machine.json"
        out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{ticket}: {result['verdict']}  ({counts['tests']}/{lock['expected']} 個測試)")
    for reason in reasons:
        print(f"  - {reason}")
    if failures:
        print(failure_summary(failures))
    if exit_code not in (0, 1):
        # 不是測試失敗，而是 pytest 沒跑起來（缺套件、語法錯誤、逾時）：把原因印出來，不要只留一個 exit code
        print("  pytest 沒有正常執行，輸出結尾：\n" + "\n".join("    " + line for line in output[-1500:].splitlines()))
    if watch_changed:
        print(f"  ! 鎖定後流程腳本有變動，請人工確認：{', '.join(watch_changed)}")
    if exit_code == 124 or (hidden and hidden["exit_code"] == 124):
        sys.exit(124)
    sys.exit(1 if reasons else 0)


if __name__ == "__main__":
    main()
