"""審查式驗收：請 verifier 逐條檢查驗收標準並找作弊，結果存成 verdicts/<ticket>.json。

用法：python scripts/review.py T03
前提：verdicts/<ticket>.machine.json 的 verdict 必須是 pass（先跑 verify.py）。
結果：verdict 為 pass 且沒有 not_verified → exit 0。
      verifier 回報規格本身有問題 → exit 3，要由使用者處理，不要回實作修正。
      其他情況 → exit 1。
"""

import json
import sys

from _flow import ROOT, ask_agent

SPEC_ISSUE_PREFIX = "規格問題"  # 與 prompts/verify_review.md 的約定一致


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    ticket = sys.argv[1]
    verdict_dir = ROOT / "verdicts"

    machine_file = verdict_dir / f"{ticket}.machine.json"
    if not machine_file.is_file():
        raise SystemExit(f"找不到 {machine_file.name}，請先執行 verify.py {ticket}")
    if json.loads(machine_file.read_text(encoding="utf-8"))["verdict"] != "pass":
        raise SystemExit("機械式驗收未通過，不進行審查式驗收")

    template = (ROOT / "prompts" / "verify_review.md").read_text(encoding="utf-8")
    verdict = ask_agent("verifier", template.replace("<ticket>", ticket), "acceptance/verdict.schema.json")
    if verdict.get("ticket") != ticket or verdict.get("verdict") not in ("pass", "fail"):
        raise SystemExit(f"verdict 格式不符：\n{json.dumps(verdict, ensure_ascii=False)[:1000]}")

    out_file = verdict_dir / f"{ticket}.json"
    out_file.write_text(json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")

    if verdict["summary"].lstrip().startswith(SPEC_ISSUE_PREFIX):
        print(f"{ticket}: 規格問題，需要使用者處理（不要回實作修正）")
        print(f"  {verdict['summary']}")
        sys.exit(3)

    not_verified = [c["criterion"] for c in verdict["criteria"] if c["status"] == "not_verified"]
    passed = verdict["verdict"] == "pass" and not not_verified
    print(f"{ticket}: {'pass' if passed else 'fail'}  （verifier 判定 {verdict['verdict']}）")
    print(f"  {verdict['summary']}")
    for criterion in not_verified:
        print(f"  - 未驗證：{criterion}")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
