"""角色解析、衝突檢查與一次性設定確認。所有會呼叫模型的入口共用。

設定只存在本機 .git/config，不隨範本或 clone 散布：
  aiFlow.confirmed  已確認配置的指紋（角色、模型指令、可用實作者、單一 AI 模式、儲存庫位置）
  aiFlow.workers    已授權的實作者，用逗號分隔
  aiFlow.solo       單一 AI 模式使用的 agent，沒設就是一般模式
只用 Python 標準庫，不匯入 _flow，避免循環匯入。
"""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

INVALID = 74  # 與 runtime.ERRORS 一致
SOLO_AGENTS = ("claude", "codex")
CHECK_ROLES = ("tester", "verifier", "checker")
INIT_HINT = "請執行 python scripts/init_flow.py 查看並確認模型配置"


def _git(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, encoding="utf-8", errors="replace")
    return result.stdout.strip() if result.returncode == 0 else ""


def setting(root, key):
    return _git(root, "config", "--local", "--get", f"aiFlow.{key}")


def resolve(cfg, solo=""):
    """依最終實作者算出實際角色。回傳 (角色, 說明)，不判斷是否合法。"""
    raw = cfg["roles"]
    if solo:
        mapping = cfg.get("solo", {}).get(solo, {})
        return {"implementer": solo, **{r: mapping.get(r, solo) for r in CHECK_ROLES}}, []
    out, notes = dict(raw), []
    family = _family(cfg, raw.get("implementer"))
    if family and "verifier" in raw and _family(cfg, raw.get("tester")) == family:
        out["tester"] = raw["verifier"]
        notes.append(f"tester（{raw['tester']}）與實作者（{raw['implementer']}）同一家，改由 verifier（{raw['verifier']}）寫測試")
    return out, notes


def apply(cfg, root):
    """讀入設定檔後套用角色。保留原始角色，換實作者時才能重新計算。"""
    solo = setting(root, "solo")
    cfg["_roles"], cfg["_solo"] = dict(cfg["roles"]), solo
    cfg["roles"], _ = resolve(cfg, solo)
    return cfg


def _family(cfg, name):
    return cfg.get("agents", {}).get(name, {}).get("family")


def problems(cfg, solo="", lite=False):
    """列出角色設定的問題。checker 只有 Lite 使用。"""
    roles = cfg["roles"]
    if solo and solo not in SOLO_AGENTS:
        return [f"單一 AI 模式只支援 {'、'.join(SOLO_AGENTS)}，目前是 {solo}"]
    used = [r for r in ("implementer", "tester", "verifier", *(["checker"] if lite else [])) if r in roles]
    missing = [r for r in ("implementer", "verifier", *(["checker"] if lite else [])) if r not in roles]
    found = [f"沒有設定角色 {r}" for r in missing]
    found += [f"{r} 指定的 {roles[r]} 沒有寫在 [agents]，或缺少 family" for r in used if not _family(cfg, roles[r])]
    if found:
        return found
    family = _family(cfg, roles["implementer"])
    for role in used[1:]:
        same = _family(cfg, roles[role]) == family
        if solo and not same:
            found.append(f"單一 AI 模式的 {role}（{roles[role]}）必須和 {solo} 同一家")
        elif same and not solo:
            found.append(f"{role}（{roles[role]}）與實作者（{roles['implementer']}）同一家，不能自己驗收自己")
    return found


def allowed_workers(root, solo=""):
    return [solo] if solo else [w for w in setting(root, "workers").split(",") if w]


def fingerprint(cfg, root, workers, solo=""):
    """只涵蓋會影響授權的內容。改文件、測試或逾時設定不會失效。"""
    raw = dict(cfg.get("_roles", cfg["roles"]), implementer="")
    checks = {r: raw[r] for r in CHECK_ROLES if r in raw}
    if solo:
        effective, _ = resolve(cfg, solo)
        checks = {r: effective[r] for r in CHECK_ROLES}
    names = sorted({*workers, *checks.values()})
    common = _git(root, "rev-parse", "--git-common-dir")
    data = dict(repo=str((Path(root) / common).resolve()) if common else "", solo=solo, workers=sorted(workers),
                roles=checks, agents={n: cfg.get("agents", {}).get(n) for n in names})
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def confirm(cfg, root, workers, solo=""):
    """寫入本機確認。指紋最後寫，中途失敗時仍是未確認。"""
    values = {"confirmed": "", "solo": solo, "workers": "" if solo else ",".join(workers)}
    for key, value in values.items():
        if value:
            subprocess.run(["git", "config", "--local", f"aiFlow.{key}", value], cwd=root, check=True)
        elif not (key == "workers" and solo):  # 單一 AI 模式保留原本的實作者清單，關閉後可沿用
            subprocess.run(["git", "config", "--local", "--unset-all", f"aiFlow.{key}"], cwd=root,
                           capture_output=True)
    digest = fingerprint(cfg, root, [solo] if solo else workers, solo)
    subprocess.run(["git", "config", "--local", "aiFlow.confirmed", digest], cwd=root, check=True)


def require(cfg, root, lite=False):
    """呼叫模型或寫入 Git 之前的共同檢查。不合格以固定錯誤碼結束，不等待輸入。"""
    solo = cfg.get("_solo", "")
    found = problems(cfg, solo, lite)
    if not found:
        workers = allowed_workers(root, solo)
        saved = setting(root, "confirmed")
        if not saved:
            found.append("這個專案還沒確認模型配置")
        elif saved != fingerprint(cfg, root, workers, solo):
            found.append("模型配置在確認後有變動，需要重新確認")
        elif cfg["roles"]["implementer"] not in workers:
            found.append(f"實作者 {cfg['roles']['implementer']} 不在已授權清單（{'、'.join(workers)}）")
    if found:
        print("沒有呼叫模型：" + "；".join(found) + f"。{INIT_HINT}", file=sys.stderr, flush=True)
        raise SystemExit(INVALID)
