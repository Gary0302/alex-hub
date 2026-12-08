# alex-hub 設計紀錄（原作者的使用與決策筆記）

> 這份是原作者在自己的 Mac mini 上跑 alex-hub 時寫的完整設計紀錄，保留每個功能**為什麼長這樣**、實測踩過的坑和殘餘風險。
> 開源時已經去識別化：「owner」＝裝這套的人；原本私人專案的段落換成通用說法；IP、帳號、路徑換成佔位符。
> 日期是原作者做決定的時間。安裝步驟請看 [README](../README.md) 和 [setup.md](setup.md)。


Alex 是一個**一直開著的互動式 Claude Code session**，跑在 Mac mini 的 tmux 裡。
owner 透過 **Discord** 跟它講話、決定修不修；各專案的 watcher 把線上故障丟給它診斷。
不用 `claude -p`：同一段對話一直延續，掛了用 `--continue` 接回來。

```
Mac mini（gui/501 登入 session）
├─ launchd app.alexhub.hubd（常駐）── hub/hubd.py
│    ├─ 收件口 127.0.0.1:8790 ← 各專案 watcher POST 事件
│    │    kind=issue → 開一個全新的 worker（hub/workers.py）；其他 → 轉給 Alex（8791）
│    └─ Discord slash command（只認 owner；不經過 Alex，Alex 忙的時候也能用）
├─ launchd app.alexhub.supervisor（每分鐘）── hub/supervisor.py ensure
│    ├─ tmux "alex" ── bin/alex-session ── claude --dangerously-skip-permissions --continue
│    │    ├─ Discord plugin（官方，--channels）  ⇄ owner 在 Alex 頻道聊天
│    │    └─ alex_events（hub/event_channel.py，channel＋HTTP 127.0.0.1:8791）
│    ├─ 收 worker：做完／超時／停太久 → 關掉、Discord 結算
│    ├─ watcher 心跳：30 分鐘沒成功跑完 → Discord
│    └─ 外部巡檢：每 10 分鐘跑 check --json（網站、部署、DB 數字），同一項連兩次紅才發、恢復再發一次
├─ tmux "diag-373-…"、"fix-373-…"（拋棄式 worker）── claude --strict-mcp-config（alex_tools＋connect）
├─ tmux "s-<名字>"（具名 session，/session new）── claude --strict-mcp-config（connect），cwd sessions/ 或 ~/code 底下指定的資料夾
├─ launchd app.alexhub.dashboard（常駐）── http://127.0.0.1:8780 ＋ Tailscale IP
└─ 各專案 watcher（例：app.your-app.watcher，每 5 分鐘）
```

## 怎麼用（Discord 打 `/help` 是短版，內容在 `hub/usage.py`）

**原則：看狀態不花 token → 問和分派找 Alex → 做事開 session → 決定按按鈕。**

| 你想… | 去哪 | 誰動手 | 花 token |
|---|---|---|---|
| 看現況、該處理什麼 | #status 面板（最上面「等你」；每個 session 的 goal、cache 熱不熱、方案用量）、`/check` `/usage` `/ctx` `/workers` | hub | 不花 |
| 問一下、交辦 | #alex 直接講 | Alex 分流：答得完就答，要做事就開 session | 少 |
| 做一件事（改 code、查資料、新專案） | `/session new 名字 [folder:資料夾]`，或叫 Alex 開 | 具名 session | 主要花在這 |
| 線上故障 | 不用動，看 issue 討論串的 🟢🟡🔴 | watcher → worker | 中 |
| 修那張 issue | 串裡 `/fix` | worker（開 PR、Codex 審） | 中 |
| 用戶回饋 | 預設是審稿卡（會 @你）；`/autoreply on` 之後意圖明確又安全的會自動回一則（卡片貼出 10 分鐘內按「先不要」可擋） | watcher → reply worker → hub 判斷、送 | 少 |
| merge、回用戶 | 按按鈕 | hub（LLM 只提案，按了才執行） | 不花 |
| session 要你許可 | 對那則請求按 Discord 的「回覆」寫字（session 收到會在你那句加眼睛反應）；直接打在 #alex 的，Alex 會貼「轉給」按鈕，你按了才轉；也可以回到通知第一行那個 PID 的終端機 | 結束後加 ✅ 移到 #archive | 那邊花 |
| 筆電要闔上 | Claude Code 打 `/handoff` | 對話和程式碼搬到 mini，變具名 session | 接著花 |
| 回到筆電 | 終端機 `alex-pull 名字` | 搬回來，接著跑 `claude --resume` | 接著花 |
| 討論串太多 | hub 每小時自動收；跟 Alex 說「整理討論串」 | hub／Alex | 不花／少 |

三種角色：

| | Alex | 具名 session | worker |
|---|---|---|---|
| 壽命 | 永遠開、同一段對話 | 開到你 `/session end`，同名可接回 | 一張 issue，做完收 |
| 誰開 | supervisor | 你、Alex（`open_session`）、`/handoff` | watcher、`/fix` `/diag`、Alex（`start_worker`） |
| 講話的地方 | #alex | 自己的討論串 | issue 討論串 |
| 工作目錄 | `session/` | `sessions/`、`~/code/<資料夾>`、交接的 worktree | `worker/`（在 `/tmp` 開 worktree） |
| MCP | 帳號連接器＋plugin 全部（**hook 只放行唯讀**）、Discord、hub 工具 | `--strict-mcp-config`：connect、`propose_user_reply` | `--strict-mcp-config`：connect、`claim_issue`、`post_issue_report`。**回饋的 reply worker 另外隔離**：`--restricted`、只有 Read／Grep／Glob（程式碼快照）＋`read_feedback`／`user_context`／`propose_user_reply`／`post_feedback_report`，沒有 shell、沒有 connect（見下面「用戶回饋」） |
| 不准 | 全部都不准 merge、推 main、force push、部署、讀密鑰、寫正式 DB；只有 owner 按按鈕或點頭才發生 | 同左 | 同左 |

實際用量（2026-10-26～11-05 對話紀錄的輸出 token）：具名 session 77 萬（72%）、Alex 19 萬（18%）、worker 10 萬（9%）。owner 找 Alex 10 天只有 15 句，多半是 `fix it`、`merge`、`yes` 這種短句，所以 Alex 的設計重點是**分流**而不是做事。

**Alex 對外的防線**（`hub/guard_outbound.py`，2026-11-05）：Alex 沒開 `--strict-mcp-config`，帳號連接器都載入了，而且跳過確認模式下呼叫不會有提示。盤點時實測它真的能呼叫 Gmail 的 `send_message` 和 Vercel 的 `create_deployment`。現在 MCP 預設擋，只放行唯讀動作（`get`、`list`、`search`…），讀環境變數、token 也擋；操作機器的工具全擋。新的連接器不用改就是安全的。

**用戶回饋的自動回覆**（owner 2026-11-11 授權，hub/user_reply.py）：watcher 看到專案的回饋資料有新的一筆 → hubd 開 reply worker（`fb-<回饋id>-…`，討論串「💬 回饋 #id」）唯讀查、分類、`propose_user_reply`。hub 再過一道 `auto_block`：worker 自己分的類要是怎麼用／紀錄疑問／道謝三類；對象要是留回饋的人（完整 id 比對，watcher 給的）；≤500 字；沒連結；沒命中錢、帳號、個資、承諾的**關鍵字與數字樣式**；每則回饋一次（同一則的所有 worker 合算）；同一位用戶 24 小時一則（送達不明也算）。**殘餘風險（2026-11-11 已告知 owner，他接受了）**：分類是 LLM 判斷、承諾和錢靠字詞樣式擋，換個說法可能漏。真正的保險是倒數中的「先不要」。

**回饋＝用戶可控的文字，reply worker 是隔離的**（2026-11-20 資安盤點；分支 `fix/feedback-injection-20261120`）：
以前 reply worker 跟 diagnose 一樣是 `--dangerously-skip-permissions`＋完整 shell，一則誘導成功的回饋就能讓它用 owner 帳號做任何事
（`guard_secrets` 的字串比對擋不住刻意繞路：自己組路徑讀 DB 連線字串、`python -c` 呼叫 `gh pr merge`、寫 `merges.json` 讓 hub 自己 merge）。現在：
- 啟動參數（`workers.launch_args`）：`--restricted --tools Read,Grep,Glob --permission-mode dontAsk`、每個 worker 一份 `--settings`（allow 白名單、deny、`guard_reply` 一個 hook：它也跑 `guard_secrets` 的比對）。hook **從進來到結束都有期限**（資安審查第二輪 S4；實測 Claude Code 的 hook 逾時＝放行）：
  外層 `perl alarm 12` 再 exec python（python 起不來、import 卡住也會被殺）、最外面 `|| exit 2`（exit 1、被殺都變成擋）；python 裡自己的 8 秒期限一到只寫標記檔就 `os._exit(2)`；
  擋下時先寫不需要鎖的標記檔，再用最多等 1.5 秒的鎖寫 workers.json；Claude Code 那邊的 timeout 30 秒、
  MCP 只有 alex_tools、不帶 connect。規則在 `worker/REPLY.md`（`--append-system-prompt`；`--restricted` 不載入 CLAUDE.md）。2026-11-20 在 mini 實測：Bash 不存在、worker/ 和快照以外讀不到、hook 照樣生效、
  **`--strict-mcp-config` 擋不到 plugin 自己註冊的 `mcp__easel__chart`**——所以 `guard_reply` 是白名單，不是黑名單
