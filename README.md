# AI Flow

用 Python 腳本在 Git 專案中執行逐票開發。實作者與驗收者分工，先鎖定測試，再實作、跑跨票回歸與審查。這是可複用的第一版流程範本，適用於使用 src/ 與 pytest 的專案。

## v1.1.1 風險導向驗收\n\n完整版鎖後 Review 依實際缺陷與必要證據分級。複審優先核對既有阻塞，同一鎖跨執行合計最多三次。

[使用、恢復與離線驗證](docs/AI-Flow-v1.1.md)涵蓋新舊票相容性、驗收分級、局部修正與五票對照方案。正式 A/B 尚未執行。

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

Lite 遇到可辨識的 pytest 斷言失敗，或審查逐項標示「可修復：」的程式缺陷時，由原實作者局部修復。每票最多額外兩次，兩類失敗共用額度。每次修復後重跑完整機械驗收，通過後再完整審查。規格不明、工具錯誤及保護檢查失敗不重試。

| 情況 | 結果 |
|---|---|
| 規格阻塞或實作回報「需要」 | 不提交該票，跳過依賴它的票，繼續獨立票。只有規格阻塞時回傳 3 |
| 本票測試或審查不過 | 保存到本機 `wip/Txx`，同名分支存在時改用 `wip/Txx-2` 等名稱。獨立票繼續，回傳 1 |
| 工具、帳號、額度、逾時或保存失敗 | 停批，保留工作區與錯誤碼，確認原因後再執行 |

精簡版把結果彙整在本機 `reports/待決定.md`。修正後重新授權並執行同一批即可略過已有 feat 提交的票。兩條流程預設不推送，只有本批已獲授權才加 `--push`，阻塞或失敗都不推送。精簡版也接受 `--no-push`。設定檔不能取代推送授權。

## 推送與補推

兩條流程都需要當次授權和 `--push`。請先為本機分支設定上游，將票與專案設定同步到上游，讀取與推送須指向同一個遠端網址。流程依上游分支明確推送指定的 commit，並用 `git ls-remote` 核對遠端分支、預期版本與本機 HEAD。讀取失敗或版本不同會回傳非零退出碼。

完整版全批成功後提交成果頁與決定清單。有推送授權時，先推這批成果，核對成功後把已確認的 SHA 寫進成果頁及授權紀錄，再推送收尾提交並核對一次。若只完成第一次，遠端成果頁會顯示「待核對」。此時本機的成功紀錄僅證明第一筆成果已送達。Lite 的逐票報告跟著功能提交，待決定清單保留在本機。

斷線後先看 `git status -sb` 和 `git log --oneline "@{u}..HEAD"`。重新取得本次推送授權後，使用原流程與原票號補推，例如 `python scripts/lite.py T01 T02 --push` 或 `python scripts/autopilot.py T01 T02 --milestone M1 --push`。全數已完成時只跑基準回歸和同步，不呼叫模型。若沒有任何待辦，`--pending --push` 會以現有票為範圍核對未推送提交。有待辦時該指令仍會啟動開發。

提交範圍依票號、流程提交格式及報告路徑檢查。若遇到其他票、手動提交或無法判斷的歷史，流程會停止，請先確認這些變更是否應一起推送。補推已同步的版本不會重複建立紀錄。

## 驗收與完整流程

兩條流程都執行 `tests/` 和已完成票的鎖定回歸。`[verify].jobs` 預設 4，僅並行執行互相隔離的 `verify.py --no-write`。可用環境變數 `AI_FLOW_JOBS` 設為 1 到 4 覆寫。隱藏測試目錄啟用時固定為 1。若專案會共用資料庫、連接埠或其他外部資源，請使用 1。升級時請同步更新已複製到目標專案的流程測試，保留業務測試及鎖定標籤。

完整版會在動工前檢查實作者與驗收者能否回應，會各送一次短提示並消耗額度。規格檢查只擋在測試本身時，同一需求版本跨執行最多自動修正 2 次，包含驗收標準修正。驗收標準和背景與目標對不上、而且只有一種合理改法時，verifier 只改驗收標準（背景與目標不動），記在 ticket 的「規格修正紀錄」後以受限 Patch 補充測試，成果頁列入待你過目。牽涉 ticket 的正式規格阻塞，保留測試提交，交由使用者決定；重跑時不用手動刪測試。規格阻塞（鎖定前或後）與三輪實作未通過只擋該票與依賴它的票，其他票照跑；鎖定後才被擋的票，改動存在 `wip/<ticket>` 分支。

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

## 從既有專案接手

先比對同名檔案，安裝 scripts、prompts、acceptance 共用檔與設定。保留原專案的學習規則。將 .cache/ 加入忽略清單。舊功能沿用 Git 歷史和現有 tests/，只為尚未交付的工作開票。不偽造 feat 或驗收標籤。

`python scripts/handoff.py` 檢查基準、工作區、現有測試、練習和票券依賴。即使有未提交工作也能盤點。加 `--check` 會執行測試及鎖定回歸，並列出待本人完成的項目。退出 0 表示一般回歸沒有失敗，仍需核對 waiting 和 changes。批次仍要求乾淨的 Git 工作區。以下是選用的 ai-flow.toml 設定，revision 換成實際的完整 Git SHA。

```toml
[handoff]
revision = "完整的歷史提交 SHA"
evidence = ["reports/M1.md"]
protected = ["DEV_SPEC.md"]

[learning.step]
file = "src/step.py"
test = "tests/test_step.py"

[jobs.train]
script = "train.py"
requires = ["step"]
inputs = ["src/step.py"]
outputs = ["results/history.json"]
timeout_seconds = 86400
heartbeat_seconds = 15
# 支援續跑的程式才加下面兩行
# checkpoint = "results/last.pt"
# resume_args = ["--resume", "results/last.pt"]
```

在票首依賴欄下加 `需要練習: step` 或 `需要任務: train`，各欄可用逗號列多個名稱。兩種流程均將未達條件的票及下游留待下次，獨立票繼續，本批不推送。作業要本人移除 TODO(human) 且專用測試通過。一般回歸只容許指定測試呼叫指定檔案、從該檔案直接拋出以 TODO(human) 開頭的 NotImplementedError。原始 pytest 不變。受保護檔案和作業不得交給實作者改。這是提交流程檢查，無法隔離任意程序寫檔。

## 獨立長任務

以 `python scripts/jobs.py check train` 做前置檢查。取得當次授權後使用 `start train` 背景執行或 `run train` 前景執行。任務只由明確指令啟動，沒有模型呼叫。用 `status train` 查詢心跳、退出碼和日誌，`stop train` 通知監控程序終止子程序樹。結果保留於 .cache/jobs/train/，勿提交。心跳證明監控存活，實際進度請看任務日誌。同名任務不能並行。監控意外中斷時先確認原子程序是否仍在執行。

有 checkpoint 且任務程式本身支援時，可用 `resume train` 從中斷處接續。既有成果會阻止全新執行。程式、設定、inputs 內容或 outputs 大小及修改時間有異動，原有成功狀態不再滿足票券。home_only=true 時需在指定訓練機以本機 Git 設定 aiFlow.trainingHost 為該機 hostname。正式機限制是避免誤操作的設定，並非權限邊界。
