"""VPS Monitor — surveillance des sites (uptime) + ressources serveur et conteneurs Docker.

- Sites   : sondes HTTP(S) définies dans monitors.yml (rechargé à chaud), certificat TLS.
- Serveur : CPU, RAM, swap, disque, charge, réseau lus dans /proc de l'hôte.
- Docker  : CPU/RAM par conteneur lus dans les cgroups v2, état/santé via le socket Docker.
- Alertes : Telegram (site down/up, conteneur arrêté/unhealthy, saturation, certificat).
"""
import asyncio
import html
import json
import logging
import os
import socket
import sqlite3
import ssl
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("monitor")
logging.getLogger("httpx").setLevel(logging.WARNING)


def env_int(name, default):
    return int(os.getenv(name, default))


def env_float(name, default):
    return float(os.getenv(name, default))


PROC = os.getenv("HOST_PROC", "/host/proc")
CGROUP = os.getenv("HOST_CGROUP", "/host/cgroup")
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "monitor.db"
MONITORS_FILE = Path(os.getenv("MONITORS_FILE", "/config/monitors.yml"))
DOCKER_SOCK = os.getenv("DOCKER_SOCK", "/var/run/docker.sock")
# Valeurs initiales Telegram ; la configuration faite dans l'interface (table settings) est prioritaire.
TG_ENV_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_ENV_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
ALERT_CATEGORIES = {
    "sites": "Sites hors ligne / rétablis",
    "containers": "Conteneurs arrêtés / unhealthy",
    "resources": "Saturation CPU / RAM / disque",
    "certs": "Certificats TLS bientôt expirés",
}
# Conteneurs qu'on ne peut pas arrêter depuis l'interface (sinon on perd l'accès au tableau de bord).
PROTECTED_STOP = {s.strip() for s in os.getenv("PROTECTED_CONTAINERS", "monitoring,traefik").split(",") if s.strip()}
SELF_CONTAINER = os.getenv("SELF_CONTAINER", "monitoring")
SERVER_NAME = os.getenv("SERVER_NAME", "VPS")
SAMPLE_EVERY = env_int("SAMPLE_INTERVAL", 10)
PERSIST_EVERY = env_int("PERSIST_INTERVAL", 60)
METRICS_RETENTION_DAYS = env_int("METRICS_RETENTION_DAYS", 7)
CHECKS_RETENTION_DAYS = env_int("CHECKS_RETENTION_DAYS", 30)
THRESHOLDS = {
    "cpu": env_float("ALERT_CPU", 90),
    "mem": env_float("ALERT_MEM", 90),
    "disk": env_float("ALERT_DISK", 90),
    "swap": env_float("ALERT_SWAP", 0),  # 0 = désactivé
}
ALERT_SUSTAIN = env_int("ALERT_SUSTAIN_SECONDS", 300)
CERT_WARN_DAYS = env_int("CERT_WARN_DAYS", 14)
USER_AGENT = "VPS-Monitor/1.0"

# --------------------------------------------------------------------------- DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS checks(monitor TEXT, ts INTEGER, up INTEGER, code INTEGER, ms REAL, err TEXT);
CREATE INDEX IF NOT EXISTS checks_m_ts ON checks(monitor, ts);
CREATE INDEX IF NOT EXISTS checks_ts ON checks(ts);
CREATE TABLE IF NOT EXISTS sys_metrics(ts INTEGER PRIMARY KEY, cpu REAL, mem REAL, swap REAL, disk REAL,
                                       load1 REAL, rx REAL, tx REAL, iowait REAL);
CREATE TABLE IF NOT EXISTS ctr_metrics(ts INTEGER, name TEXT, cpu REAL, mem INTEGER);
CREATE INDEX IF NOT EXISTS ctr_name_ts ON ctr_metrics(name, ts);
CREATE INDEX IF NOT EXISTS ctr_ts ON ctr_metrics(ts);
CREATE TABLE IF NOT EXISTS events(ts INTEGER, level TEXT, target TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS monitors(name TEXT PRIMARY KEY, position INTEGER, config TEXT);
"""


def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


DB: sqlite3.Connection | None = None


def db_exec(sql, args=()):
    DB.execute(sql, args)
    DB.commit()


async def db_read(sql, args=()):
    """Requête de lecture dans un thread (connexion dédiée) pour ne pas bloquer la boucle."""
    def run():
        conn = sqlite3.connect(DB_PATH, timeout=30)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    return await asyncio.to_thread(run)


# ----------------------------------------------------------------------- state


class MonitorRuntime:
    def __init__(self):
        self.status = "pending"   # up | down | pending
        self.fails = 0
        self.since = None
        self.last = None
        self.recent = deque(maxlen=60)
        self.next_due = 0.0
        self.running = False
        self.cert_days = None
        self.cert_error = None
        self.cert_checked = 0.0
        self.cert_alerted = 0.0


STATE = {
    "system": {},
    "containers": [],
    "docker_error": None,
    "started": time.time(),
}
MONITORS: list[dict] = []
MONITORS_ERROR = None
RT: dict[str, MonitorRuntime] = {}
STATS_CACHE = {"ts": 0, "data": {}}
BG_TASKS: set = set()


def spawn(coro):
    t = asyncio.create_task(coro)
    BG_TASKS.add(t)
    t.add_done_callback(BG_TASKS.discard)
    return t


# ---------------------------------------------------------------------- alerts

LEVEL_ICON = {"critical": "🔴", "warning": "🟠", "ok": "🟢", "info": "ℹ️"}


TG = {"token": "", "chat_id": "", "enabled": False, "bot": "", "categories": dict.fromkeys(ALERT_CATEGORIES, True)}


def setting_get(key, default=None):
    row = DB.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def setting_set(key, value):
    db_exec("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)))


def load_telegram_settings():
    saved = setting_get("telegram")
    if saved:
        TG.update(saved)
        TG["categories"] = {**dict.fromkeys(ALERT_CATEGORIES, True), **(saved.get("categories") or {})}
    elif TG_ENV_TOKEN and TG_ENV_CHAT:
        TG.update(token=TG_ENV_TOKEN, chat_id=TG_ENV_CHAT, enabled=True)


def telegram_active():
    return bool(TG["enabled"] and TG["token"] and TG["chat_id"])


async def telegram_call(token, method, payload=None):
    """Appel à l'API Bot Telegram ; lève ValueError avec un message lisible en cas d'échec."""
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"https://api.telegram.org/bot{token}/{method}", json=payload or {})
    except httpx.HTTPError as e:
        raise ValueError(f"Telegram injoignable : {e}") from e
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not data.get("ok"):
        desc = data.get("description") or f"HTTP {r.status_code}"
        if r.status_code == 401 or r.status_code == 404:
            desc = "Token invalide (vérifiez le token donné par @BotFather)"
        raise ValueError(desc)
    return data["result"]


async def telegram_send(text, token=None, chat_id=None):
    await telegram_call(token or TG["token"], "sendMessage",
                        {"chat_id": chat_id or TG["chat_id"], "text": text, "parse_mode": "HTML",
                         "disable_web_page_preview": True})


async def notify(level, target, message, cat=None):
    """Enregistre un événement et l'envoie sur Telegram si configuré pour cette catégorie."""
    log.info("[%s] %s — %s", level, target, message)
    db_exec("INSERT INTO events VALUES(?,?,?,?)", (int(time.time()), level, target, message))
    if not telegram_active() or (cat and not TG["categories"].get(cat, True)):
        return
    text = (f"{LEVEL_ICON.get(level, '')} <b>{html.escape(SERVER_NAME)}</b> · "
            f"<b>{html.escape(target)}</b>\n{html.escape(message)}")
    try:
        await telegram_send(text)
    except ValueError as e:
        log.warning("Telegram: %s", e)


def fmt_duration(seconds):
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d} j {h} h"
    if h:
        return f"{h} h {m} min"
    if m:
        return f"{m} min {s} s"
    return f"{s} s"