- 程式碼只給**快照**（`workers.reply_source`）：clone 的 HEAD 用 `git archive` 匯出追蹤檔到 `worker/reply-src/<sha>`（gitignore；在 reply worker 的工作目錄裡，不用 `--add-dir`——實測 `--add-dir` 新資料夾會跳信任確認框），只收一般檔案（symlink／hardlink 不帶）、敏感檔名和大型二進位不帶、檔案唯讀。
  clone 本身（有 `.venv`、`.git`、沒追蹤的檔案，哪天有人放 `.env` 進去就讀得到）不再給 reply worker。`guard_reply` 對 Read／Grep／Glob 用同一套檢查：
  realpath（解 `./`、`..`、symlink，不分大小寫）要在 worker/ 或快照裡、路徑上不能有敏感檔或敏感資料夾、Glob 樣式和 Grep 的 glob 不能跳出或指名敏感檔、
  對資料夾搜尋時那棵樹裡有敏感檔或 symlink 就整個不准（資安審查第一輪 S2）
- DB 只走 `user_context(kind)`（hub 用 argv 跑專案 watcher 的 `feedback-context <回饋 id> <種類>`：幾種固定 SQL，identity 在 SQL 裡由回饋 id 綁定，
  回饋 id 是 hub 記的；模型只選種類和筆數、不能寫 SQL；次數在 workers.json 的鎖裡保留，同時只跑一個；資安審查 S1／S5）；回饋原文只走 `read_feedback`（watcher 的 `feedback <id>`，固定 SQL）
- 兩個工具的結果都過 `hub/untrusted.py`：拿掉控制／零寬／方向／tag 字元、< > 換全形、長度上限，包在每次隨機的 `<<<UNTRUSTED_…>>>` 標記裡
- 可疑標記（`untrusted.flags`：像在下指令、提工具或密鑰、要別人的資料、隱形字元、連結、很長…；watcher 送 `meta.flags`、`read_feedback` 再看一次）、worker 有動作被擋下、沒用 `read_feedback` 讀過、owner 在討論串追問過（worker 還在跑也算：`hubd.deliver_worker` 先記 `followup_at`、把還在倒數的改成審稿卡，再把話貼進去；資安審查第二輪 S9） → **一律審稿卡**，卡上寫 ⚠️ 要特別看什麼。
  判斷看 `workers.reply_risk`：workers.json 裡的**永久**風險代碼（hook 和 MCP 工具每一次拒絕都寫；寫不進去留 `reply_risk/<worker>` 標記檔）＋worker 對話紀錄裡被拒絕的工具呼叫（`--settings` 的 deny 在 hook 之前就拒絕，只看得到這裡）；
  **讀不到就當有風險**。提案時查一次，倒數到了要送之前 `take_one` 再查一次（草稿記著是哪個 worker；資安審查 S3／S4）。
  這些狀態以**回饋**為單位累積（`workers.same_feedback`：同一個 repo、同一個回饋 id 的所有 reply worker；資安審查第三輪 S10）：
  第一個 worker 被擋過、留了標記檔、讀到可疑處、被追問或接回過之後失敗重開，新的 worker 一樣不能自動；前一個 worker 的對話紀錄讀不到也不准。
  只有「這個 worker 有沒有用 `read_feedback` 讀過」看自己。會為同一則回饋開新 worker 的只有 `hubd.handle_feedback`（watcher 重送、前一個沒交差就掛了）；
  Alex 的 `start_worker` 在伺服器端只收 diagnose／fix，owner 的 `/fix` `/diag` 也只開這兩種；接回（`workers.resume`）是同一個 worker
- 任何卡（含 Alex、具名 session）：內文有隱形或控制字元就退回；其他檢查都對 NFKC、NFKC 去空白、NFKC 去空白和分隔標點三個版本再看一次（全形、全形空白、「s.k.-.…」這種每個字元插標點的拆字）；
  金鑰前綴不用 Unicode `\b`（中文緊鄰時不成立），改用「前一個字元不是 ASCII 英數」；
  像金鑰、JWT、私鑰、identity、32 字以上英數 token 就退回；自動回覆另外不准有 `@` 和**任何**單獨的 6 碼 hex（`abcdef`、`123456` 也算；誤擋只是改成審稿卡）。
  這些是最後一道把關，**不是**機密的邊界：邊界是 S1 的固定查詢和 S2 的快照＋路徑檢查
- 稽核：`~/.config/alex-hub/reply_audit.jsonl`（600，只記工具名、放行／擋下、**固定的原因代碼**、分類 enum、快照裡的相對路徑，不記內文）；結算那行附摘要，有被擋下的另外 @owner。
  稽核檔只是紀錄、超過 2MB 會砍半，**不拿來做決定**（決定看上面的永久風險代碼）。被 `--settings` 的 deny 直接拒絕的（例如讀 `~/.config`）不會經過 hook，只在 worker 的對話紀錄（實測過）
- 同一位用戶一天最多 `max_feedback_per_user_per_day`（3）則回饋開 worker；超過的回饋照樣留在專案自己的後台
- 自動 merge 的倒數只給 `/fix` 開的修復 worker（和 Alex）：`event_channel.auto_merge_allowed`。reply worker 本來就叫不到 `post_issue_report`

這次之後的殘餘風險：reply worker 讀得到的是這位用戶自己的資料和不含密鑰的程式碼快照，誘導成功最多讓**草稿**寫錯——
草稿要嘛 owner 審，要嘛過自動回覆的全部條件（可疑回饋、被擋過的 worker 不會走到這步）；diagnose／fix worker、Alex、具名 session 還是全權限，
它們讀到的告警原文、DB 欄位也可能夾帶用戶的字（見 2026-11-20 盤點的「其他路徑」）。過了貼倒數卡，`auto_user_reply_after_min`（10）分鐘後 hubd 送；卡沒貼出去就不送。沒過是一般審稿卡。**預設關**（`auto_user_reply: false`），owner 接受殘餘風險之後自己打 `/autoreply on` 開（明確動作，不靠預設值）；`/autoreply off` 把還在倒數的全部改回審稿卡。

**要 owner 注意才 @他**（owner 2026-11-11）：`discord_post` 只讓 `<@owner>` 真的通知（`allowed_mentions.users`），別人和 @everyone 照舊不通知。等他按的審稿卡、卡在確認框的 worker、沒處理完的回饋會 @；Alex／session／worker 的 CLAUDE.md 也要求它們要他決定時開頭 @他。

**討論串只留值得看的**：`/session end`、`alex-pull` 當下收起；supervisor 每小時收「結束的 session（閒 1 小時）」「已經停掉的 session（閒 1 天）」「回報沒壞或已 merge 的 issue（閒 1 天）」和「其他結束的 worker（閒 3 天，🔴 還沒解決的也收：issue 還開在 GitHub、儀表板首頁，owner 2026-12-03）」。具名 session 3 天沒動也會自動收（見「記憶體上限」）。收起＝Discord 封存，有新訊息自動浮回來。任何東西還在等 owner 就不收（審稿卡、Merge、卡在確認框的 worker、任何還掛著按鈕的訊息）。

## 日常

