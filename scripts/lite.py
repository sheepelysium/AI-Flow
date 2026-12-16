"""精簡版流程：動工前規格檢查 → /goal 一路實作 → 跑既有鎖定測試防退步 → commit。

用法：python scripts/lite.py T30 [--max-turns 30]

和 autopilot.py 的差別：不另外寫、不鎖定驗收測試，不跑多輪實作與審查。
實作的 agent 自己寫測試；流程只保證兩件事：動工前 ticket 沒有和既有規則衝突，
做完後已完成票的鎖定測試沒有退步、鎖定路徑沒被動過。
起因是 2026-12-16 的實驗（docs/實驗-goal-對照-autopilot.md）：獨立測試沒抓到 /goal 的錯，
動工前的規格檢查抓到了 /goal 會繞過去的衝突。

步驟：
  1. checker（ai-flow.toml 的 roles.checker，必須和 implementer 不同家）只讀 ticket 與既有規則，
     找出照做一定會出問題的地方。有 blocker 就停（exit 3），不呼叫實作。
  2. `claude -p "/goal ..."`：依 ticket 實作到完成。checker 的待回答問題交給它用最保守的做法處理並記在 assumptions。
  3. 檢查：鎖定路徑沒被改、已完成票的鎖定測試（verify.py --no-write）與 tests/ 都通過。
  4. 通過就 commit「feat: Txx 標題」；報告寫在 reports/lite-Txx.md，包含 /goal 最後的回覆。

結果：exit 0 → 已 commit。exit 3 → 規格有 blocker，交給使用者。exit 1 → 實作沒完成或檢查沒過，不 commit，改動留在工作區。
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from _flow import ROOT, ask_agent, flow_worktree_changes, git, load_config, ticket_path
from run_agent import find_executable

GOAL = (
    "/goal 依照 {ticket_path} 實作這張 ticket。完成條件："
    "驗收標準的每一條都已實作，而且有你自己寫在 tests/ 的測試證明；"
    "`uv run pytest {locked} tests` 全部通過；"
    "不得修改或刪除 {locked}/ 底下的檔案與既有的測試檔；"
    "ticket 的要求和既有規則（已鎖定的測試、pyproject.toml、其他 ticket）衝突時，不要繞過，"
    "停止並在回覆開頭寫「需要: 」說明衝突；"
    "{questions}"
    "不要 git commit，也不要 git push。或者已經做了 {max_turns} 輪就停止。"
)


def check_spec(ticket, ticket_file, cfg):
    spec = cfg["spec"]
    docs = [d for d in spec["reference_docs"] if (ROOT / d).exists()]
    prompt = (ROOT / "prompts" / "lite_check.md").read_text(encoding="utf-8")
    for key, value in {"<ticket>": ticket, "<ticket_path>": ticket_file.relative_to(ROOT).as_posix(),
                       "<criteria_heading>": spec["criteria_heading"],
                       "<reference_docs>": "、".join(f"`{d}`" for d in docs) or "（沒有）",
                       "<locked>": cfg["verify"]["locked_paths"][0]}.items():
        prompt = prompt.replace(key, value)
    result = ask_agent("checker", prompt, "prompts/lite_check.schema.json")
    if result.get("ticket") != ticket or not isinstance(result.get("issues"), list):
        raise SystemExit(f"規格檢查結果格式不符：\n{json.dumps(result, ensure_ascii=False)[:1000]}")
    return result


def run_goal(ticket, ticket_file, questions, max_turns, cfg, log):
    """執行 /goal，回傳 result 事件（輪數、耗時、等值花費）與最後一段文字回覆。

    result 事件的 result 欄位只有最後一輪的文字；/goal 跑到輪數上限時最後一輪常是空的，
    「需要:」之類的回報在更早的輪次，所以另外取最後一段非空白的文字。
    """
    asked = ""
    if questions:
        asked = ("規格檢查留下這些待回答的問題，依最保守的做法處理，並把採用的做法寫進 ticket 的 assumptions："
                 + "；".join(f"{i['detail']}（{i['where']}）" for i in questions) + "；")
    goal = GOAL.format(ticket_path=ticket_file.relative_to(ROOT).as_posix(), locked=cfg["verify"]["locked_paths"][0],
                       questions=asked, max_turns=max_turns)
    cmd = [find_executable("claude"), "-p", goal, "--permission-mode", "auto",
           "--output-format", "stream-json", "--verbose"]
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w", encoding="utf-8") as out:
        subprocess.run(cmd, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                       encoding="utf-8", errors="replace")
    result, reply = {}, ""
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "assistant":
            texts = [c.get("text", "") for c in event.get("message", {}).get("content", []) if c.get("type") == "text"]
            reply = next((t.strip() for t in reversed(texts) if t.strip()), reply)
    return result, reply


def finished_tickets(ticket):
    tags = git("tag", "-l", "accept/*", cwd=ROOT).split()
    names = [t.split("/", 1)[1] for t in tags]
    return [t for t in names if t != ticket and git("log", "--format=%h", f"--grep=^feat: {t} ", cwd=ROOT)]


def post_checks(ticket, cfg):
    """回傳沒通過的項目。不呼叫模型。"""
    problems = []
    locked = cfg["verify"]["locked_paths"]
    touched = [p for p in flow_worktree_changes() if any(p.startswith(f"{l}/") for l in locked)]
    if touched:
        problems.append(f"動到鎖定路徑：{', '.join(touched)}")
    for other in finished_tickets(ticket):
        code = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify.py"), other, "--no-write"],
                              cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace").returncode
        if code != 0:
            problems.append(f"{other} 的鎖定測試退步")
    if (ROOT / "tests").is_dir():
        run = subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"], cwd=ROOT,
                             capture_output=True, encoding="utf-8", errors="replace")
        if run.returncode != 0:
            problems.append("tests/ 沒有全部通過：\n" + run.stdout[-1500:])
    return problems


def write_report(ticket, lines):
    out = ROOT / "reports" / f"lite-{ticket}.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def main():
    parser = argparse.ArgumentParser(usage=__doc__)
    parser.add_argument("ticket")
    parser.add_argument("--max-turns", type=int, default=30)
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    ticket, cfg = args.ticket, load_config()
    ticket_file = ticket_path(ticket, cfg)
    if not ticket_file.is_file():
        raise SystemExit(f"找不到 {ticket_file}")
    dirty = flow_worktree_changes()
    if dirty:
        raise SystemExit("工作目錄有未 commit 的變動，請先處理：\n  " + "\n  ".join(dirty))
    started = time.time()
    report = [f"# {ticket} 精簡版流程", ""]

    print(f"1. 規格檢查（checker：{cfg['roles']['checker']}）")
    spec = check_spec(ticket, ticket_file, cfg)
    blockers = [i for i in spec["issues"] if i["severity"] == "blocker"]
    questions = [i for i in spec["issues"] if i["severity"] == "question"]
    (ROOT / "verdicts").mkdir(exist_ok=True)
    (ROOT / "verdicts" / f"{ticket}.lite-check.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2),
                                                                encoding="utf-8")
    report += [f"## 規格檢查（{cfg['roles']['checker']}）", "", spec["summary"], ""]
    report += [f"- [{i['severity']}] {i['type']}（{i['where']}）：{i['detail']}\n  - 建議：{i['suggestion']}"
               for i in spec["issues"]] + [""]
    print(f"   {spec['summary']}")
    for i in spec["issues"]:
        print(f"   [{i['severity']}] {i['type']}（{i['where']}）：{i['detail']}")
    if blockers:
        out = write_report(ticket, report + [f"結果：規格有 {len(blockers)} 個 blocker，沒有動工。"])
        print(f"{ticket}: 規格有 {len(blockers)} 個 blocker，沒有動工，交給使用者。報告：{out.relative_to(ROOT)}")
        sys.exit(3)

    print(f"2. /goal 實作（最多 {args.max_turns} 輪）")
    log = ROOT / ".cache" / "lite" / f"{ticket}.jsonl"
    result, reply = run_goal(ticket, ticket_file, questions, args.max_turns, cfg, log)
    report += ["## /goal", "",
               f"結果 {result.get('subtype')}，{result.get('num_turns')} 輪，等值花費 {result.get('total_cost_usd')} 美元"
               f"（用訂閱時扣的是使用量）。完整紀錄：`{log.relative_to(ROOT).as_posix()}`", "",
               "### 最後的回覆（含「需要:」的部分請過目）", "", reply or "（沒有回覆）", ""]

    print("3. 檢查鎖定路徑與跨票回歸")
    problems = [] if result.get("subtype") == "success" and not result.get("is_error") else \
        [f"/goal 沒有正常結束（{result.get('subtype')}）"]
    problems += post_checks(ticket, cfg)
    minutes = (time.time() - started) / 60
    if problems:
        out = write_report(ticket, report + ["## 檢查沒過，沒有 commit", ""] + [f"- {p}" for p in problems]
                           + ["", f"耗時 {minutes:.1f} 分鐘。改動留在工作區。"])
        print(f"{ticket}: 檢查沒過，沒有 commit：\n  " + "\n  ".join(problems) + f"\n報告：{out.relative_to(ROOT)}")
        sys.exit(1)

    files = flow_worktree_changes()
    title = ticket_file.read_text(encoding="utf-8").splitlines()[0].lstrip("# ").strip().removeprefix(ticket).strip()
    out = write_report(ticket, report + ["## 結果", "", f"鎖定路徑沒動、{len(finished_tickets(ticket))} 張已完成票的鎖定測試"
                                         f"與 tests/ 都通過，已 commit {len(files)} 個檔案。耗時 {minutes:.1f} 分鐘。"])
    git("add", "--", *files, cwd=ROOT)
    git("commit", "-q", "-m", f"feat: {ticket} {title}", "--", *files, cwd=ROOT)
    print(f"{ticket}: 完成，已 commit（{len(files)} 個檔案），耗時 {minutes:.1f} 分鐘。報告：{out.relative_to(ROOT)}")
    if "需要:" in reply or "需要：" in reply:
        print("  /goal 的回覆裡有「需要:」，請到報告過目")
    sys.exit(0)


if __name__ == "__main__":
    main()
