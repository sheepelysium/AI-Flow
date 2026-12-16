# AI Flow

用 Python 腳本在 Git 專案中執行逐票開發。實作者與驗收者分工，先鎖定測試，再實作、跑跨票回歸與審查。這是可複用的第一版流程範本，適用於使用 src/ 與 pytest 的專案。

## 先在本機驗證

需要 Git、Python 3.11 以上及 pytest。在儲存庫根目錄執行下列指令。模型使用本機替身，Git 提交與推送測試使用拋棄式本機儲存庫。integration/ 另跑十張票的子程序整合測試，不需登入。

~~~sh
python -m pytest tests integration -q -p no:cacheprovider
python scripts/autopilot.py --help
~~~

## 切換實作者

預設 Claude Code 實作，Gemini（agy）檢查。兩個流程都可加 `--worker codex` 或 `--worker claude` 固定整批。需要途中換手時省略這個參數，在同一個專案另開終端執行 `git config --local aiFlow.worker codex` 或 `git config --local aiFlow.worker claude`。每張票開始時讀取設定，進行中的票及其重試維持原實作者。本機偏好會保留，可用 `git config --local --unset aiFlow.worker` 恢復專案預設。切換只由使用者決定，禁止 agent 自行切換。模型無法使用時不自動換供應商。

Codex 使用 `codex exec` 的 workspace-write 模式，Claude Code 精簡版沿用 /goal。輪數寫在提示內，不是硬性費用限制。

## 接到既有專案

1. 在目標 Git 專案合併 scripts/、prompts/、ai-flow.toml、docs/ 和 acceptance/ 下的兩份共用設定。先比對同名檔案，保留原有規則與鎖定內容。參考 [規則範本](docs/AGENTS.template.md) 整合到目標專案的 AGENTS.md。
2. 在 ai-flow.toml 的 [roles] 選擇模型。預設由 Claude 實作、Gemini（agy）驗收。確認兩個 CLI 的登入、實作寫入權限及資料使用授權。
3. 依 [票券範本](docs/ticket-範本.md) 建立 tickets/T01.md，列出依賴、輸入及預期結果。將既有行為放入回歸要求，新增驗收案例必須在實作前失敗。先提交設定及票券，保持工作區乾淨。
4. 確認批次授權後，在目標專案根目錄執行下方範例。這會呼叫外部模型、建立本機提交與驗收標籤，可能消耗額度。預設不推送。只有另獲推送授權才加 --push。push 時遠端有別人新推的 commit，會先接上並重跑已完成票的鎖定測試再推；有衝突或測試沒過就不推。

~~~sh
python scripts/autopilot.py T01 --milestone M1
~~~

票都寫好、看過之後，也可以用 `python scripts/autopilot.py --pending --milestone M1` 一次跑完 tickets/ 裡所有還沒完成的票。

## 精簡批次

下列指令會啟動模型。先在對話確認本批範圍、允許的實作者與是否推送。明列票號時會依照給定順序執行。所有待辦都已授權時才用 `--pending`。

~~~sh
uv run python scripts/lite.py T01 T02 T03 --worker codex
uv run python scripts/lite.py --pending
~~~

精簡版和完整版共用依賴預檢，會略過已完成的票。精簡版遇到已有驗收標籤的未完成票，會提示改用完整版接續。每次開始前會跑 `tests/` 及已完成票的鎖定回歸。預設由 Gemini 檢查規格，實作者自行寫測試。機械驗收通過後，Gemini 另做一次獨立審查，通過才將本票與 `reports/lite-Txx.md` 一起提交。精簡版不建立驗收標籤。

| 情況 | 結果 |
|---|---|
| 規格阻塞或實作回報「需要」 | 不提交該票，跳過依賴它的票，繼續獨立票。只有規格阻塞時回傳 3 |
| 本票測試或審查不過 | 保存到本機 `wip/Txx`，同名分支存在時改用 `wip/Txx-2` 等名稱。獨立票繼續，回傳 1 |
| 工具、帳號、額度、逾時或保存失敗 | 停批，保留工作區與錯誤碼，確認原因後再執行 |

