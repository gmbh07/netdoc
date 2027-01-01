"""NetDoc: Netzwerkdokumentation mit UniFi-Abfrage, Änderungslog und Patchpanel-Zuweisung."""
import os, io, re, json, time, sqlite3, threading, ipaddress, hmac, shutil, subprocess
from datetime import datetime
from collections import defaultdict

import requests, urllib3
from flask import Flask, render_template, request, jsonify, Response, send_file, abort
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, Alignment, PatternFill
from openpyxl.utils import get_column_letter

E = os.environ.get
DB = E("DB_PATH", "/data/netdoc.db")
UI_USER, UI_PASS = E("UI_USER", ""), E("UI_PASS", "")
urllib3.disable_warnings()

# Quelle für Updates, nur per Umgebungsvariable änderbar
GH_REPO, GH_BRANCH, GH_TOKEN = E("GH_REPO") or "gmbh07/netdoc", E("GH_BRANCH") or "main", E("GH_TOKEN", "")
UPD_UNIT = "netdoc-update.service"
UPD_STATUS = os.path.join(os.path.dirname(DB), "update.status")
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION"), encoding="utf-8") as fh:
        VERSION, VERSION_DATE = (fh.read().split() + ["", ""])[:2]
except OSError:
    VERSION = VERSION_DATE = ""

# Einstellungen: in der Datenbank (Webinterface) gespeichert, Umgebungsvariablen dienen als Startwerte
ENV = {"unifi_host": E("UNIFI_HOST", ""), "unifi_user": E("UNIFI_USER", ""), "unifi_pass": E("UNIFI_PASS", ""),
       "unifi_site": E("UNIFI_SITE", "default"), "unifi_verify": E("UNIFI_VERIFY", "false"),
       "poll_interval": E("POLL_INTERVAL", "300"), "log_presence": E("LOG_PRESENCE", "false")}


def cfg(k):
    try:
        c = db(); r = c.execute("select v from settings where k=?", (k,)).fetchone(); c.close()
        if r is not None:
            return r["v"]
    except sqlite3.Error:
        pass
    return ENV[k]


def cbool(k):
    return str(cfg(k)).lower() == "true"


def interval():
    try:
        return max(30, int(cfg("poll_interval") or 300))
    except ValueError:
        return 300


def norm_host(h):
    h = (h or "").strip().rstrip("/")
    return h if not h or h.lower().startswith(("http://", "https://")) else "https://" + h


app = Flask(__name__)
LOCK = threading.Lock()   # höchstens eine UniFi-Abfrage gleichzeitig
WLOCK = threading.Lock()  # kurz gehalten: Ergebnis übernehmen bzw. Einstellungen wechseln
GEN = 0                   # zählt bei jeder Änderung der Einstellungen hoch

KIND = {"network": "Netzwerk", "device": "Gerät", "port": "Port", "client": "Client"}
TRACK = {
    "network": {"name": "Name", "vlan": "VLAN", "subnet": "Subnetz", "dhcp": "DHCP-Bereich", "enabled": "Aktiv"},
    "device": {"name": "Name", "model": "Modell", "ip": "IP", "version": "Firmware", "state": "Status"},
    "port": {"name": "Portname", "up": "Link", "speed": "Geschwindigkeit", "poe": "PoE",
             "profile": "Profil", "net": "Netz", "clients": "Geräte"},
    "client": {"name": "Name", "ip": "IP", "uplink": "Anschluss", "network": "Netz"},
}
TYPES = {"usw": "Switch", "uap": "Access Point", "ugw": "Gateway", "udm": "Gateway/Switch",
         "uxg": "Gateway", "ubb": "Bridge"}


# ---------------------------------------------------------------- Datenbank
def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    c = db()
    c.execute("pragma journal_mode=wal")
    c.executescript("""
    create table if not exists snap(kind text, key text, data text, active int, first_seen text, last_seen text, primary key(kind,key));
    create table if not exists log(id integer primary key autoincrement, ts text, kind text, key text, label text, text text);
    create table if not exists panel(id integer primary key autoincrement, name text, ports int);
    create table if not exists patch(panel_id int, port int, label text, sw_mac text, sw_port int, note text, primary key(panel_id,port));
    create table if not exists meta(k text primary key, v text);
    create table if not exists settings(k text primary key, v text);
    create table if not exists ipres(ip text primary key, name text, mac text, note text);
    create table if not exists known(mac text primary key, ts text);
    """)
    try:
        os.chmod(DB, 0o600)  # enthält das UniFi-Passwort
    except OSError:
        pass
    if not c.execute("select 1 from panel").fetchone():
        c.execute("insert into panel(name,ports) values('Patchpanel 1',24)")
    c.commit(); c.close()


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def getm(c, k, d=""):
    r = c.execute("select v from meta where k=?", (k,)).fetchone()
    return r["v"] if r else d


def setm(c, k, v):
    c.execute("insert or replace into meta values(?,?)", (k, v))


def addlog(c, ts, kind, key, label, text):
    c.execute("insert into log(ts,kind,key,label,text) values(?,?,?,?,?)", (ts, kind, key, label, text))


def rows(kind):
    c = db()
    r = [(json.loads(x["data"]), x["active"], x["first_seen"], x["last_seen"])
         for x in c.execute("select * from snap where kind=?", (kind,))]
    c.close()
    return r


