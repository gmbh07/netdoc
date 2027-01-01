#!/usr/bin/env bash
# NetDoc auf den neuesten Stand des GitHub-Repos bringen (LXC/VM ohne Docker, läuft als root).
# Wird vom Webinterface gestartet, von Hand:  systemctl start netdoc-update
# Schlägt etwas fehl, wird die vorherige Version wiederhergestellt.
# GH_REPO, GH_BRANCH und GH_TOKEN (nur privates Repo) können in /etc/netdoc.env stehen.

APP=/opt/netdoc
BAK=/opt/netdoc.bak
DATA=/var/lib/netdoc
UNITS=/etc/systemd/system

status() { printf '%s|%s\n' "$1" "$2" > "$DATA/update.status.tmp" && mv "$DATA/update.status.tmp" "$DATA/update.status"; echo ">> $2"; }
fail()   { status failed "$1"; exit 1; }

gh() {  # gh PFAD [weitere curl-Optionen]
  local path="$1" auth=(); shift
  [ -n "${GH_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $GH_TOKEN")
  curl -fsSL --retry 2 --connect-timeout 15 --max-time 300 "${auth[@]}" "$@" "https://api.github.com/repos/$GH_REPO/$path"
}

healthy() {  # wartet, bis das Webinterface antwortet (401 = mit Passwortschutz)
  local i
  for i in $(seq 1 20); do
    case "$(curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8080/)" in 200|401) return 0;; esac
    sleep 2
  done
  return 1
}

rollback() {
  status running "$1 Stelle vorherige Version wieder her …"
  rm -rf "$APP" && mv "$BAK" "$APP" && cp "$APP"/.units/*.service "$UNITS"/ && rm -rf "$APP/.units"
  systemctl daemon-reload
  systemctl restart netdoc
  healthy && fail "$1 Die vorherige Version läuft wieder."
  fail "$1 Auch die vorherige Version startet nicht, siehe: journalctl -u netdoc"
}

main() {
  set -uo pipefail
  export DEBIAN_FRONTEND=noninteractive
  GH_REPO="${GH_REPO:-gmbh07/netdoc}"; GH_BRANCH="${GH_BRANCH:-main}"
  exec > >(tee "$DATA/update.log") 2>&1
  local sha tmp

  status running "Suche neueste Version …"
  sha="$(gh "commits/$GH_BRANCH" -H "Accept: application/vnd.github.sha")" && [[ "$sha" =~ ^[0-9a-f]{40}$ ]] \
    || fail "Version konnte nicht von GitHub gelesen werden (Internetzugang, Repo und Branch prüfen)."
  if [ "$sha" = "$(head -n1 "$APP/VERSION" 2>/dev/null)" ]; then status ok "NetDoc ist bereits aktuell."; exit 0; fi

  status running "Lade neue Version …"
  tmp="$(mktemp -d)" || fail "Kein Platz für den Download."
  trap 'rm -rf "$tmp"' EXIT
  mkdir "$tmp/src" && gh "tarball/$sha" -o "$tmp/src.tgz" && tar -xzf "$tmp/src.tgz" -C "$tmp/src" --strip-components=1 \
    || fail "Download fehlgeschlagen. Es wurde nichts geändert."
  python3 -c 'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), "app.py", "exec")' "$tmp/src/app.py" \
    && [ -f "$tmp/src/install.sh" ] && [ -d "$tmp/src/templates" ] || fail "Die neue Version ist unvollständig. Es wurde nichts geändert."
  { echo "$sha"; date -r "$tmp/src/app.py" +%F; } > "$tmp/src/VERSION"

  status running "Sichere aktuelle Version und Datenbank …"
  rm -rf "$BAK" "$DATA/netdoc.db.vor-update"
  cp -a "$APP" "$BAK" && mkdir -p "$BAK/.units" && cp "$UNITS"/netdoc.service "$UNITS"/netdoc-update.service "$BAK/.units/" \
    && (umask 077; python3 -c 'import sqlite3, sys; sqlite3.connect(sys.argv[1]).backup(sqlite3.connect(sys.argv[2]))' \
        "$DATA/netdoc.db" "$DATA/netdoc.db.vor-update") \
    || { rm -rf "$BAK"; fail "Sicherung fehlgeschlagen (Speicherplatz prüfen). Es wurde nichts geändert."; }

  status running "Installiere neue Version …"
  (cd "$tmp/src" && bash install.sh) || rollback "Installation fehlgeschlagen."
  status running "Starte NetDoc neu …"
  systemctl restart netdoc
  healthy || rollback "Die neue Version startet nicht."
  rm -rf "$BAK"
  status ok "Update auf ${sha:0:7} abgeschlossen."
}

main "$@"; exit  # in einer Zeile: install.sh überschreibt diese Datei, während sie läuft
