"""鎖定已在對話中授權的 ticket 驗收測試。

用法：python scripts/lock_acceptance.py T03 [測試路徑 ...]
  測試路徑預設為整個 acceptance/；也可以指定，例如 acceptance/test_t03.py

做的事：
  0. 確認 spec_check.py 已通過，而且之後 ticket 和測試都沒再改過
  1. 確認鎖定路徑已經 commit、沒有未提交的變動
  2. 在暫存目錄收集測試，算出應有的測試數量
  3. 實際執行一次：這張票（acceptance/test_<ticket>.py）的每條驗收標準都要有 test_c<編號>_，
     而且這些測試現在全部失敗。已經會通過的測試證明不了任何事，拒絕鎖定。
     這一關和 write_acceptance.py 用同一個檢查，測試檔不管是怎麼來的都要過。
  4. 建立 annotated tag accept/<ticket>，把測試路徑與數量寫在 tag 訊息裡
"""

import json
import re
import sys
import tempfile
from pathlib import Path

from _flow import (ROOT, copy_worktree, criterion_numbers, export_from_ref, git, load_config,
                   precheck_cases, run_pytest, spec_fingerprint, tag_name, ticket_path)


def count_collected(output):
    """pytest --collect-only -q 依安靜程度有兩種輸出：每個測試一行 node id，或「檔案: 數量」。"""
    node_ids = [line for line in output.splitlines() if "::" in line]
    if node_ids:
        return len(node_ids)
    per_file = re.findall(r"^\S+\.py: (\d+)$", output, flags=re.MULTILINE)
    return sum(int(n) for n in per_file)


def spec_check_status(ticket, tests, cfg):
    """回傳 (是否可鎖定, 說明)。規格檢查要通過，而且檢查之後 ticket 和測試沒再改過。"""
    spec_file = ROOT / "verdicts" / f"{ticket}.spec.json"
    if not spec_file.is_file():
        return False, f"還沒做規格檢查，請先執行 spec_check.py {ticket}"
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    from acceptance_policy import validate, reasons
    try:
        validate(spec, ticket)
    except (ValueError, TypeError):
        return False, "規格紀錄不完整，請重新審查"
    if spec["verdict"] != "pass" or reasons(spec):
        return False, f"規格檢查未通過，請看 verdicts/{ticket}.spec.md"
    if spec["tests"] != tests:
        return False, f"規格檢查的測試路徑是 {spec['tests']}，跟這次要鎖定的 {tests} 不同"
    if spec["fingerprint"] != spec_fingerprint(ticket, tests, cfg):
        return False, f"規格檢查之後 ticket 或測試被改過，請重新執行 spec_check.py {ticket}"
    questions = sum(1 for i in spec["issues"] if i["severity"] == "question")
    return True, f"規格檢查通過（{len(spec['examples'])} 筆例子、{questions} 個待回答的問題）"


def main():
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    if any(arg.startswith("-") for arg in args):
        raise SystemExit("不支援旗標，必須先通過規格檢查")
    ticket = args[0]
    cfg = load_config()
    locked_paths = cfg["verify"]["locked_paths"]
    tests = args[1:] or [locked_paths[0]]
    if git("tag", "-l", tag_name(ticket), cwd=ROOT):
        raise SystemExit(f"拒絕鎖定：{tag_name(ticket)} 已存在，驗收 tag 不得重建或移動")

    ok, message = spec_check_status(ticket, tests, cfg)
    if not ok:
        raise SystemExit(f"拒絕鎖定：{message}")
    print(f"{message}。例子表：verdicts/{ticket}.spec.md")

    if not (ROOT / cfg["verify"]["pytest_config"]).is_file():
        raise SystemExit(f"缺少 {cfg['verify']['pytest_config']}：pytest 設定檔必須放在鎖定路徑裡")
    dirty = git("status", "--porcelain", "--", *locked_paths, cwd=ROOT)
    if dirty:
        raise SystemExit(f"鎖定路徑有未提交的變動，請先 commit：\n{dirty}")

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        copy_worktree(work)  # 測試會 import 專案程式碼，所以整份複製
        export_from_ref("HEAD", locked_paths, work)
        # 只收集、不執行，再從輸出算出測試數量
        code, _, output = run_pytest(work, ["--collect-only", "-q", *tests], cfg, work / "collect.xml")
        if code == 124:
            sys.exit(124)
        expected = count_collected(output)
        if code != 0 or expected == 0:
            hint = ""
            if "ModuleNotFoundError" in output or "ImportError" in output:
                hint = ("\n提示：測試 import 的模組還不存在。鎖定前請先建立可以 import 的空殼"
                        "（函式內容寫 raise NotImplementedError），commit 之後再鎖定。")
            raise SystemExit(f"收集測試失敗（exit {code}）：\n{output}{hint}")

        criteria = criterion_numbers(ticket_path(ticket, cfg).read_text(encoding="utf-8"),
                                     cfg["spec"]["criteria_heading"])
        if not criteria or len(set(criteria)) != len(criteria):
            raise SystemExit(f"拒絕鎖定：{ticket} 的「{cfg['spec']['criteria_heading']}」必須有不重複的頂層編號")
        junit = work / "precheck.xml"
        code, _, output = run_pytest(work, tests, cfg, junit)
        if code == 124:
            sys.exit(124)
        errors, checked = precheck_cases(junit, criteria, module=f"test_{ticket.lower()}")
        if code not in (0, 1):
            errors.insert(0, f"測試無法正常執行（exit {code}）：\n{output[-2000:]}")
        if errors:
            raise SystemExit("拒絕鎖定：實作前的機械檢查沒過\n" + "\n".join(errors))
        print(f"實作前機械檢查通過：{checked} 個測試全部失敗，{len(criteria)} 條標準都有對應測試")

    lock = {"ticket": ticket, "tests": tests, "expected": expected, "spec_check": "pass"}
    tag = tag_name(ticket)
    git("tag", "-a", tag, "-m", json.dumps(lock, ensure_ascii=False), cwd=ROOT)
    print(f"已鎖定 {tag}：{expected} 個測試，路徑 {tests}")
    print(f"commit {git('rev-list', '-n', '1', tag, cwd=ROOT)}")


if __name__ == "__main__":
    main()