# ---------------------------------------------------------------- UniFi
class Unifi:
    def __init__(self, host=None, user=None, pw=None, site=None, verify=None):
        self.host = norm_host(cfg("unifi_host") if host is None else host)
        self.user = cfg("unifi_user") if user is None else user
        self.pw = cfg("unifi_pass") if pw is None else pw
        self.site = (cfg("unifi_site") if site is None else site) or "default"
        self.s = requests.Session()
        self.s.verify = cbool("unifi_verify") if verify is None else verify
        self.csrf = None

    def login(self):
        r = self.s.post(f"{self.host}/api/auth/login", json={"username": self.user, "password": self.pw, "remember": True}, timeout=15)
        r.raise_for_status()
        self.csrf = r.headers.get("X-CSRF-Token") or r.headers.get("x-csrf-token")

    def get(self, path):
        url = f"{self.host}/proxy/network/api/s/{self.site}/{path}"
        for attempt in (0, 1):
            r = self.s.get(url, headers={"X-CSRF-Token": self.csrf} if self.csrf else {}, timeout=30)
            if r.status_code in (401, 403) and attempt == 0:
                self.login()
                continue
            r.raise_for_status()
            j = r.json()
            meta = j.get("meta") or {}
            if meta.get("rc", "ok") != "ok":
                raise RuntimeError(f"UniFi meldet einen Fehler: {meta.get('msg') or meta['rc']}")
            return j.get("data", [])


U = Unifi()


def collect(u):
    nets = u.get("rest/networkconf")
    devs = u.get("stat/device")
    sta = u.get("stat/sta")
    try:
        pcs = u.get("rest/portconf")
    except Exception:
        pcs = None  # Profile unbekannt: apply() behält die bisherigen
    try:
        users = u.get("rest/user")
    except Exception:
        users = None  # feste IPs unbekannt: poll() behält die bisherigen
    netname = {n["_id"]: n.get("name", "?") for n in nets}
    pcname = {p["_id"]: p.get("name", "") for p in pcs or []}
    devname = {d["mac"]: (d.get("name") or d.get("model") or d["mac"]) for d in devs}
    out = {"network": {}, "device": {}, "port": {}, "client": {}}

    for n in nets:
        if n.get("purpose") == "wan":
            continue
        if n.get("vlan_enabled") and n.get("vlan"):
            vlan = str(n["vlan"])
        else:
            vlan = "" if "vpn" in (n.get("purpose") or "") else "1"  # VPN-Netze haben kein VLAN
        out["network"][n["_id"]] = dict(
            name=n.get("name", "?"), vlan=vlan,
            subnet=n.get("ip_subnet", ""), dhcp=f"{n['dhcpd_start']} – {n['dhcpd_stop']}"
            if n.get("dhcpd_enabled") and n.get("dhcpd_start") and n.get("dhcpd_stop") else "", purpose=n.get("purpose", ""),
            enabled="ja" if n.get("enabled", True) else "nein")

    for d in devs:
        mac, name = d["mac"], devname[d["mac"]]
        out["device"][mac] = dict(
            name=name, mac=mac, model=d.get("model", ""), type=TYPES.get(d.get("type"), d.get("type", "")),
            ip=d.get("ip", ""), version=d.get("version", ""), state="online" if d.get("state") == 1 else "offline")
        for p in d.get("port_table") or []:
            idx = p.get("port_idx")
            if idx is None:
                continue
            poe = "–"
            if p.get("port_poe"):
                poe = "an" if p.get("poe_enable") else "aus"
            out["port"][f"{mac}/{idx}"] = dict(
                sw_mac=mac, sw_name=name, idx=idx, name=p.get("name", ""), up="up" if p.get("up") else "down",
                speed=p.get("speed", 0), poe=poe, poe_power=p.get("poe_power", ""),
                profile=None if pcs is None else pcname.get(p.get("portconf_id"), ""), net=netname.get(p.get("native_networkconf_id"), ""),
                media=p.get("media", ""), uplink=bool(p.get("is_uplink")), clients=[], client_detail=[])

    for c in sta:
        mac = c["mac"]
        name = c.get("name") or c.get("hostname") or mac
        ip = c.get("ip") or c.get("last_ip") or ""
        swmac = c.get("sw_mac") or c.get("last_uplink_mac") or ""
        swport = c.get("sw_port")
        if c.get("is_wired"):
            conn = "Kabel"
            uplink = f"{devname.get(swmac, swmac)} / Port {swport}" if swmac and swport else "Kabel"
        else:
            conn = "WLAN"
            uplink = f"WLAN {c.get('essid', '')} @ {devname.get(c.get('ap_mac'), c.get('ap_mac', ''))}"
        out["client"][mac] = dict(name=name, ip=ip, mac=mac, conn=conn, uplink=uplink,
                                  network=c.get("network", ""), vendor=c.get("oui", ""), sw_mac=swmac, sw_port=swport)
        pk = f"{swmac}/{swport}"
        if c.get("is_wired") and pk in out["port"]:
            out["port"][pk]["client_detail"].append({"name": name, "ip": ip, "mac": mac})
    for p in out["port"].values():
        p["client_detail"].sort(key=lambda x: x["name"].lower())
        p["clients"] = [x["name"] for x in p["client_detail"]]
    out["fixed"] = None if users is None else {
        x["fixed_ip"]: {"mac": x.get("mac", ""), "name": x.get("name") or x.get("hostname") or x.get("mac", "")}
        for x in users if x.get("use_fixedip") and x.get("fixed_ip")}
    return out


# ---------------------------------------------------------------- Diff / Log
def fmt(v):
    if isinstance(v, list):
        return ", ".join(map(str, v)) or "–"
    return "–" if v in ("", None) else str(v)


def label(kind, d):
    if kind == "network":
        return f"{d['name']} (VLAN {d['vlan']})" if d["vlan"] else d["name"]
    if kind == "device":
        return d["name"]
    if kind == "port":
        n = d.get("name") or ""
        return f"{d['sw_name']} Port {d['idx']}" + (f" – {n}" if n and n != f"Port {d['idx']}" else "")
    return f"{d['name']} ({d['ip']})" if d.get("ip") else d["name"]


def describe(kind, d):
    if kind == "client":
        return f"{d['name']} · {d['ip'] or '–'} · {d['mac']} · {d['uplink'] or '–'}"
    if kind == "device":
        return f"{d['name']} · {d['model']} · {d['ip'] or '–'} · {d['mac']}"
    if kind == "network":
        return f"{d['name']} · VLAN {d['vlan'] or '–'} · {d['subnet'] or '–'}"
    return label(kind, d)


