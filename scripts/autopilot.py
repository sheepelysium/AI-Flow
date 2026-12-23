"""依已授權的里程碑清單執行 ticket。

用法：python scripts/autopilot.py T03 T04 [--milestone M4] [--push]
      python scripts/autopilot.py --pending [--milestone M4]   跑 tickets/ 裡所有還沒完成的票
開跑前先跑已完成票的鎖定測試（基準回歸），再各送一個短 prompt 確認 implementer 與 verifier 的 CLI 能用；
環境、既有功能或模型登入有問題就不開始。
規格阻塞（鎖前或鎖後）與三輪實作未通過只擋該票及其下游，未通過的改動存到 wip/<ticket> 分支；其他失敗停止整批。
規格檢查只擋在測試本身時，write_acceptance.py 會先退回 verifier 修正，修不好才算規格阻塞。
全數完成且有 --push 才推送。結果及重跑勾選寫入 reports/。
"""

import argparse
import queue
import threading
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

import acceptance_policy
import flow_history
import _delivery
import _project
from _flow import VERIFY_OUTPUT, add_worker_option, map_checks, project_test_error, ticket_worker
from _flow import (FIX_LOG_HEADING, ROOT, flow_worktree_changes, git, load_config, rewrite_feedback, spec_fingerprint,
                   ticket_path)

from run_ticket import HELD, HELD_REASON
from runtime import ERRORS, seconds, show_quota, terminate

RECORD = ROOT / "docs" / "授權紀錄.md"
PROGRESS = ROOT / ".cache" / "進度.html"

# 進度頁的狀態：ticket -> {"stage", "tests", "secs", "status"}
STATE = {"tickets": {}, "order": [], "started": None, "push": None, "current": None}
STAGES = ["寫測試", "規格檢查", "鎖定", "實作", "機械驗收", "跨票回歸", "審查", "完成"]
PASS = {"done", "skipped"}
LABELS = {"waiting": "等待前置條件", "done": "完成", "skipped": "已完成過", "stop": "停止", "running": "執行中",
          "pending": "未執行", "blocked": "規格阻塞", "failed": "驗收未通過", "dependency": "依賴未通過",
          "held": "待跨家補審"}
BLOCKING = {"blocked", "failed", "held"}  # 只擋這張票和依賴它的票，其他票照跑
TICKET_ID = r"T\d+"

# 子腳本輸出的關鍵字 → 階段
MARKERS = [
    (re.compile(r"規格檢查"), "規格檢查"),
    (re.compile(r"第 (\d)/3 輪"), "實作"),
    (re.compile(r"機械式驗收"), "機械驗收"),
    (re.compile(r"^--- 跨票回歸"), "跨票回歸"),
    (re.compile(r"審查式驗收"), "審查"),
]
TESTS = re.compile(r"^(T\d+): (pass|fail)\s+\((\d+/\d+) 個測試\)")
REPORT_MARK = "<!-- autopilot 產生，重跑會覆寫 -->"


def write_progress():
    PROGRESS.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    done = sum(1 for t in STATE["order"] if STATE["tickets"][t]["status"] in PASS)
    total = len(STATE["order"]) or 1
    for t in STATE["order"]:
        info = STATE["tickets"][t]
        status = info["status"]
        color = {"done": "#3fb950", "skipped": "#8b949e", "stop": "#f85149", "running": "#d29922",
                 "blocked": "#f85149", "failed": "#f85149", "dependency": "#d29922"}.get(status, "#30363d")
        idx = STAGES.index(info["stage"]) if info["stage"] in STAGES else -1
        dots = "".join(
            f'<span class="dot" style="background:{color if i <= idx else "#30363d"}" title="{st}"></span>'
            for i, st in enumerate(STAGES))
        label = f"▶ {info['stage']}" if status == "running" else LABELS[status]
        extra = info.get("round") and status == "running" and info["stage"] in ("實作", "機械驗收", "跨票回歸", "審查")
        round_note = f"（第 {info['round']}/3 輪）" if extra else ""  # 不用巢狀同引號 f-string：Python 3.11 不支援
        rows.append(
            f"<tr><td><b>{t}</b></td><td>{dots}<div class='lab' style='color:{color}'>{label}"
            f"{round_note}</div></td>"
            f"<td>{html.escape(info.get('tests') or '')}</td>"
            f"<td>{info['secs'] / 60:.1f} 分</td></tr>")
        if info.get("note") and status in {"stop", "blocked", "failed", "dependency"}:
            rows.append(f"<tr><td></td><td colspan=3 class='note'>{html.escape(info['note'])}</td></tr>")
    elapsed = (time.time() - STATE["started"]) / 60 if STATE["started"] else 0
    refresh = "" if STATE.get("finished") else '<meta http-equiv="refresh" content="15">'
    page = f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}<title>autopilot 進度</title>