# ------------------------------------------------------------- host metrics


def read_cpu_times():
    with open(f"{PROC}/stat") as f:
        v = list(map(int, f.readline().split()[1:9]))
    # user nice system idle iowait irq softirq steal
    return sum(v), v[3] + v[4], v[4]


def read_cpu_count():
    with open(f"{PROC}/stat") as f:
        return sum(1 for line in f if line.startswith("cpu") and line[3].isdigit()) or 1


def read_meminfo():
    m = {}
    with open(f"{PROC}/meminfo") as f:
        for line in f:
            k, rest = line.split(":", 1)
            m[k] = int(rest.split()[0]) * 1024
    return m


def read_loadavg():
    with open(f"{PROC}/loadavg") as f:
        return [float(x) for x in f.read().split()[:3]]


def read_uptime():
    with open(f"{PROC}/uptime") as f:
        return float(f.read().split()[0])


def read_net():
    """Octets reçus/envoyés sur les interfaces physiques de l'hôte (namespace réseau du PID 1)."""
    rx = tx = 0
    try:
        with open(f"{PROC}/1/net/dev") as f:
            for line in list(f)[2:]:
                name, data = line.split(":", 1)
                name = name.strip()
                if name == "lo" or name.startswith(("veth", "br-", "docker")):
                    continue
                d = data.split()
                rx += int(d[0])
                tx += int(d[8])
    except OSError:
        return None
    return rx, tx


def read_disk():
    # /data est sur la partition racine de l'hôte : statvfs donne l'usage de "/".
    s = os.statvfs(DATA_DIR)
    used = (s.f_blocks - s.f_bfree) * s.f_frsize
    avail = s.f_bavail * s.f_frsize
    total = s.f_blocks * s.f_frsize
    return total, used, avail, used / (used + avail) * 100 if used + avail else 0


def read_hostname():
    try:
        with open(f"{PROC}/sys/kernel/hostname") as f:
            return f.read().strip()
    except OSError:
        return socket.gethostname()


# --------------------------------------------------------- container metrics


def cgroup_dir(cid):
    for p in (f"{CGROUP}/system.slice/docker-{cid}.scope", f"{CGROUP}/docker/{cid}"):
        if os.path.isdir(p):
            return p
    return None


def read_ctr_cgroup(cid):
    d = cgroup_dir(cid)
    if not d:
        return None
    try:
        usage = 0
        with open(f"{d}/cpu.stat") as f:
            for line in f:
                if line.startswith("usage_usec"):
                    usage = int(line.split()[1])
                    break
        with open(f"{d}/memory.current") as f:
            mem = int(f.read())
        inactive = 0
        with open(f"{d}/memory.stat") as f:
            for line in f:
                if line.startswith("inactive_file "):
                    inactive = int(line.split()[1])
                    break
        with open(f"{d}/memory.max") as f:
            raw = f.read().strip()
        limit = None if raw == "max" else int(raw)
        return usage, max(mem - inactive, 0), limit
    except (OSError, ValueError):
        return None


async def docker_list():
    transport = httpx.AsyncHTTPTransport(uds=DOCKER_SOCK)
    async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=10) as c:
        r = await c.get("/containers/json", params={"all": "1"})
        r.raise_for_status()
        return r.json()


def parse_health(status):
    s = status.lower()
    if "(unhealthy)" in s:
        return "unhealthy"
    if "(healthy)" in s:
        return "healthy"
    if "health: starting" in s:
        return "starting"
    return None


# ------------------------------------------------------------ metrics loop

RES_STATE = {k: {"since": None, "alerted": False} for k in THRESHOLDS}
RES_LABEL = {"cpu": "CPU", "mem": "Mémoire", "disk": "Disque", "swap": "Swap"}
CTR_PREV: dict[str, tuple] = {}   # name -> (state, health)
MANUAL_ACTIONS: dict[str, float] = {}  # name -> horodatage de la dernière action depuis l'interface


async def check_resource_alerts(sysm):
    now = time.time()
    for key, thr in THRESHOLDS.items():
        if not thr:
            continue
        val = sysm.get(f"{key}_pct")
        if val is None:
            continue
        st = RES_STATE[key]
        if val >= thr:
            st["since"] = st["since"] or now
            if not st["alerted"] and now - st["since"] >= ALERT_SUSTAIN:
                st["alerted"] = True
                await notify("critical", f"Serveur · {RES_LABEL[key]}",
                             f"{RES_LABEL[key]} à {val:.0f} % (seuil {thr:.0f} %) depuis "
                             f"{fmt_duration(now - st['since'])}", cat="resources")
        elif val < thr - 5:
            if st["alerted"]:
                await notify("ok", f"Serveur · {RES_LABEL[key]}",
                             f"{RES_LABEL[key]} revenu à {val:.0f} %", cat="resources")
            st["since"] = None
            st["alerted"] = False


