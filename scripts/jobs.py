"""Run explicitly requested local Python jobs outside model sessions."""
import argparse
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import uuid

from _flow import ROOT, git, load_config
from _project import evidence, job_signature, learning_state, local
from runtime import terminate


def directory(root, name):
    if not re.fullmatch(r"[\w-]+", name):
        raise SystemExit("任務名稱錯誤")
    return local(root, f".cache/jobs/{name}")


def store(path, data):
    tmp = path.with_suffix("." + uuid.uuid4().hex)
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def lock(folder):
    handle = (folder / "monitor.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def read(folder):
    path = folder / "state.json"
    if not path.is_file():
        return {"state": "idle"}
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["state"] == "running":
        handle = lock(folder)
        if handle:
            handle.close()
            data["state"] = "interrupted"
    return data


def outputs(root, rule):
    result = {}
    for name in rule.get("outputs", []):
        path = local(root, name)
        if path.is_file():
            stat = path.stat()
            result[name] = [stat.st_size, stat.st_mtime_ns]
    return result


def outcome(root, name, rule):
    data = read(directory(root, name))
    if data["state"] != "success":
        return data["state"]
    if data["signature"] != job_signature(root, rule) or outputs(root, rule) != data["outputs"]:
        return "輸入或成果已變動"
    return "通過"


def validate(name, cfg, rule, resume):
    evidence(ROOT, cfg)
    for key in ("timeout_seconds", "heartbeat_seconds"):
        if type(rule.get(key)) is not int or rule[key] < 1:
            raise SystemExit(f"{key} 必須是正整數")
    for exercise in rule.get("requires", []):
        state = learning_state(ROOT, cfg, exercise, verify=True)
        if state != "通過":
            raise SystemExit(f"{exercise} {state}，不啟動")
    if rule.get("home_only"):
        host = git("config", "--local", "--get", "aiFlow.trainingHost", cwd=ROOT, check=False)
        if not host or host.casefold() != socket.gethostname().casefold():
            raise SystemExit("此機未設定為正式訓練機")
    script = local(ROOT, rule["script"])
    if script.suffix != ".py" or not script.is_file():
        raise SystemExit("找不到 Python 任務")
    cmd = [sys.executable, "-u", str(script), *rule.get("args", [])]
    if resume:
        if not rule.get("resume_args") or not local(ROOT, rule["checkpoint"]).is_file():
            raise SystemExit("任務不支援續跑或缺少 checkpoint")
        cmd.extend(rule["resume_args"])
    elif outputs(ROOT, rule):
        raise SystemExit("已有成果，拒絕覆寫")
    return cmd


def monitor(folder, cmd, rule, signature, token):
    start = time.monotonic()
    log = folder / (token + ".log")
    before = outputs(ROOT, rule)
    data = dict(state="running", run=token, signature=signature, started=time.time(), log=log.name)
    state = folder / "state.json"
    with log.open("xb") as stream:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=os.name != "nt")
        try:
            data.update(pid=proc.pid, heartbeat=time.time())
            store(state, data)
            while proc.poll() is None:
                elapsed = time.monotonic() - start
                if (folder / (token + ".stop")).exists() or elapsed >= rule["timeout_seconds"]:
                    data["state"] = "timeout" if elapsed >= rule["timeout_seconds"] else "stopped"
                    terminate(proc)
                    break
                if time.time() - data["heartbeat"] >= rule["heartbeat_seconds"]:
                    data.update(heartbeat=time.time(), log_bytes=log.stat().st_size)
                    store(state, data)
                time.sleep(0.2)
        finally:
            terminate(proc)
    after = outputs(ROOT, rule)
    if data["state"] == "running":
        valid = all(n in after and after[n][0] and after[n] != before.get(n)
                    for n in rule.get("outputs", []))
        data["state"] = "success" if not proc.returncode and valid else "failed"
    data.update(exit_code=proc.returncode, outputs=after, finished=time.time())
    store(state, data)
    return 0 if data["state"] == "success" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "resume", "status", "stop", "check", "run"])
    parser.add_argument("name")
    parser.add_argument("--monitor-id", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.monitor_id and not re.fullmatch("[a-f0-9]{32}", args.monitor_id):
        parser.error("無效的任務編號")
    cfg = load_config()
    rule = cfg.get("jobs", {}).get(args.name)
    if not rule:
        parser.error("找不到任務")
    folder = directory(ROOT, args.name)
    current = read(folder)
    if args.action == "status":
        current["outcome"] = outcome(ROOT, args.name, rule)
        print(json.dumps(current, ensure_ascii=False, indent=2))
        return 0
    if args.action == "stop":
        if current["state"] != "running":
            parser.error("沒有監控中的任務")
        (folder / (current["run"] + ".stop")).touch()
        return 0
    if current["state"] == "running":
        parser.error("任務執行中")
    resume = args.action == "resume"
    if resume and current["state"] not in ("failed", "timeout", "stopped", "interrupted"):
        parser.error("無中斷任務")
    token = args.monitor_id or uuid.uuid4().hex
    if args.monitor_id or args.action in ("run", "check"):
        cmd = validate(args.name, cfg, rule, resume)
        signature = job_signature(ROOT, rule)
        if resume and current["signature"] != signature:
            parser.error("程式或設定已變動，不能沿用上次進度")
        if args.action == "check":
            print("前置條件通過，未執行")
            return 0
        folder.mkdir(parents=True, exist_ok=True)
        return launch(folder, cmd, rule, signature, token, current.get("run"))
    folder.mkdir(parents=True, exist_ok=True)
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with (folder / "monitor.log").open("ab") as log:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), args.action, args.name, "--monitor-id", token],
                                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                creationflags=flags, start_new_session=os.name != "nt")
    for _ in range(6600):
        if read(folder).get("run") == token:
            print(folder / "state.json")
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    raise SystemExit(f"未確認啟動，請查 {folder}/monitor.log")


def launch(folder, cmd, rule, signature, token, previous):
    handle = lock(folder)
    if not handle:
        raise SystemExit("任務執行中")
    with handle:
        state = folder / "state.json"
        if state.exists() and json.loads(state.read_text(encoding="utf-8"))["run"] != previous:
            raise SystemExit("任務已換批")
        return monitor(folder, cmd, rule, signature, token)


if __name__ == "__main__":
    sys.exit(main())