| 要做的事 | 指令（在 hub 的資料夾，預設 `~/code/alex-hub`） |
|---|---|
| 看狀態 | Discord **#status** 頻道：hubd 找到名字叫 `status` 的頻道就把面板開在那裡（Uptime Kuma 式 embed：Mac mini／Hub／Claude Code／各專案，「🟢 \| 名稱 — 細節」，全綠是藍邊、有黃紅就變色），每 30 秒改，被刪掉會再開。沒有 #status 時 `/status` 開在打指令的頻道· 儀表板 `http://<Tailscale IP>:8780` · `.venv/bin/python hub/status.py` |
| 覺得壞掉了 | `bin/reload`（或 Discord `/reload`、儀表板首頁的「安全重載」按鈕）：檢查程式碼（compile／import／測試）→ 備份狀態檔 → 重開 hubd、儀表板 → 跑一次 supervisor → 驗收，結果發 Discord。`--alex` 連 Alex 也重開（接回對話，它在跑就等）· `--dry-run` 只檢查 · `--force` 檢查沒過也做。程式碼壞了就**不會**重開。worker、具名 session 不受影響 |
| 進去跟 Alex 講話 | `ssh mini -t /opt/homebrew/bin/tmux attach -t alex`（離開：`Ctrl-b d`） |
| 遙控器 | 瀏覽器開 `http://<Tailscale IP>:8780/remote`（筆電、手機都行，tailnet 內；儀表板其他頁也一樣只給自己的另一台裝置）：看畫面、打字、按鍵、傳檔到那個 session 的工作目錄、按「＋ 新的」開具名 session。mini 自己連不進去 |
| 重開（接回對話） | `.venv/bin/python hub/supervisor.py restart` |
| 整套系統關／開（拔電、搭飛機） | Discord `/system off`（`shutdown:True` 順便讓 mini 關機）／`/system on`、儀表板首頁的「關閉／開啟整套系統」，或 `.venv/bin/python hub/system.py off [--shutdown]`／`on`／`status`。細節見「一定要知道的事」的「整套系統關／開」 |
| 丟一則訊息給 Alex | `.venv/bin/python hub/supervisor.py send "…"` |
| Discord 指令 | `/ctx` 一行 context（加上 goal、cache）· `/peek [worker]` 在做什麼 · `/stop [worker]` 中斷 · `/compact [指示]`（一律要求中文摘要）· `/usage` 方案用量（讀 statusline 快照，不花 token、不打進 Alex）· `/goal condition:<條件>｜clear｜留空看現況`（做到條件成立才停；達成時 session 討論串收到「目標達成」）· `/rc` · `/model <名字> [Alex／worker]` · `/effort <等級> [Alex／worker]` · `/check [專案]` 專案現況（不花 token） · `/fix <issue>` · `/diag <issue>` · `/workers` · `/kill <worker／issue>` · `/restart` |
| 多開 session | 在任何頻道打 `/session new <名字> [model] [effort] [folder]`（folder＝`~/code` 底下的資料夾，沒有就新建，session 開在那裡；不限登記的專案）→ 在 #status 底下開同名討論串（把你拉進去）、起一個常駐 Claude Code；在討論串裡講話＝跟它講，回答自動貼回來（中途旁白是小字）。在討論串裡用 /ctx /peek /stop /compact /rc /model /effort 就是對它。`/session list`、`/session end`；同名再 new＝接回同一段對話。`/session keep <名字>`＝一直開著（不閒置回收、tmux 不在 supervisor 會自己開回來，`on:False` 取消）。每天 `session_digest_hour`（預設 10 點）hub 在 Alex 頻道 @你列出還開著、沒設成一直開著的 session，附「一直開著」「結束」按鈕；之後在別處 `/session end`、`/session keep` 或刪掉它的討論串，清單上那一列會劃掉、按鈕拿掉。刪掉 session 的討論串＝結束那個 session（對話留著，同名 `/session new` 接回、開新的討論串） |
| 交接到 mini | MacBook 的 Claude Code 打 `/handoff [說明]`：整段對話＋程式碼搬過來，變成一個具名 session，在討論串接著做 |
| 收回 MacBook | MacBook 終端機 `alex-pull <名字>`：停掉 mini 那邊、帶回對話和程式碼、接著跑 `claude --resume`。`alex-pull alex`＝複製一份 Alex 的對話（Alex 繼續跑）。`alex-handoff list` 看清單 |
| 藏討論串 | Alex 用 `hide_thread`（Discord 封存，有新訊息會浮回來）；跟 Alex 說「整理討論串」。任何還有按鈕的訊息、審稿卡、Merge（含「先不要」之後）、卡在確認框的 worker 都不准藏 |
| 看 worker | 每張 issue 一個討論串（掛在 #status 底下）：過程、報告、結算都在那裡，在串裡講話＝跟 worker 講、打 `/fix`（不用編號）就修。也可以 `/workers`、`/peek 373`、`tmux attach -t <名字>` |
| 裝／移除 launchd | `.venv/bin/python hub/supervisor.py install`／`uninstall` |
| 在 GUI session 裡跑指令 | `bin/gui-run "<指令>"`（SSH 裡要用 gh／claude 時） |
| 測試 | `uv run --with pytest pytest tests -q` |

## 一定要知道的事

- **goal、cache、方案用量**（`hub/claude_state.py`，2026-11-17）：Claude Code 每次畫 statusline 都給一份 JSON，裡面有 `prompt_cache`（熱不熱、`expires_at`、冷了要重建多少 token）和 `rate_limits`（5 小時、7 天的百分比和重置時間）。`~/.claude/statusline-command.sh` 在背景呼叫 `bin/statusline-tap`，只存這幾個欄位到 `~/.cache/alex-hub/statusline/<session id>.json`（不存路徑、session 標題）。面板、`/ctx`、`/session list`、`/usage` 都讀這裡，不花 token。session 閒著就不會再畫：cache 用 `expires_at` 跟現在比照樣準；用量停在最後一次呼叫的數字（超過 15 分鐘會標「…前的數字」，過了重置時間寫「已重置」）。goal 看對話紀錄最後一筆 `goal_status`（`met=false`＝還在做）
- **代轉**（`hub/notify_cli.py`，2026-11-17）：session 的請求只收 owner 對那則按「回覆」寫的字。他直接打在 #alex 時，Alex 呼叫 `offer_forward`，hub 在他那句下面貼還在等的請求和「轉給」按鈕；**他本人按了**，hub 才在 `notify_forwards.json`（0600）記「請求 id → 他那則的 id」，**不存字**：`replies` 每次回 Discord 重讀那則，要是他本人打的、而且在請求之後才打的才交出去、照樣在他那句加眼睛反應。Alex 改不了字、bot 代貼的不算；候選只收這個 hub 的 bot 發的請求。他已經按了回覆的，工具會叫 Alex 不用回。**殘餘風險**（Codex 11-17）：跟所有 agent 同一個 macOS 使用者，檔案權限擋不住刻意繞路；`guard_secrets` 的 hook 擋碰那份檔和寫入函式的指令（擋意外，跟審稿中的回覆同一級）。就算檔案被改，最多只能把「他在請求之後真的打過的某一句」指給那個請求
- **回覆請求不叫醒 Alex**（`hub/plugin_patch.py`，owner 2026-11-22：省用量）：他對請求按「回覆」寫的話是給等那則的 session 的，Alex 收到只會說「不用轉」卻花一整輪。plugin 的 access.json 沒有這種過濾，所以 `bin/alex-session` 每次開 Alex 前替 Discord plugin 的 `gate()` 補一段：被回覆的那則是 bot 發的、開頭是請求格式（跟 `notify_cli.REQUEST_HEAD` 一樣，測試對過）就丟掉。補過的不動；plugin 更新換了版本資料夾，下次開 Alex 時再補；改版到認不出要補的地方就不補、在 #alex 講一次（同一版一次）。`python hub/plugin_patch.py --check` 看補了沒。hubd 不替這種回覆打「輸入中」，改在 3 分鐘後看他那句有沒有 👀（wait_reply 讀到才加）：沒有就在底下說「沒有 session 在等」（發請求的 session 關了、或 mbp 在睡）
- **Alex 自動壓縮**（`hubd.auto_compact_why`，owner 2026-11-22）：每分鐘看一次，Alex 閒著、cache 還熱才壓（壓縮讀 cache，便宜；冷了才壓等於先整段重寫一次，owner 睡覺時還會自己開一個 5 小時額度窗）。兩條：這輪做到 context ≥ `alex_auto_compact_k`（預設 100k）→ 做完就壓；cache 剩不到 5 分鐘就冷、context ≥ `alex_compact_before_cold_k`（預設 60k，再小壓了不划算）→ 先壓小，下一則只要重寫摘要。結果貼 #status。等 Alex 閒下來最多 1 分鐘、cache 剩不到 2 分鐘就不壓（來不及在冷之前打進去）；沒壓成（在忙、輸入框有字）10 分鐘後再試；壓完之後沒有新的一輪就不再壓（壓完還是很大也不會一直壓）。往 session 畫面打字（`session_ctl.execute`）有跨行程的鎖：hubd 和 Alex 的 `session_command` 不會把字打在一起。壓完、下一輪之前對話紀錄只有一筆 `compact_boundary`：`transcript_usage` 用它的 `postTokens`（以前 `/ctx` 會一直報壓縮前的數字）
- **安靜時段**（`common.quiet_until`、`hubd.post_quietly`，owner 2026-11-22）：他的 5 小時額度窗每天 `plan_window_anchor`（預設 09:30，**他當地的時間**，見下面「時區」）開。anchor 前 5 小時（04:30–09:30）hub 自己開工會先開一個窗、把他的窗擠歪，所以這段時間：其他事件（watcher 自己壞了的告警，只送一次）hub 直接貼 Discord、不叫醒 Alex。**回饋、故障不受影響**：任何時間都照常馬上開 worker（`hubd.ALWAYS_HANDLED`，owner 2026-11-22：有問題要能馬上偵錯、修好、部署，這最重要）。更早的不擋：那個窗在 anchor 前就結束，用的是本來閒著的額度。`plan_window_anchor` 設 `""` 關掉。owner 自己在 Discord 打的、`/diag` `/fix` 照常
- **每天替他開額度窗**（`hub/plan_kick.py`，owner 2026-11-22）：到 anchor（config 的 `plan_window_anchor`，例如 09:30，他當地；預設關）hubd 跑一次最小的 `claude -p`（Haiku、沒有工具／MCP／設定、在 `~/.config/alex-hub/kick` 空資料夾、不存對話；實測約 590 token、0.0001 美元），不叫醒 Alex。輸出的 `rate_limit_event` 帶 5 小時窗的到期時間：是這次開的就只記 log；之前就有窗開著（他的窗被擠歪了）、或失敗了才貼 #status。失敗 3 分鐘後再試，到 anchor 後 30 分鐘為止。`plan_window_kick: false` 關掉；狀態在 `~/.config/alex-hub/plan_kick.json`。
- **時區**（`common.owner_zone`，owner 2026-11-22：他會跨時區旅行）：安靜時段和開窗都照 `~/.config/alex-hub/owner_tz.json` 的時區。mbp 開了「自動依位置設定時區」，裝在 **mbp** 的 `app.alexhub.tzpush`（`mac/tz-push.sh`：`/etc/localtime` 一換就跑，另外每 15 分鐘補一次）經 ssh 跑 `plan_kick.py tz-set 時區 --source mbp`，換了會貼 #status。沒帶 mbp 出門就在 Discord 打 `/tz Asia/Taipei`；mbp 之後回報的是同一個時區就不會蓋掉它，mbp 真的換時區才跟上。都沒有就用 config 的 `plan_window_tz`，再沒有＝mini 的本地時間。`/tz` 留空看現況和上次開窗。mbp 上的裝法：
  ```sh
  mkdir -p ~/Library/Application\ Support/alex-hub
  scp mini:code/alex-hub/mac/tz-push.sh ~/Library/Application\ Support/alex-hub/
  scp mini:code/alex-hub/mac/app.alexhub.tzpush.plist.template /tmp/ && sed "s#__HOME__#$HOME#g" /tmp/app.alexhub.tzpush.plist.template > ~/Library/LaunchAgents/app.alexhub.tzpush.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/app.alexhub.tzpush.plist
  ```
