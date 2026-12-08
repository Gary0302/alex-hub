#!/usr/bin/env python3
"""/help 的內容：什麼事去哪裡（README「怎麼用」是同一份邏輯的長版）。

寫在這裡而不是 hubd.py 裡：tests/test_threads.py 會檢查每個斜線指令都有列到，新增指令忘了寫會失敗。
"""
from __future__ import annotations

HELP = """**怎麼用 hub**（這則不花 token）

**看**（不花 token）：#status 面板（最上面「等你」＝該你處理的；每個 session 的 goal、cache 熱不熱、方案用量都在上面）· `/check [專案]` 專案現況（只有一個專案有 check 時不用填）· `/usage` 方案用量 · `/ctx` 各 session 的 context · `/workers` · `/session list`
**問一下、交辦**：在 #alex 直接講。Alex 只分流：幾句話答得完就答，要做事就開 session 給你連結
**做事**：`/session new 名字 [folder:資料夾]`、遙控器的「＋ 新的」，或叫 Alex 開。一個討論串一段對話，在串裡講話就是跟它講。folder 是 `~/code` 底下，沒有就建；不給就是一般 session（動受保護的專案用這個，它會開 worktree）
**線上故障**：不用做什麼。watcher → worker 查 → 討論串報告（🟢🟡🔴）。要修：在串裡 `/fix`；重查：`/diag`；關掉：`/kill`。面板的單照報告分沒壞／要修／修好等 Merge／卡住，點編號開 GitHub；放久的（沒壞 1 天、卡住 1 天、其他 3 天）收成一行，每天 10 點在 #alex 列出來，按「關掉」「不再追」「重跑」「7 天後再問」。worker 沒報告就收掉，GitHub 當下標 failed
**決定**：按按鈕，不用打字。「Merge 並部署」（config 開了 auto_merge_after_min 才會倒數自己 merge，「先不要」可擋）· 回覆用戶的審稿卡「送出」（審稿卡沒倒數，不按不發）
**用戶回饋**：watcher → reply worker 查、擬回覆。`/autoreply on` 之後，意圖明確又安全的，卡片貼出 10 分鐘你沒按「先不要」就自動送一則（預設關：一律審稿卡，會 @你）· `/autoreply` 看次數、開關
**要你注意的訊息會 @你**：沒 @ 的是進度，可以不看
**session 要你許可**：對那則請求按 Discord 的「回覆」寫字，session 收到會在你那句加眼睛反應；直接打在 #alex 的，Alex 會在下面貼「轉給」按鈕，你按了才轉。也可以回到通知第一行那個 PID 的終端機。事情結束會加 ✅ 移到 #archive
**換地方**：筆電 Claude Code 打 `/handoff` → 交給 mini 接著做；筆電終端機 `alex-pull 名字` → 收回來
**還開著哪些**：每天 10 點 hub 在 #alex 列出沒設「一直開著」的 session，按「一直開著」或「結束」。3 天沒動的會自己收掉（一直開著的不收；同名 `/session new` 接回原本的對話）
**討論串太多**：結束的 session、沒事的 issue 會自己收起來（worker 結束 3 天也收，🔴 也是），有新訊息會浮回來；也可以跟 Alex 說「整理討論串」
**管一個 session**（在它的討論串打就是對它）：`/peek` `/stop` `/compact` `/rc` `/model` `/effort` `/goal`（做到條件成立才停，clear 取消）· `/session end` · `/session keep`（一直開著：不閒置回收、不在了自己開回來）
**管 hub**：`/status` 開面板 · `/reload` 安全重載（儀表板首頁也有按鈕）· `/restart` 只重開 Alex · `/system off`／`on` 整套系統一鍵關／開（拔電、搭飛機前關，開機後開；儀表板首頁也有按鈕，`shutdown:True` 順便讓 mini 關機）· 瀏覽器遙控：儀表板的 `/remote`（儀表板只給你自己的另一台裝置開，mini 本機打不開）（能傳檔到那個 session 的資料夾、按「＋ 新的」開 session）· 儀表板的 Logs 只列最近 24 小時、錯誤標紅
**時區**：`/tz` 看現在照哪個時區（config 設了 plan_window_anchor 的話，每天那個時間 hub 替你開 5 小時額度窗、之前 5 小時是安靜時段，都照你當地時間）。mbp 換時區會自己跟上；沒帶 mbp 就 `/tz Asia/Taipei` 這樣設"""