async def check_container_alerts(containers):
    first = not CTR_PREV
    seen = set()
    for c in containers:
        name = c["name"]
        seen.add(name)
        cur = (c["state"], c["health"])
        prev = CTR_PREV.get(name)
        CTR_PREV[name] = cur
        if first or prev is None:
            continue
        # Action manuelle depuis l'interface : déjà journalisée, pas d'alerte.
        manual = time.time() - MANUAL_ACTIONS.get(name, 0) < 180
        if prev[0] == "running" and cur[0] != "running" and not manual:
            await notify("critical", f"Conteneur {name}", f"Arrêté ({c['status']})", cat="containers")
        elif prev[0] != "running" and cur[0] == "running" and not manual:
            await notify("ok", f"Conteneur {name}", "Redémarré", cat="containers")
        if cur[1] == "unhealthy" and prev[1] != "unhealthy":
            await notify("critical", f"Conteneur {name}", "Healthcheck en échec (unhealthy)", cat="containers")
        elif prev[1] == "unhealthy" and cur[1] == "healthy":
            await notify("ok", f"Conteneur {name}", "Healthcheck de nouveau OK", cat="containers")
    for name in list(CTR_PREV):
        if name not in seen:
            del CTR_PREV[name]
            db_exec("INSERT INTO events VALUES(?,?,?,?)",
                    (int(time.time()), "info", f"Conteneur {name}", "Supprimé"))


async def metrics_loop():
    ncpu = read_cpu_count()
    hostname = read_hostname()
    prev_cpu = read_cpu_times()
    prev_net = read_net()
    prev_t = time.monotonic()
    prev_ctr: dict[str, int] = {}
    acc_sys: list[dict] = []
    acc_ctr: dict[str, list] = {}
    last_persist = time.time()
    last_purge = 0.0

    while True:
        await asyncio.sleep(SAMPLE_EVERY)
        try:
            now_m = time.monotonic()
            dtw = max(now_m - prev_t, 0.001)
            prev_t = now_m

            total, idle, iow = read_cpu_times()
            dtot = total - prev_cpu[0]
            cpu = 100 * (1 - (idle - prev_cpu[1]) / dtot) if dtot > 0 else 0.0
            iowait = 100 * (iow - prev_cpu[2]) / dtot if dtot > 0 else 0.0
            prev_cpu = (total, idle, iow)

            mi = read_meminfo()
            mem_total = mi["MemTotal"]
            mem_used = mem_total - mi.get("MemAvailable", mi["MemFree"])
            sw_total = mi.get("SwapTotal", 0)
            sw_used = sw_total - mi.get("SwapFree", 0)

            net = read_net()
            rx = tx = None
            if net and prev_net:
                rx = max(net[0] - prev_net[0], 0) / dtw
                tx = max(net[1] - prev_net[1], 0) / dtw
            prev_net = net

            d_total, d_used, d_avail, d_pct = read_disk()
            load = read_loadavg()

            sysm = {
                "ts": int(time.time()), "hostname": hostname, "ncpu": ncpu,
                "cpu_pct": cpu, "iowait_pct": iowait, "load": load,
                "mem_total": mem_total, "mem_used": mem_used, "mem_pct": mem_used / mem_total * 100,
                "mem_cache": mi.get("Cached", 0) + mi.get("Buffers", 0),
                "swap_total": sw_total, "swap_used": sw_used,
                "swap_pct": sw_used / sw_total * 100 if sw_total else 0.0,
                "disk_total": d_total, "disk_used": d_used, "disk_avail": d_avail, "disk_pct": d_pct,
                "net_rx": rx, "net_tx": tx, "uptime": read_uptime(),
            }
            STATE["system"] = sysm

            # ---- conteneurs
            try:
                raw = await docker_list()
                STATE["docker_error"] = None
            except Exception as e:  # noqa: BLE001
                raw = []
                STATE["docker_error"] = str(e)
                log.warning("Docker API: %s", e)

            out, new_prev = [], {}
            for c in raw:
                cid = c["Id"]
                labels = c.get("Labels") or {}
                cpu_pct = mem = limit = None
                if c["State"] == "running":
                    r = read_ctr_cgroup(cid)
                    if r:
                        usage, mem, limit = r
                        if cid in prev_ctr:
                            cpu_pct = max(usage - prev_ctr[cid], 0) / (dtw * 1e6 * ncpu) * 100
                        new_prev[cid] = usage
                out.append({
                    "id": cid[:12],
                    "name": (c.get("Names") or ["/" + cid[:12]])[0].lstrip("/"),
                    "project": labels.get("com.docker.compose.project", ""),
                    "image": c.get("Image", ""),
                    "state": c["State"],
                    "status": c.get("Status", ""),
                    "health": parse_health(c.get("Status", "")),
                    "cpu_pct": cpu_pct,
                    "mem": mem,
                    "mem_pct": mem / mem_total * 100 if mem is not None else None,
                    "mem_limit": limit,
                })
            prev_ctr = new_prev
            STATE["containers"] = out

            await check_container_alerts(out)
            await check_resource_alerts(sysm)

            # ---- persistance (moyenne sur la fenêtre)
            acc_sys.append(sysm)
            for c in out:
                if c["cpu_pct"] is not None:
                    acc_ctr.setdefault(c["name"], []).append((c["cpu_pct"], c["mem"]))
            now = time.time()
            if now - last_persist >= PERSIST_EVERY and acc_sys:
                n = len(acc_sys)

                def avg(k):
                    vals = [s[k] for s in acc_sys if s[k] is not None]
                    return sum(vals) / len(vals) if vals else None

                ts = int(now)
                DB.execute("INSERT OR REPLACE INTO sys_metrics VALUES(?,?,?,?,?,?,?,?,?)",
                           (ts, avg("cpu_pct"), avg("mem_pct"), avg("swap_pct"), avg("disk_pct"),
                            sum(s["load"][0] for s in acc_sys) / n, avg("net_rx"), avg("net_tx"),
                            avg("iowait_pct")))
                DB.executemany("INSERT INTO ctr_metrics VALUES(?,?,?,?)",
                               [(ts, name, sum(v[0] for v in vals) / len(vals),
                                 int(sum(v[1] for v in vals) / len(vals)))
                                for name, vals in acc_ctr.items()])
                DB.commit()
                acc_sys, acc_ctr = [], {}
                last_persist = now

            if now - last_purge > 3600:
                last_purge = now
                m_cut = int(now - METRICS_RETENTION_DAYS * 86400)
                c_cut = int(now - CHECKS_RETENTION_DAYS * 86400)
                DB.execute("DELETE FROM sys_metrics WHERE ts < ?", (m_cut,))
                DB.execute("DELETE FROM ctr_metrics WHERE ts < ?", (m_cut,))
                DB.execute("DELETE FROM checks WHERE ts < ?", (c_cut,))
                DB.execute("DELETE FROM events WHERE ts < ?", (int(now - 90 * 86400),))
                DB.commit()
        except Exception:  # noqa: BLE001
            log.exception("metrics_loop")


# ------------------------------------------------------------ site checks


MONITOR_FIELDS = ("name", "url", "group", "interval", "timeout", "retries", "expect", "keyword",
                  "follow_redirects", "paused")