def apply(c, snapshot):
    ts = now()
    init = getm(c, "init") == ""
    presence = cbool("log_presence")
    new_devs = set()
    for kind in ("network", "device", "port", "client"):
        items = snapshot[kind]
        # Ohne log_presence auch am Port nicht protokollieren, wer gerade online ist.
        # Neue und umgesteckte Clients erscheinen weiterhin als eigener Eintrag.
        track = {k: lab for k, lab in TRACK[kind].items() if presence or (kind, k) != ("port", "clients")}
        old = {r["key"]: r for r in c.execute("select * from snap where kind=?", (kind,))}
        for key, new in items.items():
            o = old.get(key)
            if kind == "port" and new["profile"] is None:
                new["profile"] = (json.loads(o["data"]).get("profile") if o else "") or ""
            if o is None:
                c.execute("insert into snap values(?,?,?,?,?,?)", (kind, key, json.dumps(new), 1, ts, ts))
                if kind == "device":
                    new_devs.add(key)
                if not init and not (kind == "port" and new["sw_mac"] in new_devs):
                    addlog(c, ts, kind, key, label(kind, new), f"neu: {describe(kind, new)}")
                continue
            od = json.loads(o["data"])
            # Felder, die eine ältere NetDoc-Version noch nicht gespeichert hat, sind keine Änderung
            diffs = [f"{lab}: {fmt(od.get(k))} → {fmt(new.get(k))}"
                     for k, lab in track.items() if k in od and od[k] != new.get(k)]
            if diffs:
                addlog(c, ts, kind, key, label(kind, new), "; ".join(diffs))
            if not o["active"] and (kind != "client" or presence):
                addlog(c, ts, kind, key, label(kind, new), "wieder vorhanden" if kind != "client" else "wieder online")
            c.execute("update snap set data=?,active=1,last_seen=? where kind=? and key=?",
                      (json.dumps(new), ts, kind, key))
        for key, o in old.items():
            if key not in items and o["active"]:
                c.execute("update snap set active=0 where kind=? and key=?", (kind, key))
                od = json.loads(o["data"])
                if kind == "client":
                    if presence:
                        addlog(c, ts, kind, key, label(kind, od), "offline")
                else:
                    addlog(c, ts, kind, key, label(kind, od), "nicht mehr vorhanden")
    if init:
        addlog(c, ts, "system", "", "NetDoc", "Erstimport: " + ", ".join(f"{len(snapshot[k])} {KIND[k]}" for k in KIND))
        setm(c, "init", ts)


def poll():
    with LOCK:
        with WLOCK:
            gen, u = GEN, U
        snapshot, err, configured = None, None, bool(u.host and u.user)
        if configured:
            try:
                snapshot = collect(u)
            except Exception as e:
                err = e
        with WLOCK:
            if gen != GEN:  # Einstellungen während der Abfrage geändert: Ergebnis der alten Konsole verwerfen
                return False
            c = db()
            try:
                if not configured:
                    setm(c, "state", "error"); setm(c, "error", "Keine UniFi-Konsole eingerichtet (Einstellungen)"); c.commit()
                    return False
                if err:
                    raise err
                if not snapshot["device"] and c.execute("select 1 from snap where kind='device' and active=1").fetchone():
                    raise RuntimeError("Konsole lieferte keine Geräte, Abgleich übersprungen")
                prev = getm(c, "state")
                apply(c, snapshot)
                if snapshot["fixed"] is not None:
                    setm(c, "fixed", json.dumps(snapshot["fixed"]))
                if prev == "error":
                    addlog(c, now(), "system", "", "NetDoc", "UniFi-Abfrage wieder erfolgreich")
                setm(c, "last_ok", now()); setm(c, "state", "ok"); setm(c, "error", "")
                c.commit()
                return True
            except Exception as e:
                c.rollback()
                if getm(c, "state") != "error":
                    addlog(c, now(), "system", "", "NetDoc", f"UniFi-Abfrage fehlgeschlagen: {str(e)[:200]}")
                setm(c, "state", "error"); setm(c, "error", str(e)[:300])
                c.commit()
                return False
            finally:
                c.close()


def loop():
    time.sleep(3)
    while True:
        try:
            poll()
        except Exception:
            pass
        waited = 0
        while waited < interval():  # in kleinen Schritten warten, damit ein geändertes Intervall rasch greift
            time.sleep(5)
            waited += 5


# ---------------------------------------------------------------- Abschnitte (HTML, Druck, Excel)
def ipkey(s):
    try:
        return (0, int(ipaddress.ip_address(s)))
    except ValueError:
        return (1, 0)


def poe_text(d):
    t = d.get("poe", "–")
    try:
        if t == "an" and float(d.get("poe_power") or 0) > 0:
            t += f" {float(d['poe_power']):.1f} W"
    except ValueError:
        pass
    return t


def link_text(d):
    return f"up {d['speed']} Mbit/s" if d.get("up") == "up" else ("down" if d.get("up") else "")


def sec_networks():
    d = sorted([x[0] for x in rows("network") if x[1]], key=lambda n: int(n["vlan"]) if n["vlan"].isdigit() else 9999)
    return {"sheet": "Netzwerke", "title": "Netzwerke / VLANs", "cols": ["Name", "VLAN", "Subnetz", "DHCP-Bereich", "Zweck", "Aktiv"],
            "rows": [[n["name"], n["vlan"] or "–", n["subnet"], n.get("dhcp") or "–", n["purpose"], n["enabled"]] for n in d]}


