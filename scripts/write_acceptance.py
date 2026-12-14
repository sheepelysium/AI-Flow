"""步驟 2＋3：請 verifier 依 ticket 寫驗收測試與空殼，檢查後 commit，接著跑規格檢查。

用法：python scripts/write_acceptance.py T03 [--force]
  --force  測試檔已存在時覆蓋（預設拒絕，避免蓋掉已寫好的測試）

做的事：
  1. 請 verifier 讀 ticket，回傳測試檔原始碼與需要的空殼（prompts/write_acceptance.md）。
  2. 在暫存目錄檢查：測試能收集、沒有 skip/xfail、空殼只有 raise NotImplementedError、
     每條標準有實際執行的 test_c<編號>_ 測試，且全部在實作前失敗。
     通過的測試會列名交給 verifier 重寫，總共最多 2 次。
  3. 寫進專案，只 commit 測試檔、空殼與 ticket：「test: T03 驗收測試與空殼」。
  4. 執行 spec_check.py，產出 verdicts/<ticket>.spec.md 的例子表。

結果：exit 0 → 等使用者看例子表後執行 lock_acceptance.py。
      exit 1 → 產生測試失敗。
      exit 3 → 規格問題，交給使用者決定，不要自己改 ticket 或測試。
"""

import ast
import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from _flow import (ROOT, ask_agent, copy_worktree, criterion_numbers, git, load_config, parse_junit,
                   precheck_cases, run_pytest, tag_name, ticket_path)

MAX_ATTEMPTS = 2
FORBIDDEN_IN_TESTS = ("pytest.skip", "mark.skip", "skipif", "xfail", "importorskip", "conftest")


def is_stub_body(body):
    """函式內容只能是（docstring +）raise NotImplementedError。"""
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.Raise) or body[0].exc is None:
        return False
    exc = body[0].exc
    if isinstance(exc, ast.Call):
        exc = exc.func
    return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"


def check_shell(path, code):
    if not path.startswith("src/") or ".." in Path(path).parts or not path.endswith(".py"):
        return f"空殼路徑 {path} 必須在 src/ 底下且是 .py 檔"
    if (ROOT / path).exists():
        return f"空殼 {path} 已經存在，不能覆蓋"
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f"空殼 {path} 語法錯誤：{e}"

    def allowed(node, in_class=False):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Pass)):
            return True
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return True  # docstring
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return is_stub_body(node.body)
        if in_class and isinstance(node, ast.AnnAssign) and \
                (node.value is None or isinstance(node.value, ast.Constant)):
            return True  # dataclass 欄位宣告，例如 `id: str`
        if isinstance(node, ast.ClassDef) and not in_class:
            return all(allowed(n, in_class=True) for n in node.body)
        return False

    bad = [n.lineno for n in tree.body if not allowed(n)]
    if bad:
        return f"空殼 {path} 第 {bad} 行不是純空殼（函式內容只能 raise NotImplementedError）"
    return None


def check_tests(code):
    try:
        ast.parse(code)
    except SyntaxError as e:
        return f"測試檔語法錯誤：{e}"
    found = [word for word in FORBIDDEN_IN_TESTS if word in code]
    if found:
        return f"測試檔不得使用 {found}"
    return None


def try_generated(result, test_path, cfg, criteria):
    """在實作前執行測試，回傳 (錯誤訊息或 None, 實際執行的測試數)。"""
    error = check_tests(result.get("test_code", ""))
    for shell in result.get("shells", []):
        error = error or check_shell(shell["path"], shell["code"])
    if error:
        return error, 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        copy_worktree(work)
        files = {test_path: result["test_code"], **{s["path"]: s["code"] for s in result["shells"]}}
        for rel, code in files.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(code.rstrip() + "\n", encoding="utf-8", newline="\n")
        junit = work / "junit.xml"
        code, _, output = run_pytest(work, [test_path], cfg, junit)
        counts = parse_junit(junit)
        errors, _ = precheck_cases(junit, criteria)
    if counts["errors"] or code not in (0, 1):
        errors.insert(0, f"測試無法正常收集或執行（exit {code}）：\n{output[-2000:]}")
    return "\n".join(errors) or None, counts["tests"]