<style>body{{background:#0d1117;color:#e6edf3;font-family:system-ui,sans-serif;margin:16px}}
h1{{font-size:20px;margin:0 0 4px}}.sub{{color:#8b949e;font-size:13px;margin-bottom:12px}}
.bar{{background:#30363d;border-radius:6px;height:12px;overflow:hidden;margin:8px 0 16px}}
.bar>div{{background:#3fb950;height:100%}}table{{width:100%;border-collapse:collapse}}
td{{padding:8px 4px;border-bottom:1px solid #21262d;font-size:14px;vertical-align:top}}
.dot{{display:inline-block;width:12px;height:12px;border-radius:50%;margin-right:4px}}
.lab{{font-size:12px;margin-top:4px}}.note{{color:#f85149;font-size:12px}}
.legend{{color:#8b949e;font-size:12px;margin-top:12px}}</style></head><body>
<h1>autopilot 進度：{done}/{len(STATE['order'])} 張</h1>
<div class="sub">更新於 {datetime.now():%H:%M:%S}・已跑 {elapsed:.1f} 分鐘{'・push：' + STATE['push'] if STATE['push'] else ''}</div>
<div class="bar"><div style="width:{done * 100 // total}%"></div></div>
<table>{''.join(rows)}</table>
<div class="legend">圓點依序：{'→'.join(STAGES)}</div></body></html>"""
    PROGRESS.write_text(page, encoding="utf-8")


def update(ticket, **kw):
    info = STATE["tickets"][ticket]
    info.update(kw)
    if STATE["current"] == ticket and info.get("t0"):
        info["secs"] = time.time() - info["t0"]
    write_progress()


def tests_note(line, ticket):
    """verify.py 的結果行轉成成果頁的測試數。跨票回歸印出的是別張票的結果，不算這張票的。"""
    m = TESTS.search(line)
    if m and m[1] == ticket:
        return f"{m[3]}（{'通過' if m[2] == 'pass' else '未通過'}）"
    return None


def watch(proc, ticket, script):
    """Read continuously while keeping progress alive even for silent child processes."""
    lines = queue.Queue()

    def read():
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=read, daemon=True).start()
    last = time.monotonic()
    try:
        while True:
            try:
                line = lines.get(timeout=STATE.get("heartbeat", 15))
            except queue.Empty:
                label = f"基準回歸 {script}"
                if ticket:
                    update(ticket)
                    label = f"{ticket} {STATE['tickets'][ticket]['stage']}"
                print(f"[心跳] {label}，已 {time.monotonic()-last:.0f} 秒無輸出", flush=True)
                continue
            if line is None:
                return
            last = time.monotonic()
            yield line
    except BaseException:
        terminate(proc)
        raise


def run(script, *args):
    with VERIFY_OUTPUT:
        print(f"\n$ python scripts/{script} {' '.join(args)}", flush=True)
    proc = subprocess.Popen([sys.executable, "-u", str(ROOT / "scripts" / script), *args], cwd=ROOT,
                            env={**os.environ, "PYTHONIOENCODING": "utf-8", "AI_FLOW_TICKET": args[0] if args else ""},
                            start_new_session=os.name != "nt",
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    ticket = STATE["current"]
    for line in watch(proc, ticket, script):
        with VERIFY_OUTPUT:
            sys.stdout.write(line)
        if ticket is None:
            continue
        for pattern, stage in MARKERS:
            m = pattern.search(line)
            if m:
                kw = {"stage": stage}
                if stage == "實作":
                    kw["round"] = int(m.group(1))
                update(ticket, **kw)
        note = tests_note(line, ticket)
        if note:
            update(ticket, tests=note)
    return proc.wait()


def record(row):
    with open(RECORD, "a", encoding="utf-8", newline="\n") as f:
        f.write(row + "\n")
    git("add", "--", RECORD.relative_to(ROOT).as_posix(), cwd=ROOT)
    git("commit", "-q", "-m", f"docs: 授權紀錄 {row.split('|')[3].strip()}",
        "--", RECORD.relative_to(ROOT).as_posix(), cwd=ROOT)


def has_feat_commit(ticket):
    return bool(git("log", "--format=%h", f"--grep=^feat: {ticket} ", cwd=ROOT))


def is_locked(ticket):
    return git("tag", "-l", f"accept/{ticket}", cwd=ROOT) == f"accept/{ticket}"


def pending_tickets(cfg):
    """tickets/ 裡還沒有 feat commit 的票，依編號由小到大。"""
    sample = ticket_path("T0", cfg)
    found = [p.stem for p in sample.parent.glob(f"*{sample.suffix}") if re.fullmatch(TICKET_ID, p.stem)]
    return [t for t in sorted(found, key=lambda t: int(t[1:])) if not has_feat_commit(t)]


def selected_tickets(named, pending, cfg):
    """指令列列出的票在前，--pending 再補上其餘未完成的票。"""
    return named + [t for t in (pending_tickets(cfg) if pending else []) if t not in named]


def preflight(tickets, cfg):
    """驗證選定順序，批次外的依賴必須已有 feat commit。
    批次內未完成的票必須寫依賴欄（沒有前置就寫「依賴: 無」）；已有 feat commit 的舊票缺欄視為無。"""
    if len(set(tickets)) != len(tickets):
        raise SystemExit("同一張 ticket 只能在里程碑清單出現一次")
    dependencies = {}
    for ticket in tickets:
        if not re.fullmatch(TICKET_ID, ticket):
            raise SystemExit(f"無效的 ticket 編號：{ticket}")
        path = ticket_path(ticket, cfg)
        if not path.is_file():
            raise SystemExit(f"找不到 {path}：開場要先把 ticket 寫好")
        header = path.read_text(encoding="utf-8").split("\n## ", 1)[0]
        try:
            acceptance_policy.risk(header)
        except ValueError as exc:
            raise SystemExit(f"{ticket} {exc}")
        declarations = re.findall(r"^依賴[：:]([^\n]*)$", header, re.MULTILINE)
        if len(declarations) > 1:
            raise SystemExit(f"{ticket} 的依賴欄只能寫一行")
        if not declarations and not has_feat_commit(ticket):
            raise SystemExit(f"{ticket} 缺少依賴欄：在標題下寫「依賴: 無」或「依賴: T13, T14」")
        value = declarations[0].strip() if declarations else "無"
        refs = [] if value == "無" else re.split(r"\s*[,，]\s*", value)
        if any(not re.fullmatch(TICKET_ID, dep) for dep in refs) or len(set(refs)) != len(refs):
            raise SystemExit(f"{ticket} 的依賴格式有誤：請填「無」或用逗號分隔 ticket 編號")
        for dep in refs:
            if dep in tickets:
                if dep not in dependencies:
                    raise SystemExit(f"{ticket} 的依賴 {dep} 必須排在它之前，且不得循環依賴")
            elif not ticket_path(dep, cfg).is_file() or not has_feat_commit(dep):
                raise SystemExit(f"{ticket} 的批次外依賴 {dep} 尚未完成")
        dependencies[ticket] = refs
    return dependencies


def pending_test_action(ticket, test_path, cfg):
    """還沒鎖定、測試檔已經存在時，回傳 write_acceptance.py 要帶的旗標，或 "lock"、"check"。

    lock     規格檢查已通過，之後 ticket 與測試都沒改：直接鎖定，不重問 verifier。
    --fix    上次規格檢查只擋在測試本身，之後都沒改：請 verifier 依問題清單修正。
    票面改變時重新審查，保留既有測試。
    check    其他情況（例如手寫的測試）：只做規格檢查，不動測試。
    """
    spec_file = ROOT / "verdicts" / f"{ticket}.spec.json"
    if spec_file.is_file():
        spec = json.loads(spec_file.read_text(encoding="utf-8"))
        if spec.get("tests") == [test_path] and spec.get("fingerprint") == spec_fingerprint(ticket, [test_path], cfg):
            if spec["verdict"] == "pass":
                return "lock"
            return "--fix" if rewrite_feedback(spec) else "check"
    return "check"


def baseline_failures():
    """開跑前逐票跑已完成票（已鎖定且有 feat commit）的鎖定測試。回傳沒通過的票。

    本機執行、不呼叫模型。這裡不過，代表環境缺套件或既有功能已經壞了；
    繼續跑只會讓新票在跨票回歸白白用掉三輪實作。
    """
    tags = git("tag", "-l", "accept/*", cwd=ROOT).split()
    finished = [t.split("/", 1)[1] for t in tags if has_feat_commit(t.split("/", 1)[1])]
    codes = map_checks(lambda t: run("verify.py", t, "--no-write"), finished)
    for code in codes:
        if code in ERRORS:
            raise SystemExit(code)
    return [t for t, code in zip(finished, codes, strict=True) if code != 0]


def checked_baseline():
    error = project_test_error(ROOT)
    if error:
        print(error, flush=True)
        return ["tests/"]
    return baseline_failures()


def push_with_catch_up(tickets=None, *, full=False):
    try:
        return _delivery.push(ROOT, checked_baseline, tickets, full)
    except (SystemExit, ValueError, OSError) as exc:
        return False, f"推送未確認：{exc}"


def commit_reports(paths, kind, milestone, tickets):
    files = [p.relative_to(ROOT).as_posix() for p in paths]
    title = f"docs: AI-Flow {kind} {milestone} {','.join(tickets)}"
    git("add", "--", *files, cwd=ROOT)
    git("commit", "-q", "-m", title, "--", *files, cwd=ROOT)


def deliver_reports(tickets, milestone, summary):
    ok, note = push_with_catch_up(tickets, full=True)
    if not ok:
        return False, note
    # 第一階段成功後才寫入證據。第二次只補送報告的狀態與成功紀錄。
    sha = git("rev-parse", "HEAD", cwd=ROOT)
    branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=ROOT)
    status = f"成果已核對 {sha}"
    content = summary.read_text(encoding="utf-8")
    marker = " · push 待核對" if " · push 待核對" in content else " · push 未授權"
    if marker not in content:
        return False, "成果頁狀態不符，請人工確認"
    summary.write_text(content.replace(marker, " · push " + status, 1), encoding="utf-8")
    with RECORD.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"| {date.today()} | {', '.join(tickets)} | push 到 {branch}（autopilot 自動） | "
                f"開場授權涵蓋，全部 ticket 通過，{status} |\n")
    commit_reports([summary, RECORD], "receipt", milestone, tickets)
    synced, final = push_with_catch_up(tickets, full=True)
    if not synced:
        return False, f"{status}，收尾未同步：{final}"
    return True, f"{note}，授權紀錄與報告已核對"


def retry_delivery(cfg, tickets, *, full=False, milestone=None, on_result=None):
    """沒有新票時，補推已完成的票。沒有 --push 就不會進入。"""
    if flow_worktree_changes():
        raise SystemExit("工作目錄有未 commit 的變動，不能補推")
    if tickets:
        preflight(tickets, cfg)
    else:
        folder = ticket_path("T0", cfg).parent
        tickets = [p.stem for p in folder.glob("*.md") if re.fullmatch(TICKET_ID, p.stem)]
    if not all(has_feat_commit(t) for t in tickets):
        raise SystemExit("仍有未完成的票，不能補推")
    if checked_baseline():
        raise SystemExit("基準回歸失敗，不補推")
    if flow_worktree_changes():
        raise SystemExit("基準回歸期間工作區有變動，不補推")
    if full:
        title = git("log", "-1", "--first-parent", "--no-merges", "--format=%s", cwd=ROOT)
        pending = re.fullmatch(r"docs: AI-Flow reports ([\w-]+) (T\d+(?:,T\d+)*)", title)
        if pending:
            batch = pending[2].split(",")
            if not set(batch) <= set(tickets) or (milestone and milestone != pending[1]):
                raise SystemExit("待收尾的里程碑與本次授權不符")
            summary = ROOT / "reports" / f"里程碑成果-{pending[1]}.md"
            decisions = ROOT / "reports" / f"決定清單-{pending[1]}.md"
            paths = [p.relative_to(ROOT).as_posix() for p in (summary, decisions)]
            if git("status", "--porcelain", "--", *paths, cwd=ROOT):
                raise SystemExit("本機報告有未提交變動，請確認後再補推")
            ok, note = deliver_reports(batch, pending[1], summary)
            print("補推", note)
            return 0 if ok else 1
    ok, note = push_with_catch_up(tickets, full=full)
    if on_result:
        on_result(tickets, note)
    print("補推", note)
    return 0 if ok else 1


PROBE_TOKEN = "AIFLOW-PROBE-OK"
PROBE_TIMEOUT = 180


def agent_failures(cfg):
    """開跑前對這批用到的每個 agent 各送一個短 prompt，回傳 [(角色, 原因)]；都正常時回傳空清單。

    登入過期、額度用完、CLI 沒裝，都會在這裡先被擋下，不會等到寫測試或實作到一半才失敗。
    只檢查回覆裡有沒有指定的字串，不要求格式，所以把結果包成 JSON 的 CLI 也能通過。
    """
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        prompt_file = Path(tmp) / "probe.md"
        prompt_file.write_text(f"這是連線測試，不需要讀任何檔案。請只回覆這一串字：{PROBE_TOKEN}", encoding="utf-8")
        groups = {}  # 同一個 agent 擔任多個角色時只探測一次
        for role in ("implementer", "tester", "verifier"):
            if role in cfg["roles"]:
                groups.setdefault(cfg["roles"][role], []).append(role)
        for agent, names in groups.items():
            role, name = names[0], f"{'、'.join(names)}（{agent}）"
            try:
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "run_agent.py"), role, str(prompt_file),
                     "--probe-timeout", str(PROBE_TIMEOUT - 10)],
                    cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace",
                    stdin=subprocess.DEVNULL, timeout=PROBE_TIMEOUT)
            except subprocess.TimeoutExpired:
                failures.append((name, f"{PROBE_TIMEOUT} 秒內沒有回應"))
                continue
            output = (result.stdout or "") + (result.stderr or "")
            if result.returncode != 0:
                failures.append((name, f"exit {result.returncode}：{output.strip()[-500:]}"))
            elif PROBE_TOKEN not in output:
                failures.append((name, f"回覆裡沒有 {PROBE_TOKEN}：{output.strip()[-500:]}"))
    return failures


def shelve_attempt(ticket, reason="未通過的實作"):
    """把未通過的票留在工作區的改動存成 wip/<ticket> 分支，再把工作區還原成 HEAD，下一張票才能開始。

    run_ticket.py 開始前已確認工作區乾淨，所以這時的改動都來自這張票的實作。
    用暫存 index 建 commit，不切換分支、不動目前的 index；verdicts/ 與流程報告不算改動，留在原地。
    """
    paths = flow_worktree_changes()
    if not paths:
        return "工作區沒有留下改動"
    branch = f"wip/{ticket}"
    suffix = 1
    while git("branch", "--list", branch, cwd=ROOT):
        suffix += 1
        branch = f"wip/{ticket}-{suffix}"
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for args in (["read-tree", "HEAD"], ["add", "--", *paths]):
            subprocess.run(["git", *args], cwd=ROOT, env=env, check=True, capture_output=True)
        tree = subprocess.run(["git", "write-tree"], cwd=ROOT, env=env, check=True, capture_output=True,
                              encoding="utf-8").stdout.strip()
    commit = git("commit-tree", tree, "-p", "HEAD", "-m", f"wip: {ticket} {reason}（autopilot 保存）", cwd=ROOT)
    git("update-ref", "-m", f"autopilot: {ticket} {reason}", f"refs/heads/{branch}", commit, "", cwd=ROOT)
    in_head = [p for p in paths if git("ls-tree", "--name-only", "HEAD", "--", p, cwd=ROOT)]
    added = [p for p in paths if p not in in_head]
    if added:
        git("rm", "-q", "--cached", "--ignore-unmatch", "--", *added, cwd=ROOT)
        for path in added:
            (ROOT / path).unlink(missing_ok=True)
    if in_head:
        git("checkout", "-q", "HEAD", "--", *in_head, cwd=ROOT)
    if flow_worktree_changes():
        raise SystemExit(f"已保存 {branch}，工作區仍有其他改動，停止執行")
    return f"改動已存到分支 {branch}（{len(paths)} 個檔案），工作區已還原"


def run_ticket_pipeline(ticket, cfg):
    """回傳 (狀態, 說明, exit code)。"""
    if has_feat_commit(ticket):
        return "skipped", "已有 feat commit", 0
    test_path = f"{cfg['verify']['locked_paths'][0]}/test_{ticket.lower()}.py"

    if not is_locked(ticket):
        update(ticket, stage="寫測試")
        action = pending_test_action(ticket, test_path, cfg) if (ROOT / test_path).exists() else ""
        if action == "lock":
            code = 0
        elif action == "check":
            update(ticket, stage="規格檢查")
            code = run("spec_check.py", ticket, test_path)
        else:
            code = run("write_acceptance.py", ticket, *filter(None, [action]))
        if code in ERRORS:
            return "stop", ERRORS[code], code
        if code == 3:
            kept = git("log", "-1", "--format=%h", f"--grep=^test: {ticket} ", cwd=ROOT, check=False)
            kept_note = (f"；測試與空殼的 commit {kept} 保留未還原，由使用者決定修改或還原" if kept else "")
            return "blocked", f"鎖前規格檢查有 blocker，見 verdicts/{ticket}.spec.md{kept_note}", 3
        if code != 0:
            return "stop", f"寫測試或規格檢查失敗（exit {code}）", 1
        update(ticket, stage="鎖定")
        code = run("lock_acceptance.py", ticket, test_path)
        if code in ERRORS:
            return "stop", ERRORS[code], code
        if code != 0:
            return "stop", f"鎖定失敗（exit {code}）", 1
        record(f"| {date.today()} | {ticket} | 鎖定（autopilot 自動） | 開場授權涵蓋；規格檢查 0 blocker |")

    code = run("run_ticket.py", ticket)
    if code in ERRORS:
        return "stop", ERRORS[code], code
    if code == 3:
        return "blocked", f"鎖定後實作或審查回報規格問題，見 verdicts/ 與執行輸出；{shelve_attempt(ticket)}", 3
    if code == HELD:
        return "held", ("單一 AI 模式不完成高風險票。機械驗收與回歸已通過，換回其他家審查後重跑本票即可補審；"
                        + shelve_attempt(ticket, HELD_REASON)), 3
    if code == 4:
        return "failed", f"3 輪實作都沒通過；{shelve_attempt(ticket)}", 1
    if code != 0:
        return "stop", f"實作驗收沒通過（exit {code}）", 1
    solo = cfg.get("_solo")
    return "done", "verify＋review pass，已 commit" + (f" · 同一家 AI 審查（{solo}）" if solo else ""), 0


def section(text, heading):
    pattern = rf"^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)"
    match = re.search(pattern, text, re.MULTILINE | re.DOTALL)
    return match[1].strip() if match else ""


def bullet_count(text):
    """Markdown 段落裡頂層清單項目的數量。"""
    return len(re.findall(r"^- ", text, re.MULTILINE))


def assumptions_of(ticket_text):
    """ticket 的 assumptions 段落；還是範本的提示文字（以「（」開頭）時視為沒有填。"""
    text = section(ticket_text, "assumptions")
    return "" if text.startswith("（") else text


def keep_manual(path):
    """不是 autopilot 產生的同名報告（例如手寫的）改名保留，不覆寫。回傳改名後的路徑或 None。"""
    if not path.exists() or path.read_text(encoding="utf-8").startswith(REPORT_MARK):
        return None
    n = 1
    while True:
        target = path.with_name(f"{path.stem}-先前{'' if n == 1 else n}{path.suffix}")
        if not target.exists():
            path.rename(target)
            return target
        n += 1


def write_reports(milestone, cfg, elapsed):
    reports = ROOT / "reports"
    reports.mkdir(exist_ok=True)
    summary = reports / f"里程碑成果-{milestone}.md"
    decisions = reports / f"決定清單-{milestone}.md"
    order = STATE["order"]
    rows = STATE["tickets"]
    passed = sum(rows[t]["status"] in PASS for t in order)
    summary_lines = [f"# {milestone} 里程碑成果", "",
                     f"{date.today()} · 完成 {passed}/{len(order)} 張 · 耗時 {elapsed:.1f} 秒 · push {STATE['push']}", "",
                     "| Ticket | 結果 | 本票鎖定測試（verify.py Txx） | 耗時（秒） | 說明 |",
                     "|---|---|---|---:|---|"]
    previous = decisions.read_text(encoding="utf-8") if decisions.exists() else ""
    selected = set(re.findall(r"^- \[[xX]\] (T\d+)$|^- \[[xX]\] (T\d+)（", previous, re.MULTILINE))
    selected = {a or b for a, b in selected}
    reviewed = set(re.findall(r"^- \[[xX]\] (T\d+ 的(?:待回答問題|規格自動修正))", previous, re.MULTILINE))
    kept = [k for k in (keep_manual(summary), keep_manual(decisions)) if k]
    checklist = [f"# {milestone} 決定清單", "", "## 重跑勾選", "",
                 "勾選後在對話確認下一批範圍。若要改動已完成的功能，另開追蹤票。", ""]
    details = []
    pending = []  # (ticket, 成果頁說明, 過目項目, 項目補充)：流程沒停下來、要使用者事後過目的事
    for ticket in order:
        info = rows[ticket]
        status = info["status"]
        path = ticket_path(ticket, cfg)
        link = f"[{ticket}](../{path.relative_to(ROOT).as_posix()})"
        note = " ".join(info.get("note", "").split()).replace("|", "\\|")
        spec = ROOT / "verdicts" / f"{ticket}.spec.md"
        if spec.exists():
            note += f"（[規格檢查](../verdicts/{spec.name})）"
        ticket_text = path.read_text(encoding="utf-8")
        questions = section(spec.read_text(encoding="utf-8"), "需要你回答") if spec.exists() else ""
        if status == "done" and bullet_count(questions):
            n = bullet_count(questions)
            pending.append((ticket, f"{n} 個待回答問題", f"{ticket} 的待回答問題", f"（{n} 個）"))
            note += f" · {n} 個待回答問題，實作已自行假設，待你過目"
        fixes = section(ticket_text, FIX_LOG_HEADING[3:])
        if status != "skipped" and fixes:
            pending.append((ticket, "驗收標準已自動修正", f"{ticket} 的規格自動修正", ""))
            note += " · 驗收標準已由流程自動修正，待你過目"
        tests = info.get("tests") or "未執行"
        if (ROOT / ".cache/ai-flow/history.sqlite3").exists():
            version = flow_history.version(ticket_text, cfg.get("spec", {}).get("criteria_heading", "## 驗收標準"))
            note += " · " + flow_history.totals(ROOT, ticket, version)
        summary_lines.append(f"| {link} | {LABELS[status]} | {tests} | {info['secs']:.1f} | {note} |")
        checked = "x" if ticket in selected else " "
        hint = "" if status in PASS else f"（{LABELS[status]}）"
        checklist.append(f"- [{checked}] {ticket}{hint}")
        own = section(ticket_text, "自行決定")
        details.extend([f"## {link}", "", "### 自行決定", "", own or "無紀錄。", "",
                        "### 規格檢查參考問題", "", questions or "無紀錄。", ""])
        if status != "skipped" and fixes:
            details.extend(["### 規格自動修正（背景與目標沒有動，只改了驗收標準）", "", fixes, ""])
        if questions:
            details.extend(["### 實作採用的假設", "",
                            assumptions_of(ticket_text) or "實作沒有在 ticket 的 assumptions 記下做法。", ""])
    if pending:
        summary_lines[3:3] = ["待你過目：" + "、".join(f"{t}（{what}）" for t, what in
                                                     dict.fromkeys((t, w) for t, w, _, _ in pending))
                              + "。流程沒有停下來等你，已自行選了做法，"
                              f"請到[決定清單]({decisions.name})對照問題、實作假設與規格修正紀錄。", ""]
        checklist[2:2] = ["## 待你過目", "",
                          "看過下方各票的「實作採用的假設」或「規格自動修正」後勾選。不同意時另開追蹤票。", ""] + [
            f"- [{'x' if key in reviewed else ' '}] {key}{extra}已過目" for _, _, key, extra in pending] + [""]
    summary_lines.extend([
        "", "本票鎖定測試：`verify.py Txx` 只跑該票 `accept/Txx` 記載的測試。",
        "跨票回歸：`run_ticket.py` 在 commit 前逐票跑其他已完成票的 `verify.py --no-write`，"
        "有退步就不 commit。標為「完成」的票都通過了這一關。",
        "", f"[自行決定、參考問題與重跑勾選]({decisions.name})", ""])
    if kept:
        summary_lines.extend(["先前非 autopilot 產生的同名報告已改名保留："
                              + "、".join(f"[{k.name}]({k.name})" for k in kept), ""])
    summary.write_text("\n".join([REPORT_MARK] + summary_lines), encoding="utf-8")
    decisions.write_text("\n".join([REPORT_MARK] + checklist + [""] + details), encoding="utf-8")
    return summary, decisions


def execute(tickets, dependencies, cfg, push, milestone):
    started = cfg.get("_batch_started", time.time())
    STATE.update(started=started, order=tickets, tickets={}, push="未授權" if not push else "未執行",
                 current=None, finished=False)
    for ticket in tickets:
        STATE["tickets"][ticket] = {"stage": "", "status": "pending", "secs": 0.0,
                                    "note": "批次停止，尚未執行"}
    write_progress()

    waits = cfg.get("_waits")
    if waits is None:
        waits = _project.gates(ROOT, cfg, tickets, has_feat_commit)
    exit_code = 0
    for ticket in tickets:
        if ticket in waits:
            update(ticket, status="waiting", stage="等待", note=waits[ticket])
            exit_code = exit_code or 3
            continue
        waiting = [dep for dep in dependencies[ticket]
                   if dep in STATE["tickets"] and STATE["tickets"][dep]["status"] not in PASS]
        if waiting:
            update(ticket, status="dependency", note=f"依賴未通過：{', '.join(waiting)}")
            continue
        print(f"\n################ {ticket} ################", flush=True)
        STATE["current"] = ticket
        update(ticket, status="running", t0=time.time(), stage="寫測試")
        try:
            with ticket_worker(cfg) as current:
                status, note, code = run_ticket_pipeline(ticket, current)
        except (OSError, SystemExit, subprocess.CalledProcessError) as exc:
            reason = exc.code if isinstance(exc, SystemExit) else None
            code = reason if reason in ERRORS else 1
            status, note = "stop", ERRORS.get(code, f"流程失敗：{exc}")
        stage = "完成" if status in PASS else STATE["tickets"][ticket]["stage"]
        update(ticket, status=status, note=note, stage=stage)
        STATE["current"] = None
        if status == "stop":
            exit_code = code
            break
        if status in BLOCKING:
            exit_code = exit_code or code

    ready = exit_code == 0 and all(info["status"] in PASS for info in STATE["tickets"].values())
    if ready and push:
        STATE["push"] = "待核對"
    summary, decisions = write_reports(milestone, cfg, time.time() - started)
    if ready:
        try:
            commit_reports([summary, decisions], "reports", milestone, tickets)
            if push:
                ok, STATE["push"] = deliver_reports(tickets, milestone, summary)
                if not ok:
                    exit_code = 1
        except (OSError, SystemExit, subprocess.CalledProcessError) as exc:
            STATE["push"] = f"收尾失敗，保留現場（{exc}）"
            exit_code = 1
    STATE["finished"] = True
    write_progress()
    print(f"\n里程碑成果：{summary.relative_to(ROOT)}")
    print(f"決定清單：{decisions.relative_to(ROOT)}")
    for ticket, info in STATE["tickets"].items():
        print(f"  {ticket} {LABELS[info['status']]}：{info['note']}")
    print(f"  push：{STATE['push']}")
    return exit_code


def main():
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("tickets", nargs="*")
    parser.add_argument("--quota", action="store_true", help="只查詢模型額度，不執行票或修改 Git")
    parser.add_argument("--pending", action="store_true",
                        help="加上 tickets/ 裡所有還沒完成的票；授權範圍等於當下 tickets/ 的內容")
    parser.add_argument("--milestone", help="報告名稱，預設使用 ticket 編號")
    parser.add_argument("--push", action="store_true")
    add_worker_option(parser)
    args = parser.parse_args()
    cfg = load_config()
    cfg["_worker_override"] = args.worker
    if args.quota:
        if args.tickets or args.pending or args.push or args.milestone or args.worker:
            parser.error("--quota 請單獨使用")
        show_quota([*cfg["roles"].values(), "codex", "gemini"])
        return
    STATE["heartbeat"] = seconds(cfg, "heartbeat_seconds", 15)
    seconds(cfg, "timeout_seconds", 900)
    args.tickets = selected_tickets(args.tickets, args.pending, cfg)
    if args.push and (args.pending or args.tickets) and all(has_feat_commit(t) for t in args.tickets):
        sys.exit(retry_delivery(cfg, args.tickets, full=True, milestone=args.milestone))
    if not args.tickets:
        if args.pending:
            print("tickets/ 裡沒有未完成的票")
            return
        parser.error("請列出要跑的 ticket，或加 --pending")
    if args.pending:
        print("--pending 這次要跑：" + "、".join(args.tickets), flush=True)
    milestone = args.milestone if args.milestone is not None else "-".join(args.tickets)
    if not re.fullmatch(r"[\w-]+", milestone):
        parser.error("里程碑名稱只能使用文字、數字、底線與連字號")
    dependencies = preflight(args.tickets, cfg)
    with ticket_worker(cfg, quiet=True):
        pass  # 配置沒確認就在跑測試、呼叫模型與寫入 Git 之前結束
    dirty = flow_worktree_changes()
    if dirty:
        raise SystemExit("工作目錄有未 commit 的變動，請先處理：\n  " + "\n  ".join(dirty))

    cfg["_batch_started"] = time.time()
    print("開跑前基準回歸：tests/ 與已完成票的鎖定測試", flush=True)
    broken = checked_baseline()
    if broken:
        raise SystemExit("開跑前基準回歸沒過，還沒呼叫任何模型：" + "、".join(broken)
                         + "\n先看上面的 pytest 輸出。常見原因是這台電腦缺套件（用 uv sync 後以 uv run 執行），"
                         "或既有功能已經退步。")

    if any(k in cfg for k in ("learning", "jobs", "handoff")):
        waits = cfg["_waits"] = _project.gates(ROOT, cfg, args.tickets, has_feat_commit)
        held = set(waits)
        for t in args.tickets:
            if held.intersection(dependencies[t]):
                held.add(t)
        if waits and all(t in held or has_feat_commit(t) for t in args.tickets):
            sys.exit(execute(args.tickets, dependencies, cfg, args.push, milestone))
    print("開跑前檢查：各角色的 CLI 能不能用", flush=True)
    with ticket_worker(cfg) as current:
        if cfg.get("runtime", {}).get("show_quota", False):
            show_quota(current["roles"].values())
        unavailable = agent_failures(current)
    if unavailable:
        raise SystemExit("模型 CLI 無法使用，還沒開始任何 ticket：\n"
                         + "\n".join(f"- {name}：{reason}" for name, reason in unavailable)
                         + "\n常見原因是登入過期（重新執行該 CLI 的登入指令）或額度用完。")

    record(f"| {date.today()} | {', '.join(args.tickets)} | autopilot 開始 | 開場授權：自動鎖定（0 blocker 時）、"
           f"自動 commit、{'全部通過後 push' if args.push else '不 push'} |")
    sys.exit(execute(args.tickets, dependencies, cfg, args.push, milestone))


if __name__ == "__main__":
    main()
