#!/usr/bin/env bash
# Installation ohne Docker in einem Debian/Ubuntu-LXC oder einer VM.
# Aufruf im entpackten Ordner:  sudo bash install.sh
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "Bitte als root ausführen (sudo bash install.sh)"; exit 1; }

apt-get update
apt-get install -y python3 python3-venv tzdata curl ca-certificates

install -d /opt/netdoc /var/lib/netdoc
cp -r app.py requirements.txt templates update.sh /opt/netdoc/
# VERSION (Commit und Datum) legen proxmox-install.sh und update.sh an, im ZIP fehlt die Datei
if [ -f VERSION ]; then cp VERSION /opt/netdoc/; else rm -f /opt/netdoc/VERSION; fi
python3 -m venv /opt/netdoc/venv
/opt/netdoc/venv/bin/pip install --no-cache-dir -r /opt/netdoc/requirements.txt

if [ ! -f /etc/netdoc.env ]; then
  cp .env.example /etc/netdoc.env
  chmod 600 /etc/netdoc.env
  echo ">> /etc/netdoc.env angelegt. Bitte UNIFI_HOST, UNIFI_USER, UNIFI_PASS eintragen."
fi

cat > /etc/systemd/system/netdoc.service <<'EOF'
[Unit]
Description=NetDoc Netzwerkdokumentation
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/netdoc
EnvironmentFile=/etc/netdoc.env
Environment=DB_PATH=/var/lib/netdoc/netdoc.db
Environment=TZ=Europe/Vienna
ExecStart=/opt/netdoc/venv/bin/gunicorn -w 1 --threads 4 -b 0.0.0.0:8080 app:app
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Eigener Dienst für Updates aus dem Webinterface: läuft weiter, während netdoc neu startet
cat > /etc/systemd/system/netdoc-update.service <<'EOF'
[Unit]
Description=NetDoc Update

[Service]
Type=exec
EnvironmentFile=-/etc/netdoc.env
ExecStart=/bin/bash /opt/netdoc/update.sh
RuntimeMaxSec=1800
EOF

systemctl daemon-reload
systemctl enable --now netdoc
echo ">> Läuft auf Port 8080. Nach dem Eintragen der Zugangsdaten: systemctl restart netdoc"
