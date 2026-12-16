"""NetDoc: Netzwerkdokumentation mit UniFi-Abfrage, Änderungslog und Patchpanel-Zuweisung."""
import os, io, json, time, sqlite3, threading, ipaddress, hmac
from datetime import datetime
from collections import defaultdict

import requests, urllib3
from flask import Flask, render_template, request, jsonify, Response, send_file, abort
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill
from openpyxl.utils import get_column_letter

E = os.environ.get
DB = E("DB_PATH", "/data/netdoc.db")
UI_USER, UI_PASS = E("UI_USER", ""), E("UI_PASS", "")
urllib3.disable_warnings()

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

app = Flask(__name__)
LOCK = threading.Lock()

KIND = {"network": "Netzwerk", "device": "Gerät", "port": "Port", "client": "Client"}
TRACK = {
    "network": {"name": "Name", "vlan": "VLAN", "subnet": "Subnetz", "enabled": "Aktiv"},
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
        self.host = (cfg("unifi_host") if host is None else host).strip().rstrip("/")
        if self.host and not self.host.startswith("http"):
            self.host = "https://" + self.host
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
            return r.json().get("data", [])


U = Unifi()


def reset_unifi():
    global U
    U = Unifi()


def collect():
    nets = U.get("rest/networkconf")
    devs = U.get("stat/device")
    sta = U.get("stat/sta")
    try:
        pcs = U.get("rest/portconf")
    except Exception:
        pcs = []
    netname = {n["_id"]: n.get("name", "?") for n in nets}
    pcname = {p["_id"]: p.get("name", "") for p in pcs}
    devname = {d["mac"]: (d.get("name") or d.get("model") or d["mac"]) for d in devs}
    out = {"network": {}, "device": {}, "port": {}, "client": {}}

    for n in nets:
        if n.get("purpose") == "wan":
            continue
        out["network"][n["_id"]] = dict(
            name=n.get("name", "?"), vlan=str(n.get("vlan")) if n.get("vlan_enabled") and n.get("vlan") else "1",
            subnet=n.get("ip_subnet", ""), purpose=n.get("purpose", ""),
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
                profile=pcname.get(p.get("portconf_id"), ""), net=netname.get(p.get("native_networkconf_id"), ""),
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
                                  network=c.get("network", ""), sw_mac=swmac, sw_port=swport)
        pk = f"{swmac}/{swport}"
        if c.get("is_wired") and pk in out["port"]:
            out["port"][pk]["client_detail"].append({"name": name, "ip": ip, "mac": mac})
    for p in out["port"].values():
        p["client_detail"].sort(key=lambda x: x["name"].lower())
        p["clients"] = [x["name"] for x in p["client_detail"]]
    return out


# ---------------------------------------------------------------- Diff / Log
def fmt(v):
    if isinstance(v, list):
        return ", ".join(map(str, v)) or "–"
    return "–" if v in ("", None) else str(v)


def label(kind, d):
    if kind == "network":
        return f"{d['name']} (VLAN {d['vlan']})"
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
        return f"{d['name']} · VLAN {d['vlan']} · {d['subnet'] or '–'}"
    return label(kind, d)


def apply(c, snapshot):
    ts = now()
    init = getm(c, "init") == ""
    new_devs = set()
    for kind in ("network", "device", "port", "client"):
        items = snapshot[kind]
        old = {r["key"]: r for r in c.execute("select * from snap where kind=?", (kind,))}
        for key, new in items.items():
            o = old.get(key)
            if o is None:
                c.execute("insert into snap values(?,?,?,?,?,?)", (kind, key, json.dumps(new), 1, ts, ts))
                if kind == "device":
                    new_devs.add(key)
                if not init and not (kind == "port" and new["sw_mac"] in new_devs):
                    addlog(c, ts, kind, key, label(kind, new), f"neu: {describe(kind, new)}")
                continue
            od = json.loads(o["data"])
            diffs = [f"{lab}: {fmt(od.get(k))} → {fmt(new.get(k))}"
                     for k, lab in TRACK[kind].items() if od.get(k) != new.get(k)]
            if diffs:
                addlog(c, ts, kind, key, label(kind, new), "; ".join(diffs))
            if not o["active"] and (kind != "client" or cbool("log_presence")):
                addlog(c, ts, kind, key, label(kind, new), "wieder vorhanden" if kind != "client" else "wieder online")
            c.execute("update snap set data=?,active=1,last_seen=? where kind=? and key=?",
                      (json.dumps(new), ts, kind, key))
        for key, o in old.items():
            if key not in items and o["active"]:
                c.execute("update snap set active=0 where kind=? and key=?", (kind, key))
                od = json.loads(o["data"])
                if kind == "client":
                    if cbool("log_presence"):
                        addlog(c, ts, kind, key, label(kind, od), "offline")
                else:
                    addlog(c, ts, kind, key, label(kind, od), "nicht mehr vorhanden")
    if init:
        addlog(c, ts, "system", "", "NetDoc", "Erstimport: " + ", ".join(f"{len(snapshot[k])} {KIND[k]}" for k in KIND))
        setm(c, "init", ts)


def poll():
    if not (cfg("unifi_host") and cfg("unifi_user")):
        c = db(); setm(c, "state", "error"); setm(c, "error", "Keine UniFi-Konsole eingerichtet (Einstellungen)"); c.commit(); c.close()
        return False
    with LOCK:
        c = db()
        try:
            snapshot = collect()
            prev = getm(c, "state")
            apply(c, snapshot)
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
        for _ in range(interval() // 5):  # in kleinen Schritten warten, damit ein geändertes Intervall rasch greift
            time.sleep(5)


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
    d = sorted([x[0] for x in rows("network") if x[1]], key=lambda n: int(n["vlan"]) if n["vlan"].isdigit() else 0)
    return {"sheet": "Netzwerke", "title": "Netzwerke / VLANs", "cols": ["Name", "VLAN", "Subnetz", "Zweck", "Aktiv"],
            "rows": [[n["name"], n["vlan"], n["subnet"], n["purpose"], n["enabled"]] for n in d]}


def sec_devices():
    d = sorted([x[0] for x in rows("device") if x[1]], key=lambda n: (n["type"], n["name"].lower()))
    return {"sheet": "Geräte", "title": "UniFi-Geräte", "cols": ["Name", "Modell", "Typ", "IP", "MAC", "Firmware", "Status"],
            "rows": [[n["name"], n["model"], n["type"], n["ip"], n["mac"], n["version"], n["state"]] for n in d]}


def sec_clients():
    d = sorted(rows("client"), key=lambda x: ipkey(x[0]["ip"]))
    return {"sheet": "Clients", "title": "Clients (zuletzt bekannt)",
            "cols": ["Name", "IP", "MAC", "Verbindung", "Anschluss", "Netz", "Zuletzt gesehen", "Status"],
            "rows": [[c["name"], c["ip"], c["mac"], c["conn"], c["uplink"], c["network"], ls, "online" if a else "offline"]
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


def patch_rows(pid, n):
    c = db()
    pm = {r["port"]: r for r in c.execute("select * from patch where panel_id=?", (pid,))}
    c.close()
    ports = {f"{d['sw_mac']}|{d['idx']}": d for d, a, _, _ in rows("port")}
    out = []
    for i in range(1, n + 1):
        p = pm.get(i)
        sw = f"{p['sw_mac']}|{p['sw_port']}" if p and p["sw_mac"] else ""
        d = ports.get(sw) if sw else None
        out.append(dict(port=i, label=p["label"] if p else "", note=p["note"] if p else "", sw=sw, found=bool(d),
                        sw_name=f"{d['sw_name']} / Port {d['idx']}" if d else "",
                        net=d["net"] if d else "", up=d["up"] if d else "", link=link_text(d) if d else "",
                        poe=poe_text(d) if d else "", clients=d["client_detail"] if d else []))
    return out


def port_options():
    g = defaultdict(list)
    for d, a, _, _ in rows("port"):
        if not a:
            continue
        nm = d.get("name") or ""
        lab = f"Port {d['idx']}" + (f" – {nm}" if nm and nm != f"Port {d['idx']}" else "") + (" ●" if d["up"] == "up" else "")
        g[d["sw_name"]].append((d["idx"], f"{d['sw_mac']}|{d['idx']}", lab))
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


def all_sections(full_log=False):
    return sec_patch() + [sec_networks(), sec_devices()] + sec_switches() + [sec_clients(), sec_log(full_log, 40)]


# ---------------------------------------------------------------- Web
@app.before_request
def auth():
    if not UI_PASS:
        return
    a = request.authorization
    if not a or not (hmac.compare_digest(a.username or "", UI_USER) and hmac.compare_digest(a.password or "", UI_PASS)):
        return Response("Anmeldung erforderlich", 401, {"WWW-Authenticate": 'Basic realm="NetDoc"'})


@app.context_processor
def ctx():
    c = db()
    st = {"state": getm(c, "state", "wait"), "last_ok": getm(c, "last_ok"), "error": getm(c, "error"), "interval": interval()}
    c.close()
    return {"st": st}


@app.route("/")
def index():
    c = db(); lg = c.execute("select * from log order by id desc limit 15").fetchall(); c.close()
    counts = {KIND[k]: sum(1 for x in rows(k) if x[1]) for k in KIND}
    return render_template("index.html", log=lg, counts=counts, KIND=KIND)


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


@app.route("/export.xlsx")
def export_xlsx():
    wb = Workbook(); wb.remove(wb.active)
    widths = defaultdict(lambda: defaultdict(int))
    for s in all_sections(full_log=True):
        ws = wb[s["sheet"]] if s["sheet"] in wb.sheetnames else wb.create_sheet(s["sheet"])
        if ws.cell(1, 1).value is not None:
            ws.append([])
        ws.append([s["title"]]); ws.cell(ws.max_row, 1).font = Font(bold=True, size=12)
        ws.append(s["cols"]); r = ws.max_row
        for i, h in enumerate(s["cols"], 1):
            cell = ws.cell(r, i); cell.font = Font(bold=True, color="FFFFFF"); cell.fill = PatternFill("solid", fgColor="305496")
            widths[ws.title][i] = max(widths[ws.title][i], len(h))
        for row in s["rows"]:
            ws.append(["" if v is None else v for v in row])
            for i, v in enumerate(row, 1):
                ws.cell(ws.max_row, i).alignment = Alignment(wrap_text=True, vertical="top")
                longest = max((len(x) for x in str(v if v is not None else "").split("\n")), default=0)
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


@app.post("/api/patch")
def api_patch():
    j = request.get_json(force=True)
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
    j = request.get_json(force=True); a = j.get("action"); c = db()
    n = max(1, min(96, int(j.get("ports", 24) or 24)))
    if a == "add":
        c.execute("insert into panel(name,ports) values(?,?)", ((j.get("name") or "Patchpanel")[:60], n))
    elif a == "update":
        c.execute("update panel set name=?,ports=? where id=?", ((j.get("name") or "Patchpanel")[:60], n, int(j["id"])))
    elif a == "delete":
        c.execute("delete from patch where panel_id=?", (int(j["id"]),)); c.execute("delete from panel where id=?", (int(j["id"]),))
    c.commit(); c.close()
    return jsonify(ok=True)


SET_KEYS = ["unifi_host", "unifi_user", "unifi_site", "unifi_verify", "poll_interval", "log_presence"]


def truthy(v):
    return str(v).lower() in ("true", "1", "on", "yes")


@app.route("/settings")
def settings_page():
    return render_template("settings.html", v={k: cfg(k) for k in SET_KEYS}, has_pw=bool(cfg("unifi_pass")))


@app.post("/api/settings/test")
def api_settings_test():
    j = request.get_json(force=True)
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
    j = request.get_json(force=True)
    vals = {k: str(j.get(k, "")).strip() for k in SET_KEYS}
    if vals["unifi_host"] and not vals["unifi_host"].startswith("http"):
        vals["unifi_host"] = "https://" + vals["unifi_host"]
    vals["unifi_host"] = vals["unifi_host"].rstrip("/")
    vals["unifi_site"] = vals["unifi_site"] or "default"
    vals["unifi_verify"] = "true" if truthy(j.get("unifi_verify")) else "false"
    vals["log_presence"] = "true" if truthy(j.get("log_presence")) else "false"
    try:
        vals["poll_interval"] = str(max(30, int(vals["poll_interval"] or 300)))
    except ValueError:
        vals["poll_interval"] = "300"
    if j.get("unifi_pass"):
        vals["unifi_pass"] = j["unifi_pass"]
    old_host = cfg("unifi_host")
    c = db()
    for k, v in vals.items():
        c.execute("insert or replace into settings values(?,?)", (k, v))
    if truthy(j.get("reset")):  # andere Konsole: Abgleichdaten verwerfen, Log und Patchzuweisungen bleiben
        c.execute("delete from snap"); c.execute("delete from meta where k in ('init','state','error')")
        addlog(c, now(), "system", "", "NetDoc", f"UniFi-Konsole gewechselt: {old_host or '–'} → {vals['unifi_host']}")
    else:
        addlog(c, now(), "system", "", "NetDoc", f"UniFi-Einstellungen geändert ({vals['unifi_host']})")
    c.commit(); c.close()
    reset_unifi()
    threading.Thread(target=poll, daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/raw")
def api_raw():
    p = request.args.get("path", "")
    if p not in ("stat/device", "stat/sta", "rest/networkconf", "rest/portconf"):
        abort(400)
    with LOCK:
        return jsonify(U.get(p))


init_db()
if not E("NETDOC_NO_THREAD"):
    threading.Thread(target=loop, daemon=True).start()

if __name__ == "__main__":
    app.run("0.0.0.0", 8080)
