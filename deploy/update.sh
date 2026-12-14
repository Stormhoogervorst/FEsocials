#!/usr/bin/env bash
# Haal de nieuwste code op en installeer bij. Draai als root: sudo bash deploy/update.sh
set -euo pipefail
APP_DIR=/home/fesocials/fesocials
sudo -u fesocials git -C "$APP_DIR" pull -q --ff-only
sudo -u fesocials bash -lc 'cd ~/fesocials && ~/.local/bin/uv pip install --python .venv/bin/python -q -e ".[linkedin]"'
cp "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
# De losse dagelevering is vervangen door 3 posts per week op maandag.
systemctl disable --now fesocials-content-day.timer >/dev/null 2>&1 || true
for t in fesocials-daily fesocials-feedback fesocials-refresh fesocials-learn fesocials-content-week fesocials-backup; do
  systemctl enable --now "$t.timer" >/dev/null
done
echo "Bijgewerkt naar $(sudo -u fesocials git -C "$APP_DIR" log --oneline -1)"
