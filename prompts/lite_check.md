# 動工前的規格檢查（精簡版，給 checker）

ticket <ticket> 接下來會交給另一個 agent 一路實作到完成，中途不會停下來問人。
你的工作是在動工之前找出「照這張 ticket 做一定會出問題」的地方。不要修改任何檔案，也不要寫實作。

## 先讀

1. `<ticket_path>`：「<criteria_heading>」之前是背景與目標，之後是驗收標準。
2. 既有的規則，存在才讀：<reference_docs>，以及 `pyproject.toml`。
3. 已鎖定的驗收測試：`<locked>/` 底下的測試檔。這些是其他已完成 ticket 的規則，新 ticket 不能違反。

## 要檢查的事

每發現一項就在 `issues` 記一筆，寫出檔案和行號。

| type | 意思 |
|---|---|
| `goal_vs_criterion` | 某條驗收標準和背景與目標矛盾：方向相反、數字或單位不同、對象不同。 |
| `criterion_vs_criterion` | 兩條驗收標準不可能同時成立。 |
| `doc_conflict` | ticket 要求的做法違反既有文件、其他 ticket、`pyproject.toml` 或已鎖定測試檢查的規則。`detail` 要寫出衝突的那條測試或文件原文。 |
| `ambiguous` | 背景與目標沒講清楚，會讓實作有兩種以上合理做法，而且結果不同。 |

`severity`：
- `blocker`：確定照這樣做會違反既有規則，或標準與目標矛盾。實作的 agent 只能二選一，選哪個都要人決定。
- `question`：不確定，實作可以先用最保守的做法並記下假設。核心歧義用 core_question，非核心用 question，最多 3 筆，只記會改變業務行為的事。

不要記防禦性的型別問題（傳 None、字串怎麼辦），除非目標本身提到。沒有問題就回 `pass` 和空的 `issues`。
