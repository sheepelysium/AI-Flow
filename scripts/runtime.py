"""Model CLI timeouts, failure codes and read-only subscription probes."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone

ERRORS = {
    70: "模型工具或輸出格式異常，請檢查 CLI 與設定",
    71: "登入失效或權限不足，請確認帳號及授權",
    72: "額度不足或限流，請查詢額度與重置時間",
    73: "連線或服務異常，請稍後再試",
    74: "模型配置未確認或角色衝突，請執行 scripts/init_flow.py",
    124: "執行逾時，請核對工作區及逾時設定",
}


def seconds(cfg, key, default):
    value = cfg.get("runtime", {}).get(key, default)
    if type(value) is not int or value <= 0:
        raise SystemExit(f"runtime.{key} 必須為正整數")
    return value


def classify(code, message):
    """Interpret diagnostic text only for a failed invocation."""
    if code == 124:
        return 124
    patterns = [
        (72, r"quota|rate.limit|usage limit|credit balance|resource.exhausted|too many requests|\b429\b|額度|限流"),
        (71, r"unauthorized|unauthenticated|not logged in|login required|invalid.api.key|token.expired|"
             r"expired.token|authentication failed|sign-in may have ended|auth login|forbidden|\b40[13]\b|登入失效|登入過期"),
        (73, r"timed? out|timeout|connection (reset|refused|failed)|ECONN|EAI_AGAIN|ENOTFOUND|"
             r"network|fetch failed|temporarily unavailable|\b50[0234]\b|連線失敗"),
    ]
    return next((status for status, pattern in patterns if re.search(pattern, message, re.I)), 70)


def terminate(proc):
    # POSIX 先處理整個程序群組。先 poll 回收已退出的 CLI，會漏掉仍占用管線的工具。
    if proc.returncode is not None or (os.name == "nt" and proc.poll() is not None):
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def _stream(proc, payload, timeout, stop_when):
    """同時排空兩個管線。只有主執行緒負責終止子程序，Windows 也可使用。"""
    deadline = time.monotonic() + timeout
    lines = []

    def send():
        try:
            with proc.stdin:
                proc.stdin.write(payload)
        except BrokenPipeError:
            pass  # CLI 可能在讀取提示前就因設定錯誤退出

    def read():
        for line in proc.stdout:
            lines.append(line)
            if stop_when(line):
                return True
        return False

    with ThreadPoolExecutor(max_workers=3) as pool:
        error = pool.submit(proc.stderr.read)
        writer = pool.submit(send)
        try:
            stopped = pool.submit(read).result(timeout)
            if stopped:
                terminate(proc)
            writer.result(max(0, deadline - time.monotonic()))
            err = error.result(max(0, deadline - time.monotonic()))
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            if stopped and (os.name == "nt" or code in (0, -signal.SIGKILL)):
                code = "blocked"
            return code, "".join(lines), err
        except (TimeoutError, subprocess.TimeoutExpired):
            return 124, "".join(lines), ERRORS[124]
        finally:
            terminate(proc)


def invoke(cmd, cwd, payload, timeout, *, stop_when=None):
    proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                            start_new_session=os.name != "nt")
    if stop_when is not None:
        with proc:
            return _stream(proc, payload, timeout, stop_when)
    try:
        out, err = proc.communicate(payload, timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        terminate(proc)
        proc.stdout.close()
        proc.stderr.close()
        return 124, "", ERRORS[124]
    finally:
        terminate(proc)


@contextmanager
def heartbeat(label, interval):
    """在 Lite 等待 CLI 或回歸時顯示存活訊息，結束或例外時一併停止。"""
    stop = threading.Event()
    start = time.monotonic()

    def tick():
        while not stop.wait(interval):
            print(f"[心跳] {label}，已等待 {time.monotonic()-start:.0f} 秒", flush=True)

    thread = threading.Thread(target=tick, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def window_name(minutes):
    return {300: "5h", 10080: "weekly"}.get(minutes, f"{minutes}m")


def codex_limits():
    proc = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, encoding="utf-8", start_new_session=os.name != "nt")
    timer = threading.Timer(10, terminate, (proc,))
    timer.start()
    try:
        for i, (method, params) in enumerate([
                ("initialize", {"clientInfo": {"name": "ai_flow", "version": "1.0"}}),
                ("account/rateLimits/read", {})]):
            print(json.dumps(dict(id=i, method=method, params=params)), file=proc.stdin, flush=True)
            for line in proc.stdout:
                response = json.loads(line)
                if response.get("id") == i:
                    break
            else:
                return []
        data = response["result"]["rateLimits"]
        return [{"window": window_name(w["windowDurationMins"]), "remaining": 100 - w["usedPercent"],
                 "reset": datetime.fromtimestamp(w["resetsAt"], timezone.utc).isoformat() if w.get("resetsAt") else None} for w in (data.get("primary"), data.get("secondary")) if w]
    finally:
        timer.cancel()
        timer.join()
        terminate(proc)
        proc.stdin.close()
        proc.stdout.close()


def gemini_limits():
    code, out, err = invoke(["agy", "usage", "--json"], None, "", 10)
    if code:
        raise ValueError(ERRORS[classify(code, err + out)])
    groups = json.loads(out)["command"]["data"]["groups"]
    return [{"window": bucket["window"], "remaining": bucket["remaining_fraction"] * 100,
             "reset": bucket.get("reset_time")}
            for group in groups if group["name"].lower().startswith("gemini")
            for bucket in group["buckets"]]


def quota_line(name):
    probe = {"codex": codex_limits, "gemini": gemini_limits}.get(name)
    if probe is None:
        return f"{name}：未知（未接額度介面，請在 CLI 查詢）"
    try:
        parts = []
        for item in probe():
            pct = item["remaining"]
            if not 0 <= pct <= 100:
                raise ValueError()
            reset = item.get("reset")
            suffix = ""
            if reset:
                local = datetime.fromisoformat(reset).astimezone()
                suffix = f"（{local:%m/%d %H:%M %z} 重置）"
            parts.append(f"{item['window']} 剩 {pct:.1f}%{suffix}")
        if parts:
            return f"{name}：" + "、".join(parts)
    except (OSError, ValueError, AttributeError, KeyError, IndexError, TypeError, OverflowError) as exc:
        if str(exc) in ERRORS.values():
            return f"{name}：未知（{exc}）"
    return f"{name}：未知（請確認 CLI 版本與登入狀態）"


def show_quota(names):
    for name in dict.fromkeys(n.removesuffix("_review") for n in names):  # 同一帳號只查一次
        print(quota_line(name), flush=True)
