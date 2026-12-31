#!/bin/sh
# Claude Code MessageDisplay hook (ticket 57): hands each finished line of a
# reply to the bridge, only while a phone waits for a spoken answer (the
# file "on" is there). Claude Code draws nothing until this returns, so it
# does as little as possible and never fails.
D="${ANOTHER_BRIDGE_TALK_LINES:-$HOME/.another_coder/talk_lines}"
[ -e "$D/on" ] || exit 0
umask 077
{ cat > "$D/$$.part" && mv "$D/$$.part" "$D/$$.json"; } 2>/dev/null
exit 0
