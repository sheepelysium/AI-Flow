"""各流程腳本共用的工具。只用 Python 標準庫（需 3.11+）。"""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from threading import Lock
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import roles
from runtime import ERRORS, classify


VERIFY_OUTPUT = Lock()


def map_checks(check, tickets):
    """只平行化獨立的 verify.py --no-write。回傳順序與票序相同。"""
    verify = load_config().get("verify", {}) if (ROOT / "ai-flow.toml").is_file() else {}
    value = os.environ.get("AI_FLOW_JOBS", str(verify.get("jobs", 1)))
    if verify.get("hidden_tests_dir"):
        value = "1"
    if value not in ("1", "2", "3", "4"):
        raise SystemExit("AI_FLOW_JOBS 須為 1 到 4")
    if len(tickets) < 2 or value == "1":
        return [check(ticket) for ticket in tickets]
    with ThreadPoolExecutor(max_workers=int(value)) as pool:
        return list(pool.map(check, tickets))


def project_test_error(root):
    """Lite 票沒有 accept tag。完整流程也要驗 tests/，先失敗就不用再等逐票回歸。"""
    if not (root / "tests").is_dir() or not any((root / "tests").rglob("*.py")):
        return ""
    try:
        cmd = [sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"]
        config = root / "ai-flow.toml"
        learning = config.is_file() and tomllib.loads(config.read_text(encoding="utf-8")).get("learning")
        with tempfile.TemporaryDirectory() as tmp:
            junit = Path(tmp) / "tests.xml"
            if learning:
                cmd = [sys.executable, str(root / "scripts" / "_baseline.py")]
            else:
                cmd.append(f"--junitxml={junit}")
            result = subprocess.run(cmd, cwd=root, capture_output=True, encoding="utf-8", errors="replace",
                                    env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=600)
            try:
                failures = junit_failures(junit) if result.returncode == 1 else []
            except (OSError, ET.ParseError):
                failures = []  # 診斷失敗仍保留原始的 pytest 退出碼與錯誤
    except subprocess.TimeoutExpired:
        print("tests/ 執行逾時（600 秒）", file=sys.stderr)
        raise SystemExit(124)
    waiting = re.search(r"^WAITING_FOR_LEARNER=(\d+)$", result.stdout, re.M)
    if waiting:
        print(f"有 {waiting[1]} 項人工練習待完成，僅一般回歸通過")
    if result.returncode:
        summary = failure_summary(failures) or (result.stdout + result.stderr)[-1500:]
        return f"tests/ 沒有全部通過（exit {result.returncode}）\n" + summary
    return ""


def git_bytes(*args, cwd=None, check=True) -> bytes:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True)
    if check and result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失敗：{result.stderr.decode('utf-8', 'replace')}")
    return result.stdout


def git(*args, cwd=None, check=True) -> str:
    return git_bytes(*args, cwd=cwd, check=check).decode("utf-8", "replace").strip()


def _find_root() -> Path:
    """專案根目錄：在 git repo 裡用 git 的 toplevel；不在 repo 裡（例如 verify.py 的暫存沙箱只複製檔案、
    沒有 .git）時退回腳本所在專案目錄，讓 import 本模組不會中斷。真正要用 git 的指令仍會照常報錯。"""
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True)
    if result.returncode == 0:
        return Path(result.stdout.decode("utf-8", "replace").strip())
    return Path(__file__).resolve().parents[1]


ROOT = _find_root()


def flow_worktree_changes():
    """列出可能混入 ticket commit 的改動，略過流程自己產生的報告。"""
    entries = iter(git_bytes("status", "--porcelain", "-uall", "-z", cwd=ROOT)
                   .decode("utf-8").split("\0"))
    paths = []
    for entry in filter(None, entries):
        path = entry[3:]
        if "R" in entry[:2] or "C" in entry[:2]:
            paths.extend((path, next(entries)))
        elif not path.startswith("verdicts/") and not (
            entry[:2] in ("??", " M")
            and re.fullmatch(r"reports/(?:(?:里程碑成果|決定清單)-[\w-]+|lite-T\d+|待決定)\.md", path)
        ):
            paths.append(path)
    return paths


def load_config():
    with open(ROOT / "ai-flow.toml", "rb") as f:
        cfg = tomllib.load(f)
    worker = os.environ.get("AI_FLOW_TICKET_WORKER")
    if worker:
        if worker not in ("claude", "codex", "copilot"):
            raise SystemExit("未知的實作者：" + worker)
        cfg["roles"]["implementer"] = worker
    return roles.apply(cfg, ROOT)


