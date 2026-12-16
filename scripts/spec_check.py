"""鎖定前的規格檢查：請 verifier 找出 ticket 目標、驗收標準、測試之間的矛盾。

用法：python scripts/spec_check.py T03 [測試路徑 ...] [--blind 盲寫結果.json]
  --blind  直接使用事先跑好的盲寫結果（write_acceptance.py 會和寫測試同時跑盲寫）
  測試路徑要跟之後 lock_acceptance.py 用的一樣，預設為整個 acceptance/。

做的事：
  1. 盲寫：verifier 在空資料夾裡只看 ticket 的「背景與目標」，寫出具體的輸入與預期結果。
  2. 檢查：verifier 讀 ticket、測試和既有文件，逐項比對，並拿盲寫的例子對照。
  3. 產出 verdicts/<ticket>.spec.json（給 lock_acceptance.py 檢查）
     和 verdicts/<ticket>.spec.md（例子表，給使用者在鎖定前過目）。

結果：沒有 blocker、每條驗收標準都有測試 → exit 0。
      有規格問題 → exit 3，要由使用者決定怎麼改，agent 不要自己改 ticket 或測試。
      檢查期間來源被改動或腳本出錯 → exit 1。
"""

import json
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timezone

from _flow import ROOT, ask_agent, load_config, spec_fingerprint, ticket_path

ISSUE_TYPES = {
    "goal_vs_criterion": "驗收標準與目標矛盾",
    "criterion_vs_criterion": "驗收標準互相矛盾",
    "test_vs_criterion": "測試與驗收標準不一致",
    "untested_criterion": "驗收標準沒有測試",
    "doc_conflict": "與既有文件衝突",
    "blind_mismatch": "與盲寫例子不同",
    "ambiguous": "目標沒講清楚",
}


def _squash(text):
    """比對引文用：拿掉空白與常見的 Markdown 標記，避免換行或粗體讓原文對不上。"""
    return "".join(ch for ch in str(text) if not ch.isspace() and ch not in "`*_>")


MIN_EVIDENCE = 6  # 引文太短（例如只引一個名詞）幾乎任何 ticket 都找得到，不算證據


def downgrade_unsupported(issues, goal):
    """盲寫不一致的 blocker 必須逐字引用背景與目標；引文對不上就降成 question。回傳被降級的筆數。

    盲寫只看過背景與目標，所以「目標明確支持盲寫例子」要能在原文找到那一句。
    T25 曾因為 ticket 明寫不改、盲寫卻預期要改，被誤判成 blocker 而停下來等人。
    """
    goal_text = _squash(goal)
    downgraded = 0
    for issue in issues:
        if issue["type"] != "blind_mismatch" or issue["severity"] != "blocker":
            continue
        quote = _squash(issue.get("evidence", ""))
        if len(quote) >= MIN_EVIDENCE and quote in goal_text:
            continue
        issue["severity"] = "question"
        issue["detail"] += "（腳本降級：引文在背景與目標裡找不到，不能當成目標支持盲寫例子的證據）"
        downgraded += 1
    return downgraded


def cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_markdown(record):
    lines = [f"# {record['ticket']} 規格檢查：{record['verdict']}", "", record["summary"], ""]
    for severity, title in (("blocker", "必須先處理"), ("question", "需要你回答")):
        issues = [i for i in record["issues"] if i["severity"] == severity]
        if issues:
            lines += [f"## {title}", ""]
            for i in issues:
                lines += [f"- **{ISSUE_TYPES.get(i['type'], i['type'])}**（{i['where']}）：{i['detail']}",
                          f"  - 建議：{i['suggestion']}"]
            lines.append("")
    lines += ["## 例子表（鎖定前請確認每一列都是你要的行為）", "",
              "| 驗收標準 | 輸入 | 預期結果 | 測試 |", "|---|---|---|---|"]
    lines += [f"| {cell(e['criterion'])} | {cell(e['input'])} | {cell(e['expected'])} | {cell(e['test']) or '（沒有）'} |"
              for e in record["examples"]]
    lines += ["", "## 盲寫例子（只看背景與目標寫出來的）", "", "| 情況 | 輸入 | 預期結果 |", "|---|---|---|"]
    lines += [f"| {cell(e['situation'])} | {cell(e['input'])} | {cell(e['expected'])} |"
              for e in record["blind"]["examples"]]
    if record["blind"]["open_questions"]:
        lines += ["", "盲寫時無法從目標判斷的事："]
        lines += [f"- {q}" for q in record["blind"]["open_questions"]]
    return "\n".join(lines) + "\n"