def sec_devices():
    d = sorted([x[0] for x in rows("device") if x[1]], key=lambda n: (n["type"], n["name"].lower()))
    return {"sheet": "Geräte", "title": "UniFi-Geräte", "cols": ["Name", "Modell", "Typ", "IP", "MAC", "Firmware", "Status"],
            "rows": [[n["name"], n["model"], n["type"], n["ip"], n["mac"], n["version"], n["state"]] for n in d]}


def sec_clients():
    d, known = sorted(rows("client"), key=lambda x: ipkey(x[0]["ip"])), known_macs()
    return {"sheet": "Clients", "title": "Clients (zuletzt bekannt)",
            "cols": ["Name", "IP", "MAC", "Hersteller", "Verbindung", "Anschluss", "Netz", "Zuletzt gesehen", "Status", "Bekannt"],
            "rows": [[c["name"], c["ip"], c["mac"], c.get("vendor", ""), c["conn"], c["uplink"], c["network"], ls,
                      "online" if a else "offline", "ja" if c["mac"] in known else "nein"]
                     for c, a, _, ls in d]}


def sec_switches():
    by = defaultdict(list)
    for d, a, _, _ in rows("port"):
        if a:
            by[d["sw_mac"]].append(d)
    devs = {d["mac"]: d for d, a, _, _ in rows("device")}
    out = []
    for mac, ports in sorted(by.items(), key=lambda x: devs.get(x[0], {}).get("name", "").lower()):
        dv = devs.get(mac, {"name": mac, "model": "", "ip": ""})
        ports.sort(key=lambda p: p["idx"])
        out.append({"sheet": "Switch-Ports", "title": f"Ports: {dv['name']} ({dv['model']}, {dv['ip']})",
                    "cols": ["Port", "Name", "Link", "PoE", "Profil", "Native Netz", "Geräte"],
                    "rows": [[p["idx"], p["name"], link_text(p), poe_text(p), p["profile"], p["net"],
                              "\n".join(f"{x['name']} ({x['ip']})" for x in p["client_detail"])] for p in ports]})
    return out


def sec_log(full=False, limit=500):
    c = db()
    q = "select * from log order by id desc" + ("" if full else f" limit {limit}")
    r = c.execute(q).fetchall(); c.close()
    return {"sheet": "Änderungslog", "title": "Änderungslog", "cols": ["Zeit", "Typ", "Objekt", "Änderung"],
            "rows": [[x["ts"], KIND.get(x["kind"], x["kind"]), x["label"], x["text"]] for x in r]}


def switch_names():
    """Anzeigename je Switch-MAC. Bei Gleichnamigen kommt die MAC dazu, ein entfernter Switch
    verändert den Namen seines Nachfolgers nicht."""
    sw = {}
    for d, a, _, _ in rows("port"):
        sw[d["sw_mac"]] = (d["sw_name"], sw.get(d["sw_mac"], ("", 0))[1] or a)
    cnt = defaultdict(int)
    for n, a in sw.values():
        cnt[n] += 1 if a else 0
    return {m: n if cnt[n] == (1 if a else 0) else f"{n} ({m})" for m, (n, a) in sw.items()}


def patch_rows(pid, n):
    c = db()
    pm = {r["port"]: r for r in c.execute("select * from patch where panel_id=?", (pid,))}
    c.close()
    ports = {f"{d['sw_mac']}|{d['idx']}": (d, a) for d, a, _, _ in rows("port")}
    names = switch_names()
    out = []
    for i in range(1, n + 1):
        p = pm.get(i)
        sw = f"{p['sw_mac']}|{p['sw_port']}" if p and p["sw_mac"] else ""
        d, active = ports.get(sw, (None, 0)) if sw else (None, 0)
        out.append(dict(port=i, label=p["label"] if p else "", note=p["note"] if p else "", sw=sw, found=bool(active),
                        sw_name=f"{names.get(p['sw_mac'], p['sw_mac'])} / Port {p['sw_port']}" if sw else "",
                        net=d["net"] if d else "", up=d["up"] if d else "", link=link_text(d) if d else "",
                        poe=poe_text(d) if d else "", clients=d["client_detail"] if d else []))
    return out


def port_options():
    g, names = defaultdict(list), switch_names()
    for d, a, _, _ in rows("port"):
        if not a:
            continue
        nm = d.get("name") or ""
        lab = f"Port {d['idx']}" + (f" – {nm}" if nm and nm != f"Port {d['idx']}" else "") + (" ●" if d["up"] == "up" else "")
        g[names[d["sw_mac"]]].append((d["idx"], f"{d['sw_mac']}|{d['idx']}", lab))
    return [(k, [(v, l) for _, v, l in sorted(x)]) for k, x in sorted(g.items())]


def panels_data():
    c = db(); ps = c.execute("select * from panel order by id").fetchall(); c.close()
    res, cnt = [], defaultdict(int)
    for p in ps:
        r = patch_rows(p["id"], p["ports"])
        for x in r:
            if x["sw"]:
                cnt[x["sw"]] += 1
        res.append({"id": p["id"], "name": p["name"], "ports": p["ports"], "rows": r})
    for p in res:
        for x in p["rows"]:
            x["dup"] = bool(x["sw"]) and cnt[x["sw"]] > 1
    return res


def sec_patch():
    out = []
    for p in panels_data():
        out.append({"sheet": "Patchpanel", "title": f"Patchpanel: {p['name']}",
                    "cols": ["Port", "Bezeichnung / Dose", "Switch / Port", "Netz", "Link", "Endgerät", "IP", "MAC", "PoE", "Notiz"],
                    "rows": [[r["port"], r["label"], r["sw_name"], r["net"], r["link"],
                              "\n".join(c["name"] for c in r["clients"]), "\n".join(c["ip"] for c in r["clients"]),
                              "\n".join(c["mac"] for c in r["clients"]), r["poe"], r["note"]] for r in p["rows"]]})
    return out


