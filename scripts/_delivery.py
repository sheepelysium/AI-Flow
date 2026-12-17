"""只推送本批的提交，對照實際上游分支確認交付。"""
import re
import subprocess

from _flow import git


def upstream(root):
    branch = git("symbolic-ref", "--short", "HEAD", cwd=root)
    remote = git("config", "--get", f"branch.{branch}.remote", cwd=root, check=False)
    ref = git("config", "--get-all", f"branch.{branch}.merge", cwd=root, check=False)
    if not remote or remote == "." or not ref.startswith("refs/heads/") or "\n" in ref:
        raise ValueError("請先設定唯一的遠端上游分支")
    urls = git("remote", "get-url", "--push", "--all", remote, cwd=root).splitlines()
    if urls != [git("remote", "get-url", remote, cwd=root)]:
        raise ValueError("推送與讀取網址不同或有多個目的地，無法確認唯一上游")
    return remote, ref


def remote_head(root, remote, ref):
    result = git("ls-remote", "--exit-code", "--refs", remote, ref, cwd=root, check=False)
    for line in result.splitlines():
        sha, _, name = line.partition("\t")
        if ref == name:
            return sha
    raise ValueError(f"無法確認 {remote} {ref} 的遠端版本")


def verify(root, remote, ref, expected, note):
    actual = remote_head(root, remote, ref)
    if actual != expected or git("rev-parse", "HEAD", cwd=root) != expected:
        return False, f"核對失敗，預期 {expected}，遠端 {actual}，請檢查本機 HEAD 與上游"
    print(f"已核對 {remote} {ref} = HEAD {expected}", flush=True)
    return True, note


def check_scope(root, base, head, tickets, full):
    """舊版沒有補推紀錄。只接受本次指定票的流程提交，拒絕夾帶其他歷史。"""
    log = git("log", "--format=%H %s", f"{base}..{head}", cwd=root)
    for line in log.splitlines():
        sha, _, title = line.partition(" ")
        feature = re.match(r"feat: (T\d+) ", title)
        if feature and feature[1] in tickets:
            continue
        if title.startswith("merge: autopilot 接上 "):
            parents = git("show", "-s", "--format=%P", sha, cwd=root).split()
            if len(parents) == 2 and subprocess.run(
                ["git", "merge-base", "--is-ancestor", parents[1], base], cwd=root
            ).returncode == 0:
                continue
        if full:
            test = re.match(r"test: (T\d+) ", title)
            if test and test[1] in tickets:
                continue
            paths = set(git("-c", "core.quotepath=false", "diff-tree", "--no-commit-id",
                            "-r", "--name-only", sha, cwd=root).splitlines())
            if title.startswith("docs: 授權紀錄 ") and paths == {"docs/授權紀錄.md"}:
                row = git("show", f"{sha}:docs/授權紀錄.md", cwd=root).rsplit("\n", 1)[-1]
                fields = row.split("|")
                if len(fields) >= 5 and set(fields[2].strip().split(", ")) <= tickets:
                    continue
            report = re.fullmatch(r"docs: AI-Flow (reports|receipt) ([\w-]+) (T\d+(?:,T\d+)*)", title)
            if report and set(report[3].split(",")) <= tickets:
                allowed = {f"reports/{kind}-{report[2]}.md" for kind in ("里程碑成果", "決定清單")}
                if report[1] == "receipt":
                    allowed.add("docs/授權紀錄.md")
                if paths and paths <= allowed:
                    continue
        raise ValueError(f"待推送的 {sha[:10]} 不在本批授權範圍，請先檢查 git log")


def push(root, baseline, tickets=None, full=False):
    remote, ref = upstream(root)
    upstream_name = f"{remote}/{ref.removeprefix('refs/heads/')}"
    head = git("rev-parse", "HEAD", cwd=root)
    base = remote_head(root, remote, ref)
    if base == head:
        return verify(root, remote, ref, head, "已同步")
    if not git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}", cwd=root, check=False):
        git("fetch", "-q", "--no-tags", remote, ref, cwd=root)
        if git("rev-parse", "FETCH_HEAD", cwd=root) != base:
            raise ValueError("上游在讀取期間已改變，請重新確認")
    if tickets is not None:
        check_scope(root, base, head, set(tickets), full)
    incoming = git("rev-list", "--count", f"{head}..{base}", cwd=root)
    note = "完成"
    if incoming != "0":
        if git("rev-list", "--count", f"{base}..{head}", cwd=root) == "0":
            return False, "上游已領先，本機沒有待推送提交，請先同步分支"
        if git("rev-parse", "HEAD", cwd=root) != head:
            return False, "合併前 HEAD 發生變動"
        merged = subprocess.run(["git", "merge", "--no-edit", "-m",
                                 f"merge: autopilot 接上 {upstream_name} 的 {incoming} 個新 commit", base], cwd=root)
        if merged.returncode:
            if git("rev-parse", "--verify", "--quiet", "MERGE_HEAD", cwd=root, check=False):
                git("merge", "--abort", cwd=root)
            return False, f"失敗：與 {upstream_name} 合併衝突，需要你處理"
        merged_head = git("rev-parse", "HEAD", cwd=root)
        try:
            broken = baseline()
        except (SystemExit, OSError):
            git("reset", "-q", "--keep", head, cwd=root)
            raise
        if broken:
            git("reset", "-q", "--keep", head, cwd=root)
            kind = "專案測試" if broken == ["tests/"] else "鎖定測試"
            return False, f"失敗：{'、'.join(broken)} 的{kind}沒過，已退回合併前，需要你處理"
        head = merged_head
        note += f"（先接上 {upstream_name} 的 {incoming} 個新 commit）"
    if git("rev-parse", "HEAD", cwd=root) != head or upstream(root) != (remote, ref):
        return False, "推送前 HEAD 或上游發生變動"
    result = subprocess.run(["git", "push", "--no-follow-tags", remote, f"{head}:{ref}"], cwd=root)
    if result.returncode:
        return False, f"推送失敗（exit {result.returncode}），保留本機提交"
    return verify(root, remote, ref, head, note)
