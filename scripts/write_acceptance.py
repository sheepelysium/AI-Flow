"""步驟 2＋3：請 verifier 依 ticket 寫驗收測試與空殼，檢查後 commit，接著跑規格檢查。

用法：python scripts/write_acceptance.py T03 [--force | --fix]
  --force  僅可初始化空白或只有註解的檔案，不得重寫已有測試
  --fix    上次規格檢查只擋在測試本身（ticket 與測試之後都沒改過）時，請 verifier 依那份問題清單修正

做的事：
  1. 請 verifier 讀 ticket，回傳測試檔原始碼與需要的空殼（prompts/write_acceptance.md）。
  2. 在暫存目錄檢查：測試能收集、沒有 skip/xfail、空殼只有 raise NotImplementedError、
     每條標準有實際執行的 test_c<編號>_ 測試，且全部在實作前失敗。
     通過的測試會列名交給 verifier 重寫，總共最多 2 次。
  3. 寫進專案，只 commit 測試檔、空殼與 ticket：「test: T03 驗收測試與空殼」。
  4. 執行 spec_check.py，產出 verdicts/<ticket>.spec.md 的例子表。
  5. 規格檢查的 blocker 全部是測試本身的問題（測試與標準不一致、標準沒有測試）時，
     把問題清單退回 verifier 修正測試，再從第 2 步重來，最多 2 次。ticket 不會被改。
  6. blocker 是驗收標準和背景與目標對不上（目標與標準矛盾、標準互相矛盾、與盲寫例子不同）時，
     請 verifier 判斷能不能只改驗收標準解決。只有一種合理改法才修：腳本只替換驗收標準段落
     （背景與目標一個字都不動、不刪任何一條標準），在 ticket 最後的「規格修正紀錄」記下改了什麼，
     再依新標準追加案例並複審。同版最多修訂標準一次，與測試修正共用兩次上限。
     與既有文件或其他 ticket 衝突、verifier 判定要問人、或修了還沒過，才交給使用者。

結果：exit 0 → 等使用者看例子表後執行 lock_acceptance.py。
      exit 1 → 產生測試失敗。
      exit 3 → 規格問題，交給使用者決定，不要自己改 ticket 或測試。
"""

import ast
import os
import acceptance_policy as policy
import acceptance_patch
import flow_history as history
import json
import subprocess
import sys

import _project
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import re
from datetime import date

import roles
from _flow import (FIX_LOG_HEADING, ROOT, ask_agent, copy_worktree, criteria_fix_issues, criterion_numbers, git,
                   load_config, parse_junit, precheck_cases, rewrite_feedback, run_pytest, spec_fingerprint,
                   tag_name, ticket_path)

MAX_ATTEMPTS = 2
MAX_REWRITES = 2  # 規格檢查只擋在測試本身時，退回 verifier 修正的次數上限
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
        return f"空殼 {path} 已經存在，不能覆蓋；已存在的檔案不要列在 shells"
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
        if shell["path"] in _project.protected(cfg):
            return "不可建立保留給使用者的檔案", 0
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
    if code == 124:
        sys.exit(124)
    if counts["errors"] or code not in (0, 1):
        errors.insert(0, f"測試無法正常收集或執行（exit {code}）：\n{output[-2000:]}")
    return "\n".join(errors) or None, counts["tests"]


def load_spec(ticket):
    spec_file = ROOT / "verdicts" / f"{ticket}.spec.json"
    return json.loads(spec_file.read_text(encoding="utf-8")) if spec_file.is_file() else None


def build_prompt(ticket, ticket_file, ticket_text, test_path, cfg, issues):
    """issues 是規格檢查退回的問題清單；有的話請 verifier 就地修正現有測試，不要整份重寫。"""
    src_files = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "src").rglob("*.py")) \
        if (ROOT / "src").is_dir() else []
    prompt = (ROOT / "prompts" / "write_acceptance.md").read_text(encoding="utf-8")
    for key, value in {"<ticket>": ticket, "<test_path>": f"`{test_path}`",
                       "<pythonpath>": "、".join(f"`{p}`" for p in cfg["verify"]["pythonpath"])}.items():
        prompt = prompt.replace(key, value)
    prompt += ("\n\n## 既有的 src/ 檔案\n\n" + ("\n".join(f"- `{f}`" for f in src_files) or "（沒有）")
               + f"\n\n## Ticket：`{ticket_file.relative_to(ROOT).as_posix()}`\n\n{ticket_text}")
    prompt += policy.checklist(ticket_text)
    if issues:
        prompt += "\n\n## 規格檢查退回的問題（這次只修這些）\n" + issues
    return prompt


