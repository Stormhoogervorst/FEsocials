#!/usr/bin/env bash
# Haal de nieuwste code op en installeer bij. Draai als root: sudo bash deploy/update.sh
set -euo pipefail
APP_DIR=/home/fesocials/fesocials
sudo -u fesocials git -C "$APP_DIR" pull -q --ff-only
sudo -u fesocials bash -lc 'cd ~/fesocials && ~/.local/bin/uv pip install --python .venv/bin/python -q -e ".[linkedin]"'
cp "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
for t in fesocials-daily fesocials-feedback fesocials-learn fesocials-content-week fesocials-content-day fesocials-backup; do
  systemctl enable --now "$t.timer" >/dev/null
done
echo "Bijgewerkt naar $(sudo -u fesocials git -C "$APP_DIR" log --oneline -1)"