# ---------------------------------------------------------------- IP-Übersicht, bekannte Geräte
IP_STATE = {"conflict": "Konflikt", "online": "online", "offline": "offline", "dhcp": "frei (DHCP)", "free": "frei"}
GRID_MAX = 1024  # Adressen, bis zu denen ein Netz als Raster erscheint (/22)


def ipint(s):
    try:
        return int(ipaddress.IPv4Address(s))
    except ValueError:
        return None


def ipstr(n):
    return str(ipaddress.IPv4Address(n))


def known_macs():
    c = db(); r = {x["mac"] for x in c.execute("select mac from known")}; c.close()
    return r


def unknown_clients():
    known = known_macs()
    return [{**d, "online": bool(a), "first": fs, "last": ls, "random": len(d["mac"]) > 1 and d["mac"][1].lower() in "26ae"}
            for d, a, fs, ls in sorted(rows("client"), key=lambda x: (x[2], x[3]), reverse=True) if d["mac"] not in known]


def ip_entry(n, holders, res, fixed, gateway):
    """Eine belegte Adresse: Gerät laut letzter Abfrage, feste IP in UniFi, eigene Reservierung."""
    on = [h for h in holders if h["online"]]
    main = max(on or holders, key=lambda h: h["seen"], default=None)
    macs, conflicts, notes = {h["mac"] for h in on}, [], []
    if len(macs) > 1:
        conflicts.append("mehrere Geräte: " + ", ".join(f"{h['name']} ({h['mac']})" for h in on))
    for src, r in (("reserviert für", res), ("feste IP in UniFi für", fixed)):
        if r and r["mac"] and macs - {r["mac"]}:
            conflicts.append(f"{src} {r['name']} ({r['mac']}), verwendet von " + ", ".join(f"{h['name']} ({h['mac']})" for h in on if h["mac"] != r["mac"]))
    own = res or fixed or {}
    state = "conflict" if conflicts else "online" if on else "fixed" if own or gateway else "offline"
    status = ("reserviert" if res else "feste IP" if fixed else "Gateway") if state == "fixed" else IP_STATE[state]
    if gateway and status != "Gateway":
        notes.append("Gateway")
    if fixed:
        notes.append("feste IP in UniFi")
    if res and main and res["name"] != main["name"]:
        notes.append(f"reserviert: {res['name']}")
    elif res and status != "reserviert":
        notes.append("reserviert")
    if res and res["note"]:
        notes.append(res["note"])
    return dict(n=n, ip=ipstr(n), state=state, status=status, name=main["name"] if main else own.get("name") or "Gateway",
                mac=main["mac"] if main else own.get("mac", ""), vendor=main["vendor"] if main else "", where=main["where"] if main else "",
                seen=main["seen"] if main else "", conflicts=conflicts, notes=notes)


def ip_nets():
    """Alle IPv4-Netze aus UniFi (ohne VPN) mit ihren belegten Adressen."""
    c = db()
    res = {ipint(r["ip"]): dict(r) for r in c.execute("select * from ipres")}
    fixed = {ipint(ip): v for ip, v in json.loads(getm(c, "fixed") or "{}").items()}
    nets = [(r["key"], json.loads(r["data"])) for r in c.execute("select key,data from snap where kind='network' and active=1")]
    c.close()
    holders = defaultdict(list)
    for kind in ("device", "client"):
        for d, a, _, seen in rows(kind):
            n = ipint(d["ip"])
            if n is not None:
                holders[n].append(dict(name=d["name"], mac=d["mac"], vendor=d.get("vendor") or d.get("model", ""), seen=seen,
                                       where=d.get("uplink") or d.get("type", ""), online=bool(a) and d.get("state", "online") == "online"))
    out = []
    for key, d in nets:
        try:
            iface = ipaddress.IPv4Interface(d["subnet"])
        except ValueError:
            continue
        net, small = iface.network, iface.network.prefixlen >= 31
        if "vpn" in d["purpose"] or net.prefixlen == 32:
            continue
        lo, hi, gw = int(net.network_address), int(net.broadcast_address), int(iface.ip)
        first, last = (lo, hi) if small else (lo + 1, hi - 1)
        a, b = (ipint(x) for x in d["dhcp"].split(" – ")) if d.get("dhcp") else (None, None)
        pool = range(max(a, first), min(b, last) + 1) if a and b else range(0)
        used = {n: ip_entry(n, holders.get(n, []), res.get(n), fixed.get(n), n == gw)
                for n in sorted({*holders, *res, *fixed, gw} - {None}) if first <= n <= last}
        for n, e in used.items():
            if n in pool and n in res and n not in fixed:
                e["notes"].append("liegt im DHCP-Bereich, UniFi kann sie anderweitig vergeben")
        nxt = first
        while nxt <= last and (nxt in used or nxt in pool):
            nxt = pool[-1] + 1 if nxt in pool else nxt + 1
        in_pool = sum(1 for n in used if n in pool)
        out.append(dict(key=key, name=d["name"], vlan=d["vlan"], subnet=str(net), dhcp=d.get("dhcp", ""), lo=lo, hi=hi, first=first, last=last,
                        pool=pool, used=used, online=sum(1 for e in used.values() if e["state"] in ("online", "conflict")),
                        conflicts=[e for e in used.values() if e["conflicts"]], pool_used=in_pool,
                        free=last - first + 1 - len(pool) - (len(used) - in_pool), next=ipstr(nxt) if nxt <= last else ""))
    return sorted(out, key=lambda x: (int(x["vlan"]) if x["vlan"].isdigit() else 9999, x["lo"]))