def normalize_monitor(raw, defaults=None):
    """Valide et normalise une sonde (venant de l'interface ou de monitors.yml). Lève ValueError."""
    d = defaults or {}
    name = str(raw.get("name") or "").strip()
    url = str(raw.get("url") or "").strip()
    if not name or len(name) > 80:
        raise ValueError("Le nom est obligatoire (80 caractères max)")
    if "/" in name:
        raise ValueError("Le nom ne peut pas contenir de « / »")
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("L'URL doit commencer par http:// ou https:// et contenir un nom de domaine")
    try:
        interval = int(raw.get("interval") or d.get("interval", 60))
        timeout = float(raw.get("timeout") or d.get("timeout", 10))
        retries = int(raw.get("retries") or d.get("retries", 2))
    except (TypeError, ValueError) as e:
        raise ValueError("Intervalle, délai et tentatives doivent être des nombres") from e
    if not 20 <= interval <= 3600:
        raise ValueError("L'intervalle doit être entre 20 et 3600 secondes")
    if not 1 <= timeout <= 60 or timeout >= interval:
        raise ValueError("Le délai doit être entre 1 et 60 s, et inférieur à l'intervalle")
    if not 1 <= retries <= 10:
        raise ValueError("Le nombre d'échecs avant alerte doit être entre 1 et 10")
    expect = raw.get("expect")
    if isinstance(expect, str):
        expect = [x for x in expect.replace(";", ",").replace(" ", ",").split(",") if x]
    if expect:
        try:
            expect = sorted({int(x) for x in expect})
        except (TypeError, ValueError) as e:
            raise ValueError("Codes HTTP attendus : nombres séparés par des virgules (ex. 200, 401)") from e
        if any(not 100 <= c <= 599 for c in expect):
            raise ValueError("Codes HTTP attendus : valeurs entre 100 et 599")
    keyword = str(raw.get("keyword") or "").strip() or None
    return {
        "name": name, "url": url, "group": str(raw.get("group") or "").strip(),
        "interval": interval, "timeout": timeout, "retries": retries,
        "expect": expect or None, "keyword": keyword,
        "follow_redirects": bool(raw.get("follow_redirects", d.get("follow_redirects", False))),
        "paused": bool(raw.get("paused", False)),
        "cert": bool(raw.get("check_cert", url.startswith("https://"))),
    }


def save_monitors():
    with DB:
        DB.execute("DELETE FROM monitors")
        DB.executemany("INSERT INTO monitors VALUES(?,?,?)",
                       [(m["name"], i, json.dumps(m)) for i, m in enumerate(MONITORS)])


def sync_runtimes(immediate=()):
    now = time.time()
    names = {m["name"] for m in MONITORS}
    for i, m in enumerate(MONITORS):
        if m["name"] not in RT:
            rt = RT[m["name"]] = MonitorRuntime()
            rt.next_due = now + (i * 1.5) % max(m["interval"], 1)
            restore_runtime(m, rt)
        if m["name"] in immediate:
            RT[m["name"]].next_due = now
    for name in list(RT):
        if name not in names:
            del RT[name]
    STATS_CACHE["ts"] = 0


def import_monitors_yml():
    """Import initial depuis monitors.yml (uniquement si la base ne contient encore aucune sonde)."""
    if not MONITORS_FILE.exists():
        return []
    cfg = yaml.safe_load(MONITORS_FILE.read_text()) or {}
    d = cfg.get("defaults") or {}
    mons, names = [], set()
    for raw in cfg.get("monitors") or []:
        m = normalize_monitor(raw, d)
        if m["name"] not in names:
            names.add(m["name"])
            mons.append(m)
    return mons


def load_monitors():
    global MONITORS, MONITORS_ERROR
    rows = DB.execute("SELECT config FROM monitors ORDER BY position").fetchall()
    if rows:
        MONITORS = [json.loads(r[0]) for r in rows]
    else:
        try:
            MONITORS = import_monitors_yml()
            save_monitors()
            log.info("%d sondes importées depuis %s", len(MONITORS), MONITORS_FILE)
        except Exception as e:  # noqa: BLE001
            MONITORS_ERROR = f"Import de monitors.yml impossible : {e}"
            log.error(MONITORS_ERROR)
    for m in MONITORS:
        m.setdefault("paused", False)
    sync_runtimes()
    log.info("%d sondes chargées", len(MONITORS))


def restore_runtime(m, rt):
    """Reprend l'état depuis la base pour ne pas réalerter après un redémarrage."""
    rows = DB.execute("SELECT ts, up, code, ms, err FROM checks WHERE monitor=? ORDER BY ts DESC LIMIT 60",
                      (m["name"],)).fetchall()
    if not rows:
        return
    for ts, up, code, ms, err in reversed(rows):
        rt.recent.append({"ts": ts, "up": bool(up), "ms": ms})
    ts, up, code, ms, err = rows[0]
    rt.last = {"ts": ts, "up": bool(up), "code": code, "ms": ms, "err": err}
    trailing_fails = 0
    for r in rows:
        if r[1]:
            break
        trailing_fails += 1
    rt.fails = trailing_fails
    if up:
        rt.status = "up"
    elif trailing_fails >= m["retries"]:
        rt.status = "down"      # panne déjà confirmée (et alertée) avant le redémarrage
    else:
        rt.status = "pending"   # échec non confirmé : l'alerte partira au prochain échec
        rt.next_due = time.time() + 5
        return
    since = DB.execute("SELECT min(ts) FROM checks WHERE monitor=? AND ts > "
                       "coalesce((SELECT max(ts) FROM checks WHERE monitor=? AND up=?), 0)",
                       (m["name"], m["name"], 0 if up else 1)).fetchone()[0]
    rt.since = since or ts


def get_cert_days(host, port):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=10) as s:
        with ctx.wrap_socket(s, server_hostname=host) as ss:
            not_after = ss.getpeercert()["notAfter"]
    return (ssl.cert_time_to_seconds(not_after) - time.time()) / 86400


async def check_cert(m, rt):
    u = urlparse(m["url"])
    try:
        rt.cert_days = await asyncio.to_thread(get_cert_days, u.hostname, u.port or 443)
        rt.cert_error = None
    except Exception as e:  # noqa: BLE001
        rt.cert_days = None
        rt.cert_error = str(e)[:200]
    rt.cert_checked = time.time()
    if rt.cert_days is not None and rt.cert_days < CERT_WARN_DAYS and time.time() - rt.cert_alerted > 86400:
        rt.cert_alerted = time.time()
        await notify("warning", m["name"], f"Certificat TLS de {u.hostname} expire dans {rt.cert_days:.0f} jours", cat="certs")


