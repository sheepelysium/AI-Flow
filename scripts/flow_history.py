"""Local-only, transactionally reserved repair rounds and review history."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import sqlite3
import uuid

from acceptance_policy import digest, issue_ids


@contextmanager
def database(root):
    folder = root / ".cache" / "ai-flow"
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "history.sqlite3", timeout=15)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS repairs(
                ticket TEXT, version TEXT, round INTEGER, kind TEXT, status TEXT, stamp TEXT,
                PRIMARY KEY(ticket,version,round))""")
            db.execute("""CREATE TABLE IF NOT EXISTS reviews(
                ticket TEXT, version TEXT, stamp TEXT, data TEXT)""")
            db.execute(
                "CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY, ticket TEXT, data TEXT)"
            )
            db.execute("""CREATE TABLE IF NOT EXISTS locked_reviews(
                ticket TEXT, revision TEXT, attempt INTEGER, stamp TEXT, result TEXT,
                PRIMARY KEY(ticket,revision,attempt))""")
            yield db
    finally:
        db.close()


def version(text, heading):
    # Only the authorized goal, never generated criteria, status or repair logs.
    import re

    goal = text.partition(heading)[0]
    goal = re.sub(
        r"(?im)^[ \t]*(?:[-*][ \t]*)?(?:status|狀態|更新時間|updated_at|timestamp)[ \t]*[:：].*$",
        "",
        goal,
    )
    return digest(" ".join(goal.split()))


def now():
    return datetime.now(timezone.utc).isoformat()


def reserve(root, ticket, rev, kind, limit=2):
    with database(root) as db:
        rows = db.execute(
            "SELECT kind,status FROM repairs WHERE ticket=? AND version=?",
            (ticket, rev),
        ).fetchall()
        if any(status != "applied" for _, status in rows):
            print(f"{ticket} 有中斷或失敗的修正，須人工核對，禁止重送")
            raise SystemExit(3)
        if len(rows) >= limit or (
            kind == "criteria" and any(k == "criteria" for k, _ in rows)
        ):
            print(f"{ticket} 同版自動修正額度已用完，保留現場並交由使用者裁決")
            raise SystemExit(3)
        number = len(rows) + 1
        db.execute(
            "INSERT INTO repairs VALUES(?,?,?,?,?,?)",
            (ticket, rev, number, kind, "started", now()),
        )
    os.environ.pop("AI_FLOW_ATTEMPT", None)
    os.environ["AI_FLOW_ROUND"] = str(number)
    return number


def finish(root, ticket, rev, number, status):
    with database(root) as db:
        db.execute(
            "UPDATE repairs SET status=? WHERE ticket=? AND version=? AND round=?",
            (status, ticket, rev, number),
        )


def previous(root, ticket, rev):
    with database(root) as db:
        row = db.execute(
            "SELECT data FROM reviews WHERE ticket=? AND version=? ORDER BY rowid DESC LIMIT 1",
            (ticket, rev),
        ).fetchone()
    return json.loads(row[0]) if row else None


def remember(root, record, rev, lines, head):
    ticket = record["ticket"]
    with database(root) as db:
        entries = [
            json.loads(row[0])
            for row in db.execute(
                "SELECT data FROM reviews WHERE ticket=? AND version=? ORDER BY rowid",
                (ticket, rev),
            )
        ]
        last = entries[-1] if entries else {}
        past = {key for entry in entries for key in entry["ids"]}
        old = set(last.get("ids", []))
        current = set(issue_ids(record))
        first = last.get("first_lines", lines)
        ratio = lines / first if first else None
        warnings = []
        if ratio and ratio > 2:
            warnings.append("測試行數超過首版兩倍")
        if entries and len(current) > len(old):
            warnings.append("阻塞增加")
        count = db.execute(
            "SELECT count(*) FROM repairs WHERE ticket=? AND version=?", (ticket, rev)
        ).fetchone()[0]
        stats = dict(
            ids=sorted(current),
            new=sorted(current - past),
            repeated=sorted(current & old),
            resolved=sorted(old - current),
            reopened=sorted((current & past) - old),
            first_lines=first,
            lines=lines,
            ratio=ratio,
            warnings=warnings,
            repairs=count,
        )
        record["progress"] = stats
        data = dict(
            **stats,
            revision=head,
            fingerprint=record["fingerprint"],
            verdict=record["verdict"],
            issues=record["issues"],
            reasons=record.get("reasons", []),
        )
        db.execute(
            "INSERT INTO reviews VALUES(?,?,?,?)",
            (ticket, rev, now(), json.dumps(data, ensure_ascii=False)),
        )