def repair(ticket, prompt, path, cfg, criteria, spec):
    target = ROOT / path
    if target.is_symlink() or not target.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError("拒絕連結或越界路徑")
    old = target.read_text(encoding="utf-8")
    ids = policy.issue_ids(spec)
    if not ids:
        raise ValueError("缺少修正依據")
    prompt = prompt[prompt.index("## Ticket"):]
    prompt += (
        "\n只回傳 JSON 插入式 Patch，不要輸出完整測試檔或空殼。先唯讀查看指定測試，其他測試函式原樣保留。"
        "\n每項指定阻塞 id 和 reason。anchor 為空表示在檔尾追加新的 test_cN_ 函式，"
        "否則在唯一的原文 anchor 前插入參數化的額外常值。禁止改動舊案例、門檻、skip、xfail 或共用邏輯。"
        f"\npath={path}\nbase={policy.digest(old)}\nids={json.dumps(ids)}\n"
        + json.dumps([i for i in spec["issues"] if i["severity"] == "blocker"], ensure_ascii=False))
    reply = ask_agent(test_writer(cfg), prompt, "prompts/acceptance_patch.schema.json")
    code = acceptance_patch.apply(reply, ticket, path, old, ids)
    result = dict(test_code=code, shells=[], notes=[])
    error, count = try_generated(result, path, cfg, criteria)
    if error:
        raise ValueError("Patch 未通過紅燈驗證")
    if target.read_text(encoding="utf-8") != old or git("tag", "-l", tag_name(ticket), cwd=ROOT):
        raise ValueError("Patch 基底變動或已鎖定")
    return result, count


def test_writer(cfg):
    """寫測試的角色。沒有設定 tester 時沿用 verifier。"""
    return "tester" if "tester" in cfg.get("roles", {}) else "verifier"


def generate(ticket, prompt, test_path, cfg, criteria):
    """請 tester 產生測試並在暫存目錄做機械檢查。回傳 (回覆, 測試數)；都不合格回傳 (None, 0)。"""
    writer = test_writer(cfg)
    feedback = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        os.environ["AI_FLOW_ROUND"] = "0"
        os.environ["AI_FLOW_ATTEMPT"] = str(attempt)
        print(f"[{attempt}/{MAX_ATTEMPTS}] 請 {writer}（{cfg['roles'][writer]}）撰寫 {ticket} 驗收測試…")
        result = ask_agent(writer, prompt + feedback, "prompts/write_acceptance.schema.json")
        if (result.get("ticket") != ticket or not isinstance(result.get("shells"), list)
                or not isinstance(result.get("test_code"), str)):
            error = "回傳格式不符"
        else:
            error, total = try_generated(result, test_path, cfg, criteria)
        if not error:
            return result, total
        print(f"  不合格：{error}")
        feedback = f"\n\n## 上一次的輸出不合格，請修正\n\n{error}\n"
    return None, 0