def add_worker_option(parser, lite=False):
    choices = ("claude", "codex") if lite else ("claude", "codex", "copilot")
    parser.add_argument("--worker", choices=choices,
                        help="本批固定實作者。省略時每票讀取 git config --local aiFlow.worker")


@contextmanager
def ticket_worker(cfg, quiet=False):
    """在票與票之間切換，子程序與重試沿用同一個實作者。每次都重新檢查角色與確認狀態。"""
    if "_worker_override" not in cfg:
        yield cfg
        return
    solo = cfg.get("_solo", "")
    if solo and cfg["_worker_override"] not in (None, "", solo):
        print(f"目前是單一 AI 模式（{solo}），不能指定 --worker {cfg['_worker_override']}", file=sys.stderr)
        raise SystemExit(roles.INVALID)
    worker = solo or cfg["_worker_override"] or git("config", "--local", "--get", "aiFlow.worker",
                                            cwd=ROOT, check=False) or cfg["roles"].get("implementer", "claude")
    if worker not in ("claude", "codex", "copilot"):
        raise SystemExit(f"無效的 aiFlow.worker：{worker}")
    current = dict(cfg, roles=dict(cfg.get("_roles", cfg["roles"]), implementer=worker))
    current["roles"], notes = roles.resolve(current, solo)
    roles.require(current, ROOT, lite=cfg.get("_lite", False))
    previous = os.environ.get("AI_FLOW_TICKET_WORKER")
    os.environ["AI_FLOW_TICKET_WORKER"] = worker
    try:
        if not quiet:
            print(f"實作 {worker} / 檢查 {current['roles']['verifier']}" + ("（單一 AI 模式）" if solo else ""), flush=True)
            for note in notes:
                print(f"  {note}", flush=True)
        yield current
    finally:
        if previous is None:
            os.environ.pop("AI_FLOW_TICKET_WORKER", None)
        else:
            os.environ["AI_FLOW_TICKET_WORKER"] = previous


def tag_name(ticket):
    return f"accept/{ticket}"


def read_lock(ticket):
    """讀取鎖定 tag 的資訊。tag 必須是 annotated，訊息是 JSON。"""
    tag = tag_name(ticket)
    if git("tag", "-l", tag, cwd=ROOT) != tag:
        raise SystemExit(f"找不到鎖定 tag {tag}，請先執行 lock_acceptance.py {ticket}")
    message = git("tag", "-l", "--format=%(contents)", tag, cwd=ROOT)
    try:
        lock = json.loads(message)
    except json.JSONDecodeError:
        raise SystemExit(f"{tag} 不是 lock_acceptance.py 建立的 annotated tag")
    lock["tag"] = tag
    lock["commit"] = git("rev-list", "-n", "1", tag, cwd=ROOT)
    return lock


