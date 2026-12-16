#!/usr/bin/env bash
# NetDoc: kompletter Installer für Proxmox VE (läuft auf dem PVE-Host als root).
# Legt einen Debian-12-LXC an, installiert NetDoc aus dem (privaten) GitHub-Repo und richtet den Dienst ein.
#
# Neuinstallation:   bash proxmox-install.sh
# Update:            bash proxmox-install.sh update <CTID>
#
# Alle Werte lassen sich per Umgebungsvariable vorgeben (sonst Standardwerte bzw. Rückfrage):
#   GH_REPO=gmbh07/netdoc  GH_BRANCH=main  GH_TOKEN=<Token mit Lesezugriff, nur bei privatem Repo>
#   CTID  CT_HOSTNAME=netdoc  STORAGE=local-lvm  TEMPLATE_STORAGE=local  DISK=4  RAM=512  CORES=1
#   BRIDGE=vmbr0  CT_IP=dhcp  (oder z. B. 192.168.1.50/24)  CT_GW=192.168.1.1  VLAN=  CT_PASSWORD=
#   UNIFI_HOST  UNIFI_USER  UNIFI_PASS  POLL_INTERVAL=300  UI_USER  UI_PASS
set -euo pipefail

GH_REPO="${GH_REPO:-gmbh07/netdoc}"
GH_BRANCH="${GH_BRANCH:-main}"
GH_TOKEN="${GH_TOKEN:-}"

say()  { echo -e "\e[1;34m>>\e[0m $*"; }
die()  { echo -e "\e[1;31mFEHLER:\e[0m $*" >&2; exit 1; }

[ "$(id -u)" = 0 ]        || die "Bitte als root auf dem Proxmox-Host ausführen."
command -v pct  >/dev/null || die "pct nicht gefunden. Dieses Skript muss auf dem Proxmox-Host laufen."
command -v pveam >/dev/null || die "pveam nicht gefunden."

# Token bei Bedarf abfragen (leer lassen, wenn das Repo öffentlich ist)
if [ -z "$GH_TOKEN" ] && [ -t 0 ]; then
  read -rsp "GitHub-Token mit Lesezugriff auf $GH_REPO (leer = öffentlich): " GH_TOKEN; echo
fi

# Quellcode als Tarball ins Zielsystem holen und install.sh ausführen
fetch_and_install() {  # $1 = CTID
  pct exec "$1" -- env GH_TOKEN="$GH_TOKEN" GH_REPO="$GH_REPO" GH_BRANCH="$GH_BRANCH" bash -euo pipefail -c '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq curl ca-certificates >/dev/null
    rm -rf /tmp/netdoc-src && mkdir -p /tmp/netdoc-src
    auth=()
    [ -n "$GH_TOKEN" ] && auth=(-H "Authorization: Bearer $GH_TOKEN")
    curl -fsSL "${auth[@]}" -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/$GH_REPO/tarball/$GH_BRANCH" -o /tmp/netdoc.tgz \
      || { echo "Download vom GitHub-Repo fehlgeschlagen (Token/Repo/Branch prüfen)"; exit 1; }
    tar -xzf /tmp/netdoc.tgz -C /tmp/netdoc-src --strip-components=1
    cd /tmp/netdoc-src && bash install.sh
    rm -rf /tmp/netdoc-src /tmp/netdoc.tgz
  '
}

# ---------------------------------------------------------------- Update
if [ "${1:-}" = "update" ]; then
  CTID="${2:-${CTID:-}}"
  [ -n "$CTID" ] || die "Aufruf: bash proxmox-install.sh update <CTID>"
  pct status "$CTID" | grep -q running || pct start "$CTID"
  say "Aktualisiere NetDoc in CT $CTID …"
  fetch_and_install "$CTID"
  pct exec "$CTID" -- systemctl restart netdoc
  say "Update abgeschlossen. Zugangsdaten und Datenbank blieben unverändert."
  exit 0
fi

# ---------------------------------------------------------------- Neuinstallation
CTID="${CTID:-$(pvesh get /cluster/nextid)}"
CT_HOSTNAME="${CT_HOSTNAME:-netdoc}"
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
STORAGE="${STORAGE:-local-lvm}"
DISK="${DISK:-4}"; RAM="${RAM:-512}"; CORES="${CORES:-1}"
BRIDGE="${BRIDGE:-vmbr0}"; CT_IP="${CT_IP:-dhcp}"; CT_GW="${CT_GW:-}"; VLAN="${VLAN:-}"
CT_PASSWORD="${CT_PASSWORD:-}"
POLL_INTERVAL="${POLL_INTERVAL:-300}"