async def probe(m, client):
    """Un test HTTP : renvoie (up, code, ms, err)."""
    t0 = time.perf_counter()
    code = err = None
    up = False
    try:
        r = await client.get(m["url"], timeout=m["timeout"], follow_redirects=m["follow_redirects"])
        code = r.status_code
        up = code in m["expect"] if m["expect"] else 200 <= code < 400
        if not up:
            err = f"HTTP {code}"
        elif m["keyword"] and m["keyword"] not in r.text:
            up = False
            err = f"Mot-clé « {m['keyword']} » absent"
    except httpx.TimeoutException:
        err = f"Délai dépassé ({m['timeout']:.0f} s)"
    except httpx.HTTPError as e:
        err = f"{type(e).__name__}: {str(e)[:180]}" or type(e).__name__
    return up, code, (time.perf_counter() - t0) * 1000, err


async def run_check(m, rt, client):
    up, code, ms, err = await probe(m, client)
    ts = int(time.time())

    db_exec("INSERT INTO checks VALUES(?,?,?,?,?,?)", (m["name"], ts, int(up), code, ms, err))
    rt.last = {"ts": ts, "up": up, "code": code, "ms": ms, "err": err}
    rt.recent.append({"ts": ts, "up": up, "ms": ms})

    if up:
        rt.fails = 0
        if rt.status == "down":
            downtime = ts - (rt.since or ts)
            await notify("ok", m["name"], f"De nouveau en ligne après {fmt_duration(downtime)} "
                                          f"(HTTP {code}, {ms:.0f} ms)", cat="sites")
        if rt.status != "up":
            rt.status, rt.since = "up", ts
    else:
        rt.fails += 1
        if rt.fails >= m["retries"] and rt.status != "down":
            rt.status, rt.since = "down", ts
            await notify("critical", m["name"], f"Hors ligne : {err}\n{m['url']}", cat="sites")
        elif rt.status != "down":
            # échec non confirmé : on revérifie vite
            rt.next_due = min(rt.next_due, time.time() + 20)

    if m["cert"] and time.time() - rt.cert_checked > 6 * 3600:
        await check_cert(m, rt)


async def guarded_check(m, rt, client):
    try:
        await run_check(m, rt, client)
    except Exception:  # noqa: BLE001
        log.exception("check %s", m["name"])
    finally:
        rt.running = False


HTTP_LIMITS = httpx.Limits(max_connections=50, max_keepalive_connections=0)


async def checks_loop():
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, limits=HTTP_LIMITS, verify=True) as client:
        while True:
            try:
                now = time.time()
                for m in MONITORS:
                    rt = RT.get(m["name"])
                    if m.get("paused") or not rt or rt.running or now < rt.next_due:
                        continue
                    rt.running = True
                    rt.next_due = now + m["interval"]
                    spawn(guarded_check(m, rt, client))
            except Exception:  # noqa: BLE001
                log.exception("checks_loop")
            await asyncio.sleep(2)


# -------------------------------------------------------------------- API


@asynccontextmanager
async def lifespan(_app):
    global DB
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB = db_connect()
    DB.executescript(SCHEMA)
    load_telegram_settings()
    load_monitors()
    spawn(metrics_loop())
    spawn(checks_loop())
    log.info("Démarré — Telegram %s", "activé" if telegram_active() else "désactivé")
    yield
    for t in list(BG_TASKS):
        t.cancel()


app = FastAPI(title="VPS Monitor", lifespan=lifespan, docs_url=None, redoc_url=None)
STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/healthz")
async def healthz():
    return {"ok": True, "metrics": bool(STATE["system"])}


async def uptime_stats():
    if time.time() - STATS_CACHE["ts"] < 60:
        return STATS_CACHE["data"]
    now = int(time.time())
    q = ("SELECT monitor, avg(up)*100, avg(CASE WHEN up THEN ms END), count(*) "
         "FROM checks WHERE ts >= ? GROUP BY monitor")
    r24, r7, r30 = await asyncio.gather(db_read(q, (now - 86400,)), db_read(q, (now - 7 * 86400,)),
                                        db_read(q, (now - 30 * 86400,)))
    data = {}
    for key, rows in (("24h", r24), ("7d", r7), ("30d", r30)):
        for name, up, ms, n in rows:
            data.setdefault(name, {})[key] = {"uptime": up, "avg_ms": ms, "n": n}
    STATS_CACHE.update(ts=time.time(), data=data)
    return data


@app.get("/api/overview")
async def overview():
    stats = await uptime_stats()
    monitors = []
    for m in MONITORS:
        rt = RT.get(m["name"]) or MonitorRuntime()
        monitors.append({
            "name": m["name"], "url": m["url"], "group": m["group"], "interval": m["interval"],
            "status": "paused" if m.get("paused") else rt.status, "paused": bool(m.get("paused")), "since": rt.since, "last": rt.last, "fails": rt.fails,
            "recent": list(rt.recent)[-40:], "cert_days": rt.cert_days, "cert_error": rt.cert_error,
            "stats": stats.get(m["name"], {}),
        })
    events = await db_read("SELECT ts, level, target, message FROM events ORDER BY ts DESC LIMIT 40")
    return {
        "now": time.time(),
        "server_name": SERVER_NAME,
        "system": STATE["system"],
        "containers": STATE["containers"],
        "docker_error": STATE["docker_error"],
        "monitors": monitors,
        "monitors_error": MONITORS_ERROR,
        "events": [{"ts": t, "level": lv, "target": tg, "message": ms} for t, lv, tg, ms in events],
        "config": {
            "thresholds": THRESHOLDS, "telegram": telegram_active(),
            "protected": sorted(PROTECTED_STOP), "self": SELF_CONTAINER,
            "sample_interval": SAMPLE_EVERY, "metrics_retention_days": METRICS_RETENTION_DAYS,
            "checks_retention_days": CHECKS_RETENTION_DAYS,
        },
    }


def bucket_for(hours):
    return max(PERSIST_EVERY, int(hours * 3600 / 360))


@app.get("/api/history/system")
async def history_system(hours: float = Query(24, gt=0, le=24 * 31)):
    b = bucket_for(hours)
    rows = await db_read(
        "SELECT (ts/?)*? AS t, avg(cpu), avg(mem), avg(swap), avg(disk), avg(load1), avg(rx), avg(tx), avg(iowait) "
        "FROM sys_metrics WHERE ts >= ? GROUP BY t ORDER BY t", (b, b, int(time.time() - hours * 3600)))
    keys = ["t", "cpu", "mem", "swap", "disk", "load1", "rx", "tx", "iowait"]
    return [dict(zip(keys, r)) for r in rows]