def export_from_ref(ref, paths, dest):
    """把 ref 裡的 paths 解到 dest，先刪掉 dest 裡原有的同名路徑。"""
    for p in paths:
        target = dest / p
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
    data = git_bytes("archive", "--format=tar", ref, "--", *paths, cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")


def copy_worktree(dest):
    """複製工作目錄中「已追蹤 + 未追蹤但未被忽略」的檔案，不帶快取與忽略檔。"""
    listing = git_bytes("ls-files", "-co", "--exclude-standard", "-z", cwd=ROOT)
    for rel in filter(None, listing.decode("utf-8").split("\0")):
        src = ROOT / rel
        if not src.is_file():
            continue  # 已追蹤但在工作目錄被刪除
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def run_pytest(workdir, tests, cfg, junit_path):
    """在 workdir 用鎖定的設定檔跑 pytest，回傳 (exit_code, 指令, 完整輸出)。"""
    verify_cfg = cfg["verify"]
    cmd = [
        sys.executable, "-m", "pytest",
        "-c", verify_cfg["pytest_config"],
        "--rootdir", ".",
        "--confcutdir", verify_cfg["locked_paths"][0],
        "-p", "no:cacheprovider",
        f"--junitxml={junit_path}",
        *tests,
    ]
    env = dict(os.environ)
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(name, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join(str(workdir / p) for p in verify_cfg["pythonpath"])
    try:
        result = subprocess.run(
            cmd, cwd=workdir, env=env, capture_output=True,
            encoding="utf-8", errors="replace", timeout=verify_cfg["timeout_seconds"],
        )
        code, output = result.returncode, result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        code, output = 124, f"逾時（{verify_cfg['timeout_seconds']} 秒）"
    return code, " ".join(cmd[1:]), output


def junit_failures(path):
    """僅供公開測試定位。保留參數化名稱，不把整段 traceback 或擷取的 stdout 送回模型。"""
    if not path.is_file():
        return []
    rows = []
    for case in ET.parse(path).iter("testcase"):
        for problem in case:
            if problem.tag not in ("failure", "error"):
                continue
            parts = case.get("classname", "").split(".")
            module = next((i for i in reversed(range(len(parts)))
                           if parts[i].startswith("test_") or parts[i].endswith("_test")), len(parts)-1)
            file = case.get("file") or "/".join(parts[:module+1]) + ".py"
            node = "::".join([file.replace("\\", "/"), *parts[module+1:], case.get("name", "")])
            locations = re.findall(r"^([^\n]+?\.py:\d+):", problem.text or "", re.M)
            message = " ".join(problem.get("message", "").split())[:240]
            rows.append(dict(node=node, kind=problem.tag, message=message,
                             location=locations[-1] if locations else ""))
    return rows


def failure_summary(rows):
    """保留 pytest 的 FAILED/ERROR 前綴，讓 Lite 仍只修明確的斷言失敗。"""
    lines = []
    for row in rows:
        label = "FAILED" if row["kind"] == "failure" else "ERROR"
        where = f" ({row['location']})" if row["location"] else ""
        lines.append(f"{label} {row['node']} - {row['message']}{where}")
    return "\n".join(lines)


def parse_junit(junit_path):
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    if not Path(junit_path).exists():
        return counts
    root = ET.parse(junit_path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    for suite in suites:
        for key in counts:
            counts[key] += int(suite.get(key, 0))
    return counts


def ticket_path(ticket, cfg):
    return ROOT / cfg["spec"]["ticket_path"].format(ticket=ticket)


def criterion_numbers(ticket_text, heading):
    """只讀驗收標準段落的頂層編號，排除後續段落的清單。"""
    match = re.search(rf"^{re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)",
                      ticket_text, re.MULTILINE | re.DOTALL)
    return re.findall(r"^([1-9]\d*)[.)][ \t]+", match[1], re.MULTILINE) if match else []


def precheck_cases(junit_path, criteria, module=None):
    """實作前的機械檢查：每條標準都有實際執行的 test_c<編號>_，而且沒有任何測試已經通過。

    write_acceptance.py（產生測試時）與 lock_acceptance.py（鎖定時）共用，
    所以不管測試檔是怎麼來的，鎖定前都躲不掉這一關。
    module 有給就只看該測試模組（例如 test_t16）的案例，同時被鎖定的舊票測試不算在內。
    回傳 (錯誤訊息清單, 納入檢查的案例數)。
    """
    cases = ET.parse(junit_path).findall(".//testcase") if Path(junit_path).exists() else []
    if module:
        cases = [case for case in cases if module in case.get("classname", "").split(".")]
    errors = []
    if not cases:
        errors.append("沒有收集到這張票的驗收測試" + (f"（模組 {module}）" if module else ""))
    broken = [case.get("name", "") for case in cases
              if case.find("skipped") is not None or case.find("error") is not None]
    if broken:
        errors.append("下列測試被 skip 或在執行前就出錯：" + "、".join(broken))
    executed = [case for case in cases if case.get("name", "") not in broken]
    missing = [f"test_c{number}_" for number in criteria
               if not any(case.get("name", "").startswith(f"test_c{number}_") for case in executed)]
    if missing:
        errors.append("缺少實際執行的驗收測試：" + "、".join(missing))
    passed = [case.get("name", "") for case in executed if case.find("failure") is None]
    if passed:
        errors.append("下列測試在實作前就通過（專案只有既有程式與新增空殼），請重寫讓它們能抓到缺漏：\n"
                      + "\n".join(f"- {name}" for name in passed))
    return errors, len(cases)


def spec_fingerprint(ticket, tests, cfg):
    """ticket 與測試檔內容的雜湊。規格檢查之後只要其中一個檔案被改過，雜湊就會不同。"""
    files = [ticket_path(ticket, cfg)]
    for test in tests:
        target = ROOT / test.split("::")[0]
        if target.is_dir():
            files += sorted(f for f in target.rglob("*")
                            if f.is_file() and "__pycache__" not in f.parts)
        else:
            files.append(target)
    digest = hashlib.sha256()
    for f in files:
        digest.update(f.relative_to(ROOT).as_posix().encode("utf-8") + b"\0")
        digest.update(f.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


# 規格檢查的問題類型裡，只有這兩種是「測試寫得不對、ticket 不用改」，可以退回 verifier 重寫
TEST_SIDE_ISSUES = {"test_vs_criterion", "untested_criterion"}
# 驗收標準和背景與目標對不上：背景與目標是使用者確認過的，只改驗收標準就可能解決
CRITERIA_SIDE_ISSUES = {"goal_vs_criterion", "criterion_vs_criterion", "blind_mismatch"}
FIX_LOG_HEADING = "## 規格修正紀錄"


def rewrite_feedback(spec):
    """規格檢查沒過、而且問題全在測試本身時，回傳要交給 verifier 的修正清單；其他情況回傳空字串。

    spec 是 verdicts/<ticket>.spec.json 的內容。只要有任何一個 blocker 牽涉 ticket
    （目標與標準矛盾、標準互相矛盾、與既有文件衝突、與盲寫例子不同），就必須由使用者決定，不能自動重寫。
    """
    from acceptance_policy import needs_user
    if needs_user(spec):
        return ""
    blockers = [i for i in spec["issues"] if i["severity"] == "blocker"]
    untested = [e["criterion"] for e in spec["examples"] if not e["test"].strip()]
    if spec["verdict"] == "pass" or not spec["examples"] or not (blockers or untested):
        return ""
    if any(i["type"] not in TEST_SIDE_ISSUES for i in blockers):
        return ""
    lines = [f"- （{i['where']}）{i['detail']}\n  - 建議：{i['suggestion']}" for i in blockers]
    lines += [f"- 這條驗收標準沒有任何測試在檢查：{criterion}" for criterion in untested]
    return "\n".join(lines)


def criteria_fix_issues(spec):
    """規格檢查的 blocker 都能靠只改驗收標準（加上重寫測試）解決時，回傳要交給 verifier 的清單；否則回傳空字串。

    只要有一個 blocker 牽涉背景與目標以外的東西（與既有文件或其他 ticket 衝突，例如已鎖定的測試），
    或規格檢查沒有任何驗收標準這一側的 blocker，就不自動修。
    """
    from acceptance_policy import needs_user
    if needs_user(spec):
        return ""
    blockers = [i for i in spec["issues"] if i["severity"] == "blocker"]
    if spec["verdict"] == "pass" or not any(i["type"] in CRITERIA_SIDE_ISSUES for i in blockers):
        return ""
    if any(i["type"] not in CRITERIA_SIDE_ISSUES | TEST_SIDE_ISSUES for i in blockers):
        return ""
    return "\n".join(f"- [{i['type']}]（{i['where']}）{i['detail']}\n  - 建議：{i['suggestion']}" for i in blockers)


def extract_json(text):
    """從 agent 的輸出取出 JSON 物件。有些 CLI（例如 agy）會把結果包在 structured_output 裡。"""
    try:
        reply = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        try:
            reply = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            raise SystemExit(f"agent 的輸出不是 JSON：\n{text[-1000:]}")
    if isinstance(reply, dict) and isinstance(reply.get("structured_output"), dict):
        return reply["structured_output"]
    return reply


def ask_agent(role, prompt, schema, cwd=None):
    """請某個角色回答 prompt，回傳符合 schema（相對於專案根目錄的路徑）的 JSON 物件。

    由 run_agent 依實際角色決定傳入 schema 路徑或附加格式說明。
    cwd 用來讓 agent 在別的資料夾執行（例如空資料夾，讓它看不到專案檔案）。
    """
    schema_file = ROOT / schema
    with tempfile.TemporaryDirectory() as tmp:
        prompt_file = Path(tmp) / "prompt.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        cmd = [sys.executable, str(ROOT / "scripts" / "run_agent.py"), role, str(prompt_file),
               "--schema", str(schema_file)]
        if cwd is not None:
            cmd += ["--cwd", str(cwd)]
        result = subprocess.run(cmd, cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        print(f"{role} 執行失敗：{result.stderr}", file=sys.stderr)
        sys.exit(result.returncode if result.returncode in ERRORS else 70)
    try:
        reply = extract_json(result.stdout)
    except SystemExit:
        sys.exit(classify(1, result.stdout))
    if not isinstance(reply, dict):
        sys.exit(70)
    if reply.get("status") in ("ERROR", "error", "FAILED") or reply.get("is_error") is True:
        sys.exit(classify(1, result.stdout))
    return reply
