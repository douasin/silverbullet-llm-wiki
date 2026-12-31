# 自檢 hook

Claude Code 的 PreToolUse hook。寫入、以及會等待或長時間執行的呼叫，第一次送出會被擋下並列出題目；把每一題的答案寫進擋下訊息給的答案檔，再把同一個呼叫原樣重送，才會執行。

這份檔是給 AI 讀的。使用者要你安裝時，照「安裝」一步一步做；裝好之後被擋下時，照擋下訊息做。

## 資料夾內容

- hook 腳本不在這個資料夾：它是 `claude/hooks/self_check_gate.py`，只用 Python 標準函式庫，和刪除 hook 放在一起，刪除 hook 也要用它。
- `settings_hooks.json`：要併進 `~/.claude/settings.json` 的四組 hook。
- `memory/`：四個 memory 檔，題目問到的規則寫在裡面。
- `memory_index_lines.md`：這四個 memory 檔在 `MEMORY.md` 的索引行。

## 安裝

1. 確認這台機器叫得起 Python 3.7 以上：`python --version`。指令名是 `python3` 的機器，後面每一處 `python` 都換成 `python3`，`settings_hooks.json` 裡的 `"command": "python"` 也一樣。

2. 腳本用這個 clone 裡的 `claude/hooks/self_check_gate.py`，不複製到別處：刪除 hook 用的是同一個檔。這個 clone 要放在不會被搬走或刪掉的位置：腳本檔不見時 Python 的退出碼也是 2，每一筆寫入都會被擋下。

3. 驗收腳本。下面兩條指令的結果要和預期相同，`<腳本>` 換成第 2 步的絕對路徑。

   Git Bash、macOS、Linux：

   ```
   echo '{"session_id":"install-check","tool_name":"Write","tool_input":{"file_path":"x.txt","content":"x"}}' | python <腳本> write; echo "exit=$?"
   echo '{"session_id":"install-check","tool_name":"Bash","tool_input":{"command":"ls"}}' | python <腳本> long-task; echo "exit=$?"
   ```

   PowerShell 7：

   ```
   '{"session_id":"install-check","tool_name":"Write","tool_input":{"file_path":"x.txt","content":"x"}}' | python <腳本> write; "exit=$LASTEXITCODE"
   '{"session_id":"install-check","tool_name":"Bash","tool_input":{"command":"ls"}}' | python <腳本> long-task; "exit=$LASTEXITCODE"
   ```

   預期：第一條印出以「擋下：寫入前先自檢。」開頭的訊息與七題，`exit=2`；第二條什麼都不印，`exit=0`。
   驗收完刪掉 `~/.claude/self_check/install-check/` 這個資料夾。

4. 放 memory。把 `memory/` 的四個檔複製進這個 session 的 memory 目錄（系統提示裡寫的那個路徑），再把 `memory_index_lines.md` 裡的四行加到同一個目錄的 `MEMORY.md` 結尾。
   - memory 目錄裡已經有同名的檔：不覆蓋，停下來告訴使用者。
   - 這個 session 沒有 memory 目錄：停下來告訴使用者。
   - memory 目錄是一個專案一個，hook 是所有專案都生效。到另一個專案工作時，這一步在那個專案再做一次。

5. 接上 hook。把 `settings_hooks.json` 的四組 hook（`PreToolUse` 兩組、`PostToolUse` 一組、`PostToolUseFailure` 一組）併進 `~/.claude/settings.json`：檔案裡已有的設定與 hook 全部保留，只加這四組；檔案不存在就建一個只含這四組的。四組都要接：少了後兩組，放行過的呼叫之後原樣再送都不會被擋。`<absolute path to>` 換成第 2 步腳本所在資料夾的絕對路徑。併完確認整份檔仍是合法的 JSON。

6. 驗收 hook 已接上。用 Write 建一個檔 `~/.claude/self_check/install_check.txt`，內容是 `check`。
   - 預期：被擋下，訊息以「擋下：寫入前先自檢。」開頭。照訊息把答案寫進答案檔，再把同一個 Write 原樣重送，這一次寫入成功。然後刪掉 `install_check.txt`。
   - 沒有被擋下：請使用者在 Claude Code 開一次 `/hooks`，或重開 session，再做一次這一步。

## 裝好之後

- `Edit`、`Write`、`NotebookEdit` 的每一個呼叫都會被擋一次。
- 例外：一筆 `Edit` 只改了某一行裡的數字（新舊文字都只有一行，把數字遮掉之後相同），而同一個檔的同一行在十分鐘內有一筆這樣的 `Edit` 答過題放行，這一筆不擋。十分鐘從答過題的那一筆算起。
- 答案通過之後，呼叫被別的檢查攔下而沒有執行：原樣重送會直接放行，不必再答。呼叫執行過之後，同一個呼叫再送會重新被擋。
- `Bash`、`PowerShell` 的呼叫帶下面任何一項才會被擋：`run_in_background` 是 true、`timeout` 超過 60000 毫秒、指令文字裡有整個詞的 `sleep` 或 `timeout /t`。
- `Agent`、`Workflow`、`ScheduleWakeup` 的每一個呼叫都會被擋一次。
- 寫答案檔那一筆 Write 不會被擋。
- 放行過的每一份答案留在 `~/.claude/self_check/<session id>/answered/`，腳本不會刪它們。

## 可以調整的地方

都在 `self_check_gate.py` 開頭，改完存檔，下一個呼叫就生效。

- `WRITE_QUESTIONS`：寫入的題目，現在七題。
- `LONG_TASK_QUESTIONS`：等待或長時間執行的題目，現在三題。
- `MINIMUM_ANSWER_CHARACTERS`：每一題的答案最少幾個字元，現在 10。
- `MAXIMUM_ANSWER_CHARACTERS`：每一題的答案最多幾個字元，現在 120。
- `WRITE_ANSWER_REQUIREMENTS`：個別題目的答案另外要過的檢查，現在有兩題：「是否已有等價實作？」只收以「沒有」或「有，這筆用它」開頭的答案；問 log、探針、計數的那一題只收以「不是」開頭的答案。把其中一題從 `WRITE_QUESTIONS` 拿掉時，它的這一項也要一起拿掉；只拿掉題目，腳本一執行就出錯，之後的呼叫都不會被擋。
- `SECONDS_AN_EDIT_OF_NUMBERS_IN_AN_ANSWERED_LINE_GOES_UNASKED`：只改一行數字的 `Edit` 答過題之後，同一行再改數字多少秒內不擋，現在 600。
- `NUMBER`：什麼寫法算數字，現在是整數與小數；名稱裡的數字（例如 `var1`）不算。
- `LONG_TIMEOUT_MILLISECONDS`：`timeout` 超過多少毫秒算長時間，現在 60000。
- `TOOLS_THAT_ALWAYS_RUN_LONG`：每一個呼叫都算長時間的工具。
- `WAIT_WORDING`：指令文字裡算作等待的詞。

題目問到某一條規則時，那條規則要在 memory 裡找得到；換題目時一起換 memory。
要多擋一個會寫入的工具（例如某個 MCP 工具），把它的工具名加進 `settings.json` 三個地方的 `matcher`，用 `|` 隔開：`PreToolUse` 第一組、`PostToolUse`、`PostToolUseFailure`。

## 移除

從 `~/.claude/settings.json` 拿掉這四組 hook。腳本 `claude/hooks/self_check_gate.py` 留著，刪除 hook 要用它。`~/.claude/self_check/` 底下的答案記錄不會自己消失，要不要刪由使用者決定。