@app.get("/api/history/container")
async def history_container(name: str, hours: float = Query(24, gt=0, le=24 * 31)):
    b = bucket_for(hours)
    rows = await db_read(
        "SELECT (ts/?)*? AS t, avg(cpu), avg(mem) FROM ctr_metrics WHERE name=? AND ts >= ? "
        "GROUP BY t ORDER BY t", (b, b, name, int(time.time() - hours * 3600)))
    return [{"t": t, "cpu": c, "mem": mm} for t, c, mm in rows]


@app.get("/api/history/monitor")
async def history_monitor(name: str, hours: float = Query(24, gt=0, le=24 * 31)):
    b = bucket_for(hours)
    rows = await db_read(
        "SELECT (ts/?)*? AS t, avg(CASE WHEN up THEN ms END), avg(up)*100 FROM checks "
        "WHERE monitor=? AND ts >= ? GROUP BY t ORDER BY t", (b, b, name, int(time.time() - hours * 3600)))
    incidents = await db_read(
        "SELECT ts, code, err FROM checks WHERE monitor=? AND up=0 AND ts >= ? ORDER BY ts DESC LIMIT 20",
        (name, int(time.time() - hours * 3600)))
    return {"points": [{"t": t, "ms": ms, "up": up} for t, ms, up in rows],
            "failures": [{"ts": ts, "code": c, "err": e} for ts, c, e in incidents]}




# ------------------------------------------------------------ actions (écriture)


def require_ui(request: Request):
    """Anti-CSRF : les actions exigent un en-tête personnalisé (impossible à envoyer depuis un
    autre site sans pré-requête CORS, que l'on n'autorise pas) et une origine identique."""
    if request.headers.get("x-requested-with") != "vps-monitor":
        raise HTTPException(403, "Requête refusée")
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Origine refusée")


def mask_token(t):
    return f"{t[:6]}…{t[-4:]}" if len(t) > 12 else ("•" * len(t))


def telegram_public():
    return {
        "enabled": TG["enabled"], "active": telegram_active(),
        "token_set": bool(TG["token"]), "token_hint": mask_token(TG["token"]) if TG["token"] else "",
        "chat_id": TG["chat_id"], "chat_title": TG.get("chat_title", ""), "bot": TG.get("bot", ""),
        "categories": TG["categories"], "category_labels": ALERT_CATEGORIES,
    }


@app.get("/api/settings/telegram")
async def get_telegram():
    return telegram_public()


@app.post("/api/settings/telegram/verify", dependencies=[Depends(require_ui)])
async def verify_telegram(payload: dict = Body(default={})):
    token = (payload.get("token") or "").strip() or TG["token"]
    if not token:
        raise HTTPException(400, "Collez d'abord le token du bot")
    try:
        me = await telegram_call(token, "getMe")
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"username": me.get("username"), "name": me.get("first_name")}


@app.post("/api/settings/telegram/detect", dependencies=[Depends(require_ui)])
async def detect_chats(payload: dict = Body(default={})):
    token = (payload.get("token") or "").strip() or TG["token"]
    if not token:
        raise HTTPException(400, "Collez d'abord le token du bot")
    try:
        updates = await telegram_call(token, "getUpdates", {"limit": 100, "timeout": 0})
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    chats = {}
    for u in updates:
        for k in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (u.get(k) or {}).get("chat")
            if chat:
                title = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
                if chat.get("username"):
                    title += f" (@{chat['username']})"
                chats[str(chat["id"])] = {"id": str(chat["id"]), "title": title or str(chat["id"]), "type": chat.get("type")}
    return list(chats.values())


@app.put("/api/settings/telegram", dependencies=[Depends(require_ui)])
async def save_telegram(payload: dict = Body(...)):
    new = dict(TG)
    token = (payload.get("token") or "").strip()
    if token:
        try:
            me = await telegram_call(token, "getMe")
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        new["token"], new["bot"] = token, me.get("username", "")
    if "chat_id" in payload:
        new["chat_id"] = str(payload.get("chat_id") or "").strip()
        new["chat_title"] = payload.get("chat_title") or ""
    if "enabled" in payload:
        new["enabled"] = bool(payload["enabled"])
    if isinstance(payload.get("categories"), dict):
        new["categories"] = {k: bool(payload["categories"].get(k, True)) for k in ALERT_CATEGORIES}
    if new["enabled"] and not (new["token"] and new["chat_id"]):
        raise HTTPException(400, "Token et chat requis pour activer les alertes")
    TG.update(new)
    setting_set("telegram", {k: TG[k] for k in ("token", "chat_id", "chat_title", "enabled", "bot", "categories")
                             if k in TG})
    db_exec("INSERT INTO events VALUES(?,?,?,?)", (int(time.time()), "info", "Alertes Telegram",
            "Configuration enregistrée — " + ("activées" if telegram_active() else "désactivées")))
    return telegram_public()


@app.post("/api/test-alert", dependencies=[Depends(require_ui)])
async def test_alert():
    if not (TG["token"] and TG["chat_id"]):
        raise HTTPException(400, "Telegram non configuré : ouvrez « Alertes Telegram » et suivez les étapes")
    try:
        await telegram_send(f"ℹ️ <b>{html.escape(SERVER_NAME)}</b> · <b>Test</b>\n"
                            "Alerte de test envoyée depuis le tableau de bord ✅")
    except ValueError as e:
        raise HTTPException(400, f"Échec de l'envoi : {e}") from e
    return {"ok": True}


async def docker_request(method, path, timeout=90):
    transport = httpx.AsyncHTTPTransport(uds=DOCKER_SOCK)
    async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=timeout) as c:
        return await c.request(method, path)


async def refresh_container_state(name):
    """Met à jour l'état d'un conteneur tout de suite après une action, sans attendre la collecte."""
    try:
        r = await docker_request("GET", f"/containers/{name}/json", timeout=10)
        info = r.json()["State"]
    except Exception:  # noqa: BLE001
        return
    for c in STATE["containers"]:
        if c["name"] == name:
            c["state"] = info.get("Status", c["state"])
            c["health"] = (info.get("Health") or {}).get("Status")
            c["status"] = "Démarré à l'instant" if c["state"] == "running" else f"Arrêté (code {info.get('ExitCode')})"
            if c["state"] != "running":
                c["cpu_pct"] = c["mem"] = c["mem_pct"] = None
            CTR_PREV[name] = (c["state"], c["health"])


ACTION_LABEL = {"start": "Démarré", "stop": "Arrêté", "restart": "Redémarré"}


