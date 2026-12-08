---
name: discord-notify
description: 真的非 owner 不可才用（merge、對外寄送、正式環境破壞性動作、花錢、只有他能做的操作、他必須親眼看的 preview／審稿）：先把能做的全做完，再經 Mac mini 發一則簡短 Discord 請求（審查頁一律是手機打得開的 Tailscale 連結），接著在背景跑 wait_reply.sh 等他在 Discord 回覆；事情結束跑 done.sh 移到 #archive。進度、完成回報、能自己決定的事都不發。
---

# Discord 請求（經跑 alex-hub 的常駐機）

## 什麼時候發

**owner 的注意力最貴。** 先把能做的全做完（PR 就做到 mergeable：專案的完整驗證、Codex 審到 APPROVE），下一步沒有他真的做不下去才發。

| 發 | 不發 |
|---|---|
| merge、對外寄送／發布、部署到正式環境 | 進度、「做完了」回報 |
| 正式環境破壞性動作、花錢 | 能用合理預設解決的選擇（選一個、最後講一句） |
| 只有他能做的操作（登入、後台勾選） | 「要不要繼續」「要不要我驗證」 |
| 他必須親眼看的 preview／審稿 | 自己查得到的事、同一件事狀態沒變 |

同一次停頓只發一則，多個決定併在一起。

## 怎麼發

```sh
~/.claude/skills/discord-notify/notify.sh \
  --kind "Merge 請求" \
  --material /tmp/review.txt --material https://preview.example \
  --desc "畫面與文案完成；另外 #420 要不要更新分支後再 merge" \
  --reason "#420 今早排程因衝突停下，條款同意還沒上線"
```

Discord 上會是（機器和 PID 腳本自動帶，不用給）：

```
**Merge 請求**｜來自 mbp｜PID 71368
審查：<http://100.x.y.z:8799/1793928780-4242/>
說明：畫面與文案完成；另外 #420 要不要更新分支後再 merge
原因：#420 今早排程因衝突停下，條款同意還沒上線
```

- `--kind`：`Merge 請求`／`寄信請求`／`部署請求`／`審稿請求`／`操作請求`。
- `--desc`、`--reason`：各一句，zh-TW。換行會被壓成一行。
- `--material`（可重複，沒東西要審就不給）：要他看的東西，腳本做成一頁最輕的 HTML。文字檔→`<pre>`、圖→`<img>`、網址／HTML→連結。
- PID：終端機分頁的 shell（Cursor 分頁 hover 看得到）；mini 上就是 tmux pane 的 PID。
  背景 job 會報「開它的那個前景分頁」並標 `（背景 job <id>）`，例如 `PID 34254（背景 job 7f3653ea）`——不是 daemon 的 PID（2026-11-10 修）。
- 連結：**一律是 mini 的 Tailscale 網址**（`http://<mini 的 Tailscale IP>:8799/…`，腳本自己查），他的手機打得開。mbp 上產生的審查頁，腳本會自動複製到 mini；**不要自己貼 `localhost` 連結**，手機打不開（owner 2026-11-17）。頁面由 mini 的 launchd `app.discordnotify.review` 提供；腳本警告「複製到 mini 失敗」或「伺服器沒在跑」時，在對話裡講一句。

印出訊息 id＝送到，**記住這個 id**。印 `FAILED`／SSH 錯誤＝沒送到，在對話裡說一句，不要重試超過一次。

**發完立刻在背景等他在 Discord 回覆**（用 Bash 的 `run_in_background`，不要前景等）：

```sh
~/.claude/skills/discord-notify/wait_reply.sh <訊息 id>      # 不給 --hours：等到他回覆為止
```

- **不設逾時**（owner 2026-11-22）：背景工作一結束 session 就被叫醒，逾時那次叫醒什麼都不做，卻要花一整輪用量（cache 早冷了），
  還可能在他睡覺時開掉一個 5 小時額度窗、打亂他自己的作息。所以**不要加 `--hours`**，除非他要你等到某個時間就放棄。
  session 關掉時它會自己安靜結束。

- 他在 Discord 對那則請求按「回覆」寫的話，會讓這個背景工作結束、session 被叫醒，輸出是
  `owner 在 Discord 回覆（時間）：<他的話>`；mini 會在他那則回覆加 👀，讓他知道 session 收到了。
- 只認白名單裡他那一個帳號、而且必須是回覆**這一則**請求（不是隨便在頻道打字、不是回別則）。
  他的回覆就是他對這則請求的答覆，照著做（例如「merge」「yes」＝這則請求列的事可以做）；
  意思不清楚就在終端機問，不要猜。
- 他也可能直接回終端機（看到 PID 回來），兩邊都算；先到的為準。他先回終端機的話，**馬上用 TaskStop 停掉背景的 wait_reply**，
  不然他之後在 Discord 隨手回一句又會叫醒這個 session。
- 他在 Discord 回覆時，Alex（mini 的常駐 session）不會被叫醒、也不會插手，只有這個 session 收得到；沒有 session 在等，
  hub 會在他那句底下說一聲。
- 有給 `--hours` 而逾時（exit 2）：停著等他回終端機，不要再發一則，也不要再跑一次 wait_reply。

## 事情結束

merge 完、他說不要、或這件事不用等了（背景的 wait_reply 還在跑就先用 TaskStop 停掉——它不會自己逾時）：

```sh
~/.claude/skills/discord-notify/done.sh <訊息 id>
```

訊息會加上 ✅ 移到 `#archive`（Discord 不能搬訊息，實際是複製＋刪原本的），審查頁跟著清掉，`#alex` 只留還在等他的事。

## 內容限制

- Discord 訊息裡不放憑證、token、使用者個資（identity、email、電話）、預覽 share 連結裡的 token。
- 那些連結放審查頁：頁面只有 Tailscale 裡的裝置看得到。憑證和使用者個資仍然不放。
- 細節放審查頁或對話，Discord 只是叫他回來看。