def ip_grid(net):
    """Zellen des Rasters in Blöcken zu 256 Adressen, None bei zu großen Netzen."""
    if net["hi"] - net["lo"] + 1 > GRID_MAX:
        return None
    blocks = defaultdict(list)
    for n in range(net["lo"], net["hi"] + 1):
        e = net["used"].get(n)
        if not net["first"] <= n <= net["last"]:
            state, text = "none", "Netzadresse" if n == net["lo"] else "Broadcast"
        elif e:
            state = e["state"]
            text = " · ".join(x for x in [e["status"], e["name"], e["mac"], e["where"], *e["conflicts"], *e["notes"]] if x)
        else:
            state = "dhcp" if n in net["pool"] else "free"
            text = IP_STATE[state]
        blocks[n >> 8].append(dict(ip=ipstr(n), last=n & 255, state=state, text=text))
    return [(ipstr(k << 8).rsplit(".", 1)[0], v) for k, v in blocks.items()]


def sec_ips():
    return [{"sheet": "IP-Adressen", "title": f"IP-Adressen: {n['name']} ({n['subnet']})",
             "cols": ["IP", "Status", "Name", "MAC", "Hersteller / Modell", "Anschluss", "Zuletzt gesehen", "Hinweis"],
             "rows": [[e["ip"], e["status"], e["name"], e["mac"], e["vendor"], e["where"], e["seen"],
                       "; ".join(e["conflicts"] + e["notes"])] for e in n["used"].values()]} for n in ip_nets()]


def all_sections(full_log=False):
    return sec_patch() + [sec_networks()] + sec_ips() + [sec_devices()] + sec_switches() + [sec_clients(), sec_log(full_log, 40)]


# ---------------------------------------------------------------- Web
@app.before_request
def auth():
    if not UI_PASS:
        return
    a = request.authorization
    # als Bytes vergleichen, compare_digest lehnt Text mit Umlauten ab
    if not a or not (hmac.compare_digest((a.username or "").encode(), UI_USER.encode())
                     and hmac.compare_digest((a.password or "").encode(), UI_PASS.encode())):
        return Response("Anmeldung erforderlich", 401, {"WWW-Authenticate": 'Basic realm="NetDoc", charset="UTF-8"'})


@app.context_processor
def ctx():
    c = db()
    st = {"state": getm(c, "state", "wait"), "last_ok": getm(c, "last_ok"), "error": getm(c, "error"), "interval": interval()}
    c.close()
    return {"st": st, "ui_open": bool(UI_USER and not UI_PASS)}


@app.route("/")
def index():
    c = db(); lg = c.execute("select * from log order by id desc limit 15").fetchall(); c.close()
    counts = {KIND[k]: sum(1 for x in rows(k) if x[1]) for k in KIND}
    return render_template("index.html", log=lg, counts=counts, KIND=KIND, unknown=len(unknown_clients()),
                           conflicts=sum(len(n["conflicts"]) for n in ip_nets()))


@app.route("/ip")
def ip_page():
    nets = ip_nets()
    cur = next((n for n in nets if n["key"] == request.args.get("net")), nets[0] if nets else None)
    c = db(); res = {r["ip"]: dict(r) for r in c.execute("select * from ipres")}; c.close()
    lost = [r for ip, r in sorted(res.items(), key=lambda x: ipkey(x[0])) if not any(n["first"] <= ipint(ip) <= n["last"] for n in nets)]
    return render_template("ip.html", nets=nets, cur=cur, grid=ip_grid(cur) if cur else None, res=res, lost=lost)


@app.route("/unknown")
def unknown_page():
    return render_template("unknown.html", devs=unknown_clients(), known=len(known_macs()))


@app.route("/patch")
def patch_page():
    return render_template("patch.html", panels=panels_data(), options=port_options())


PAGES = {"networks": ("Netzwerke", lambda: [sec_networks()]), "devices": ("Geräte", lambda: [sec_devices()]),
         "clients": ("Clients", lambda: [sec_clients()]), "switches": ("Switch-Ports", sec_switches),
         "log": ("Änderungslog", lambda: [sec_log(request.args.get("all") == "1")])}


@app.route("/t/<name>")
def tables(name):
    if name not in PAGES:
        abort(404)
    return render_template("tables.html", heading=PAGES[name][0], sections=PAGES[name][1](), printmode=False)


@app.route("/print")
def print_page():
    return render_template("tables.html", heading="Netzwerkdokumentation", sections=all_sections(), printmode=True, today=now())


def xl(v):
    """Wert für eine Excel-Zelle: ohne None und ohne in Excel unzulässige Steuerzeichen."""
    return ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else ("" if v is None else v)


@app.route("/export.xlsx")
def export_xlsx():
    wb = Workbook(); wb.remove(wb.active)
    widths = defaultdict(lambda: defaultdict(int))
    for s in all_sections(full_log=True):
        if s["sheet"] in wb.sheetnames:
            ws = wb[s["sheet"]]; ws.append([])
        else:
            ws = wb.create_sheet(s["sheet"])
        ws.append([xl(s["title"])]); ws.cell(ws.max_row, 1).font = Font(bold=True, size=12)
        ws.append(s["cols"]); r = ws.max_row
        for i, h in enumerate(s["cols"], 1):
            cell = ws.cell(r, i); cell.font = Font(bold=True, color="FFFFFF"); cell.fill = PatternFill("solid", fgColor="305496")
            widths[ws.title][i] = max(widths[ws.title][i], len(h))
        for row in s["rows"]:
            row = [xl(v) for v in row]
            ws.append(row)
            for i, v in enumerate(row, 1):
                cell = ws.cell(ws.max_row, i); cell.alignment = Alignment(wrap_text=True, vertical="top")
                if isinstance(v, str) and cell.data_type != "s":  # z. B. Name mit „=“ am Anfang: Text, keine Formel
                    cell.data_type = "s"; cell.quotePrefix = True
                longest = max((len(x) for x in str(v).split("\n")), default=0)
                widths[ws.title][i] = max(widths[ws.title][i], longest)
    for name, w in widths.items():
        for i, n in w.items():
            wb[name].column_dimensions[get_column_letter(i)].width = min(max(n + 2, 8), 55)
    bio = io.BytesIO(); wb.save(bio); bio.seek(0)
    return send_file(bio, as_attachment=True, download_name=f"netzdoku-{datetime.now():%Y-%m-%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/poll")