@app.post("/api/containers/{name}/{action}", dependencies=[Depends(require_ui)])
async def container_action(name: str, action: str):
    if action not in ACTION_LABEL:
        raise HTTPException(400, "Action inconnue")
    if not any(c["name"] == name for c in STATE["containers"]):
        raise HTTPException(404, f"Conteneur {name} introuvable")
    if action == "stop" and name in PROTECTED_STOP:
        raise HTTPException(403, f"{name} est protégé : l'arrêter couperait l'accès au tableau de bord")
    MANUAL_ACTIONS[name] = time.time()
    path = f"/containers/{name}/{action}" + ("?t=20" if action != "start" else "")

    if name == SELF_CONTAINER:
        # Se redémarrer soi-même : on répond d'abord, puis on lance l'action.
        async def later():
            await asyncio.sleep(1)
            await docker_request("POST", path)
        db_exec("INSERT INTO events VALUES(?,?,?,?)",
                (int(time.time()), "info", f"Conteneur {name}", f"{ACTION_LABEL[action]} depuis le tableau de bord"))
        spawn(later())
        return {"ok": True, "pending": True}

    try:
        r = await docker_request("POST", path)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Docker injoignable : {e}") from e
    if r.status_code not in (204, 304):
        msg = r.json().get("message", r.text) if r.headers.get("content-type", "").startswith("application/json") else r.text
        raise HTTPException(502, f"Docker : {msg[:300]}")
    MANUAL_ACTIONS[name] = time.time()
    note = " (déjà dans cet état)" if r.status_code == 304 else ""
    db_exec("INSERT INTO events VALUES(?,?,?,?)",
            (int(time.time()), "info", f"Conteneur {name}", f"{ACTION_LABEL[action]} depuis le tableau de bord{note}"))
    await refresh_container_state(name)
    return {"ok": True, "state": next((c["state"] for c in STATE["containers"] if c["name"] == name), None)}


# ------------------------------------------------------------ gestion des sondes


def monitor_public(m):
    return {k: m.get(k) for k in MONITOR_FIELDS}


def find_monitor(name):
    for i, m in enumerate(MONITORS):
        if m["name"] == name:
            return i, m
    raise HTTPException(404, f"Sonde « {name} » introuvable")


def log_event(target, message):
    db_exec("INSERT INTO events VALUES(?,?,?,?)", (int(time.time()), "info", target, message))


@app.get("/api/monitors")
async def list_monitors():
    return [monitor_public(m) for m in MONITORS]


@app.post("/api/monitors", dependencies=[Depends(require_ui)])
async def create_monitor(payload: dict = Body(...)):
    try:
        m = normalize_monitor(payload)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if any(x["name"] == m["name"] for x in MONITORS):
        raise HTTPException(409, f"Une sonde s'appelle déjà « {m['name']} »")
    # Une ancienne sonde du même nom a pu laisser un historique : on repart de zéro.
    db_exec("DELETE FROM checks WHERE monitor=?", (m["name"],))
    MONITORS.append(m)
    save_monitors()
    sync_runtimes(immediate={m["name"]})
    log_event(f"Sonde {m['name']}", f"Ajoutée : {m['url']}")
    return monitor_public(m)


@app.put("/api/monitors/{name}", dependencies=[Depends(require_ui)])
async def update_monitor(name: str, payload: dict = Body(...)):
    i, old = find_monitor(name)
    try:
        m = normalize_monitor({**monitor_public(old), **payload})
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    renamed = m["name"] != name
    if renamed and any(x["name"] == m["name"] for x in MONITORS):
        raise HTTPException(409, f"Une sonde s'appelle déjà « {m['name']} »")
    target_changed = any(m[k] != old.get(k) for k in ("url", "expect", "keyword", "follow_redirects"))
    if renamed:
        with DB:
            DB.execute("DELETE FROM checks WHERE monitor=?", (m["name"],))
            DB.execute("UPDATE checks SET monitor=? WHERE monitor=?", (m["name"], name))
        if name in RT:
            RT[m["name"]] = RT.pop(name)
    MONITORS[i] = m
    rt = RT.get(m["name"])
    if rt and (target_changed or m["paused"] != bool(old.get("paused"))):
        # Nouvelle cible ou sortie de pause : état remis à zéro, test immédiat.
        rt.status, rt.fails, rt.since = "pending", 0, None
        if target_changed:
            rt.recent.clear()
            rt.last, rt.cert_days, rt.cert_error, rt.cert_checked = None, None, None, 0.0
    save_monitors()
    sync_runtimes(immediate={m["name"]} if not m["paused"] else ())
    what = []
    if renamed:
        what.append(f"renommée (ancien nom : {name})")
    if m["paused"] != bool(old.get("paused")):
        what.append("mise en pause" if m["paused"] else "réactivée")
    if target_changed:
        what.append(f"cible : {m['url']}")
    log_event(f"Sonde {m['name']}", "Modifiée" + (" — " + ", ".join(what) if what else ""))
    return monitor_public(m)


@app.delete("/api/monitors/{name}", dependencies=[Depends(require_ui)])
async def delete_monitor(name: str):
    i, m = find_monitor(name)
    MONITORS.pop(i)
    save_monitors()
    db_exec("DELETE FROM checks WHERE monitor=?", (name,))
    sync_runtimes()
    log_event(f"Sonde {name}", f"Supprimée ({m['url']})")
    return {"ok": True}


@app.post("/api/monitors/test", dependencies=[Depends(require_ui)])
async def test_monitor(payload: dict = Body(...)):
    """Teste une URL avec les réglages du formulaire, sans rien enregistrer."""
    try:
        m = normalize_monitor({**payload, "name": "test"})
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, verify=True) as client:
        up, code, ms, err = await probe(m, client)
    return {"up": up, "code": code, "ms": ms, "err": err}


# ------------------------------------------------------------ vidéos dailyshorts

import re
import shutil

from fastapi.responses import FileResponse as _FileResponse

DS_OUTPUT = Path(os.getenv("DAILYSHORTS_OUTPUT", "/dailyshorts/output"))
DS_PUBLIC = Path(os.getenv("DAILYSHORTS_PUBLIC", "/dailyshorts/public"))
DS_AREAS = {"output": DS_OUTPUT, "public": DS_PUBLIC}
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DS_DOWNLOADABLE = {".mp4", ".jpg", ".jpeg", ".png"}
DS_ACTIVE_SECONDS = 30 * 60   # dossier modifié récemment = génération en cours, suppression bloquée
DS_CACHE = {"ts": 0.0, "data": None}
# Fichiers intermédiaires : inutiles une fois la vidéo finale produite.
DS_INTERMEDIATE_FILES = {"video_noaudio.mp4", "voice.wav"}
DS_INTERMEDIATE_DIRS = {"images", "captions"}
DS_VIDEO_LABELS = {"short/final.mp4": "Short (vertical)", "long/final.mp4": "Vidéo longue",
                   "long/final_social.mp4": "Vidéo longue (réseaux sociaux)"}