def _section_span(text, heading):
    """heading 段落內容（標題下一行到下一個 ## 之前）的起訖位置；找不到回傳 None。"""
    match = re.search(rf"^{re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    return match.span(1) if match else None


def apply_criteria_fix(text, heading, criteria, log_entry):
    """只替換驗收標準段落，並把修正紀錄加到「規格修正紀錄」段落（沒有就加在檔尾）。"""
    start, end = _section_span(text, heading)
    lead = text[start:end][:len(text[start:end]) - len(text[start:end].lstrip("\n"))]  # 標題下原本的空行
    text = text[:start] + lead + criteria.strip() + "\n\n" + text[end:].lstrip("\n")
    span = _section_span(text, FIX_LOG_HEADING)
    if span is None:
        return text.rstrip() + f"\n\n{FIX_LOG_HEADING}\n\n{log_entry}\n"
    _, end = span
    return text[:end].rstrip() + f"\n{log_entry}\n\n" + text[end:].lstrip("\n")


def fix_criteria(ticket, ticket_file, spec, cfg):
    """請 verifier 只改驗收標準解決規格檢查的 blocker。改好就寫回 ticket 並回傳 True（由呼叫端 commit）。"""
    heading = cfg["spec"]["criteria_heading"]
    text = ticket_file.read_text(encoding="utf-8")
    prompt = (ROOT / "prompts" / "spec_fix.md").read_text(encoding="utf-8")
    for key, value in {"<ticket>": ticket, "<criteria_heading>": heading, "<issues>": criteria_fix_issues(spec),
                       "<ticket_path>": ticket_file.relative_to(ROOT).as_posix(), "<ticket_text>": text}.items():
        prompt = prompt.replace(key, value)
    print(f"規格檢查的 blocker 在驗收標準這一側，請 verifier（{cfg['roles']['verifier']}）判斷能不能只改驗收標準")
    result = ask_agent("verifier", prompt + policy.checklist(text), "prompts/spec_fix.schema.json")
    if result.get("ticket") != ticket or result.get("decision") not in ("fix", "ask"):
        print("  verifier 回傳格式不符，交給使用者")
        return False
    if result["decision"] != "fix":
        print(f"  verifier 判定要問使用者：{result.get('reason', '')}")
        return False
    old = criterion_numbers(text, heading)
    new_text = apply_criteria_fix(text, heading, result["criteria"], "")
    new = criterion_numbers(new_text, heading)
    if re.search(r"^#{1,2} ", result["criteria"], re.MULTILINE):
        print("  修正不合格（驗收標準裡不能有新的段落標題），交給使用者")
        return False
    if not result["changes"] or len(set(new)) != len(new) or not set(old) <= set(new):
        print(f"  修正不合格（沒有列出改動、編號重複或刪了標準：{old} → {new}），交給使用者")
        return False
    lines = [f"- {date.today()} 流程自動修正（verifier：{cfg['roles']['verifier']}）：{result['reason']}"]
    for c in result["changes"]:
        before = c["before"].strip() or "（新增）"
        lines.append(f"  - 標準 {c['criterion']}：{before} → {c['after'].strip()}。依據：{c['why'].strip()}")
    new_text = apply_criteria_fix(text, heading, result["criteria"], "\n".join(lines))
    print("  已修正驗收標準：\n" + "\n".join(lines))
    return new_text


def run_spec_check(ticket, test_path, blind):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(blind, f, ensure_ascii=False)
        blind_file = f.name
    try:
        return subprocess.run([sys.executable, "-u", str(ROOT / "scripts" / "spec_check.py"), ticket, test_path,
                               "--blind", blind_file], cwd=ROOT).returncode
    finally:
        Path(blind_file).unlink(missing_ok=True)


def main():
    sys.stdout.reconfigure(line_buffering=True)
    flags = {a for a in sys.argv[1:] if a in ("--force", "--fix")}
    args = [a for a in sys.argv[1:] if a not in flags]
    if len(args) != 1 or len(flags) > 1:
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
    if (ROOT / test_path).exists() and not flags:
        raise SystemExit(f"{test_path} 已存在；依上次規格檢查修正請加 --fix")
    if git("tag", "-l", tag_name(ticket), cwd=ROOT):
        raise SystemExit(f"{ticket} 已鎖定，禁止重寫驗收測試")

    rev = history.version(ticket_text, heading)
    os.environ.update(AI_FLOW_TICKET=ticket, AI_FLOW_VERSION=rev, AI_FLOW_ROUND="0")
    if not re.fullmatch(r"T[0-9]+", ticket):
        raise SystemExit("票號格式錯誤")
    policy.risk(ticket_text)
    if "--force" in flags and (ROOT / test_path).exists() and ast.parse(
            (ROOT / test_path).read_text(encoding="utf-8")).body:
        raise SystemExit("已有測試不可整檔重產，請先對新需求執行 spec_check.py")
    # --fix：從上次規格檢查留下的問題清單接續，那一次也算一次退回
    issues, rewrites, blind = "", 0, None
    if "--fix" in flags:
        spec = load_spec(ticket)
        if (spec is None or spec.get("ticket") != ticket or spec.get("tests") != [test_path]
                or not (ROOT / test_path).exists()
                or spec["fingerprint"] != spec_fingerprint(ticket, [test_path], cfg)):
            raise SystemExit(f"--fix 需要上次的規格檢查紀錄，而且之後 ticket 與 {test_path} 都沒改過")
        issues = rewrite_feedback(spec)
        if not issues:
            raise SystemExit(f"{ticket} 上次規格檢查的問題不是只在測試本身，要由使用者決定，不能自動修正")
        rewrites, blind = 1, spec["blind"]

    # 規格檢查的「盲寫」只看背景與目標，跟寫測試互不相干，先在背景同時跑；ticket 不變就不用重跑
    from spec_check import run_blind
    goal = ticket_text.partition(heading)[0]

    original_ticket = ticket_text
    criteria_fixed = False  # 這次執行已經自動修過驗收標準
    with ThreadPoolExecutor(max_workers=1) as pool:
        blind_future = pool.submit(run_blind, goal) if blind is None else None
        while True:
            prompt = build_prompt(ticket, ticket_file, ticket_text, test_path, cfg, issues)
            if issues or criteria_fixed:
                if issues:
                    rewrites = history.reserve(ROOT, ticket, rev, "patch", MAX_REWRITES)
                print(f"依規格檢查局部修正（第 {rewrites}/{MAX_REWRITES} 次）")
                try:
                    result, total = repair(ticket, prompt, test_path, cfg, criteria, spec)
                except (ValueError, SyntaxError, OSError, TypeError, KeyError) as exc:
                    history.finish(ROOT,ticket,rev,rewrites,"rejected: " + str(exc)[:180])
                    print(f"Patch 未套用，原檔保留：{exc}")
                    sys.exit(3)
                except BaseException as exc:
                    history.finish(ROOT,ticket,rev,rewrites,type(exc).__name__)
                    raise
            else:
                result, total = generate(ticket, prompt, test_path, cfg, criteria)
            if result is None:
                print(f"{ticket}: 產生驗收測試失敗（{MAX_ATTEMPTS} 次都不合格）")
                sys.exit(1)
            if blind_future is not None:
                blind, blind_future = blind_future.result(), None

            if ticket_file.read_text(encoding="utf-8") != original_ticket or git("tag","-l",tag_name(ticket),cwd=ROOT):
                raise SystemExit("規格已變或測試已鎖定")
            written = [test_path] + [s["path"] for s in result["shells"]]
            for shell in result["shells"]:
                (ROOT / shell["path"]).parent.mkdir(parents=True, exist_ok=True)
                (ROOT / shell["path"]).write_text(shell["code"].rstrip() + "\n", encoding="utf-8", newline="\n")
            target = ROOT / test_path
            with tempfile.NamedTemporaryFile("w", dir=target.parent, encoding="utf-8",
                                             newline="\n", delete=False) as tmp:
                tmp.write(result["test_code"].rstrip() + "\n")
            os.replace(tmp.name, target)
            if criteria_fixed and ticket_text != original_ticket:
                ticket_file.write_text(ticket_text, encoding="utf-8", newline="\n")
                original_ticket = ticket_text
            if rewrites:
                history.finish(ROOT,ticket,rev,rewrites,"applied")

            print(f"{ticket}: {total} 個測試，實作前全部失敗")
            for note in result.get("notes", []):
                print(f"  verifier 備註：{note}")

            # ticket 一起 commit，鎖定時 tag 指向的 commit 才包含測試依據的那一版規格
            to_commit = written + [ticket_file.relative_to(ROOT).as_posix()]
            git("add", "--", *to_commit, cwd=ROOT)
            if git("diff", "--cached", "--name-only", "--", *to_commit, cwd=ROOT):
                subject = (f"test: {ticket} 驗收測試依規格檢查修正（第 {rewrites} 次）" if issues
                           else f"test: {ticket} 依規格檢查修正驗收標準，補強驗收測試" if criteria_fixed
                           else f"test: {ticket} 驗收測試與空殼")
                git("commit", "-q", "-m", subject, "--", *to_commit, cwd=ROOT)
                print(f"  已 commit：{', '.join(to_commit)}")

            print(f"\n執行規格檢查：spec_check.py {ticket} {test_path}")
            code = run_spec_check(ticket, test_path, blind)
            if code != 3:
                break
            spec = load_spec(ticket)
            issues = rewrite_feedback(spec) if spec else ""
            if not issues:
                if criteria_fixed or not spec or not criteria_fix_issues(spec):
                    break
                rewrites = history.reserve(ROOT, ticket, rev, "criteria", MAX_REWRITES)
                fixed = fix_criteria(ticket, ticket_file, spec, cfg)
                if not fixed:
                    history.finish(ROOT,ticket,rev,rewrites,"needs decision")
                    break
                criteria_fixed = True
                ticket_text = fixed
                criteria = criterion_numbers(ticket_text, heading)
                continue
            if rewrites >= MAX_REWRITES:
                print(f"{ticket}: verifier 修正 {MAX_REWRITES} 次後規格檢查仍未通過，交給使用者決定")
                break
            # 額度在下一次模型呼叫前以交易保留。

    if code == 0:
        print(f"\n下一步（使用者）：看過 verdicts/{ticket}.spec.md 後執行\n"
              f"  python scripts/lock_acceptance.py {ticket} {test_path}")
    sys.exit(code)


if __name__ == "__main__":
    if len(sys.argv) > 1:  # 在保留額度或寫入 Git 之前擋下未確認的配置
        roles.require(load_config(), ROOT)
    main()
