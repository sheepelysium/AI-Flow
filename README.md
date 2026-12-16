# AI Flow

用 Python 腳本在 Git 專案中執行逐票開發。實作者與驗收者分工，先鎖定測試，再實作、跑跨票回歸與審查。這是可複用的第一版流程範本，適用於使用 src/ 與 pytest 的專案。

## 先在本機驗證

需要 Git、Python 3.11 以上及 pytest。在儲存庫根目錄執行下列指令。測試使用替身模擬模型、標籤與推送。

~~~sh
python -m pytest tests/test_flow.py -q -p no:cacheprovider
python scripts/autopilot.py --help
~~~

## 接到既有專案

1. 在目標 Git 專案合併 scripts/、prompts/、ai-flow.toml、docs/ 和 acceptance/ 下的兩份共用設定。先比對同名檔案，保留原有規則與鎖定內容。參考 [規則範本](docs/AGENTS.template.md) 整合到目標專案的 AGENTS.md。
2. 在 ai-flow.toml 的 [roles] 選擇模型。預設由 Claude 實作、Gemini（agy）驗收。確認兩個 CLI 的登入、實作寫入權限及資料使用授權。使用 Copilot 前先核對 CLI 參數及實際模型供應商。
3. 依 [票券範本](docs/ticket-範本.md) 建立 tickets/T01.md，列出依賴、輸入及預期結果。將既有行為放入回歸要求，新增驗收案例必須在實作前失敗。先提交設定及票券，保持工作區乾淨。
4. 確認批次授權後，在目標專案根目錄執行下方範例。這會呼叫外部模型、建立本機提交與驗收標籤，可能消耗額度。預設不推送。只有另獲推送授權才加 --push。push 時遠端有別人新推的 commit，會先接上並重跑已完成票的鎖定測試再推；有衝突或測試沒過就不推。

~~~sh
python scripts/autopilot.py T01 --milestone M1
~~~

票都寫好、看過之後，也可以用 `python scripts/autopilot.py --pending --milestone M1` 一次跑完 tickets/ 裡所有還沒完成的票。

精簡版（試驗中）：`uv run python scripts/lite.py T30`，只做動工前規格檢查（`roles.checker`，預設 Codex）、/goal 實作與鎖定測試防退步，見 docs/實驗-goal-對照-autopilot.md。

進度頁在 .cache/進度.html。結束後查看 reports/ 的成果與決定清單，以及 verdicts/ 的逐票證據。開跑前會先跑已完成票的鎖定測試，沒過就不呼叫模型。接著各送一個短 prompt 確認兩個模型的 CLI 能用，登入過期或額度用完就不開跑。規格檢查只擋在測試本身時，會自動退回 verifier 修正最多 2 次。驗收標準和背景與目標對不上、而且只有一種合理改法時，verifier 只改驗收標準（背景與目標不動），記在 ticket 的「規格修正紀錄」後重寫測試，成果頁列入待你過目。牽涉 ticket 的正式規格阻塞，保留測試提交，交由使用者決定；重跑時不用手動刪測試。規格阻塞（鎖定前或後）與三輪實作未通過只擋該票與依賴它的票，其他票照跑；鎖定後才被擋的票，改動存在 `wip/<ticket>` 分支。

## 目前限制

目前使用專案內的腳本與手動模型設定。獨立安裝、訂閱額度監控、自動切換模型及多專案管理仍在規劃中。