def _tree_stats(path: Path):
    """Taille totale, nombre de fichiers, date de dernière modification, taille des intermédiaires."""
    size = count = inter = 0
    latest = 0.0
    stack = [(path, False)]
    while stack:
        d, in_inter = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append((e.path, in_inter or e.name in DS_INTERMEDIATE_DIRS))
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        size += st.st_size
                        count += 1
                        latest = max(latest, st.st_mtime)
                        if in_inter or e.name in DS_INTERMEDIATE_FILES:
                            inter += st.st_size
                except OSError:
                    continue
    return size, count, latest, inter


def _scan_dailyshorts():
    now = time.time()
    days = []
    if DS_OUTPUT.is_dir():
        for d in sorted(DS_OUTPUT.iterdir(), reverse=True):
            if not (d.is_dir() and DAY_RE.match(d.name)):
                continue
            size, count, latest, inter = _tree_stats(d)
            videos = []
            for rel, label in DS_VIDEO_LABELS.items():
                f = d / rel
                if f.is_file():
                    videos.append({"path": f"{d.name}/{rel}", "label": label, "size": f.stat().st_size})
            published = None
            pj = d / "published.json"
            if pj.is_file():
                try:
                    published = len(json.loads(pj.read_text()) or {})
                except (OSError, ValueError):
                    published = None
            days.append({
                "day": d.name, "size": size, "files": count, "intermediate_size": inter,
                "active": now - latest < DS_ACTIVE_SECONDS if latest else False,
                "done": (d / ".done").exists(), "failed": (d / ".failed").exists(),
                "published": published, "videos": videos,
            })
    public = []
    if DS_PUBLIC.is_dir():
        for f in sorted(DS_PUBLIC.iterdir(), reverse=True):
            if f.is_file() and f.suffix.lower() in DS_DOWNLOADABLE:
                st = f.stat()
                public.append({"path": f.name, "size": st.st_size, "mtime": st.st_mtime})
    other = 0
    if DS_OUTPUT.is_dir():
        for e in DS_OUTPUT.iterdir():
            if not (e.is_dir() and DAY_RE.match(e.name)):
                other += _tree_stats(e)[0] if e.is_dir() else e.stat().st_size
    return {
        "available": DS_OUTPUT.is_dir(),
        "days": days, "public": public,
        "output_size": sum(x["size"] for x in days) + other,
        "public_size": sum(x["size"] for x in public),
        "intermediate_size": sum(x["intermediate_size"] for x in days),
    }


async def dailyshorts_data(force=False):
    if force or not DS_CACHE["data"] or time.time() - DS_CACHE["ts"] > 30:
        DS_CACHE["data"] = await asyncio.to_thread(_scan_dailyshorts)
        DS_CACHE["ts"] = time.time()
    return DS_CACHE["data"]


def ds_resolve(area: str, rel: str) -> Path:
    """Chemin sûr à l'intérieur d'une zone dailyshorts (aucune sortie possible avec ../ ou liens)."""
    base = DS_AREAS.get(area)
    if base is None:
        raise HTTPException(400, "Zone inconnue")
    p = (base / rel).resolve()
    if base.resolve() not in p.parents or not p.is_file() or p.suffix.lower() not in DS_DOWNLOADABLE:
        raise HTTPException(404, "Fichier introuvable")
    return p


def ds_day_dir(day: str) -> Path:
    if not DAY_RE.match(day):
        raise HTTPException(400, "Jour invalide")
    d = DS_OUTPUT / day
    if not d.is_dir():
        raise HTTPException(404, f"Aucun dossier pour le {day}")
    return d


def ds_check_not_active(d: Path):
    latest = _tree_stats(d)[2]
    if latest and time.time() - latest < DS_ACTIVE_SECONDS:
        raise HTTPException(409, "Génération en cours (dossier modifié il y a moins de 30 min) : réessayez plus tard")


@app.get("/api/dailyshorts")
async def get_dailyshorts(refresh: bool = False):
    return await dailyshorts_data(force=refresh)


@app.get("/api/dailyshorts/file")
async def download_dailyshorts(area: str, path: str, download: bool = True):
    p = ds_resolve(area, path)
    name = path.replace("/", "-") if area == "output" else p.name
    return _FileResponse(p, filename=f"dailyshorts-{name}" if area == "output" else name,
                         content_disposition_type="attachment" if download else "inline")


@app.delete("/api/dailyshorts/file", dependencies=[Depends(require_ui)])
async def delete_dailyshorts_file(area: str, path: str):
    p = ds_resolve(area, path)
    if area == "output":
        ds_check_not_active(p.parent)
    size = p.stat().st_size
    p.unlink()
    log_event("Dailyshorts", f"Fichier supprimé : {area}/{path} ({size / 2**20:.0f} Mo)")
    return {"ok": True, "freed": size, "data": await dailyshorts_data(force=True)}


@app.delete("/api/dailyshorts/day/{day}", dependencies=[Depends(require_ui)])
async def delete_dailyshorts_day(day: str):
    d = ds_day_dir(day)
    ds_check_not_active(d)
    size = _tree_stats(d)[0]
    await asyncio.to_thread(shutil.rmtree, d)
    log_event("Dailyshorts", f"Journée {day} supprimée ({size / 2**20:.0f} Mo libérés)")
    return {"ok": True, "freed": size, "data": await dailyshorts_data(force=True)}


@app.post("/api/dailyshorts/day/{day}/clean", dependencies=[Depends(require_ui)])
async def clean_dailyshorts_day(day: str):
    """Supprime les fichiers intermédiaires (images, sous-titres, voix, vidéo sans son) ; garde les vidéos finales."""
    d = ds_day_dir(day)
    ds_check_not_active(d)
    if not any((d / rel).is_file() for rel in DS_VIDEO_LABELS):
        raise HTTPException(409, "Aucune vidéo finale dans ce dossier : nettoyage annulé par précaution")

    def run():
        freed = 0
        for sub in ("short", "long"):
            base = d / sub
            for name in DS_INTERMEDIATE_FILES:
                f = base / name
                if f.is_file():
                    freed += f.stat().st_size
                    f.unlink()
            for name in DS_INTERMEDIATE_DIRS:
                sd = base / name
                if sd.is_dir():
                    freed += _tree_stats(sd)[0]
                    shutil.rmtree(sd)
        return freed

    freed = await asyncio.to_thread(run)
    log_event("Dailyshorts", f"Journée {day} : fichiers intermédiaires supprimés ({freed / 2**20:.0f} Mo libérés)")
    return {"ok": True, "freed": freed, "data": await dailyshorts_data(force=True)}
