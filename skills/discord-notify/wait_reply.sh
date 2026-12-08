#!/bin/sh
# 等 owner 在 Discord 用「回覆」回那則請求；收到就印他的話並 exit 0。用法：wait_reply.sh <notify.sh 印出的訊息 id> [--hours 12]
# session 一律用背景執行（run_in_background），他回覆時 session 會被叫醒。
exec /usr/bin/python3 "$(dirname "$0")/notify.py" --wait "$@"