def main():
    sys.stdout.reconfigure(line_buffering=True)
    args = [a for a in sys.argv[1:] if a != "--force"]
    force = "--force" in sys.argv[1:]
    if len(args) != 1:
        raise SystemExit(__doc__)
    ticket = args[0]
    cfg = load_config()
    ticket_file = ticket_path(ticket, cfg)
    if not ticket_file.is_file():
        raise SystemExit(f"找不到 {ticket_file}")
    ticket_text = ticket_file.read_text(encoding="utf-8")
    heading = cfg["spec"]["criteria_heading"]
    criteria = criterion_numbers(ticket_text, heading)
    if not criteria or len(set(criteria)) != len(criteria):
        raise SystemExit(f"{ticket_file.name} 的「{heading}」必須有不重複的頂層編號")

    locked = cfg["verify"]["locked_paths"][0]
    test_path = f"{locked}/test_{ticket.lower()}.py"
    if (ROOT / test_path).exists() and not force:
        raise SystemExit(f"{test_path} 已存在；要重寫請加 --force")
    if git("tag", "-l", tag_name(ticket), cwd=ROOT):
        raise SystemExit(f"{ticket} 已鎖定，禁止重寫驗收測試")

    src_files = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "src").rglob("*.py")) \
        if (ROOT / "src").is_dir() else []
    prompt = (ROOT / "prompts" / "write_acceptance.md").read_text(encoding="utf-8")
    for key, value in {"<ticket>": ticket, "<test_path>": f"`{test_path}`",
                       "<pythonpath>": "、".join(f"`{p}`" for p in cfg["verify"]["pythonpath"])}.items():
        prompt = prompt.replace(key, value)
    prompt += (f"\n\n## 既有的 src/ 檔案\n\n" + ("\n".join(f"- `{f}`" for f in src_files) or "（沒有）")
               + f"\n\n## Ticket：`{ticket_file.relative_to(ROOT).as_posix()}`\n\n{ticket_text}")

    # 規格檢查的「盲寫」只看背景與目標，跟寫測試互不相干，先在背景同時跑
    from spec_check import run_blind
    goal = ticket_text.partition(heading)[0]

    feedback = ""
    with ThreadPoolExecutor(max_workers=1) as pool:
        blind_future = pool.submit(run_blind, goal)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            print(f"[{attempt}/{MAX_ATTEMPTS}] 請 verifier（{cfg['roles']['verifier']}）撰寫 {ticket} 驗收測試…")
            result = ask_agent("verifier", prompt + feedback, "prompts/write_acceptance.schema.json")
            if (result.get("ticket") != ticket or not isinstance(result.get("shells"), list)
                    or not isinstance(result.get("test_code"), str)):
                error = "回傳格式不符"
            else:
                error, total = try_generated(result, test_path, cfg, criteria)
            if not error:
                break
            print(f"  不合格：{error}")
            feedback = f"\n\n## 上一次的輸出不合格，請修正\n\n{error}\n"
        else:
            print(f"{ticket}: 產生驗收測試失敗（{MAX_ATTEMPTS} 次都不合格）")
            sys.exit(1)
        blind = blind_future.result()

    written = [test_path] + [s["path"] for s in result["shells"]]
    for shell in result["shells"]:
        (ROOT / shell["path"]).parent.mkdir(parents=True, exist_ok=True)
        (ROOT / shell["path"]).write_text(shell["code"].rstrip() + "\n", encoding="utf-8", newline="\n")
    (ROOT / test_path).write_text(result["test_code"].rstrip() + "\n", encoding="utf-8", newline="\n")

    print(f"{ticket}: {total} 個測試，實作前全部失敗")
    for note in result.get("notes", []):
        print(f"  verifier 備註：{note}")

    # ticket 一起 commit，鎖定時 tag 指向的 commit 才包含測試依據的那一版規格
    to_commit = written + [ticket_file.relative_to(ROOT).as_posix()]
    git("add", "--", *to_commit, cwd=ROOT)
    if git("diff", "--cached", "--name-only", "--", *to_commit, cwd=ROOT):
        git("commit", "-q", "-m", f"test: {ticket} 驗收測試與空殼", "--", *to_commit, cwd=ROOT)
        print(f"  已 commit：{', '.join(to_commit)}")

    print(f"\n執行規格檢查：spec_check.py {ticket} {test_path}（盲寫已在背景完成）")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(blind, f, ensure_ascii=False)
        blind_file = f.name
    try:
        code = subprocess.run([sys.executable, "-u", str(ROOT / "scripts" / "spec_check.py"), ticket, test_path,
                               "--blind", blind_file], cwd=ROOT).returncode
    finally:
        Path(blind_file).unlink(missing_ok=True)
    if code == 0:
        print(f"\n下一步（使用者）：看過 verdicts/{ticket}.spec.md 後執行\n"
              f"  python scripts/lock_acceptance.py {ticket} {test_path}")
    sys.exit(code)


if __name__ == "__main__":
    main()
