# AI-Flow v1.1 風險導向驗收

本版沿用既有完整版與 Lite 入口。基準採 c699507f2f75a9030d78dd8495814b116f1890d6。範圍依 [凍結指令](https://github.com/sheepelysium/ChestXrayLab/blob/00f670f/reports/AI-Flow-v1.1-development.md)。目前為離線候選版，尚未完成模型 A/B。

## v1.1.1 鎖後 Review 修訂

- 全版第一輪仍獨立執行每條標準的測試、審查實作與副作用。可合併執行一份測試檔，同一場景可對應多條標準。按實際交付風險評估證據，無須為每個參數提出假想錯誤。
- 延用鎖定的 verdict schema。實作缺陷交回修正，規格矛盾或重大證據缺口停票。提醒和建議列在通過摘要，不會單獨觸發修正。若 verdict 明示失敗、必要條款不全、未執行或測試非零，一律不放行。criterion 以條款編號開頭，每條各一筆。
- 複審附上次判定與未通過條款，優先核對修正和回歸，仍須攔截新重大缺陷。每次都保留原機械驗收與獨立 Review。原有鎖前兩次修正與實作最多三輪不變。
- 同工作區同票同一鎖定提交最多三次獨立 Review，包含首輪。呼叫前在 history.sqlite3 的 locked_reviews 以交易保留，失敗也計入。首次由 v1.1 升級時，計入 calls 有同一需求指紋的 verdict 呼叫。手動重開、改工作區票面、直接跑 review.py 均不增加額度。鎖定 tag 不可移動。舊版缺紀錄或跨工作區須另核對歷史。中斷或額度耗盡保留現場並交人裁決，不得改鎖、清空紀錄或重抽。
- 僅修訂完整版鎖後 Review。Lite 無鎖定階段，沿用既有規則。離線回歸見 tests/test_review_limits.py 與 integration/test_risk_cli.py。

## 使用與保護

1. 依 README 合併腳本、提示、schema 和票券範本。保留目標專案的模型、費用、授權與資料保護設定。既有鎖與驗收標籤保持原位。確認 .cache/ 已排除版控。
2. 在第一個二級標題前填入 risk 及 risk_reason。low 看代表例與回歸，medium 補異常、邊界與重要交互作用，high 補關鍵路徑、反例、副作用和獨立依據。舊票預設 medium，非法或重複欄位須修正。複雜度只影響情境拆分。共用清單位於 scripts/acceptance_policy.py。
3. 授權後沿用 autopilot。先做盲寫與首版，再由 Python 核對規格回覆。core_question 優先交人裁決，blocker 才進入可修性判定。question、warning、suggestion 彙整到報告。格式錯誤、過期指紋、缺少必要證據及機械驗收失敗仍會攔截。Lite 保留原有獨立審查與提交規則，不新增鎖定階段。
4. 完整版修正共用兩次額度，含至多一次符合原規則的標準修正。只允許對未鎖定檔案追加測試或常值參數。Patch 必須給出原阻塞 ID、理由、路徑、基底指紋和唯一插入點。先在暫存區收集與驗證紅燈。既有邏輯須修改時交由人工裁決。複審核對原問題及新增回歸。實作後仍執行完整機械回歸與獨立 Review。
5. 讓 Python 等待子程序。主對話長等待或接收完成通知，僅在完成、逾時、取消、失敗、需裁決或使用者查詢時讀取摘要。心跳不需模型解讀。

## 記錄、恢復與回退

- verdicts/ 下的規格報告顯示風險、行數倍率、阻塞變化及用量。倍率超過兩倍或阻塞增加只提醒。問題以 ID 追蹤，舊資料缺 ID 時以內容雜湊辨識，改寫措辭可能被算成新問題。
- .cache/ai-flow/history.sqlite3 的 repairs、reviews、calls 保存本工作區各票歷史。需求版本取驗收標準標題之前的內容，排除常見狀態及時間欄位。只允許經授權的實質變更。資料庫無法判斷人工改字是否已授權，亦不跨副本同步。升級前已用的輪次須先核對舊紀錄，不能視為獲得新額度。
- 各家用量口徑不同，不能直接相加比較。Claude 的 input 會加上快取讀取與寫入。Codex 的 input 已包含快取。Gemini（agy）的快取讀取另列，沒有併入 input 或 total。取不到的值留空，不當成 0。
- 呼叫記錄保留 UTC 時間、階段、結果、設定和可取得的 CLI 用量。Claude 與 Codex 的快取是輸入子集，缺值保留空值。報告顯示本票同版已知總量與覆蓋率。主對話、缺少識別資訊的預檢及無結構化輸出的 CLI 無法完整歸戶。無資料時不可重跑補數、換算金額或推算訂閱用量。
- 失敗時核對票面、測試、最近規格紀錄及 Git 狀態。相同指紋可由原流程接續可修問題。中斷、Patch 拒絕或額度耗盡須保留現場，核對交易與已提交內容後人工裁決。禁止刪除歷史重試。改票後重新審查，--force 不可覆寫現存案例。既有標籤不重建。回退時停止批次，先保存歷史、Git 及 wip 分支，在隔離副本還原原版流程檔、提示與設定並跑完整回歸，保留各票的額度限制。

## 離線工程驗證

在上游根目錄執行 `python -m pytest tests integration -q -p no:cacheprovider --tb=short`。使用模擬 CLI 和拋棄式 Git 儲存庫。基準 119 項通過。候選版第一輪完整回歸 133 項通過，環境另有 requests 相依套件版本警告。補上取消和拒絕過期 Patch 兩項測試並調整用量分版後，以相同命令設定 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 執行，135 項全過（106.89 秒）。兩輪環境不同，不比較速度。下列為測試位置，離線通過僅涵蓋列出的情境。

| 編號 | 驗證與位置 |
|---|---|
| AC01 | tests/test_risk.py 風險預設及非法值，integration/test_risk_cli.py 高風險費用計算 |
| AC02 | integration/test_risk_cli.py 共用清單與盲寫隔離，tests/test_flow.py 缺驗收對應拒鎖。提示語意效果待盲測 |
| AC03 | tests/test_risk.py Python 判定，整合測試驗證 warning 搭配 fail 仍續行 |
| AC04 | tests/test_risk.py 混合核心疑義、未知分類、錯票，tests/test_flow.py 檢查期間來源變動 |
| AC05 | tests/test_risk.py SQLite 中斷、併發、同版上限，tests/test_flow.py 接續與超限 |
| AC06 | tests/test_risk.py 追加、門檻、覆蓋、標記、過期與越界，tests/test_flow.py 拒改已鎖測試 |
| AC07 | tests/test_risk.py 問題沿用、解決與新增，integration/test_risk_cli.py 複審及獨立 Review |
| AC08 | tests/test_runtime.py 心跳、逾時與失敗，tests/test_risk.py 取消時單次等待並終止 |
| AC09 | tests/test_risk.py 快取、重複事件、缺值、呼叫去重、行數與阻塞增加 |
| AC10 | integration/test_risk_cli.py 全流程，tests/test_flow.py 依賴、失敗保存及鎖定回歸 |
| AC11 | tests 與 integration 全套。歷史參照重播另列，重大缺陷盲測尚未驗證 |

## 五票隔離對照

A 固定為上列基準。B 執行前凍結候選提交或保存完整差異及 SHA-256。依凍結指令第六節執行。對每列用 git show --format=fuller --stat 核對首版，用 git rev-parse 核對其父版本。只匯出父版必要來源及票面到兩份全新目錄，分別放入 A、B 流程。排除原 Git 歷史、驗收答案、後續報告、快取與資料。固定模型、推理、環境、順序及輸入雜湊。兩組均以外部觀測計時與計量，同票首版後至多兩次修正，停票也計入。

下表「空殼紅燈」為本次唯讀匯出各首版 src Python 檔與對應 acceptance/test_tXX.py，在暫存目錄設定 PYTHONPATH 指向 src 後執行 pytest -q --tb=no -p no:cacheprovider。數字是預期失敗案例數。最後兩欄保留給正式試驗。

| 票與風險 | 父版 → 首版 | 空殼紅燈 | 評測端正誤對照 | A | B |
|---|---|---:|---|---|---|
| T01 medium | cf20610 → ef38d57 | 100 | 正確模板與可解析曲線，拒絕覆寫、錯策略、分數不符及像素損壞 | 未跑 | 未跑 |
| T02 medium | 05d4f65 → fb40fc5 | 30 | 兩組不同類別比例須產生對應原始權重，拒絕常數或忽略欄位 | 未跑 | 未跑 |
| T03 medium | 696d79a → 4cd2b62 | 9 | 分別改 rank、alpha、學習率，拒絕各自寫死 | 未跑 | 未跑 |
| T04 high | d46445d → 42cda9a | 40 | 完美排序 AUROC 為 1，拒絕固定 0.5 或將敏感度 0.80 降到 0.75 | 未跑 | 未跑 |
| T08 medium | 93d9fe9 → 4a46520 | 58 | 第一框命中且末框未命中仍計命中，另驗極小正框 | 未跑 | 未跑 |

T01 原始需求另回放 2ec62b3 的 142 項及 cf47c69 的 159 項，空殼均全紅。52e34b9 僅供評測端核對。主試驗以 cf20610 起始程式搭配 cf47c69 票面，僅抽取 test_c3_exact_reason 必要訊息契約供雙方使用。原始票不追溯固定模板要求。歷史空殼無法作為合格正對照。

T08 僅在評測端匯出 src/chestxraylab/localization.py 及 52e34b9 的 tests/test_localization_precision.py。舊版 ae15a1d6b917a2290474f09eb4179e4e998d5ecf 重現 3 敗 2 過，3319962 為 5 過。此結果只校準參照測試。

正式試驗須另獲模型授權。凍結兩組產測後，在評測端分別重播正確版及單一錯誤版，逐項記錄機械測試與獨立 Review 的首次檢出、誤拒、漏檢及環境失敗。合成正誤實作與十次票級盲測仍待完成。比較每票修正次數、人工裁決、耗時及完整覆蓋範圍的 Token。不得將空殼失敗、無關退件或事後回歸計為檢出。若有重大漏檢、正確版誤拒或保護退化，停止推廣。