- **只有 Alex 連 Discord**（`supervisor.stop_stray_discord`，2026-11-22）：supervisor 每分鐘把不在 Alex 底下的 Discord plugin（連子行程）收掉，一天在 Discord 講一次是誰開的。mini 上的 Cursor 會照開 `~/.claude/plugins` 的 plugin（抓到一支 0.0.5 從 11/19 連著）：同一個 bot 多一條連線會在 owner 每句加 👀（hubd 就看不出請求回覆有沒有 session 收到）、回覆請求的過濾也不在它身上。worker、具名 session 本來就不帶（`--strict-mcp-config`、settings 關掉 discord）
- **mini 重開／網路晚到**（2026-11-19；11-18 一天重開五次，`last` 都記成 crash、沒有 panic，多半是停電）：
  - Alex 的 Discord plugin 開機時查不到 discord.com 就結束、Claude Code 不會重開它（11-18 連三次，Alex 一天多收不到 Discord、面板卻是綠的）。`bin/alex-session` 先等 discord.com 查得到（最多 3 分鐘）；supervisor 每分鐘看 Alex 底下有沒有 plugin 的程式，開好兩分鐘後還不在就趁閒重開 Alex（10 分鐘最多一次、會在 Alex 頻道說一聲），漏掉的從 plugin 最後還在的時候補送（最多一天）。`/reload` 驗收和面板也看這一項
  - Discord plugin 只在 Alex 的專案設定（`session/.claude/settings.json`）啟用，使用者層關掉：Cursor 會載入 `~/.claude` 的 plugin，之前它也用 Alex 的 bot 登入，收到訊息會顯示「輸入中」然後丟掉
  - Claude Code 結束時手上還有背景工作，會把對話轉到背景、用**新的 session id** 接著跑（舊檔留 `continued-in`），hub 再拿舊 id 接回就是「回溯＋fork」。hub 開的 Claude Code（Alex、具名 session、worker）都設 `CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1`；接回前順著 `continued-in` 找最後有人講話的那份（`hub/claude_live.py`）；開著的時候照 `~/.claude/sessions/<pid>.json` 跟著實際的 id 走（具名 session 換 id 時 relay 從新檔結尾開始，抄過去的舊對話不重貼）。Alex 改用 supervisor 記下的 id `--resume`，不再靠 `--continue` 猜
  - owner 自己開的 tmux（不是具名 session）登記在 `user_tmux.json`，supervisor 每分鐘補回不在的視窗（`python hub/user_tmux.py list|rm <名字>`；Claude Code 視窗包在 login zsh 裡，/exit 之後留著 shell 不會又被開）
- **Alex 的「輸入中」**（2026-11-19）：plugin 只在收到訊息時送一次（10 秒就消失）。hubd 看到 owner 在 Alex 頻道講話就記下來，Alex 在忙就每 8 秒補一次，做完或 45 秒都沒開始就停（最多 30 分鐘）
- **Alex 重開時漏掉的訊息**（`supervisor.recover_missed`，2026-11-17）：Discord plugin 只收連線之後的訊息。每次 Alex 開起來，等開機的時間窗過了、Alex 閒著的時候核對**一次**（忙就等，最多 6 小時）：#alex 最近 100 則裡 owner 在重開前 2 小時到開好後 3 分鐘打的，沒有以 plugin 的 `<channel>` 訊息送進過 Alex 對話紀錄（最新兩份整份解析：送進去、排隊中都算，tool 結果和引用不算）的，經 alex_events 補送（supervisor.json 的 `missed_seen`、`missed_done_for`）
- **具名 session 一次只開一個**（`named.ensure_running`）：一直開著的自動重開、下一則訊息接回、`/session keep`、`/session end` 都拿同一把檔案鎖，鎖裡重讀登記（結束的不開、別人剛開好的不動）；開了還沒人看到輸入框的（`unready-<tmux>`），貼訊息前一定先等到輸入框出現。每天清單的按鈕綁 session 那一回的 `started_at`，舊清單動不到之後同名重開的

- **整套系統關／開**（`hub/system.py`，owner 2026-12-05：要拔電帶 mini 搭飛機）：
  - 關＝先在 `system.json` 記旗標，再收掉 worker（state `killed`，討論串貼一行，之後在串裡講話接回）、具名 session 的 tmux（登記留著）、最後才收 Alex（呼叫的可能就是 Alex）。回報貼 #alex，附「開啟」按鈕
  - 旗標在的時候：supervisor 的 `ensure` 一開頭就返回（不開 Alex、不開回一直開著的 session 和 owner 自己的 tmux、不巡檢、不收討論串）；`supervisor.start()`、`workers.spawn`／`resume`、`named._spawn` 都擋；hubd 收件口回 503（watcher 放回佇列，開回來再送）；owner 在 #alex 或 session／worker 討論串講話，hubd 回一句附「開啟」按鈕（同頻道 5 分鐘一次；回請求的照常轉）。hubd、儀表板照開
  - hubd 自己的排程在關著時也停：倒數中的自動 merge 改成 held（跟按「先不要」一樣，卡片改寫，Merge 按鈕還在）、自動回覆改成審稿卡（`hubd.hold_auto_actions`，兩個倒數迴圈每輪先看旗標；開機那一刻也不會把過期的補送）；9:30 開額度窗（plan_kick）、Alex 自動壓縮都不跑。狀態面板、請求轉送照常
  - 開回來時 Alex 只補「打開前 2 小時內」在 #alex 打的字（supervisor 的漏訊息補送），更早的不會；沒設一直開著、超過 3 天沒動的 session，supervisor 恢復巡檢後會照規則收掉（同名 `/session new` 接回）
  - `shutdown`：20 秒後用 loginwindow 的「直接關機」（不用 sudo）。macOS 擋了就是沒關，從 Apple 選單關或直接拔（東西都停了）
  - 旗標重開機後還在：插電開機＝維持關著，按「開啟」才開（清旗標、`launchctl kickstart` supervisor）。mini 開了「停電後自動開機」，但正常關機後插電不會自己開，要按電源鍵
- **狀態面板**（hub/status.py）不花 token、自己不查 DB（專案那塊是 supervisor 巡檢存下來的結果）：tmux 畫面、對話紀錄 usage、supervisor／watcher 狀態檔、上一次巡檢的燈號（存在 supervisor.json 的 patrol.items）、gh 的 autofix issue（快取 5 分鐘）。時間用 Discord 的 `<t:…:R>`；「更新」那個時間停住＝hubd 掛了 → `bin/reload`
- **外部巡檢**（`supervisor.patrol`）補的是「專案自己發不出告警」的情況：例如 Vercel 整個掛掉、部署失敗時，靠部署在上面的程式送告警的那條路也一起斷了。只在**變紅**（連兩次，間隔 2 分鐘）和**恢復**時發 Discord；網站和 GitHub 同時連不上視為 mini 自己斷網，不判定。間隔是 config 的 `patrol_min`（0＝關）

- **SSH 進來拿不到 login keychain**：claude、gh、git https 在 SSH 裡都像沒登入。
  tmux server 必須由 launchd（gui/501）開；`supervisor.py start` 在 SSH 裡會自動改走 `bin/gui-run`。
- **自訂 channel 要 `--dangerously-load-development-channels`**，每次啟動都跳全螢幕警告。
  supervisor **只**在畫面出現警告、而且游標停在「1. I am using this for local development」時按 Enter。
  其他畫面（資料夾信任、權限確認）一律不碰。
