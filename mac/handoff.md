---
description: 暫停這個 session，把整段對話和手上的程式碼交給 Mac mini，在 Discord 討論串接著做
argument-hint: [交接說明，可省略；要指定名字就寫「名字 xxx」]
---

owner 要把這個 session 交給 Mac mini 接手。他的說明：$ARGUMENTS

1. 不要先做別的事，直接用 Bash 跑一次：

   `alex-handoff push --note '<現在做到哪、下一步是什麼，最多三句；不要放密鑰或用戶個資>'`

   owner 指定了名字就加 `--name <名字>`（小寫英數和 -，最多 20 字）。

2. 成功：用一兩句話回報討論串連結，並提醒「這裡先別繼續，收回來在終端機跑 `alex-pull <名字>`」。然後停下來，這個 session 不要再做任何工作。

3. 失敗：原樣回報錯誤，不要重試，也不要換別的方式搬。這個 session 繼續留在這裡。
