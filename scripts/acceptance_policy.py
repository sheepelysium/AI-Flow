"""Risk and review rules shared by generation, review and locking."""

import hashlib
import json
import re
from pathlib import Path

RULES = """共同驗收清單 v1.1
依複雜度拆情境，依風險取證。Low 核心代表例與必要回歸；Medium 加重要異常、邊界與關鍵交互作用；
High 加完整關鍵路徑、反例、重要副作用及獨立正確性依據。每條標準須有證據。
用等價類、邊界值和可區分正誤的對照，同一情境可檢查多條需求。明訂案例及高風險事前防護不可省。
驗證第三方介面的必要操作、成功、失敗與副作用。除明確需求或已重現缺陷，不窮舉函式庫內部行為。
不得擴充需求。僅明確需求、已裁決規格或具體重大風險可阻塞，列出依據、錯誤行為和交付影響。
假想作弊、更多排列列 suggestion；具體但不阻礙交付的改善列 warning。非核心疑義列 question。
只有不同答案會改變核心結果、門檻或安全邊界才用 core_question，列明兩種答案及影響。
實作後獨立 Review 針對真實差異檢查硬編碼、異常存取、副作用與邏輯缺陷。"""
LEVELS = {"low", "medium", "high"}
SEVERITIES = {"blocker", "question", "core_question", "warning", "suggestion"}


def risk(text):
    header = text.split("\n## ", 1)[0]
    fields = {}
    for key, value in re.findall(r"^(risk(?:_reason)?):[ \t]*(.*)$", header, re.M):
        if key in fields or not value.strip():
            raise ValueError(f"重複或空白的 {key}")
        fields[key] = value.strip()
    level = fields.get("risk", "medium").lower()
    if level not in LEVELS:
        raise ValueError("risk 只接受 low、medium、high")
    return dict(
        level=level,
        source="ticket" if "risk" in fields else "default",
        reason=fields.get("risk_reason", "未指定"),
    )


def checklist(text):
    return "\n\n" + RULES + "\n本票風險 " + json.dumps(risk(text), ensure_ascii=False)


def validate(result, ticket, lite=False):
    if (
        not isinstance(result, dict)
        or result.get("ticket") != ticket
        or result.get("verdict") not in ("pass", "fail")
        or not isinstance(result.get("summary"), str)
        or not isinstance(result.get("issues"), list)
    ):
        raise ValueError("規格回覆格式或票號不符")
    schema = "lite_check" if lite else "spec_check"
    path = Path(__file__).resolve().parents[1] / "prompts" / (schema + ".schema.json")
    props = json.loads(path.read_text(encoding="utf-8"))["properties"]
    types = props["issues"]["items"]["properties"]["type"]["enum"]
    for item in result["issues"]:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            item["id"] = item["id"].strip()
            if not item["id"] and item.get("severity") != "blocker":
                del item["id"]  # 模型常在選填欄位填空字串，視為沒提供
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("severity"), str)
            or item["severity"] not in SEVERITIES
            or item.get("type") not in types
            or any(
                not isinstance(item.get(k), str)
                for k in props["issues"]["items"]["required"]
            )
            or (
                "id" in item
                and (not isinstance(item["id"], str) or not item["id"].strip())
            )
            or not item["detail"].strip()
            or not item["where"].strip()
        ):
            raise ValueError("規格問題缺欄或分類錯誤")
    if not lite:
        ids = [
            i["id"]
            for i in result["issues"]
            if "id" in i and i["severity"] == "blocker"
        ]
        if len(set(ids)) != len(ids):
            raise ValueError("阻塞 ID 重複")
        examples = result.get("examples")
        if not isinstance(examples, list) or any(
            not isinstance(e, dict)
            or any(
                not isinstance(e.get(k), str)
                for k in ("criterion", "test", "input", "expected")
            )
            or not e["criterion"].strip()
            for e in examples
        ):
            raise ValueError("規格例子格式錯誤")


def needs_user(record):
    return any(i["severity"] == "core_question" for i in record["issues"])


def reasons(result):
    issues = result["issues"]
    errors = []
    count = sum(i["severity"] == "blocker" for i in issues)
    if count:
        errors.append(f"{count} 個必須先處理的規格問題")
    if needs_user(result):
        errors.append("核心問題須使用者裁決")
    if not result["examples"]:
        errors.append("沒有產出例子表")
    missing = sum(not e["test"].strip() for e in result["examples"])
    if missing:
        errors.append(f"{missing} 筆例子沒有對應的測試")
    return errors


def issue_ids(spec):
    ids = []
    for issue in spec["issues"]:
        if issue["severity"] == "blocker":
            key = (
                issue.get("id")
                or digest(issue["type"] + issue["where"] + issue["detail"])[:12]
            )
            ids.append(key)
    ids.extend(
        "coverage-" + digest(e["criterion"])[:12]
        for e in spec.get("examples", [])
        if not e["test"].strip()
    )
    return sorted(set(ids))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
