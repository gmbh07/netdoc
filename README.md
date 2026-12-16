# NetDoc: Netzwerkdokumentation für UniFi

Liest per lokalem Benutzer zyklisch Netzwerke/VLANs, UniFi-Geräte, Switch-Ports und Clients (MAC, IP, Port) von der UDM Pro Max,
protokolliert jede Änderung und erlaubt die manuelle Zuweisung von Patchpanel-Ports zu Switch-Ports.
Export als Excel und als druckfertige Gesamtdokumentation (Browser: Drucken, als PDF speichern).

## 1. Benutzer auf der UDM anlegen

UniFi OS → Admins & Users → neuen Benutzer anlegen:
- Nur lokaler Zugriff (kein Ubiquiti-Konto), eigener Name z. B. `netdoc`
- Rolle: nur Lesezugriff auf die Network-Anwendung (Protect wird nicht benötigt)

## 2. Installation

### Variante 0: Alles automatisch auf dem Proxmox-Host (empfohlen)
Das Repo ist privat. Dafür ein GitHub-Token anlegen: GitHub → Settings → Developer settings → Fine-grained tokens,
Zugriff nur auf dieses Repo, Berechtigung „Contents: Read-only“.

Auf der Proxmox-Shell (als root):
```
export GH_TOKEN=github_pat_XXXX
bash -c "$(curl -fsSL -H "Authorization: Bearer $GH_TOKEN" -H 'Accept: application/vnd.github.raw' \
  https://api.github.com/repos/gmbh07/netdoc/contents/proxmox-install.sh)"
```
Das Skript fragt UniFi-Adresse, Benutzer und Passwort ab, legt einen Debian-12-LXC an (1 Kern, 512 MB, 4 GB), installiert NetDoc
als Dienst und zeigt am Ende die Adresse an. Alle Werte (CTID, Storage, Bridge, feste IP, VLAN …) lassen sich per Umgebungsvariable
vorgeben, siehe Kopf von `proxmox-install.sh`.

Update auf die neueste Version (Zugangsdaten und Datenbank bleiben erhalten):
```
bash proxmox-install.sh update <CTID>
```

### Variante A: LXC ohne Docker (ressourcenschonend)
1. Debian-12-LXC auf Proxmox anlegen (unprivilegiert, 512 MB RAM, 2 GB Disk, feste IP).
2. ZIP in den Container kopieren und entpacken, dann `sudo bash install.sh`.
3. `/etc/netdoc.env` bearbeiten (UNIFI_HOST, UNIFI_USER, UNIFI_PASS), dann `systemctl restart netdoc`.

### Variante B: Docker (in VM oder LXC mit aktiviertem Nesting)
```
cp .env.example .env     # Zugangsdaten eintragen
docker compose up -d --build
```
Die Datenbank liegt im Ordner `./data` (regelmäßig sichern, z. B. über Proxmox-Backup des Containers).

Aufruf: `http://<IP des Containers>:8080`

## 3. Bedienung

| Seite | Zweck |
|---|---|
| Übersicht | Status der Abfrage, Anzahl Objekte, letzte Änderungen, Button „Jetzt abfragen“ |
| Patchpanel | Panels anlegen, je Port Bezeichnung/Dose, Switch-Port wählen, Notiz. Netz, Link, PoE und angeschlossenes Endgerät (Name, IP, MAC) kommen automatisch von UniFi |
| Netzwerke / Geräte / Switch-Ports / Clients | Tabellen mit Filter |
| Änderungslog | Neue/entfernte Geräte, IP-Wechsel, Umstecken auf anderen Port, Link up/down, Port-Profil, PoE, VLAN-Änderungen |
| Druckansicht | Gesamte Dokumentation, A4 quer (Browser: Drucken oder PDF) |
| Excel | `netzdoku-JJJJ-MM-TT.xlsx` mit je einem Blatt pro Bereich |

## 4. Hinweise

- Die Zuordnung Patchpanel-Port ↔ Switch-Port bleibt manuell, UniFi kennt das Patchfeld nicht.
- Beim ersten Lauf wird nur ein Erstimport protokolliert, danach jede Änderung.
- Clients, die offline gehen, bleiben als „offline“ mit letztem Anschluss in der Liste (Log nur mit `LOG_PRESENCE=true`).
- Protect-Kameras und PoE-Geräte erscheinen als Clients am Switch-Port. Protect-Funksensoren hängen nicht im Netzwerk und tauchen daher nicht auf.
- Die Weboberfläche hat ohne `UI_USER`/`UI_PASS` keinen Passwortschutz. Nur im internen Netz betreiben.
- Fehlersuche: `/api/raw?path=stat/device` (auch `stat/sta`, `rest/networkconf`, `rest/portconf`) zeigt die Rohdaten der UDM.
