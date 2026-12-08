#!/bin/sh
# 發一則要 owner 許可的請求。參數見 notify.py／SKILL.md；印出訊息 id，失敗印 FAILED 並 exit 非 0。
exec /usr/bin/python3 "$(dirname "$0")/notify.py" "$@"
