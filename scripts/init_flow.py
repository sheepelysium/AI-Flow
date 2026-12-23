"""確認這個專案的模型配置。每個專案確認一次，之後不再逐票詢問，也不呼叫模型。

用法：python scripts/init_flow.py                                顯示配置，在終端機輸入 yes 確認
      python scripts/init_flow.py --workers claude,codex --yes   允許兩種實作者
      python scripts/init_flow.py --solo codex --yes             這個月只有 Codex 時，三個角色都用它
      python scripts/init_flow.py --solo off --yes               恢復一般模式
--yes 代表使用者已看過配置並同意。由 agent 代為執行時，要先在對話取得同意。
沒有終端機又沒加 --yes 時只顯示配置，以 74 結束。
"""

import argparse
import sys

import roles
from _flow import ROOT, load_config


def model_name(agent):
    cmd = agent.get("cmd", [])
    named = [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg in ("-m", "--model")]
    return named[-1] if named else "CLI 預設模型（依帳號設定，可能用到另外收費的模型）"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workers", help="可用的實作者，用逗號分隔。省略時沿用上次，第一次則用 ai-flow.toml 的 implementer")
    parser.add_argument("--solo", choices=(*roles.SOLO_AGENTS, "off"), help="只有一個 AI 時使用。省略時沿用目前設定")
    parser.add_argument("--yes", action="store_true", help="使用者已同意下列配置")
    args = parser.parse_args()

    cfg = load_config()
    raw = cfg["_roles"]
    solo = cfg["_solo"] if args.solo is None else ("" if args.solo == "off" else args.solo)
    if solo and args.workers:
        parser.error("單一 AI 模式不需要 --workers")
    listed = args.workers.split(",") if args.workers else roles.allowed_workers(ROOT) or [raw["implementer"]]
    workers = [solo] if solo else list(dict.fromkeys(w.strip() for w in listed if w.strip()))

    print("單一 AI 模式：" + (f"{solo}（同一家 AI 寫程式又審查，高風險票會保留到其他家補審）" if solo else "關閉"))
    found, used = [], {}
    for worker in workers:
        current = dict(cfg, roles=dict(raw, implementer=worker))
        current["roles"], notes = roles.resolve(current, solo)
        found += roles.problems(current, solo)
        lite = [p for p in roles.problems(current, solo, lite=True) if p not in found]
        print(f"\n實作者 {worker}")
        for role, name in current["roles"].items():
            if role != "implementer":
                print(f"  {role:<9} {name}")
            used[name] = cfg["agents"].get(name, {})
        for note in notes + [f"Lite 不能使用：{p}" for p in lite]:
            print(f"  ! {note}")
    print("\n模型")
    for name, agent in used.items():
        print(f"  {name}：{model_name(agent)}")
    print("\n額度用完、登入失效或服務異常時會停批並保留現場，不自動換模型，也不買點數。"
          "\n供應商是否額外計費由帳號決定，請在帳號端設定消費上限。")
    if found:
        print("\n配置不能使用：" + "；".join(dict.fromkeys(found)), file=sys.stderr)
        return roles.INVALID
    if not args.yes:
        try:  # Windows 的 NUL 也會被當成終端機，所以同時處理讀不到輸入的情況
            answer = input("\n同意這份配置請輸入 yes：") if sys.stdin.isatty() else None
        except EOFError:
            answer = None
        if answer is None:
            print("\n尚未確認。使用者同意後，加上 --yes 再執行一次。", file=sys.stderr)
            return roles.INVALID
        if answer.strip().lower() != "yes":
            print("沒有確認，設定未變更。")
            return roles.INVALID
    roles.confirm(cfg, ROOT, workers, solo)
    print("\n已確認，只記在本機 .git/config。角色、模型或可用實作者改變時才需要重新確認。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
