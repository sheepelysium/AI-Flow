"""用「角色」呼叫 agent，讓流程腳本不必知道現在用的是哪一家。

用法：python scripts/run_agent.py <implementer|tester|verifier|checker> <prompt 檔> [--schema 檔] [--cwd 資料夾] [額外參數 ...]
  agent 的回覆直接輸出到 stdout，工具錯誤轉為流程錯誤碼。
  --schema  輸出要符合的 JSON Schema 檔；會填進指令裡的 "{schema}"。
            沒給的話，"{schema}" 和它前面那個參數（例如 --json-schema）會一起拿掉。
  --cwd     agent 執行的資料夾，預設是專案根目錄。

角色對應哪個 agent、各家的指令長什麼樣子，都寫在 ai-flow.toml。
切換 agent 只要改 [roles] 的一行。
"""

import argparse
from datetime import datetime, timezone
from flow_history import codex_message, log_call
import json
import shutil
import sys
from pathlib import Path

import roles
from _flow import ROOT, load_config
from runtime import ERRORS, classify, invoke, seconds


def build_command(template, prompt, schema):
    cmd = []
    for part in template:
        if part == "{prompt}":
            cmd.append(prompt)
        elif part == "{schema}":
            if schema is None:
                cmd.pop()  # 連同前面的旗標一起拿掉
            else:
                cmd.append(schema)
        else:
            cmd.append(part)
    return cmd


def prepare_prompt(template, prompt, schema):
    """CLI 已經接收 schema 路徑時，避免再把同一份格式塞進上下文。"""
    if not schema or "{schema}" in template:
        return prompt
    body = Path(schema).read_text(encoding="utf-8").strip()
    return (prompt + "\n\n## 輸出格式\n\n只輸出一份符合以下 JSON Schema 的 JSON，不要有其他文字。\n\n"
            f"```json\n{body}\n```\n")


def claude_reply(output):
    """先記錄原始 usage，再只交出最終答覆，保留「規格問題」等停止訊號。"""
    try:
        event = json.loads(output)
    except ValueError:
        raise SystemExit(70)
    if not isinstance(event, dict) or event.get("type") != "result":
        raise SystemExit(70)
    if event.get("is_error") or event.get("subtype") != "success":
        raise SystemExit(classify(1, str(event.get("result", ""))))
    if isinstance(event.get("structured_output"), dict):
        return json.dumps(event["structured_output"], ensure_ascii=False)
    reply = event.get("result")
    if not isinstance(reply, str) or not reply.strip():
        raise SystemExit(70)
    return reply


def find_executable(name):
    """Windows 上 npm 會在同一個資料夾放無副檔名的 sh 腳本和 .cmd，前者無法直接執行，所以先找 PATHEXT 的版本。"""
    if sys.platform == "win32" and not Path(name).suffix:
        for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep):
            found = shutil.which(name + ext)
            if found:
                return found
    return shutil.which(name)


def main():
    parser = argparse.ArgumentParser(usage=__doc__)
    parser.add_argument("role")
    parser.add_argument("prompt_file", type=Path)
    parser.add_argument("--schema")
    parser.add_argument("--probe-timeout", type=int)
    parser.add_argument("--cwd", default=str(ROOT))
    args, extra = parser.parse_known_args()

    cfg = load_config()
    role_map, agents = cfg["roles"], cfg["agents"]
    if args.role not in role_map:
        raise SystemExit(f"未知的角色 {args.role}，可用：{', '.join(role_map)}")
    roles.require(cfg, ROOT, lite=args.role == "checker")

    agent = agents[role_map[args.role]]
    prompt = args.prompt_file.read_text(encoding="utf-8")
    prompt = prepare_prompt(agent["cmd"], prompt, args.schema)
    via_stdin = agent.get("prompt_via", "arg") == "stdin"
    cmd = build_command(agent["cmd"], prompt, args.schema) + extra
    claude_json = False
    if agent["family"] == "anthropic" and Path(cmd[0]).stem.lower() == "claude" and "-p" in cmd:
        if not any(x == "--output-format" or x.startswith("--output-format=") for x in cmd):
            cmd += ["--output-format", "json"]
        claude_json = "--output-format=json" in cmd or any(
            a == "--output-format" and b == "json" for a, b in zip(cmd, cmd[1:]))
    executable = find_executable(cmd[0])
    if executable is None:
        raise SystemExit(f"找不到指令 {cmd[0]}（角色 {args.role} → {role_map[args.role]}）")

    timeout = seconds(cfg, "timeout_seconds", 900)
    if args.probe_timeout:
        timeout = min(timeout, args.probe_timeout)
    started = datetime.now(timezone.utc)
    code, out = "interrupted", ""
    try:
        code, out, err = invoke([executable, *cmd[1:]], args.cwd, prompt if via_stdin else "", timeout)
    except OSError as exc:
        code = 70
        print(f"CLI 無法啟動：{exc}", file=sys.stderr)
        sys.exit(70)
    finally:
        stage = "probe" if args.probe_timeout else (Path(args.schema).name.split(".")[0] if args.schema else args.role)
        log_call(ROOT,agent,stage,started,code,out)
    if code:
        status = classify(code, out + "\n" + err)
        print(f"{role_map[args.role]}：{ERRORS[status]}（CLI exit {code}）", file=sys.stderr)
        sys.exit(status)
    if claude_json:
        out = claude_reply(out)
    if agent["family"] == "openai" and "--json" in cmd:
        out = codex_message(out)
        if not out.strip():
            sys.exit(70)
    sys.stdout.write(out)


if __name__ == "__main__":
    main()