- **`--mcp-config` 載入的 server 不會被登記成 channel**（banner 會說 `no MCP server configured with that name`，
  事件被默默丟掉）。alex_events 要用 `claude mcp add --scope local`（在 `session/` 裡）登記。
- **Claude Code 2.1.310 起「專案」認的是 git 根目錄**（hub 的資料夾，不是 `session/`）。
  alex_events 的 local 登記要在那個身分底下；升版或搬目錄後在 `session/` 跑 `claude mcp get alex_events`，
  說找不到就重跑 `claude mcp add --scope local alex_events -- .venv/bin/python hub/event_channel.py`（絕對路徑）再 restart。
  專案身分一換，資料夾信任框會再跳一次，**預設選項是 No**——supervisor 不按，卡 2 分鐘會發 Discord。
  按完到 `/permissions`（Deny 分頁）和 `/hooks` 確認 deny 規則與兩個 hook 都在。
- **官方 Discord plugin 會丟掉所有 bot 發的訊息**，所以 watcher 不能用 Discord 交辦工作，要走 alex_events。
- **同一個 bot token 只能給一支程式用**：別的 bot 程式用同一個 token 會搶 gateway 連線。
- Alex 跑在 `--dangerously-skip-permissions`（owner 2026-10-26 決定）。這個模式下**仍然有效**的防線：
  `session/.claude/settings.json` 的 deny（merge、推 main、force push、vercel、讀 `.env`／`~/.config`）、
  `hub/guard_secrets.py`（任何工具碰到密鑰檔路徑就擋）、各專案的 SQL 閘門 hook、GitHub branch protection。
  2026-10-26 在 mini 上實測過 deny 規則在 skip 模式下仍會擋。

- **2.1.310 的 spinner 不寫 `esc to interrupt`**：跑的時候是「✳ Fiddle-faddling… (1m 3s · …)」、
  跑完是「✻ Baked for 6s · done」。忙不忙靠 `session_ctl._SPINNER`（「…（經過時間」）；判錯會在 Alex 跑的時候往輸入框打字
- **`--add-dir`、`--mcp-config` 會吃掉後面所有參數**：worker 的 prompt 一定要放在 `--` 後面（`workers.launch_args`）
- **`/model`、`/effort` 在 Alex 裡改會存成 mini 上所有新 session 的預設**；worker 一律在啟動時明確帶 `--model`／`--effort`
- hubd 的指令註冊在 owner 的伺服器（guild，即時生效），不是全域。bot 以前註冊過全域指令想清掉：config 設
  `"clear_global_commands_once": true`，下次啟動清一次（預設不清，開源版改的：不能無聲刪掉別的程式的指令）
- worker：同時最多一個 diagnose、一個 fix；每天最多 `max_workers_per_day`（預設 8）；diagnose 45 分、fix 150 分上限；
  停 15 分鐘沒報告會提醒、40 分鐘關掉。設定都在 `~/.config/alex-hub/config.json`（預設值在 `common.DEFAULTS`）
- watcher 的 issue 要改回丟給 Alex：config `"issue_handler": "alex"`

## Discord 頻道分工（2026-10-27）

| 頻道 | 放什麼 |
|---|---|
| #alex | 跟 Alex 講話；系統通知（巡檢、Alex 卡住、reload 結果） |
| #status | 主畫面只有狀態面板（永遠在最下面；有人打字或開新討論串就重貼）。打字沒人理，只認 / 指令，**在主畫面打的指令只回給 owner 看**（ephemeral，不留在頻道裡；`/reload` 的結果改發到 Alex 頻道）。issue 討論串、具名 session 討論串都掛在這底下 |

owner 的設計：「討論串都掛在 status 底下，主畫面打字不理、只認 / 指令」。#status 不在 Discord plugin 的名單裡，Alex 收不到那裡的字。

## issue 討論串（hub/workers.py，2026-10-27）

owner：「處理 issue 要開新討論串在那裡做，Alex 主頻道留給我的事」。

- worker 開起來時，這張 issue 還沒有討論串就在 **#status** 底下開一個（照名字找；找不到才用 config 的 `issue_channel_id`）（starter 訊息附 GitHub 連結），把 owner 拉進去（他才收得到通知）。同一張單的診斷、修、追問都用同一串（從 workers.json 找）
- hubd 把 worker 的 transcript 貼進討論串（同具名 session 的 relay：旁白小字、回答正常字）；收掉後 5 分鐘內還會把最後幾句貼完。開始、報告（post_issue_report）、結算、提醒都發在討論串，**Alex 頻道不再收 worker 的通知**
- owner 在討論串講話：worker 在跑 → bracketed paste 貼進去；已經收掉 → `--resume` 接回同一段對話再貼（追問：時間從接回算、舊報告不算、閒 `followup_idle_min` 分鐘就安靜收掉，不擋新 worker、不算每日上限）。在串裡打 `/fix`、`/diag` 不用給編號；開新 worker 會先收掉同一張單的追問
- 討論串的上層頻道不能是 Alex 頻道（plugin 會把討論串的話也轉給 Alex）。沒設或開不起來就照舊：開始／結算發在 Alex 頻道、不貼過程
- bot 沒有 Manage Threads：討論串刪不掉，只能封存；要刪請 owner 手動
- 討論串裡的 worker／session 已經收掉時，/peek /stop /compact /rc /model /effort **不會落到 Alex 身上**，改回一句「已經收起來了」（10/27 以前在做完的串裡打 /stop 會按掉 Alex 正在做的事）。在 worker 討論串改 /model、/effort 只記在那個 worker（追問接回時照用），不動 Alex 的 config
- `/session new` 在 issue 討論串裡打會被擋（不然那串的話會改送給 session）；名字已經開著、已經 10 個、或記憶體／硬碟不夠時，在開討論串**之前**就擋（不然留下一個 bot 刪不掉的空討論串）。同名接回一律先找原本的討論串
- 同名但換了 `folder`：講過話的擋（對話紀錄在原本的資料夾，換了就接不回），一樣在開討論串之前擋，剛替他建的空資料夾收回去；從來沒講過話的直接改綁新資料夾（2026-11-13：某個 session 先開在 sessions/、再加 `folder:` 被擋，還留下一個空討論串）
- owner 連續講兩句：同一個 worker／session 一次只貼一則，接回（最多等 45 秒）時第二句排在後面，不會貼進還沒開好的畫面

## issue 做完之後怎麼收（hub/issues.py，2026-12-03）

owner 12-03：面板一直掛著早就處理完的單（#445 從 11-11 掛到 12-03），討論串藏起來後連結顯示 unknown。

- **面板**：照那張單最後一個 worker 的報告分「沒壞（🟢）／要修，等你 /fix／修好了，等你按 Merge／卡住（🔴）」，Alex 處理的、hub 沒紀錄的寫「有報告」。
  編號是 GitHub 連結；討論串只在還沒藏起來時附（Discord API 查 `thread_metadata.archived`，快取 5 分鐘）。
  放多久從報告時間算（GitHub 的 updatedAt 會被「還在發生」的留言刷新，不用）：沒壞 1 天、卡住 1 天、其他 3 天，過了收成一行「N 張舊單等你決定」
- **每天的清單**：跟 session 清單同一個小時（`session_digest_hour`），每個有 issue 流程的專案在 #alex @owner 列出舊單（一則最多 5 張，放最久的先），每張四顆按鈕（`hub:iss:<動作>:<專案>:<編號>`，hubd 接、只認 owner）：
  關掉（closed completed：同指紋再出現 watcher 會重開、重查）· 不再追（closed not planned：watcher 以後不為這個指紋開單，告警照樣到後台）·
  重跑（拿掉 done／failed，watcher 下一輪交辦）· 7 天後再問（`issue_digest.json`）。按的時候單已經關了或有 worker 在做就不動
- **worker 沒報告就收掉**（逾時、停太久、自己結束）：supervisor 在 reap 之後（`issues.mark_unreported_failed`）把 GitHub 上還掛 `autofix:running` 的改成 `autofix:failed`、留言寫真正原因。
  以前要等 watcher 2 小時，這段時間佇列卡住、留言還說「session 可能掛了」（11-28 #408）。只看最近一天收掉的；gh 失敗下一分鐘再試；同一張單有別的 worker 在跑就不碰
- **watcher 一次失敗不變色**：面板和 `/check` 連續失敗 3 輪（`WATCHER_WARN_FAILURES`，≈15 分鐘）才黃；30 分鐘沒成功跑完才紅、發 Discord（跟以前一樣）

## 解決了沒有＋Merge 按鈕（hub/verdict.py、hub/merge.py，2026-11-02）

owner：「Discord 訊息第一眼就要看到解決了沒，然後我給它 merge 的權限，不然修好了還是要等我」。

