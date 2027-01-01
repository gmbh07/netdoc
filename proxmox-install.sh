#!/usr/bin/env bash
# NetDoc: kompletter Installer für Proxmox VE (läuft auf dem PVE-Host als root).
# Legt einen Debian-12-LXC an, installiert NetDoc aus dem GitHub-Repo und richtet den Dienst ein.
# Ressourcen, Netzwerk und Zugangsdaten werden in einer Eingabemaske abgefragt.
#
# Neuinstallation:   bash proxmox-install.sh
# Update:            bash proxmox-install.sh update <CTID>
# Ohne lokale Datei: bash -c "$(curl -fsSL https://raw.githubusercontent.com/gmbh07/netdoc/main/proxmox-install.sh)" -- update <CTID>
#
# Ohne Eingabemaske (Automatisierung): NONINTERACTIVE=1 und Werte per Umgebungsvariable vorgeben:
#   CTID CT_HOSTNAME STORAGE TEMPLATE_STORAGE DISK RAM CORES BRIDGE CT_IP(dhcp|a.b.c.d/24) CT_GW CT_DNS VLAN CT_PASSWORD
#   UNIFI_HOST UNIFI_USER UNIFI_PASS POLL_INTERVAL UI_USER UI_PASS
#   GH_REPO=gmbh07/netdoc GH_BRANCH=main GH_TOKEN (nur bei privatem Repo)
set -euo pipefail

GH_REPO="${GH_REPO:-gmbh07/netdoc}"
GH_BRANCH="${GH_BRANCH:-main}"
GH_TOKEN="${GH_TOKEN:-}"

say() { echo -e "\e[1;34m>>\e[0m $*"; }
die() { echo -e "\e[1;31mFEHLER:\e[0m $*" >&2; exit 1; }

[ "$(id -u)" = 0 ]          || die "Bitte als root auf dem Proxmox-Host ausführen."
command -v pct   >/dev/null || die "pct nicht gefunden. Dieses Skript muss auf dem Proxmox-Host laufen."
command -v pveam >/dev/null || die "pveam nicht gefunden."

INTERACTIVE=1
{ [ -t 0 ] && [ -t 1 ] && [ "${NONINTERACTIVE:-0}" != 1 ]; } || INTERACTIVE=0
USE_WT=0; { [ "$INTERACTIVE" = 1 ] && command -v whiptail >/dev/null; } && USE_WT=1
TITLE="NetDoc Installation"