def api_poll():
    return jsonify(ok=poll())


# get_json() bewusst ohne force=True: Der verlangte Content-Type application/json verhindert,
# dass fremde Webseiten über den Browser eines Benutzers Anfragen auslösen (CSRF).
@app.post("/api/patch")
def api_patch():
    j = request.get_json()
    mac, idx = (j.get("sw") or "|").split("|")[:2] if j.get("sw") else ("", "")
    c = db()
    c.execute("""insert into patch(panel_id,port,label,sw_mac,sw_port,note) values(?,?,?,?,?,?)
                 on conflict(panel_id,port) do update set label=excluded.label,sw_mac=excluded.sw_mac,
                 sw_port=excluded.sw_port,note=excluded.note""",
              (int(j["panel"]), int(j["port"]), (j.get("label") or "")[:120], mac, int(idx) if idx else None, (j.get("note") or "")[:300]))
    c.commit(); c.close()
    return jsonify(ok=True)


@app.post("/api/panel")
def api_panel():
    j = request.get_json(); a = j.get("action")
    try:
        n = int(j.get("ports", 24))
    except (TypeError, ValueError):
        n = 0
    if a in ("add", "update") and not 1 <= n <= 96:
        return jsonify(ok=False, msg="Die Anzahl der Ports muss zwischen 1 und 96 liegen."), 400
    c = db()
    if a == "add":
        c.execute("insert into panel(name,ports) values(?,?)", ((j.get("name") or "Patchpanel")[:60], n))
    elif a == "update":
        c.execute("update panel set name=?,ports=? where id=?", ((j.get("name") or "Patchpanel")[:60], n, int(j["id"])))
    elif a == "delete":
        c.execute("delete from patch where panel_id=?", (int(j["id"]),)); c.execute("delete from panel where id=?", (int(j["id"]),))
    c.commit(); c.close()
    return jsonify(ok=True)


@app.post("/api/ip")
def api_ip():
    j = request.get_json()
    n = ipint(str(j.get("ip", "")).strip())
    if n is None:
        return jsonify(ok=False, msg="Keine gültige IPv4-Adresse."), 400
    c = db()
    if j.get("action") == "delete":
        c.execute("delete from ipres where ip=?", (ipstr(n),)); c.commit(); c.close()
        return jsonify(ok=True)
    c.close()
    name = str(j.get("name") or "").strip()[:60]
    mac = str(j.get("mac") or "").strip().lower().replace("-", ":")
    if not name:
        return jsonify(ok=False, msg="Bitte eine Bezeichnung angeben."), 400
    if mac and not re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        return jsonify(ok=False, msg="MAC-Adresse bitte als aa:bb:cc:dd:ee:ff angeben."), 400
    if not any(x["first"] <= n <= x["last"] for x in ip_nets()):
        return jsonify(ok=False, msg="Die Adresse liegt in keinem bekannten Netz."), 400
    c = db()
    c.execute("insert or replace into ipres(ip,name,mac,note) values(?,?,?,?)", (ipstr(n), name, mac, str(j.get("note") or "").strip()[:200]))
    c.commit(); c.close()
    return jsonify(ok=True)


@app.post("/api/known")
def api_known():
    j = request.get_json()
    macs = [(str(m),) for m in j.get("macs") or []]
    c = db()
    if truthy(j.get("known")):
        c.executemany("insert or ignore into known(mac,ts) values(?,?)", [(m, now()) for m, in macs])
    else:
        c.executemany("delete from known where mac=?", macs)
    c.commit(); c.close()
    return jsonify(ok=True)


SET_KEYS = ["unifi_host", "unifi_user", "unifi_site", "unifi_verify", "poll_interval", "log_presence"]


PW_MSG = "Bei einer neuen Adresse bitte auch das Passwort eingeben."


def truthy(v):
    return str(v).lower() in ("true", "1", "on", "yes")


def needs_pw(host):
    """Das gespeicherte Passwort darf nur an die Konsole gehen, für die es eingegeben wurde."""
    return bool(host and cfg("unifi_pass") and host != norm_host(cfg("unifi_host")))


@app.route("/settings")
def settings_page():
    return render_template("settings.html", v={k: cfg(k) for k in SET_KEYS}, has_pw=bool(cfg("unifi_pass")),
                           version=VERSION[:7], version_date=VERSION_DATE, can_update=can_update(), repo=GH_REPO)


@app.post("/api/settings/test")
def api_settings_test():
    j = request.get_json()
    if not j.get("unifi_pass") and needs_pw(norm_host(j.get("unifi_host"))):
        return jsonify(ok=False, msg=PW_MSG)
    try:
        u = Unifi(j.get("unifi_host", ""), j.get("unifi_user", ""), j.get("unifi_pass") or cfg("unifi_pass"),
                  j.get("unifi_site") or "default", truthy(j.get("unifi_verify")))
        if not u.host or not u.user:
            raise ValueError("Adresse und Benutzer angeben")
        u.login()
        devs, nets = u.get("stat/device"), u.get("rest/networkconf")
        return jsonify(ok=True, msg=f"Verbindung OK: {len(devs)} Geräte, {len(nets)} Netzwerke gefunden")
    except requests.exceptions.SSLError:
        return jsonify(ok=False, msg="Zertifikat nicht vertrauenswürdig. „Zertifikat prüfen“ ausschalten (UDM nutzt meist ein selbstsigniertes).")
    except requests.exceptions.ConnectionError:
        return jsonify(ok=False, msg="Konsole nicht erreichbar (Adresse/Netzwerk/Firewall prüfen).")
    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else 0
        hint = {401: "Anmeldung abgelehnt (Benutzer/Passwort prüfen)", 403: "Zugriff verweigert (Berechtigung des Benutzers prüfen)",
                404: "Network-Anwendung oder Site nicht gefunden (Site-Name prüfen)"}.get(code, f"HTTP-Fehler {code}")
        return jsonify(ok=False, msg=hint)
    except Exception as e:
        return jsonify(ok=False, msg=str(e)[:200])