- 報告那則（post_issue_report 發的）**第一行一定是燈號**：🟢 沒壞，不用修（`no_action`）／🔴 還沒解決：要修（`diagnosed`）／
  🔴 還沒解決：卡住了（`failed`）／🟡 修好了，等你按 Merge（`fixed`）。fixed 的燈號 hub 自己去 GitHub 對過：
  PR 查不到、不是 `autofix/` 分支、CI 沒過、Codex 沒 APPROVE 都不會說「修好了」。第二行小字是 CI 與 Codex 結果
- worker 收掉的結算改成小字（時間、token）；沒報告就收掉（逾時／卡住／自己結束）第一行是 🔴 還沒解決
- **「Merge 並部署」按鈕**：只有 fixed＋CI 沒壞＋Codex APPROVE（或只剩 nit）才有。custom_id `hub:merge:<專案>:<PR>:<head sha>`，
  hubd 的 `on_interaction` 接（Discord plugin 只認 `perm:…`，不會搶）。只認 owner；同一個 PR 連按只跑一次
- 按下去（merge.run）：PR 要 OPEN、base main、`autofix/` 分支、不是 draft、**head 還是報告當下那個 commit**（之後又推過＝
  owner 沒看過，不 merge）→ 落後 main 就 `gh pr update-branch`（merge，不 rebase）再等 CI（最多 `merge_ci_wait_min`）→
  CI 每一項都過 → `gh pr merge --merge --match-head-commit` → 確認 MERGED 才刪分支 → 等 merge commit 上 Vercel 的
  commit status（最多 `deploy_wait_min`）→ 改那則訊息的第一行（🟢 已解決・已上線／🔴 部署失敗…）並另發一則通知
- **worker／Alex 本身還是不能 merge**（deny 規則沒動）：merge 只會在 owner 按了之後、由 hub 的程式做。
  可以重試的失敗（CI 等太久、GitHub 拒絕）按鈕會回來；不會再試的（CI 沒過、有衝突、被推過）按鈕拿掉
- PR 內文有 `Fixes #N`，merge 會把 issue 關成 completed；同一個告警之後再出現，watcher 會重開
- **自動 merge**（`auto_merge_after_min`，開源版預設 0＝關；原作者 11/2 開成 10 分鐘）：報告附了 Merge 按鈕、而且 Discord 確定發出去了，就在
  `~/.config/alex-hub/merges.json` 記一筆 pending、訊息多一行「⏱️ HH:MM 前沒等到你，hub 會自己 merge」和「先不要」按鈕。
  hubd 每 30 秒看一次（`merge.take_due`），倒數到了就跑**同一個** `merge.run`（檢查一樣）。`auto_merge_after_min`（預設 10，0＝關掉）
  - 「先不要」＝held：永遠不自己 merge，owner 按 Merge 照樣可以。正在跑（running）的不會被跑第二次（按鈕、倒數都一樣）
  - 同一個 PR 有新報告（worker 改了再報）：新的一筆蓋掉舊的、重新倒數，舊訊息的按鈕拿掉（舊按鈕按了也會被擋：綁的 sha 不同）
  - 新報告**不能 merge**（沒修好、Codex 沒過）或同一張 issue 開了**別的 PR**：舊的倒數一律作廢（`merge.supersede`，superseded），
    舊卡片的按鈕拿掉，按到也會被擋（2026-11-20 審查前，舊倒數會照跑、自己 merge）
  - 自動跑出 retry（CI 等太久、GitHub 拒絕）**不會自己再試**，按鈕回來等 owner。gh 一下 502 會等一下再看，連 3 次才放棄
  - hubd 半路重開（/reload、當掉）留下的 running：hubd 一開起來就改成 interrupted、把 Merge 按鈕放回來、@owner 去 GitHub 看做到哪

## 交接（hub/handoff.py，2026-11-05）

同一支檔案兩邊跑：mini 上是 `hub/handoff.py`，MacBook 上複製成 `~/.local/bin/alex-handoff`（只用標準函式庫）。
**安裝／更新 MacBook 那邊**：第一次 `scp mini:code/alex-hub/hub/handoff.py ~/.local/bin/alex-handoff && chmod +x ~/.local/bin/alex-handoff && alex-handoff self-update`，之後改了就 `alex-handoff self-update`（連 `alex-pull` 和 `/handoff` 一起更新）。

- **認 session**：`CLAUDE_CODE_SESSION_ID`，多個 session 平行也不會搬錯。收回時這段對話還開在 MacBook 就拒絕
- **對話**：連 subagent、存到檔案的工具輸出一起，放到 `claude --resume` 找得到的地方；交接那一輪沒寫完的工具呼叫會切掉。目的地已有不同版本就改名 `.before-handoff-<時間>` 留著
- **程式碼**：`git bundle`，不經過 GitHub。快照用暫時的 index 做，不動來源的 index 和工作目錄；到了一律開新 worktree（`~/.cache/alex-hub/worktrees/<名字>`），未提交的改動在 staged；絕不重用舊 worktree、不移動既有分支（同名不同內容就開 `handoff/<名字>`）。**舊 worktree 不會自動清**。不是 git repo 的資料夾整包複製，不刪東西，不同的舊檔改名 `.before-handoff`
- **帶哪些 repo**：工作目錄的 repo，加上這段對話寫過檔案或 `cd` 進去過的 repo 和 worktree，最近動過而且有改動的當工作目錄。工具輸出、記憶檔、Bash 裡只是看一下的路徑都不算。主 checkout 還有別的 session 開著時，只帶這段對話動過的髒檔案，其他列在「留在原地」；沒有別人就全帶
- **直接用現成的 clone 的條件**：HEAD 就是快照、工作目錄乾淨、而且不是受保護的 clone。其他一律開 worktree
- **不帶**：密鑰檔（`SECRET_RE`，只回報檔名）、`.gitignore` 的檔案、20 MB 以上的檔案、裡面又包一個 repo 的資料夾。`SECRET_RE` 只看工作目錄的檔案：本機已經 commit 的東西會原樣跟著 bundle 走（只在 owner 自己的兩台之間）。記憶索引帶唯讀快照（`~/.cache/alex-hub/handoff/<名字>/in/memory`），在 mini 改不會帶回去
- **接手的 session**：開在 worktree，`--settings` 帶上 sessions/ 的 deny 和 hook（2026-11-05 實測：`gh pr merge` 被 deny 擋、密鑰路徑片段被 hook 擋、沒有 Discord 和 Vercel MCP）。第一則訊息講清楚環境差異，並說明 MacBook 上給的核可到這裡不算數
- **資料夾信任框**：只有 owner 自己指定的資料夾（`/session new folder:`、交接）和 Alex 剛建的空資料夾才替他答 Yes。Alex 常駐 session 的信任框仍然不碰

## 回覆用戶（hub/user_reply.py，2026-11-04）

owner：session 可以設計這通 API 呼叫，但自己不能發。

- Alex 和具名 session 呼叫 `propose_user_reply(code, text, why)` → 工具查對象、貼審稿卡（Alex 頻道／session 自己的討論串）。**這一步不會發送**
- owner 按「送出」→ hubd 的 `reply_button` 跑專案 plugin 的發送程式（`PUSH_SCRIPT`，用 plugin 的 `PUSH_PYTHON`、自己讀發送 token）。
  「不要送」＝取消。**沒有倒數**：訊息推到用戶手機收不回來