精簡版把結果彙整在本機 `reports/待決定.md`。修正後重新授權並執行同一批即可略過已有 feat 提交的票。兩條流程預設不推送，只有本批已獲授權才加 `--push`，阻塞或失敗都不推送。精簡版也接受 `--no-push`。設定檔不能取代推送授權。

## 驗收與完整流程

兩條流程都執行 `tests/` 和已完成票的鎖定回歸。`[verify].jobs` 預設 4，僅並行執行互相隔離的 `verify.py --no-write`。可用環境變數 `AI_FLOW_JOBS` 設為 1 到 4 覆寫。隱藏測試目錄啟用時固定為 1。若專案會共用資料庫、連接埠或其他外部資源，請使用 1。升級時請同步更新已複製到目標專案的流程測試，保留業務測試及鎖定標籤。

完整版會在動工前檢查實作者與驗收者能否回應，會各送一次短提示並消耗額度。規格檢查只擋在測試本身時，會自動退回 verifier 修正最多 2 次。驗收標準和背景與目標對不上、而且只有一種合理改法時，verifier 只改驗收標準（背景與目標不動），記在 ticket 的「規格修正紀錄」後重寫測試，成果頁列入待你過目。牽涉 ticket 的正式規格阻塞，保留測試提交，交由使用者決定；重跑時不用手動刪測試。規格阻塞（鎖定前或後）與三輪實作未通過只擋該票與依賴它的票，其他票照跑；鎖定後才被擋的票，改動存在 `wip/<ticket>` 分支。

## 目前限制

目前使用專案內的腳本與手動模型設定。獨立安裝、訂閱額度監控、自動切換模型及多專案管理仍在規劃中。

## 額度查詢與停批診斷

在儲存庫根目錄執行單獨的查詢命令。不執行票、不呼叫生成模型、不提交或推送。

~~~sh
python scripts/autopilot.py --quota
~~~

精簡版也支援 `python scripts/lite.py --quota`。單獨查詢會列出目前設定的角色及 Codex、Gemini。Codex 從 app-server 讀取 ChatGPT 限額，Gemini 用 agy usage --json。百分比為帳戶剩餘額度，重置時間使用本機時區。Claude、Copilot 暫未接入，缺工具或沒有可用資料時顯示「未知」。每個查詢最多等待約 10 秒。

在 ai-flow.toml 的 [runtime] 可調整下列設定。

- show_quota 預設 true，在基準回歸通過後顯示本批角色的額度。Lite 遇到新實作者時只查新增的角色。僅供參考，沒有切換模型、增加預算或自動重試。關閉後仍可使用 --quota。
- heartbeat_seconds 預設 15。Lite 在等待規格檢查、實作、回歸和審查時印出耗時。完整版在子腳本沒有新輸出時顯示等待時間並更新 .cache/進度.html。心跳表示監控程序仍在等待，無法證明模型正在推進。
- timeout_seconds 預設 900。單次模型 CLI 超時會嘗試終止程序樹。pytest 使用獨立的 [verify].timeout_seconds。兩項時間間隔都須為正整數秒。

| 退出碼 | 原因 | 處理 |
|---|---|---|
| 70 | 工具異常或輸出格式錯誤 | 確認 CLI 與輸出格式 |
| 71 | 登入或權限異常 | 檢查帳號並重新登入 |
| 72 | 額度或請求頻率限制 | 查詢剩餘額度及重置時間 |
| 73 | 網路或服務異常 | 確認連線與服務狀態 |
| 124 | 執行逾時 | 檢查工作區與時間上限 |

模型 CLI 以失敗訊息分類。上述錯誤會停止批次，不會交給實作者重寫，也不會推送。既有的規格檢查、測試修正及正常驗收重試仍照原流程。若中斷留下未提交變更，先確認內容再重新授權執行。監控僅涵蓋 AI Flow 腳本，專案業務程式直接呼叫的模型需另外處理。
