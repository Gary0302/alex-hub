#!/bin/sh
# 事情結束：把通知加上 ✅ 移到 #archive，清掉審查頁。用法：done.sh <notify.sh 印出的訊息 id>
exec /usr/bin/python3 "$(dirname "$0")/notify.py" --done "$@"