def run_blind(goal):
    """盲寫：在空資料夾執行，只給背景與目標。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as empty:
        blind = ask_agent("verifier", (ROOT / "prompts" / "spec_blind.md").read_text(encoding="utf-8")
                          + goal.strip() + "\n", "prompts/spec_blind.schema.json", cwd=empty)
    if not isinstance(blind.get("examples"), list) or not isinstance(blind.get("open_questions"), list):
        raise SystemExit(f"盲寫結果格式不符：\n{json.dumps(blind, ensure_ascii=False)[:1000]}")
    return blind


def main():
    sys.stdout.reconfigure(line_buffering=True)
    argv = sys.argv[1:]
    blind_file = None
    if "--blind" in argv:
        i = argv.index("--blind")
        blind_file = argv[i + 1]
        del argv[i:i + 2]
    sys.argv = [sys.argv[0], *argv]
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    ticket = sys.argv[1]
    cfg = load_config()
    spec_cfg = cfg["spec"]
    tests = sys.argv[2:] or [cfg["verify"]["locked_paths"][0]]

    ticket_file = ticket_path(ticket, cfg)
    if not ticket_file.is_file():
        raise SystemExit(f"找不到 {ticket_file}")
    heading = spec_cfg["criteria_heading"]
    goal, found, _ = ticket_file.read_text(encoding="utf-8").partition(heading)
    if not found or not goal.strip():
        raise SystemExit(f"{ticket_file.name} 必須先寫背景與目標，再用「{heading}」開始列驗收標準")
    for test in tests:
        if not (ROOT / test.split("::")[0]).exists():
            raise SystemExit(f"找不到測試路徑 {test}")
    fingerprint = spec_fingerprint(ticket, tests, cfg)
    prompts = ROOT / "prompts"

    # 1. 盲寫：在空資料夾執行，只給背景與目標（已有結果就直接用）
    if blind_file:
        blind = json.loads(Path(blind_file).read_text(encoding="utf-8"))
    else:
        blind = run_blind(goal)

    # 2. 檢查
    docs = [d for d in spec_cfg["reference_docs"] if (ROOT / d).exists()]
    prompt = (prompts / "spec_check.md").read_text(encoding="utf-8")
    for key, value in {
        "<ticket_path>": ticket_file.relative_to(ROOT).as_posix(),
        "<ticket>": ticket,
        "<criteria_heading>": heading,
        "<tests>": "、".join(f"`{t}`" for t in tests),
        "<reference_docs>": "、".join(f"`{d}`" for d in docs) or "（沒有）",
        "<blind>": json.dumps(blind, ensure_ascii=False, indent=2),
    }.items():
        prompt = prompt.replace(key, value)
    result = ask_agent("verifier", prompt, "prompts/spec_check.schema.json")
    if (result.get("ticket") != ticket or result.get("verdict") not in ("pass", "fail")
            or not isinstance(result.get("examples"), list) or not isinstance(result.get("issues"), list)):
        raise SystemExit(f"檢查結果格式不符：\n{json.dumps(result, ensure_ascii=False)[:1000]}")

    # 3. 判定：不只看 verifier 自己寫的 verdict
    downgraded = downgrade_unsupported(result["issues"], goal)
    reasons = []
    blockers = [i for i in result["issues"] if i["severity"] == "blocker"]
    if blockers:
        reasons.append(f"{len(blockers)} 個必須先處理的規格問題")
    if result["verdict"] != "pass" and not blockers and not downgraded:
        reasons.append("verifier 判定 fail")
    if not result["examples"]:
        reasons.append("沒有產出例子表")
    untested = [e["criterion"] for e in result["examples"] if not e["test"].strip()]
    if untested:
        reasons.append(f"{len(untested)} 筆例子沒有對應的測試")
    if spec_fingerprint(ticket, tests, cfg) != fingerprint:
        raise SystemExit("檢查過程中 ticket 或測試被改動，這次沒有有效的規格檢查結果")

    record = {
        "ticket": ticket,
        "verdict": "fail" if reasons else "pass",
        "reasons": reasons,
        "tests": tests,
        "fingerprint": fingerprint,
        "verifier": cfg["roles"]["verifier"],
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary": result["summary"],
        "issues": result["issues"],
        "downgraded": downgraded,
        "examples": result["examples"],
        "blind": blind,
    }
    verdict_dir = ROOT / "verdicts"
    verdict_dir.mkdir(exist_ok=True)
    (verdict_dir / f"{ticket}.spec.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    (verdict_dir / f"{ticket}.spec.md").write_text(render_markdown(record), encoding="utf-8")

    questions = [i for i in result["issues"] if i["severity"] == "question"]
    print(f"{ticket}: 規格檢查 {record['verdict']}  （{len(result['examples'])} 筆例子、"
          f"{len(blockers)} 個 blocker、{len(questions)} 個待回答）")
    print(f"  {result['summary']}")
    if downgraded:
        print(f"  - {downgraded} 個盲寫不一致的 blocker 沒有附上背景與目標的原文，已降成待回答問題")
    for reason in reasons:
        print(f"  - {reason}")
    for i in result["issues"]:
        print(f"  [{i['severity']}] {ISSUE_TYPES.get(i['type'], i['type'])}（{i['where']}）：{i['detail']}")
    print(f"  例子表：verdicts/{ticket}.spec.md")
    sys.exit(3 if reasons else 0)


if __name__ == "__main__":
    main()
