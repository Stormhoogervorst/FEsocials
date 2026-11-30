#!/usr/bin/env bash
# LinkedIn-login op de server, via een browservenster dat je op je eigen computer ziet.
# Draai als gebruiker fesocials:  sudo -u fesocials bash ~fesocials/fesocials/deploy/login.sh
# Op je eigen computer, in een tweede terminal:  ssh -L 6080:localhost:6080 <jij>@<server>
# Open dan http://localhost:6080/vnc.html en klik Connect.
set -euo pipefail
APP_DIR=$(cd "$(dirname "$0")/.." && pwd)
DISPLAY_NR=:42
cleanup() { kill "${PIDS[@]}" 2>/dev/null || true; }
PIDS=()
trap cleanup EXIT

Xvfb $DISPLAY_NR -screen 0 1280x900x24 & PIDS+=($!)
sleep 1
# Alleen op localhost: van buitenaf is dit scherm niet bereikbaar, alleen via de SSH-tunnel.
x11vnc -display $DISPLAY_NR -localhost -nopw -forever -quiet -rfbport 5942 & PIDS+=($!)
websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5942 >/dev/null 2>&1 & PIDS+=($!)
sleep 1
echo "Browser staat klaar op http://localhost:6080/vnc.html (via je SSH-tunnel)."
echo "Log in bij LinkedIn, inclusief een eventuele controle. Het venster sluit zichzelf daarna."
cd "$APP_DIR"
DISPLAY=$DISPLAY_NR .venv/bin/python -m fesocials login