- 送出去的字＝卡片上的字：太長（上限 1500）、含 ``` 或含用戶 id／token 的內文直接退回，不截斷也不遮蔽。按鈕綁（對象＋內文）的雜湊，狀態檔被改過就不送
- 同一份只送一次；送到一半 hubd 掛了不重送（狀態不明，要 owner 先確認）；同一位用戶有新草稿，舊卡作廢
- 倒數卡（自動回覆）的「先不要」＝不要自動送，卡片改成一般審稿卡（送出／不要送），草稿留著
- 狀態在 `~/.config/alex-hub/user_replies.json`（600）；送完就把 identity 和內文擦掉，只留代碼和結果，7 天後整筆刪除
- **防線等級跟 merge 一樣**：session 沒有發送的工具，hook 擋提到 `reply_push`（發送程式的命名慣例）的工具呼叫——擋意外，不是擋處心積慮的繞路（session 跟 hubd 是同一個 macOS 使用者）
- worker 沒有這個工具（它們讀的是 issue 和告警內容，不該起草對外訊息）
- 發送程式的 `resolve` 查不到對象（例如對方在另一個發送帳號底下）時，工具會在提案時就退回，請 owner 自己到後台回
- 新工具要 session 重開才看得到：Alex 自己跑 `hub/supervisor.py restart-me --why … --then …`（見下面「Alex 自己重開」），或 `bin/reload --alex`；具名 session `/session end <名字>` 再 `/session new <名字>`（接回同一段對話）

## 遙控器（hub/remote.py、hub/remote.html，2026-11-05）

手寫的：只用標準函式庫＋一頁 HTML，沒有 xterm.js、ttyd、WebSocket，不用裝東西。tmux 本身就是終端模擬器，所以不用解 VT：

- **畫面**：`capture-pane -e` 抓算好的格子 → 解 SGR → 只傳變過的列（SSE）。剛按鍵 40ms 抓一次、畫面在動 150ms、閒著 400ms；分頁藏起來就關串流，沒人看就不抓
- **按鍵**：`send-keys -H` 逐 byte 送。**不要改用 `-l`：tmux 會吃掉結尾的 `;`**（當成指令分隔，2026-11-05 實測）
- **貼上**：`paste-buffer -p`，ESC 先拿掉（內容裡的 `\x1b[201~` 會提早結束 bracketed paste，後面的字就變成打字）
- **捲動**：Claude Code 跑在 alternate screen（tmux 沒有 scrollback），滾輪和上下滑轉成滑鼠事件給它自己捲；程式沒開滑鼠模式才送 PageUp／PageDown
- **格寬**：CJK、emoji、⏺ 這類符號用別的字型，寬度不準，所以每個字固定佔 1 或 2 格（`cell_kind`），不然整列會歪
- 兩種輸入：**即時**（桌面預設，打一個字送一個字；注音組字時留在框裡，選字後才送）、**整句**（手機預設，打完按送出）
- **Mac 的編輯鍵**（2026-11-19，跟 Ghostty、iTerm2 的預設一樣，對 Claude Code 2.1.329 實測過）：⌘⌫＝`C-u` 刪到行首、⌘⌦＝`C-k`、⌘←／→＝`C-a`／`C-e`、⌘Z＝`C-_` 復原、⌥⌫＝`M-BSpace` 刪一個字、⌥←／→＝`M-b`／`M-f`、⌥＋字母＝`M-字母`（⌥P 換模型）。⌘C、⌘V、⌘R 這些照樣是瀏覽器的。整句模式框裡有字時，這些鍵是編輯框裡那一句
- **焦點**：打字一律進輸入框。按鈕（分頁、貼合、模式、按鍵列）不搶焦點，切回視窗、點畫面都回到輸入框。焦點還是跑掉時（例如剛選過字），一般的字只負責把焦點帶回來、這個字不送（注音那時還沒接手，ㄅ會變成 1，剛好在權限確認就是按了 Yes）；⌘⌫、Enter、方向鍵照送。組字到一半換分頁，字留在原本的 session。選字之後按 Esc 只取消選取，不會送 Esc 打斷 Claude。手機不自己跳鍵盤
- **狀態列**：右上是連線（已連線／畫面連線中／tmux 沒回應／連不到 mini（幾秒、超過兩分鐘寫最後連上的時間）／這台沒網路）和這個 session 在做什麼（執行中、等你選、閒著、閒著・背景 N 個 shell、其他畫面）。分頁上的點：綠閒著、藍執行中、黃等你選，連不到時全灰；別的 session 在等你選時，瀏覽器分頁標題前面寫「（N 個等你）」。mini 每 5 秒送一次心跳（具名 SSE 事件，`: 註解` 瀏覽器收不到），12 秒沒消息就當斷線、自己重連（筆電睡醒、換網路）。判斷規則在 `remote.screen_state`：沒有輸入框但有「❯ 1.」＝等你選（權限確認、問題、選單）
- 送失敗不重送：字晚到比沒到危險。session 結束不會自動跳到別的 session：手上還在打字，會打錯地方
- **傳檔**（2026-12-03，owner：「send a file from this mac to that mac」）：按輸入列的「傳檔」、把檔案拖到畫面上，或貼上只有檔案的剪貼簿（截圖），都會送到 `POST /remote/upload`（octet-stream，一樣要同源 Origin＋`X-Alex-Remote`），存進**這個 session 的工作目錄**（tmux `pane_current_path`）
  - 只收 `~/code`、`~/worktrees`、`/tmp` 底下的目錄
  - 檔名只留最後一段、拿掉控制字元和開頭的 `.`（`.env` 會變成 `env`）
  - 同名加 ` (1)`、` (2)`。用 hard link 換名，所以絕不覆蓋，symlink 也不會被寫穿
  - 先寫進同目錄的 `.remote-upload-*.part`，收完才換名，斷線不會留下半個檔
  - 上限 2 GB；傳完 mini 要剩 10 GB；同時最多 2 個；60 秒收不到東西就斷
  - 傳完把路徑打進輸入框、不送出。整句模式放進框裡；即時模式只有畫面是閒著或執行中才打，因為在等你選的時候，路徑裡的數字會被當成選項
  - 資料夾要先壓成 zip
  - log 只記誰傳了多大的檔給哪個 session，不記檔名

**誰能用**：連線來源要是**同一個 Tailscale 帳號的另一台裝置**（`tailscale whois`，查不到就拒絕）。mini 自己（127.0.0.1、自己的 Tailscale IP）一律拒絕：Alex、worker、具名 session 都跑在 mini 上，不能讓它們透過這裡往彼此的輸入框打字。所以**開了 `tailscale serve` 之後，從 serve 進來的連線來源是 127.0.0.1，會被拒絕**；要走 serve 得另外設計。

**瀏覽器那一側**：`host_ok` 擋 DNS rebinding（整個儀表板都套用）；POST 要同源 Origin＋`X-Alex-Remote` header＋JSON；前端只用 textContent，有測試擋 innerHTML；CSP `default-src 'none'`。

**只開放** `alex`、`s-*`、`diag-*`／`fix-*`（`TARGET_RE`），mini 上其他專案的 tmux 看不到。不能從這裡開任意的 shell。

**開新的**（2026-12-03，owner：「add a open new terminal button」）：分頁列右邊「＋ 新的」→ 名字（空白就用 `t月日-時分`）、資料夾（`~/code` 底下，空白＝一般 session）→ `POST /remote/new`。
跟 `/session new` 走同一套（`named.precheck`、`resolve_dir`、`open_thread`）：同時 10 個、記憶體、硬碟、同名不能換資料夾都照擋，討論串開在 #status 底下、同名接回原本的對話。
不等輸入框（tmux 開起來就回，瀏覽器切到新分頁）；有指定資料夾時信任框在背景替他答（跟 `/session new` 一樣）。20 秒一次、一小時最多 6 次。

**favicon**：儀表板用 owner 給的圖（`hub/favicon-hub.png`），遙控器用終端機圖示（`hub/favicon.svg`），都從同源提供（遙控器的 CSP 加了 `img-src 'self'`）。輸入內容不進 log，只記誰動了哪個 session（`dashboard.log`，同一人同一 session 60 秒記一次）。

**貼合**：手機預設把 tmux 視窗暫時改成螢幕大小（`resize-window`），瀏覽器每 10 秒續約，30 秒沒續約就還原並拿掉 `window-size manual`；原本的大小記在 `~/.config/alex-hub/remote_fit.json`，儀表板重開也還原得回來。`session_ctl.screen_info` 在手機寬度下認得輸入框（2026-11-05 對真 Claude Code 實測）。桌面預設不貼合，看畫面不會動到 session。

iOS 實機（鍵盤開關時的版面）只有 Chrome 模擬過，沒在 iPhone 上跑過。

## 具名 session（hub/named.py）

- 不帶 Discord plugin：hubd 把 owner 在討論串的訊息用 bracketed paste 貼進 tmux，再從 transcript 把 assistant 的文字貼回去。session 在跑時貼進去的訊息，Claude Code 會排隊
- **不能開在 Alex 頻道或它底下的討論串**：Discord plugin 的討論串沿用上層頻道的設定，Alex 也會收到、兩邊搶著回
- 跟 worker 一樣 `env -i`、`--strict-mcp-config`（只帶 connect 和 alex_tools 的 `propose_user_reply`）；`sessions/.claude/settings.json` 關 Discord plugin、deny 規則與 hook 跟 Alex 一樣
- 登記在 `~/.config/alex-hub/sessions.json`（session id、綁的頻道、模型、relay 讀到 transcript 的哪個 byte）；同時最多 10 個（`MAX_ACTIVE`），而且開新的時候 mini 要剩至少 20% 可用記憶體、10GB 硬碟，不夠就擋（已經開著的不動）
- session 掛了不會自己重開；下一則訊息進來時用 `--resume` 接回再送
- 陷阱：`claude -n <名字>` 會把名字畫在輸入框上面那條分隔線（`──── s-demo ─`），認分隔線不能要求整行都是 ─

## 儀表板（hub/dashboard.py）

- **誰能看**（2026-12-03 第三批）：除了 `/healthz` 和 favicon，每一頁都跟遙控器同一套 `remote.authorize`：同一個 Tailscale 帳號的**另一台**裝置。mini 自己（Alex、worker、具名 session、owner 在 mini 上開瀏覽器）一律 403——以前只看 Host，mini 上任何程式都能讀 `/session`（這台所有 Claude 的對話紀錄）、`/send` 往 Alex 送話、`/restart` 重開 Alex。身分看 `tailscale whois`，不信 `Tailscale-User-Login` header；`dashboard_allowed_logins` 比對的是 whois 的帳號。`/send`、`/restart` 一定要帶同源 Origin。HTML 頁都有 CSP
- 首頁：Alex 狀態、遙控器連結（以前的「即時畫面」拿掉了：沒有身分檢查，誰連得到儀表板都看得到 Alex 的畫面；`/api/pane` 現在只給看在跑的 worker）、Worker（在跑的；結束的收在預設摺起來的「已結束」）、事件、各專案 issue、launchd、「安全重載」按鈕
- **安全重載按鈕**：跟 `bin/reload` 一樣，開在獨立的 tmux `hub-reload` 裡（`reload.start_detached`，Discord `/reload` 也走這支），所以重開儀表板不會砍到它。關卡跟遙控器一樣：同一個 Tailscale 帳號的另一台裝置、同源 Origin＋`X-Alex-Remote`＋JSON；3 分鐘一次、一小時最多 6 次。可以勾「連 Alex 也重開」
- **Logs**：每個 log 標最後寫入時間和最近一筆錯誤；預設只列最近 24 小時（舊的錯誤不會一直掛著，看起來像現在壞了），錯誤標紅；`/logs?all=1` 看最後 150 行
- **看門狗**：launchd 的 `KeepAlive` 管「行程不在」；supervisor 每分鐘打 `/healthz`，連 3 次沒回應就 `kickstart -k`，job 被 bootout 了就照 plist 載回去（10 分鐘最多一次，一直起不來才發 Discord）

## 對外監聽巡檢（supervisor.watch_listeners，2026-12-03）

mini 的 macOS 防火牆是關的。supervisor 每小時跑 `lsof` 看有沒有程式聽在 loopback 和自己的 Tailscale IP 以外（`*`、LAN 位址），新冒出來的（同一個 pid＋port 只講一次）在 #alex @owner。
AirPlay 這類系統服務不算。起因：曾有一個專案的預覽 `python -m http.server` 聽在所有介面，整個 repo 連 `.env` 對同一個區網開了 6 天。
Alex、session、worker 的說明都加了一條：預覽伺服器只能綁 127.0.0.1 或 Tailscale IP，用完關掉。

## 密鑰在哪（都是 600，不進 repo）

| 檔案 | 內容 |
|---|---|
| `~/.claude/channels/discord/.env` | `DISCORD_BOT_TOKEN`（官方 Discord plugin 的設定） |
| `~/.claude/channels/discord/access.json` | Discord 白名單：只放行 owner；Alex 頻道免 @ |
| `~/.config/alex-hub/event_token` | watcher → alex_events 的共用 token |
| `~/.config/alex-hub/config.json` | `notify_channel_id`、`dashboard_extra_binds`（不是密鑰） |
| 各專案自己的 env | 例如正式 DB 連線字串、發送 token：路徑寫進 projects.json 的 `secrets`，guard_secrets 就會擋 |

## 專案（projects.json、hub/projects.py、projects/<專案>/；2026-12-03 第二批拆開）

通用的 hub（session、遙控器、儀表板、supervisor、Discord、討論串、交接、guard）不寫死任何專案，只透過 `hub/projects.py` 讀 `projects.json`。
每個專案宣告自己有哪些功能，沒寫的＝沒有（通用程式就不顯示、不開）：

| 欄位 | 用在哪 |
|---|---|
| `name`、`repo`、`path` | 顯示、GitHub、mini 上的 clone |
| `guide` | 給 Alex／session／worker 的專案指引（clone、唯讀 DB、verify、merge 規則）。worker 開場會帶這個路徑；`hub/projects.py list` 列出來 |
| `watcher` | `label`（launchd，儀表板顯示、reload 會 kick）、`state`（`last_ok_tick`，30 分鐘沒成功跑完發 Discord）、`log`（儀表板 Logs） |
| `issues` | `label`（gh issue 清單）、`branch_prefix`（Merge 按鈕只 merge 這個前綴，空的照預設 `autofix/`）。claim_issue、start_worker、`/fix` 只認有這項的 repo |
| `merge` | `deploy_status`：merge 後等哪個 commit status（例如 `Vercel`）；沒寫就不等部署 |
| `check` | `python`、`script`：`/check [專案]`、外部巡檢、面板、`hub/projects.py check` |
| `feedback` | `plugin`（只收 `projects.` 底下的模組）：用戶回饋 → reply worker、回覆用戶。關卡都在 hub，plugin 只管「回饋在哪、怎麼讀、能查哪幾種資料、用哪個 python 送」 |
| `protected` | clone 不能當 session 工作目錄（有 watcher 的也是）；一般 session 會 `--add-dir` 這些 clone、從它開 worktree |
| `secrets` | 額外的密鑰路徑片段，`guard_secrets` 會再擋這些（只加不減：寫死的照擋） |

舊的平格式（`watcher_state`）照舊語意讀：有 path 就受保護、有 repo 就有 issue 流程。

| `guard_hooks` | 專案自己的 PreToolUse hook（例如擋寫正式 DB 的 SQL 閘門），`hub/setup.py` 產生設定時加進 Alex／session／worker 三份 |

**範例專案**（`projects/example/`）：`check.py`、`feedback.py`（回饋 plugin）、`reply_push.py`（發送程式的介面，範例什麼都不送）、`GUIDE.md`。
完整的 projects.json 範例在 `projects.example.json`。

### 加一個新專案

1. `projects.json` 加一筆。只想讓 Alex 認識：`name`、`path`、`guide` 就夠（寫一份 `projects/<專案>/GUIDE.md`）
2. 要 watcher → issue → worker：在那個專案寫 watcher，發現問題 → 開 GitHub issue（標 `issues.label`）→
   `POST http://127.0.0.1:8790/event`（header `X-Alex-Token`），body：
   `{"source": "...", "title": "...", "text": "給 worker 的專案指引", "meta": {"kind": "issue", "project": "...", "repo": "owner/name", "issue": "12"}}`
   再加 `watcher`、`issues`（要 Merge 按鈕等部署就加 `merge`）
3. 想要 `/check` 和外部巡檢：寫 `projects/<專案>/check.py`（`--json` 印 `{"items": [[key, 燈號, 一行字]], "offline": bool}`），加 `check`
4. 想要用戶回饋：寫 `projects/<專案>/feedback.py`（照 `projects/example/feedback.py` 的介面），加 `feedback`
5. 通用程式不用改。Alex 的 MCP 工具在它開起來時載入 projects.json：改了之後 `/restart`（或 Alex 自己 restart-me）

## Tailscale serve（HTTPS＋身分）

現在儀表板直接聽 Tailscale IP（純 HTTP，tailnet 內）。要換成 `https://<machine>.<tailnet>.ts.net`：
先到 Tailscale 管理頁替這台機器開啟 Serve，再跑
`bin/gui-run "/Applications/Tailscale.app/Contents/MacOS/Tailscale serve --bg 8780"`。
之後可以在 `config.json` 設 `dashboard_allowed_logins` 只放行自己的 Tailscale 帳號。

## Alex 自己重開（hub/supervisor.py，owner 2026-11-20）

Alex 改了 alex_events 用到的程式（`hub/event_channel.py`、`hub/named.py`…）之後，hubd 重載了，Alex 自己的 MCP 還載著舊版。以前要 owner 按 `/restart`，現在 Alex 自己留單：

`.venv/bin/python hub/supervisor.py restart-me --why "<原因>" --then "<重開好要接著做的事>"`

- 只是在 `~/.config/alex-hub/alex_self_restart.json` 留一張單；supervisor 每分鐘看一次，等 Alex 這一輪做完（不在跑、沒有背景 Bash、畫面靜 20 秒）才重開（`--resume` 接回、不算進 restarts），#alex 貼一行
- 開好 30 秒、閒著，把 `--then` 經 alex_events 交回給它；30 分鐘還交不回去就放棄（記 log）
- 10 分鐘內只能一次、一小時最多三次（防止重開完又要求重開）；2 小時都沒閒下來就取消；留單之後已經因為別的原因重開過就不再重開，`--then` 照樣交回
- `bin/reload --alex`、`supervisor.py restart` 是給人用的：會在 Alex 的一輪中間砍掉它

## 記憶體上限

全部安靜地做（只寫 log，不發 Discord）。前兩項不會掉對話；第三項是唯一會讓 Alex 忘記舊對話的（舊檔還在，只是不再接回）：

| 東西 | 上限 | 超過時 |
|---|---|---|
| 具名 session | 畫面和對話都 6 小時沒動靜（看對話最後一筆的時間，不看檔案 mtime）、沒在跑、沒有背景指令；設成一直開著的（`/session keep`）不算 | 關 tmux，下一則訊息 `--resume` 接回 |
| 具名 session（收掉） | 對話 3 天沒動靜（tmux 還開著的話畫面也要 3 天沒動、沒在跑、沒背景指令）；`keep` 的不算、討論串還有東西等 owner 的不算（`supervisor.close_stale_sessions`，每小時，owner 2026-12-03） | 跟 `/session end` 一樣：登記成結束、藏討論串、每天清單劃掉。對話不刪，同名 `/session new` 接回 |
| Alex | 整棵程序樹 2GB、閒置 15 分鐘 | 重開，`--continue` 接回；6 小時最多一次 |
| Alex 對話檔 | 50MB（約三個月） | 下次啟動開新對話 |
| `*.log`、`events.jsonl` | 5MB | 原地只留最後 1MB |
