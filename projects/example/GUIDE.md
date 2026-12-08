# 範例專案的指引（給 Alex／具名 session／worker）

這份是範本：照你的專案改寫，路徑寫在 `projects.json` 的 `guide`。worker 開場會帶這個路徑，Alex 和 session 動專案之前也會先讀。

- **是什麼**：一兩句話講這個專案做什麼、部署在哪。repo `your-org/your-app`
- **clone**：`~/code/your-app`。如果有 watcher 在用（會自己拉回 main），寫清楚**只讀，不要在這裡改**，改東西一律從 `origin/main` 開 `/tmp` worktree
- **唯讀查詢**：怎麼查正式資料（例如一支只接受 SELECT 的腳本）。不要讓 agent 自己拿連線字串
- **驗證**：交付前要跑的完整檢查（`make verify`、`pytest`…）
- **merge**：誰可以 merge、merge 之後怎麼部署（hub 的 Merge 按鈕只 merge `issues.branch_prefix` 開頭的分支）
- **check 看不到的東西**：`/check` 只有彙總燈號；更深入的檢查在哪裡做