def _usage(output):
    """Read final CLI usage once. Never count reasoning or cache twice."""
    result = dict(input=None, cached=None, output=None, total=None)
    uncached = None
    try:
        events = [json.loads(output)]
    except ValueError:
        events = []
        for line in output.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    for event in events:
        if not isinstance(event, dict) or event.get("parent_tool_use_id") or event.get("type") not in (
            None,
            "result",
            "turn.completed",
            "response.completed",
        ):
            continue
        body = event.get("response")
        if not isinstance(body, dict) or not isinstance(body.get("usage"), dict):
            body = event  # agy 的 response 是文字，usage 在外層
        u = body.get("usage")
        if not isinstance(u, dict):
            continue

        def number(key):
            n = u.get(key)
            return n if type(n) is int and n >= 0 else None

        i, o = number("input_tokens"), number("output_tokens")
        cache = number("cached_input_tokens")
        if "cache_read_input_tokens" in u or "cache_creation_input_tokens" in u:
            cache = number("cache_read_input_tokens")
            if i is not None:
                i += (cache or 0) + (number("cache_creation_input_tokens") or 0)
        if "cache_read_tokens" in u:  # agy 依原始欄位分列，勿重複扣除快取
            cache = number("cache_read_tokens")
        details = u.get("input_tokens_details")
        if isinstance(details, dict) and type(details.get("cached_tokens")) is int and details["cached_tokens"] >= 0:
            cache = details["cached_tokens"]
        total = number("total_tokens")
        if total is None and i is not None and o is not None:
            total = i + o
        result = dict(input=i, cached=cache, output=o, total=total)
        if "cache_read_tokens" in u:
            uncached = i  # 沿用專案 agy 口徑，input 與 cache_read 分開
        else:
            uncached = i - cache if i is not None and cache is not None and cache <= i else None
    return result, uncached


def usage(output):
    return _usage(output)[0]


def log_call(root, agent, stage, start, code, output, call_id=None):
    ticket = os.environ.get("AI_FLOW_TICKET", "")
    cmd = agent.get("cmd", [])
    model = next(
        (cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg in ("-m", "--model")), None
    )
    effort = next(
        (v.split("=", 1)[1] for v in cmd if v.startswith("model_reasoning_effort=")),
        None,
    )
    end = datetime.now(timezone.utc)
    counts, uncached = _usage(output)
    data = dict(
        project=root.name,
        stage=stage,
        attempt=os.getenv("AI_FLOW_ATTEMPT"),
        version=os.getenv("AI_FLOW_VERSION"),
        round=os.getenv("AI_FLOW_ROUND"),
        family=agent.get("family"),
        model=model,
        effort=effort,
        source="CLI stdout",
        start=start.isoformat(),
        end=end.isoformat(),
        seconds=(end - start).total_seconds(),
        exit=code,
        uncached=uncached,
        **counts,
    )
    with database(root) as db:
        db.execute(
            "INSERT OR IGNORE INTO calls VALUES(?,?,?)",
            (call_id or uuid.uuid4().hex, ticket, json.dumps(data)),
        )


def totals(root, ticket, rev=None):
    with database(root) as db:
        rows = [
            json.loads(row[0])
            for row in db.execute("SELECT data FROM calls WHERE ticket=?", (ticket,))
        ]
    if rev is not None:
        rows = [row for row in rows if row.get("version") == rev]
    available = [row["total"] for row in rows if row["total"] is not None]
    return f"CLI 用量覆蓋 {len(available)}/{len(rows)}，已知 Token {sum(available) if available else '無資料'}"


def codex_message(events):
    """Retain only the final assistant text, never tool or reasoning events."""
    text = ""
    for line in events.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if (
            isinstance(item, dict)
            and item.get("type") == "agent_message"
            and isinstance(item.get("text"), str)
        ):
            text = item["text"]
    return text


REVIEW_LIMIT = 3


def review_slot(root, ticket, revision, version_id, *, reserve=False):
    """同一驗收鎖最多三次，舊版已有的同版呼叫併入額度。"""
    with database(root) as db:
        row = db.execute(
            "SELECT attempt,result FROM locked_reviews WHERE ticket=? AND revision=? ORDER BY attempt DESC LIMIT 1",
            (ticket, revision),
        ).fetchone()
        if row:
            count, result = row
            if result is None:
                print(f"{ticket} 已有審查執行中或中斷，保留現場")
                raise SystemExit(3)
            prior = json.loads(result)
        else:
            calls = (
                json.loads(r[0])
                for r in db.execute("SELECT data FROM calls WHERE ticket=?", (ticket,))
            )
            count = sum(
                c.get("stage") == "verdict" and c.get("version") == version_id
                for c in calls
            )
            prior = None
        if count >= REVIEW_LIMIT:
            print(f"{ticket} 同版 Review 已達上限，停止呼叫並保留紀錄")
            raise SystemExit(3)
        if reserve:
            db.execute(
                "INSERT INTO locked_reviews VALUES(?,?,?,?,NULL)",
                (ticket, revision, count + 1, now()),
            )
        return count + 1, prior


def finish_review(root, ticket, revision, attempt, result):
    with database(root) as db:
        db.execute(
            "UPDATE locked_reviews SET result=? WHERE ticket=? AND revision=? AND attempt=? AND result IS NULL",
            (json.dumps(result, ensure_ascii=False), ticket, revision, attempt),
        )
