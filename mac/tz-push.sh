#!/bin/sh
# mbp 的時區一換就告訴 mini 的 hub（owner 2026-11-22：他會跨時區旅行）。
# mbp 開了「自動依位置設定時區」：到了新地方 /etc/localtime 會換，launchd 的 WatchPaths 叫醒這支；
# 另外每 15 分鐘跑一次補漏（剛換時區時 Tailscale 還沒連上之類）。hub 那邊：hub/plan_kick.py tz-set。
# 裝法見 docs/setup.md「時區」。只送時區名，不送位置。
set -u
tz=$(readlink /etc/localtime 2>/dev/null | sed 's#.*/zoneinfo/##')
case "$tz" in
  ""|*[!A-Za-z0-9_/+-]*) exit 0 ;;          # 讀不到、或不像時區名：不送
esac
# 跑 hub 那台的 ssh 名字和 hub 位置：launchd 不帶 shell 的環境變數，要改就寫在同資料夾的 tz-push.env（ALEX_HOST=…）
here=$(dirname "$0")
[ -f "$here/tz-push.env" ] && . "$here/tz-push.env"
host="${ALEX_HOST:-mini}"
hub="${ALEX_HUB_REMOTE:-code/alex-hub}"
state="$HOME/Library/Caches/alex-hub-tz-pushed"
[ "$(cat "$state" 2>/dev/null)" = "$tz" ] && exit 0
if ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 "$host" \
     "~/$hub/.venv/bin/python ~/$hub/hub/plan_kick.py tz-set '$tz' --source mbp" >/dev/null; then
  printf '%s\n' "$tz" > "$state"
  echo "$(date '+%F %T') 推給 mini：$tz"
else
  echo "$(date '+%F %T') 推 $tz 給 mini 失敗（下一輪再試）" >&2
fi
