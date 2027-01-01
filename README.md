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
Auf der Proxmox-Shell (als root):
```
bash -c "$(curl -fsSL https://raw.githubusercontent.com/gmbh07/netdoc/main/proxmox-install.sh)"
```
Nur falls das Repo wieder privat gestellt wird: Umgebungsvariable `GH_TOKEN` mit Lesezugriff „Contents: Read-only“ setzen.

Eine Eingabemaske führt durch die Einrichtung (alles vorbelegt, Enter übernimmt den Vorschlag):
- **Ressourcen:** Container-ID, Hostname, CPU-Kerne, RAM, Disk, Storage (Auswahl)
- **Netzwerk:** Bridge, DHCP oder feste IP mit Gateway, DNS, VLAN-Tag
- **Zugänge:** Root-Passwort des Containers, UniFi-Konsole mit Benutzer und Passwort (mit Anmeldetest), optional Passwortschutz fürs Webinterface
- **Zusammenfassung** zur Bestätigung vor dem Start

Die UniFi-Konsole kann leer bleiben und später im Webinterface eingetragen werden.
Für Automatisierung ohne Maske: `NONINTERACTIVE=1` und Werte per Umgebungsvariable, siehe Kopf von `proxmox-install.sh`.

Nach der Installation zeigt das Skript die Adresse an.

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

### Update

**Im Webinterface:** Einstellungen → „Nach Updates suchen“ → „Jetzt aktualisieren“. NetDoc zeigt vorher, was sich geändert hat.
Zugangsdaten und Datenbank bleiben erhalten, die Datenbank wird zusätzlich nach `/var/lib/netdoc/netdoc.db.vor-update` gesichert.
Startet die neue Version nicht, wird die vorherige automatisch wiederhergestellt. Protokoll: `/var/lib/netdoc/update.log`.

**Auf dem Proxmox-Host** (einmalig nötig, wenn die installierte Version die Update-Funktion noch nicht hat):
```
bash -c "$(curl -fsSL https://raw.githubusercontent.com/gmbh07/netdoc/main/proxmox-install.sh)" -- update <CTID>
```

**Docker:** Das Webinterface zeigt neue Versionen nur an. Aktualisieren im Projektordner: `git pull && docker compose up -d --build`

## 3. Bedienung

| Seite | Zweck |
|---|---|
| Übersicht | Status der Abfrage, Anzahl Objekte, letzte Änderungen, Button „Jetzt abfragen“ |
| Patchpanel | Panels anlegen, je Port Bezeichnung/Dose, Switch-Port wählen, Notiz. Netz, Link, PoE und angeschlossenes Endgerät (Name, IP, MAC) kommen automatisch von UniFi |
| IP-Übersicht | Je Netz: Raster mit belegten und freien Adressen, DHCP-Bereich, feste IPs aus UniFi, nächste freie Adresse außerhalb des DHCP-Bereichs, IP-Konflikte. Adressen lassen sich mit Bezeichnung, MAC und Notiz reservieren (nur in NetDoc, UniFi bleibt unverändert) |
| Unbekannte Geräte | Alle Clients, die du noch nicht als bekannt markiert hast, mit Hersteller und Erstsichtung. Beim ersten Öffnen sind das alle: einmal prüfen und gesammelt bestätigen, danach fallen neue Geräte auf |
| Netzwerke / Geräte / Switch-Ports / Clients | Tabellen mit Filter |
| Änderungslog | Neue/entfernte Geräte, IP-Wechsel, Umstecken auf anderen Port, Link up/down, Port-Profil, PoE, VLAN-Änderungen |
| Druckansicht | Gesamte Dokumentation, A4 quer (Browser: Drucken oder PDF) |
| Excel | `netzdoku-JJJJ-MM-TT.xlsx` mit je einem Blatt pro Bereich |
| Einstellungen | UniFi-Konsole erstmals eintragen, ändern oder auf eine andere umstellen (Adresse, Benutzer, Passwort, Site, Intervall, Zertifikatsprüfung), mit „Verbindung testen“. Bei einer anderen Konsole die Option „Abgleichdaten verwerfen“ wählen: Log und Patchpanel-Einträge bleiben erhalten. Außerdem: nach Updates suchen und aktualisieren |

Einstellungen aus dem Webinterface werden in der Datenbank gespeichert und haben Vorrang vor den Werten aus `/etc/netdoc.env`.
Das Passwort liegt dort im Klartext (Datei nur für root lesbar). Deshalb einen eigenen Benutzer mit Lesezugriff verwenden.

## 4. Hinweise

- Die Zuordnung Patchpanel-Port ↔ Switch-Port bleibt manuell, UniFi kennt das Patchfeld nicht.
- Beim ersten Lauf wird nur ein Erstimport protokolliert, danach jede Änderung.
- Clients, die offline gehen, bleiben als „offline“ mit letztem Anschluss in der Liste (Log nur mit `LOG_PRESENCE=true`).
- Protect-Kameras und PoE-Geräte erscheinen als Clients am Switch-Port. Protect-Funksensoren hängen nicht im Netzwerk und tauchen daher nicht auf.
- IP-Konflikte erkennt NetDoc aus den UniFi-Daten: zwei Geräte gleichzeitig mit derselben IP oder ein fremdes Gerät auf einer reservierten oder in UniFi fest vergebenen Adresse. Geräte mit statischer IP, die UniFi nicht sieht, bitte selbst reservieren.
- Smartphones nutzen oft zufällige MAC-Adressen und können dadurch mehrfach als unbekannt erscheinen (Kennzeichen „zufällige MAC“).
- Die Weboberfläche hat ohne `UI_USER`/`UI_PASS` keinen Passwortschutz. Nur im internen Netz betreiben.
- Fehlersuche: `/api/raw?path=stat/device` (auch `stat/sta`, `rest/networkconf`, `rest/portconf`, `rest/user`) zeigt die Rohdaten der UDM.
