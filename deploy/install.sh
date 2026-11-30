#!/usr/bin/env bash
# Eenmalige installatie op een verse Ubuntu 24.04-server. Draai als root:
#   curl -fsSL https://raw.githubusercontent.com/Stormhoogervorst/FEsocials/main/deploy/install.sh | bash
# of na een git clone: sudo bash deploy/install.sh
# Opnieuw draaien is veilig: het werkt bij wat er al staat.
set -euo pipefail

APP_USER=fesocials
APP_HOME=/home/$APP_USER
APP_DIR=$APP_HOME/fesocials
REPO=${FESOCIALS_REPO:-https://github.com/Stormhoogervorst/FEsocials.git}
BRANCH=${FESOCIALS_BRANCH:-main}

[ "$(id -u)" = 0 ] || { echo "Draai dit als root (sudo)."; exit 1; }

echo "== Tijdzone en swap"
timedatectl set-timezone Europe/Amsterdam
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== Pakketten"
export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=900 update -q
apt-get -o DPkg::Lock::Timeout=900 install -yq git curl sqlite3 xvfb x11vnc novnc websockify unattended-upgrades fail2ban libatomic1
systemctl enable --now fail2ban
dpkg-reconfigure -f noninteractive unattended-upgrades

echo "== Gebruiker $APP_USER"
id $APP_USER >/dev/null 2>&1 || useradd --create-home --shell /bin/bash $APP_USER
loginctl enable-linger $APP_USER || true

echo "== Code"
if [ -d "$APP_DIR/.git" ]; then
  sudo -u $APP_USER git -C "$APP_DIR" fetch -q origin "$BRANCH"
  sudo -u $APP_USER git -C "$APP_DIR" checkout -q "$BRANCH"
  sudo -u $APP_USER git -C "$APP_DIR" pull -q --ff-only origin "$BRANCH"
else
  sudo -u $APP_USER git clone -q --branch "$BRANCH" "$REPO" "$APP_DIR"
fi

echo "== Python 3.13 en afhankelijkheden"
sudo -u $APP_USER bash -lc '
  set -e
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
  cd ~/fesocials
  [ -x .venv/bin/python ] || uv venv --python 3.13 .venv
  uv pip install --python .venv/bin/python -q -e ".[linkedin]"
'
# Chromium plus de systeembibliotheken die het nodig heeft (als root).
"$APP_DIR/.venv/bin/python" -m playwright install-deps chromium
sudo -u $APP_USER "$APP_DIR/.venv/bin/python" -m playwright install chromium

echo "== Data en geheimen"
sudo -u $APP_USER mkdir -p "$APP_DIR/data/logs" "$APP_DIR/data/backups"
chmod 700 "$APP_DIR/data"
ENV_FILE=$APP_HOME/fesocials.env
if [ ! -f "$ENV_FILE" ]; then
  cp "$APP_DIR/deploy/fesocials.env.example" "$ENV_FILE"
  chown $APP_USER: "$ENV_FILE"
fi
chmod 600 "$ENV_FILE"

echo "== Geplande taken (systemd)"
cp "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
for t in fesocials-daily fesocials-feedback fesocials-learn fesocials-content-week fesocials-content-day fesocials-backup; do
  systemctl enable --now "$t.timer"
done

cat <<MSG

Klaar. Nog drie stappen:
  1. Vul de geheimen in:      sudo -u $APP_USER nano $ENV_FILE
  2. Log in bij LinkedIn:     zie deploy/README.md, stap 'LinkedIn-login'
  3. Proefrun:                sudo systemctl start fesocials-daily && sudo journalctl -u fesocials-daily -f
MSG