# ---------------------------------------------------------------- Eingabehilfen (whiptail, sonst einfache Abfrage)
ask() {      # ask VAR "Frage" "Standardwert"
  local __v="$1" q="$2" d="${3:-}" r
  if [ "$USE_WT" = 1 ]; then
    r="$(whiptail --title "$TITLE" --inputbox "$q" 11 70 "$d" 3>&1 1>&2 2>&3)" || die "Abgebrochen."
  else
    read -rp "$q [$d]: " r; r="${r:-$d}"
  fi
  printf -v "$__v" '%s' "$r"
}
askpw() {    # askpw VAR "Frage"
  local __v="$1" q="$2" r
  if [ "$USE_WT" = 1 ]; then
    r="$(whiptail --title "$TITLE" --passwordbox "$q" 11 70 3>&1 1>&2 2>&3)" || die "Abgebrochen."
  else
    read -rsp "$q: " r; echo
  fi
  printf -v "$__v" '%s' "$r"
}
choose() {   # choose VAR "Frage" wert1 "Beschreibung1" wert2 "Beschreibung2" ...
  local __v="$1" q="$2" r; shift 2
  if [ "$USE_WT" = 1 ]; then
    r="$(whiptail --title "$TITLE" --menu "$q" 18 70 8 "$@" 3>&1 1>&2 2>&3)" || die "Abgebrochen."
  else
    echo "$q"; local i=1 first="$1" args=("$@")
    while [ $i -le $# ]; do echo "  ${args[$((i-1))]}  (${args[$i]})"; i=$((i+2)); done
    read -rp "Auswahl [$first]: " r; r="${r:-$first}"
  fi
  printf -v "$__v" '%s' "$r"
}
yesno() {    # yesno "Frage"  -> 0 = ja
  if [ "$USE_WT" = 1 ]; then whiptail --title "$TITLE" --yesno "$1" 20 72
  else local r; read -rp "$1 [J/n]: " r; [[ ! "${r:-j}" =~ ^[nN] ]]; fi
}
info() { if [ "$USE_WT" = 1 ]; then whiptail --title "$TITLE" --msgbox "$1" 14 72; else echo -e "$1"; fi; }

json_esc() { local v="${1//\\/\\\\}"; printf '%s' "${v//\"/\\\"}"; }   # Text für einen JSON-String
env_line() {  # env_line NAME WERT -> Zeile für systemd-EnvironmentFile, Sonderzeichen bleiben erhalten
  local v="${2//\\/\\\\}"; v="${v//\"/\\\"}"; v="${v//\$/\\\$}"; v="${v//\`/\\\`}"
  printf '%s="%s"\n' "$1" "$v"
}
wait_net() {  # $1 = CTID, wartet bis zu 2 Minuten auf Netzwerk und DNS im Container
  local i
  for i in $(seq 1 60); do
    pct exec "$1" -- getent hosts github.com >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

# ---------------------------------------------------------------- Download + Installation im Container
fetch_and_install() {  # $1 = CTID
  pct exec "$1" -- env GH_TOKEN="$GH_TOKEN" GH_REPO="$GH_REPO" GH_BRANCH="$GH_BRANCH" bash -euo pipefail -c '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq curl ca-certificates >/dev/null
    rm -rf /tmp/netdoc-src && mkdir -p /tmp/netdoc-src
    auth=()
    [ -n "$GH_TOKEN" ] && auth=(-H "Authorization: Bearer $GH_TOKEN")
    sha="$(curl -fsSL "${auth[@]}" -H "Accept: application/vnd.github.sha" "https://api.github.com/repos/$GH_REPO/commits/$GH_BRANCH" || true)"
    curl -fsSL "${auth[@]}" -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/$GH_REPO/tarball/${sha:-$GH_BRANCH}" -o /tmp/netdoc.tgz \
      || { echo "Download vom GitHub-Repo fehlgeschlagen (Repo öffentlich? sonst GH_TOKEN setzen)"; exit 1; }
    tar -xzf /tmp/netdoc.tgz -C /tmp/netdoc-src --strip-components=1
    [ -z "$sha" ] || { echo "$sha"; date -r /tmp/netdoc-src/app.py +%F; } > /tmp/netdoc-src/VERSION
    cd /tmp/netdoc-src && bash install.sh
    rm -rf /tmp/netdoc-src /tmp/netdoc.tgz
  '
}

# ---------------------------------------------------------------- Update
if [ "${1:-}" = "update" ]; then
  CTID="${2:-${CTID:-}}"
  [ -n "$CTID" ] || die "Aufruf: bash proxmox-install.sh update <CTID>"
  pct status "$CTID" | grep -q running || pct start "$CTID"
  wait_net "$CTID" || die "Container $CTID hat keine Netzwerkverbindung."
  say "Aktualisiere NetDoc in CT $CTID …"
  fetch_and_install "$CTID"
  pct exec "$CTID" -- systemctl restart netdoc
  say "Update abgeschlossen. Einstellungen und Datenbank blieben unverändert."
  exit 0
fi

# ---------------------------------------------------------------- Standardwerte
CTID="${CTID:-$(pvesh get /cluster/nextid)}"
CT_HOSTNAME="${CT_HOSTNAME:-netdoc}"
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
STORAGE="${STORAGE:-local-lvm}"
DISK="${DISK:-4}"; RAM="${RAM:-512}"; CORES="${CORES:-1}"
BRIDGE="${BRIDGE:-vmbr0}"; CT_IP="${CT_IP:-dhcp}"; CT_GW="${CT_GW:-}"; CT_DNS="${CT_DNS:-}"; VLAN="${VLAN:-}"
CT_PASSWORD="${CT_PASSWORD:-}"
POLL_INTERVAL="${POLL_INTERVAL:-300}"
UNIFI_HOST="${UNIFI_HOST:-}"; UNIFI_USER="${UNIFI_USER:-}"; UNIFI_PASS="${UNIFI_PASS:-}"
UI_USER="${UI_USER:-}"; UI_PASS="${UI_PASS:-}"

# ---------------------------------------------------------------- Eingabemaske
if [ "$INTERACTIVE" = 1 ]; then
  info "Willkommen bei NetDoc.\n\nDie folgenden Fragen legen Ressourcen, Netzwerk und Zugangsdaten des neuen Containers fest. Alles ist vorbelegt, mit Enter bestätigst du den Vorschlag.\n\nDie UniFi-Konsole kann auch später im Webinterface unter „Einstellungen“ eingetragen oder geändert werden."

  # 1) Ressourcen
  ask CTID        "Container-ID (CTID)" "$CTID"
  ask CT_HOSTNAME "Hostname des Containers" "$CT_HOSTNAME"
  ask CORES       "CPU-Kerne" "$CORES"
  ask RAM         "Arbeitsspeicher in MB" "$RAM"
  ask DISK        "Festplatte in GB" "$DISK"
  mapfile -t STORES < <(pvesm status --content rootdir | awk 'NR>1{print $1}')
  [ "${#STORES[@]}" -gt 0 ] || die "Kein Storage für Container-Disks gefunden."
  opts=(); for s in "${STORES[@]}"; do opts+=("$s" "Storage"); done
  [[ " ${STORES[*]} " == *" $STORAGE "* ]] || STORAGE="${STORES[0]}"
  choose STORAGE "Storage für die Container-Disk" "$STORAGE" "empfohlen" "${opts[@]}"

  # 2) Netzwerk
  mapfile -t BRIDGES < <(ls /sys/class/net | grep -E '^vmbr' || true)
  if [ "${#BRIDGES[@]}" -gt 1 ]; then
    opts=(); for b in "${BRIDGES[@]}"; do opts+=("$b" "Bridge"); done
    choose BRIDGE "Netzwerk-Bridge" "$BRIDGE" "Standard" "${opts[@]}"
  else
    ask BRIDGE "Netzwerk-Bridge" "$BRIDGE"
  fi
  choose ipmode "IP-Adresse des Containers" dhcp "automatisch per DHCP" static "feste IP-Adresse"
  if [ "$ipmode" = static ]; then
    d_ip="192.168.1.50/24"; [ "$CT_IP" != dhcp ] && d_ip="$CT_IP"
    ask CT_IP "IP-Adresse mit Netzmaske (z. B. 192.168.1.50/24)" "$d_ip"
    [[ "$CT_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] || die "Ungültige IP-Adresse (Format a.b.c.d/24)."
    ask CT_GW "Gateway" "${CT_GW:-${CT_IP%.*}.1}"
    ask CT_DNS "DNS-Server (leer = vom Host übernehmen)" "${CT_DNS:-$CT_GW}"
  else
    CT_IP=dhcp
    ask CT_DNS "DNS-Server (leer = vom DHCP/Host übernehmen)" "$CT_DNS"
  fi
  ask VLAN "VLAN-Tag (leer = kein VLAN)" "$VLAN"
  [[ -z "$VLAN" || "$VLAN" =~ ^[0-9]+$ ]] || die "VLAN muss eine Zahl sein."

  # 3) Zugänge
  askpw CT_PASSWORD "Root-Passwort für den Container (leer = kein Passwort, Zugriff dann über 'pct enter $CTID')"
  while true; do
    ask UNIFI_HOST "UniFi-Konsole, z. B. https://192.168.1.1  (leer = später im Webinterface eintragen)" "$UNIFI_HOST"
    [ -z "$UNIFI_HOST" ] && { UNIFI_USER=""; UNIFI_PASS=""; break; }
    [[ "$UNIFI_HOST" == http* ]] || UNIFI_HOST="https://$UNIFI_HOST"
    ask   UNIFI_USER "UniFi lokaler Benutzer (nur Lesezugriff auf Network)" "$UNIFI_USER"
    askpw UNIFI_PASS "Passwort dieses Benutzers"
    code="$(curl -ks -o /dev/null -w '%{http_code}' --max-time 10 -X POST -H 'Content-Type: application/json' \
            -d "$(printf '{"username":"%s","password":"%s"}' "$(json_esc "$UNIFI_USER")" "$(json_esc "$UNIFI_PASS")")" \
            "${UNIFI_HOST%/}/api/auth/login" || true)"
    if [ "$code" = 200 ]; then say "UniFi-Anmeldung erfolgreich getestet."; break; fi
    yesno "Anmeldetest an der UniFi-Konsole fehlgeschlagen (HTTP $code).\n\nTrotzdem fortfahren? Bei „Nein“ kannst du die Daten erneut eingeben." && break
  done
  ask UI_USER "Webinterface-Login: Benutzername (leer = kein Passwortschutz)" "$UI_USER"
  UI_PASS=""
  while [ -n "$UI_USER" ] && [ -z "$UI_PASS" ]; do askpw UI_PASS "Webinterface-Login: Passwort (darf nicht leer sein)"; done

  # 4) Zusammenfassung
  net_txt="$CT_IP"; [ "$CT_IP" != dhcp ] && net_txt="$CT_IP, GW $CT_GW"
  yesno "Zusammenfassung\n\nCT $CTID ($CT_HOSTNAME): $CORES Kern(e), $RAM MB RAM, $DISK GB auf $STORAGE\nNetz: $BRIDGE, $net_txt${VLAN:+, VLAN $VLAN}${CT_DNS:+, DNS $CT_DNS}\nUniFi: ${UNIFI_HOST:-später im Webinterface}${UNIFI_USER:+ ($UNIFI_USER)}\nWebinterface-Schutz: ${UI_USER:-nein}\n\nInstallation starten?" || die "Abgebrochen."
fi

# ---------------------------------------------------------------- Prüfungen
[ -z "$UI_USER" ] || [ -n "$UI_PASS" ] || die "UI_USER ist gesetzt, UI_PASS aber leer: Das Webinterface wäre ungeschützt."
pct status "$CTID" >/dev/null 2>&1 && die "CT $CTID existiert bereits (andere CTID wählen oder 'update' verwenden)."
if ! pvesm status --content rootdir | awk 'NR>1{print $1}' | grep -qx "$STORAGE"; then
  alt="$(pvesm status --content rootdir | awk 'NR>1{print $1; exit}')"
  [ -n "$alt" ] || die "Kein Storage für Container-Disks gefunden."
  say "Storage '$STORAGE' nicht verfügbar, verwende '$alt'."; STORAGE="$alt"
fi

# ---------------------------------------------------------------- Template + Container
say "Suche Debian-12-Template …"
pveam update >/dev/null
TEMPLATE="$(pveam available --section system | awk '/debian-12-standard/{print $2}' | sort -V | tail -1)"
[ -n "$TEMPLATE" ] || die "Kein Debian-12-Template gefunden."
pveam list "$TEMPLATE_STORAGE" | grep -q "$TEMPLATE" || { say "Lade $TEMPLATE …"; pveam download "$TEMPLATE_STORAGE" "$TEMPLATE" >/dev/null; }

NET="name=eth0,bridge=$BRIDGE,ip=$CT_IP"
[ "$CT_IP" != "dhcp" ] && [ -n "$CT_GW" ] && NET="$NET,gw=$CT_GW"
[ -n "$VLAN" ] && NET="$NET,tag=$VLAN"
EXTRA=()
[ -n "$CT_PASSWORD" ] && EXTRA+=(--password "$CT_PASSWORD")
[ -n "$CT_DNS" ]      && EXTRA+=(--nameserver "$CT_DNS")

say "Erstelle LXC $CTID ($CT_HOSTNAME) …"
pct create "$CTID" "$TEMPLATE_STORAGE:vztmpl/$TEMPLATE" \
  --hostname "$CT_HOSTNAME" --cores "$CORES" --memory "$RAM" --swap 256 \
  --rootfs "$STORAGE:$DISK" --net0 "$NET" --unprivileged 1 --onboot 1 \
  --features nesting=0 --description "NetDoc Netzwerkdokumentation" "${EXTRA[@]}"
pct start "$CTID"

say "Warte auf Netzwerk im Container …"
wait_net "$CTID" || die "Container hat keine Netzwerkverbindung (IP/Gateway/DNS/VLAN prüfen). Container $CTID bleibt zur Analyse bestehen."

# Startwerte ablegen, install.sh überschreibt die Datei nicht. Spätere Änderungen erfolgen im Webinterface.
tmp="$(mktemp)"
{
  env_line UNIFI_HOST "$UNIFI_HOST"
  env_line UNIFI_USER "$UNIFI_USER"
  env_line UNIFI_PASS "$UNIFI_PASS"
  env_line UNIFI_SITE default
  env_line UNIFI_VERIFY false
  env_line POLL_INTERVAL "$POLL_INTERVAL"
  env_line LOG_PRESENCE false
  env_line UI_USER "$UI_USER"
  env_line UI_PASS "$UI_PASS"
  env_line GH_REPO "$GH_REPO"      # Quelle für Updates aus dem Webinterface
  env_line GH_BRANCH "$GH_BRANCH"
} > "$tmp"
pct push "$CTID" "$tmp" /etc/netdoc.env --perms 600
rm -f "$tmp"

say "Installiere NetDoc …"
fetch_and_install "$CTID"

IP="$(pct exec "$CTID" -- hostname -I | awk '{print $1}')"
MSG="NetDoc läuft unter  http://$IP:8080"
[ -n "$UNIFI_HOST" ] || MSG="$MSG\n\nUniFi-Konsole noch eintragen: Webinterface → Einstellungen."
MSG="$MSG\n\nUpdate später: Webinterface → Einstellungen, oder auf dem Proxmox-Host:\nbash -c \"\$(curl -fsSL https://raw.githubusercontent.com/$GH_REPO/$GH_BRANCH/proxmox-install.sh)\" -- update $CTID"
say "Fertig."; info "$MSG"; echo -e "$MSG"
