#!/usr/bin/env bash
# Draait één taak, schrijft het log weg en waarschuwt in Slack als er iets misgaat.
#   run-job.sh <naam> <fesocials-argumenten...>
set -uo pipefail
NAME=$1; shift
APP_DIR=$(cd "$(dirname "$0")/.." && pwd)
LOG="$APP_DIR/data/logs/$NAME.log"
cd "$APP_DIR"

exec 9>"$APP_DIR/data/.lock"
flock -w 3600 9 || { echo "Andere taak loopt nog; $NAME overgeslagen."; exit 1; }

OUT=$(mktemp)
{
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') $NAME: $*"
  # xvfb-run geeft Chromium een scherm, zodat linkedin.headless ook op false kan.
  xvfb-run -a .venv/bin/python -m fesocials "$@" 2>&1
  echo "exit $?"
} | tee "$OUT" >> "$LOG"
CODE=$(tail -n1 "$OUT" | awk '{print $2}')

PROBLEMS=$(grep -E "mislukt:|sessie is verlopen|Traceback" "$OUT" | head -5)
if [ "$CODE" != 0 ] || [ -n "$PROBLEMS" ]; then
  .venv/bin/python - "$NAME" "$CODE" "$PROBLEMS" <<'PY'
import json, os, sys, urllib.request
name, code, problems = sys.argv[1:4]
text = f":warning: FEsocials `{name}` (exit {code})\n```{problems or 'zie data/logs/' + name + '.log'}```"
if "verlopen" in problems or "geblokkeerd" in problems:
    text += "\nDe LinkedIn-sessie moet opnieuw: zie deploy/README.md, 'LinkedIn-login'."
url = os.environ.get("SLACK_WEBHOOK_URL_ALERT")
token, channel = os.environ.get("SLACK_BOT_TOKEN"), os.environ.get("SLACK_CHANNEL_ID")
req = None
if url:  # een apart meldingenkanaal gaat voor
    req = urllib.request.Request(url, json.dumps({"text": text}).encode(), {"Content-Type": "application/json"})
elif token and channel:  # anders hetzelfde kanaal als de posts
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        json.dumps({"channel": channel, "text": text}).encode(),
        {"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
    )
elif os.environ.get("SLACK_WEBHOOK_URL_TEST"):
    req = urllib.request.Request(
        os.environ["SLACK_WEBHOOK_URL_TEST"], json.dumps({"text": text}).encode(), {"Content-Type": "application/json"}
    )
if req:
    try:
        urllib.request.urlopen(req, timeout=20)
    except Exception as exc:
        print(f"Slack-melding niet verstuurd: {exc}", file=sys.stderr)
PY
fi

if [ "$CODE" = 0 ] && [ -n "${HEALTHCHECK_URL:-}" ] && [ "$NAME" = daily ]; then
  curl -fsS -m 10 "$HEALTHCHECK_URL" >/dev/null || true
fi
rm -f "$OUT"
exit "$CODE"
