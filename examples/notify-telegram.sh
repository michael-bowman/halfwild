#!/bin/sh
# HalfWild notification hook: send each event to a Telegram chat.
# Configure with:  notify = ["/path/to/notify-telegram.sh"]
# Needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in HalfWild's environment
# (or fetch the token here from your secret manager).
set -eu
text=$(python3 -c '
import json, sys
e = json.load(sys.stdin)
where = "{}#{} ".format(e["project"], e["issue"]) if e.get("project") else ""
title = "({}) ".format(e["title"]) if e.get("title") else ""
print("HalfWild {}: {}{}{}".format(e["event"], where, title, e.get("reason") or "").strip())
')
curl -fsS --max-time 15 "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=${text}" >/dev/null
