#!/bin/sh
# HalfWild notification hook: send each event to a Telegram chat.
# Configure with:  notify = ["/path/to/notify-telegram.sh"]
# Needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in HalfWild's environment
# (or fetch the token here from your secret manager).
set -eu
payload=$(cat)
text=$(printf '%s' "$payload" | python3 -c '
import json, sys
e = json.load(sys.stdin)
where = f"{e[\"project\"]}#{e[\"issue\"]} " if e.get("project") else ""
title = f"({e[\"title\"]}) " if e.get("title") else ""
print(f"HalfWild {e[\"event\"]}: {where}{title}{e.get(\"reason\") or \"\"}".strip())
')
curl -fsS --max-time 15 "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=${text}" >/dev/null