pct status "$CTID" >/dev/null 2>&1 && die "CT $CTID existiert bereits (CTID=... setzen oder 'update' verwenden)."

# Storage für Container-Disk prüfen, sonst ersten passenden nehmen
if ! pvesm status --content rootdir | awk 'NR>1{print $1}' | grep -qx "$STORAGE"; then
  alt="$(pvesm status --content rootdir | awk 'NR>1{print $1; exit}')"
  [ -n "$alt" ] || die "Kein Storage für Container-Disks gefunden."
  say "Storage '$STORAGE' nicht verfügbar, verwende '$alt'."
  STORAGE="$alt"
fi

# UniFi-Zugangsdaten (aus Umgebung oder interaktiv)
UNIFI_HOST="${UNIFI_HOST:-}"; UNIFI_USER="${UNIFI_USER:-}"; UNIFI_PASS="${UNIFI_PASS:-}"
if [ -t 0 ]; then
  [ -n "$UNIFI_HOST" ] || read -rp  "UniFi-Adresse (z. B. https://192.168.1.1): " UNIFI_HOST
  [ -n "$UNIFI_USER" ] || read -rp  "UniFi lokaler Benutzer (nur Lesezugriff): " UNIFI_USER
  [ -n "$UNIFI_PASS" ] || { read -rsp "Passwort dieses Benutzers: " UNIFI_PASS; echo; }
fi

# Debian-12-Template bereitstellen
say "Suche Debian-12-Template …"
pveam update >/dev/null
TEMPLATE="$(pveam available --section system | awk '/debian-12-standard/{print $2}' | sort -V | tail -1)"
[ -n "$TEMPLATE" ] || die "Kein Debian-12-Template gefunden."
pveam list "$TEMPLATE_STORAGE" | grep -q "$TEMPLATE" || { say "Lade $TEMPLATE …"; pveam download "$TEMPLATE_STORAGE" "$TEMPLATE" >/dev/null; }

# Container anlegen
NET="name=eth0,bridge=$BRIDGE,ip=$CT_IP"
[ "$CT_IP" != "dhcp" ] && [ -n "$CT_GW" ] && NET="$NET,gw=$CT_GW"
[ -n "$VLAN" ] && NET="$NET,tag=$VLAN"
PW_ARGS=(); [ -n "$CT_PASSWORD" ] && PW_ARGS=(--password "$CT_PASSWORD")

say "Erstelle LXC $CTID ($CT_HOSTNAME) …"
pct create "$CTID" "$TEMPLATE_STORAGE:vztmpl/$TEMPLATE" \
  --hostname "$CT_HOSTNAME" --cores "$CORES" --memory "$RAM" --swap 256 \
  --rootfs "$STORAGE:$DISK" --net0 "$NET" --unprivileged 1 --onboot 1 \
  --features nesting=0 --description "NetDoc Netzwerkdokumentation" "${PW_ARGS[@]}"
pct start "$CTID"

say "Warte auf Netzwerk im Container …"
for i in $(seq 1 60); do
  pct exec "$CTID" -- getent hosts github.com >/dev/null 2>&1 && break
  sleep 2
  [ "$i" = 60 ] && die "Container hat keine Netzwerkverbindung (DHCP/Gateway/DNS prüfen)."
done

# Zugangsdaten vorab ablegen, install.sh überschreibt die Datei nicht
tmp="$(mktemp)"
cat > "$tmp" <<EOF
UNIFI_HOST=$UNIFI_HOST
UNIFI_USER=$UNIFI_USER
UNIFI_PASS=$UNIFI_PASS
UNIFI_SITE=default
UNIFI_VERIFY=false
POLL_INTERVAL=$POLL_INTERVAL
LOG_PRESENCE=false
UI_USER=${UI_USER:-}
UI_PASS=${UI_PASS:-}
EOF
pct push "$CTID" "$tmp" /etc/netdoc.env --perms 600
rm -f "$tmp"

say "Installiere NetDoc …"
fetch_and_install "$CTID"

IP="$(pct exec "$CTID" -- hostname -I | awk '{print $1}')"
say "Fertig. NetDoc läuft unter  http://$IP:8080"
[ -n "$UNIFI_HOST" ] || echo "   Zugangsdaten fehlen noch: pct exec $CTID -- nano /etc/netdoc.env && pct exec $CTID -- systemctl restart netdoc"
echo "   Update später:  bash proxmox-install.sh update $CTID"