@app.post("/api/settings")
def api_settings():
    j = request.get_json()
    vals = {k: str(j.get(k, "")).strip() for k in SET_KEYS}
    vals["unifi_host"] = norm_host(vals["unifi_host"])
    if not j.get("unifi_pass") and needs_pw(vals["unifi_host"]):
        return jsonify(ok=False, msg=PW_MSG), 400
    vals["unifi_site"] = vals["unifi_site"] or "default"
    vals["unifi_verify"] = "true" if truthy(j.get("unifi_verify")) else "false"
    vals["log_presence"] = "true" if truthy(j.get("log_presence")) else "false"
    try:
        vals["poll_interval"] = str(max(30, int(vals["poll_interval"] or 300)))
    except ValueError:
        vals["poll_interval"] = "300"
    if j.get("unifi_pass"):
        vals["unifi_pass"] = j["unifi_pass"]
    global U, GEN
    with WLOCK:
        old_host = cfg("unifi_host")
        c = db()
        for k, v in vals.items():
            c.execute("insert or replace into settings values(?,?)", (k, v))
        if truthy(j.get("reset")):  # andere Konsole: Abgleichdaten verwerfen, Log und Patchzuweisungen bleiben
            c.execute("delete from snap"); c.execute("delete from meta where k in ('init','state','error','fixed')")
            addlog(c, now(), "system", "", "NetDoc", f"UniFi-Konsole gewechselt: {old_host or '–'} → {vals['unifi_host']}")
        else:
            addlog(c, now(), "system", "", "NetDoc", f"UniFi-Einstellungen geändert ({vals['unifi_host']})")
        c.commit(); c.close()
        U = Unifi(); GEN += 1
    threading.Thread(target=poll, daemon=True).start()
    return jsonify(ok=True)


# ---------------------------------------------------------------- Update (ausgeführt von update.sh über systemd)
def can_update():
    return bool(shutil.which("systemctl")) and os.path.exists("/etc/systemd/system/" + UPD_UNIT)


def update_state():
    try:
        with open(UPD_STATUS, encoding="utf-8") as fh:
            state, msg = fh.read().strip().split("|", 1)
    except (OSError, ValueError):
        state, msg = "", ""
    r = subprocess.run(["systemctl", "is-active", UPD_UNIT], capture_output=True, text=True, timeout=10)
    if r.stdout.strip() in ("active", "activating"):
        return "running", msg or "Update wird gestartet …"
    if state == "running":
        return "failed", "Update wurde unterbrochen, siehe: journalctl -u netdoc-update"
    return state, msg


def gh_api(path):
    h = {"Accept": "application/vnd.github+json"}
    if GH_TOKEN:
        h["Authorization"] = f"Bearer {GH_TOKEN}"
    r = requests.get(f"https://api.github.com/repos/{GH_REPO}/{path}", headers=h, timeout=15)
    r.raise_for_status()
    return r.json()


def commit_info(c):
    return {"sha": c["sha"][:7], "date": c["commit"]["committer"]["date"][:10], "msg": c["commit"]["message"].split("\n")[0]}


@app.get("/api/update")
def api_update_state():
    state, msg = update_state() if can_update() else ("", "")
    return jsonify(state=state, msg=msg)


@app.post("/api/update/check")
def api_update_check():
    request.get_json()
    try:
        latest = gh_api(f"commits/{GH_BRANCH}")
    except requests.exceptions.HTTPError as e:
        code = e.response.status_code
        hint = {403: "GitHub lehnt die Abfrage ab (Abfragelimit oder fehlende Rechte), bitte später erneut versuchen.",
                404: f"Repo {GH_REPO} oder Branch {GH_BRANCH} nicht gefunden."}.get(code, f"GitHub antwortet mit Fehler {code}.")
        return jsonify(ok=False, msg=hint)
    except requests.exceptions.RequestException:
        return jsonify(ok=False, msg="GitHub nicht erreichbar (Internetzugang prüfen).")
    changes, newer = [], latest["sha"] != VERSION
    if newer and VERSION:
        try:
            changes = [commit_info(c) for c in reversed(gh_api(f"compare/{VERSION}...{latest['sha']}")["commits"])][:20]
        except (requests.exceptions.RequestException, KeyError):
            pass  # installierter Stand auf GitHub unbekannt: nur die neueste Version zeigen
    return jsonify(ok=True, newer=newer, latest=commit_info(latest), changes=changes or [commit_info(latest)])


@app.post("/api/update/start")
def api_update_start():
    request.get_json()
    if not can_update():
        return jsonify(ok=False, msg="Diese Installation kann sich nicht selbst aktualisieren."), 400
    if update_state()[0] != "running":
        with open(UPD_STATUS, "w"):  # Ergebnis des letzten Updates verwerfen
            pass
        r = subprocess.run(["systemctl", "start", UPD_UNIT], capture_output=True, text=True, timeout=30)
        if r.returncode:
            return jsonify(ok=False, msg=f"Update konnte nicht gestartet werden: {r.stderr.strip()[:200]}"), 500
    return jsonify(ok=True)


@app.get("/api/raw")
def api_raw():
    p = request.args.get("path", "")
    if p not in ("stat/device", "stat/sta", "rest/networkconf", "rest/portconf", "rest/user"):
        abort(400)
    try:
        with LOCK:
            return jsonify(U.get(p))
    except Exception as e:
        return jsonify(error=f"UniFi-Abfrage fehlgeschlagen: {str(e)[:300]}"), 502


init_db()
if not E("NETDOC_NO_THREAD"):
    threading.Thread(target=loop, daemon=True).start()

if __name__ == "__main__":
    app.run("0.0.0.0", 8080)
