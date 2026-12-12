#!/usr/bin/env python3
"""Live resource monitor: runs sampler.py locally and over SSH, streams to a web page.

  python3 server.py                       # this machine only, http://127.0.0.1:8765
  python3 server.py --bind 0.0.0.0        # reachable from the LAN
  python3 server.py --host 'Workstation=local' --host 'GPU box=user@gpu-box.local'

Without --host, hosts are read from hosts.conf next to this file (one 'Label=target'
per line, '#' comments), falling back to the local machine alone. A line may add power
controls after the target: wake=<MAC> [wake_via=<broadcast>] and off=ssh or
off=dsm:https://<nas>:5001 [cert_name=<name>], sleep=ssh, limits=sudo for CPU clock / GPU
power limits, templog=<dir> (local host) to show daily sensor logs, and tab=<Name> to put the host on
its own page tab (underscores become spaces); see hosts.example.conf. Optional power
meters (Tuya Cloud plugs, NUT UPS) are read from power.conf; see power.example.conf.
"""
import argparse
import collections
import configparser
import json
import os
import queue
import re
import signal
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import control
import energylog
import nut
import templog
import tuya
import tuya_local

HERE = os.path.dirname(os.path.abspath(__file__))
BOOT_ID = f"{time.time():.6f}"  # lets open pages notice a restart (host/meter order may have changed)
SAMPLER = os.path.join(HERE, "sampler.py")
HOSTS_CONF = os.path.join(HERE, "hosts.conf")
POWER_CONF = os.path.join(HERE, "power.conf")
DEFAULT_HOSTS = ["This machine=local"]
ONLINE_FILE = os.path.join(HERE, "run", "online.json")  # when each source came online / was last seen
ENERGY_DIR = os.path.join(HERE, "run", "energy")  # saved energy log (energylog.py)
RESUME = 600  # after a monitor restart, a source seen up within this many seconds keeps its earlier "online since"


class Online:
    """When a source came online (as the monitor saw it) and when it last answered; hosts add their boot time."""

    def init_online(self):
        self.up_since = self.last_up = self.boot = None
        self.resumed = False  # up_since/last_up came from the file written before a restart

    def mark_up(self, boot=None):
        now = time.time()
        gap = RESUME if self.resumed else max(60.0, 5 * self.interval)
        if self.last_up is None or now - self.last_up > gap:
            self.up_since = now
        self.last_up, self.resumed = now, False
        if boot is not None and (self.boot is None or abs(boot - self.boot) > 30):  # ignore clock jitter
            self.boot = round(boot)

    def online(self):
        return {"up_since": self.up_since, "last_up": self.last_up, "boot": self.boot}


class Host(Online):
    OPTIONS = {"wake", "wake_via", "off", "sleep", "cert_name", "limits", "templog", "tab"}
    MAX_FAILS, LOCKOUT = 5, 300  # wrong passwords in a row, then seconds before sudo actions are allowed again

    def __init__(self, idx, spec, interval, keep):
        label, _, rest = spec.partition("=")
        target, *opts = rest.split() or [""]
        self.id, self.label, self.target, self.interval = f"h{idx}", label.strip(), target, interval
        self.opts = dict(o.partition("=")[::2] for o in opts)
        bad = set(self.opts) - self.OPTIONS
        if not target or bad:
            sys.exit(f"host {spec!r}: " + (f"unknown option {sorted(bad)[0]!r}" if bad else "missing target"))
        self.wake, self.wake_via = self.opts.get("wake"), self.opts.get("wake_via", "255.255.255.255")
        if self.wake and not control.MAC.fullmatch(self.wake):
            sys.exit(f"host {self.label!r}: wake= needs a MAC address")
        self.off = self.opts.get("off")
        if self.off == "ssh" and (target == "local" or target.startswith("snmp:")):
            sys.exit(f"host {self.label!r}: off=ssh needs an SSH target")
        if self.off not in (None, "ssh") and not self.off.startswith("dsm:https://"):
            sys.exit(f"host {self.label!r}: off= must be ssh or dsm:https://host:port")
        self.sleep = self.opts.get("sleep")
        if self.sleep not in (None, "ssh") or (self.sleep and (target == "local" or target.startswith("snmp:"))):
            sys.exit(f"host {self.label!r}: sleep= must be ssh, on an SSH host")
        self.limits = self.opts.get("limits")
        if self.limits not in (None, "sudo") or (self.limits and target.startswith("snmp:")):
            sys.exit(f"host {self.label!r}: limits= must be sudo, on a local or SSH host")
        self.templog = self.opts.get("templog")
        if self.templog and target != "local":
            sys.exit(f"host {self.label!r}: templog= reads files on this machine, so only for the local host")
        self.templog = self.templog and templog.TempLog(self.templog)
        self.power_lock = threading.Lock()
        self.init_online()
        self.fails, self.locked_until = 0, 0.0
        self.history = collections.deque(maxlen=keep)
        self.last = None
        self.status, self.error = "connecting", ""
        self.proc = None
        self.seen = 0.0  # monotonic time of the last sample

    def info(self):
        return {"id": self.id, "kind": "host", "label": self.label, "target": self.target,
                "interval": self.interval, "status": self.status, "error": self.error,
                "power": {"wake": bool(self.wake), "off": self.off and self.off.split(":", 1)[0], "sleep": bool(self.sleep),
                          "limits": bool(self.limits)},
                "templog": bool(self.templog), "online": self.online(),
                "tab": self.opts.get("tab", "").replace("_", " ").strip() or None}

    def power(self, action, body):
        """Wake needs nothing; shutdown, sleep and limits need the machine's password in the request (never stored)."""
        if action == "wake":
            if not self.wake:
                raise control.ControlError("Wake-on-LAN is not set up for this host")
            control.wake(self.wake, self.wake_via)
            return "wake packet sent"
        if action == "umount":
            mount = str(body.get("mount", ""))
            if self.target.startswith("snmp:"):
                raise control.ControlError("unmount needs a local or SSH host")
            # only a mount this machine itself reported as unplugged-but-mounted, never any path a request names
            gone = [d["mount"] for d in (self.last or {}).get("disks", []) if d.get("gone")]
            if self.status != "up" or mount not in gone:
                raise control.ControlError("that drive is not listed as unplugged on this machine")
            run = lambda pw: control.unmount_gone(self.target, pw, mount)
        elif action == "sleep":
            if not self.sleep:
                raise control.ControlError("sleep is not set up for this host")
            run = lambda pw: control.ssh_suspend(self.target, pw)
        elif action == "off":
            if not self.off:
                raise control.ControlError("power-off is not set up for this host")
            if self.off == "ssh":
                run = lambda pw: control.ssh_poweroff(self.target, pw)
            else:
                run = lambda pw: control.dsm_shutdown(self.off[4:], str(body.get("account", "")), pw,
                                                      str(body.get("otp", "")), self.opts.get("cert_name"))
        else:
            run = self.limit_action(action, body)
        return self.with_password(body, run)

    def limit_action(self, action, body):
        """Check a CPU/GPU limit request against the ranges the machine itself last reported."""
        if not self.limits:
            raise control.ControlError("limits are not set up for this host")
        if self.status != "up":
            raise control.ControlError("the machine is not live")
        s = self.last or {}
        if action == "cpu":
            f = s.get("freq") or {}
            if f.get("limit") is None or not f.get("rated"):
                raise control.ControlError("this machine does not report a CPU clock limit")
            ghz = body.get("ghz")  # null = remove the cap
            if ghz is None:
                khz = 0
            elif isinstance(ghz, (int, float)) and not isinstance(ghz, bool) and (f.get("floor") or 0) <= ghz <= f["rated"]:
                khz = 0 if ghz >= f["rated"] else int(round(ghz * 10)) * 100_000
            else:
                raise control.ControlError(f"CPU limit must be {f.get('floor') or 0:g}–{f['rated']:g} GHz")
            return lambda pw: control.set_cpu_limit(self.target, pw, khz)
        idx = body.get("index", 0)
        if not isinstance(idx, int) or isinstance(idx, bool):
            raise control.ControlError("bad GPU index")
        g = next((x for x in s.get("gpus", []) if x.get("index") == idx), None)
        if g is None or g.get("power_min") is None or g.get("power_max") is None:
            raise control.ControlError("this GPU does not report an adjustable power limit")
        w = body.get("watts")
        if not isinstance(w, (int, float)) or isinstance(w, bool) or not g["power_min"] <= w <= g["power_max"]:
            raise control.ControlError(f"GPU power limit must be {g['power_min']:g}–{g['power_max']:g} W")
        return lambda pw: control.set_gpu_power(self.target, pw, idx, round(w))

    def with_password(self, body, run):
        pw = body.get("password")
        if not isinstance(pw, str) or not pw or len(pw) > 512 or any(c in pw for c in "\r\n\0"):
            raise control.ControlError("enter the password")
        if not self.power_lock.acquire(blocking=False):
            raise control.ControlError("a power request for this host is already running")
        try:
            wait = self.locked_until - time.monotonic()
            if wait > 0:
                raise control.ControlError(f"too many wrong passwords; try again in {wait / 60:.0f} min")
            try:
                msg = run(pw)
            except control.BadPassword:
                self.fails += 1
                if self.fails >= self.MAX_FAILS:
                    self.fails, self.locked_until = 0, time.monotonic() + self.LOCKOUT
                raise
            self.fails = 0
            return msg
        finally:
            self.power_lock.release()

    def cmd(self):
        args = ["-u", "-", "--interval", str(self.interval)]
        if self.target.startswith("snmp:"):  # SNMPv3 device (e.g. Synology), polled from this machine
            conf = os.path.expanduser(self.target[5:])
            return ["python3", "-u", os.path.join(HERE, "snmp_sampler.py"), "--conf", conf,
                    "--interval", str(self.interval)]
        if self.target == "local":
            return ["python3"] + args
        return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
                "--", self.target, "python3"] + args


class Meter(Online):
    """A power source (Tuya plug over the LAN or the cloud, or a NUT UPS); keeps its own history and integrates energy."""

    TYPES = {"tuya-local": (5.0, 2.0), "tuya-cloud": (30.0, 5.0), "nut": (5.0, 1.0)}  # default and minimum poll interval

    def __init__(self, idx, name, cfg, keep_minutes):
        self.type = cfg.get("type", "tuya-cloud")
        if self.type not in self.TYPES:
            sys.exit(f"power.conf [{name}]: unknown type {self.type!r} (tuya-local, tuya-cloud or nut)")
        try:
            if self.type == "nut":
                nominal = cfg.getfloat("nominal_watts", 0.0) or None
                self.plug = nut.NutUPS(cfg["host"], cfg.getint("port", 3493), cfg.get("ups", "ups"), nominal)
            elif self.type == "tuya-local":
                key = cfg.get("local_key")
                if key is None:  # or keep the key in its own file
                    with open(os.path.expanduser(cfg["local_key_file"])) as f:
                        key = f.read().strip()
                self.plug = tuya_local.TuyaLocalPlug(cfg["host"], cfg["device_id"], key, cfg.get("version", "auto"))
            else:
                secret = cfg.get("access_secret")
                if secret is None:  # or keep the secret in its own file
                    with open(os.path.expanduser(cfg["access_secret_file"])) as f:
                        secret = f.read().strip()
                cloud = tuya.TuyaCloud(cfg["access_id"], secret, cfg.get("endpoint", "us"))
                self.plug = tuya.TuyaPlug(cloud, cfg["device_id"])
        except KeyError as e:
            sys.exit(f"power.conf [{name}]: missing {e.args[0]}")
        self.id, self.label = f"m{idx}", cfg.get("label", name)
        default, minimum = self.TYPES[self.type]
        self.interval = cfg.getfloat("interval", default)
        if self.interval < minimum:
            sys.exit(f"power.conf [{name}]: interval must be >= {minimum:g} s")
        self.history = collections.deque(maxlen=max(1, int(keep_minutes * 60 / self.interval)))
        self.last = None
        self.status, self.error = "connecting", ""
        self.since, self.energy_wh = time.time(), 0.0
        self.init_online()

    def info(self):
        return {"id": self.id, "kind": "meter", "type": self.type, "label": self.label, "interval": self.interval,
                "status": self.status, "error": self.error, "since": self.since, "online": self.online()}


def load_meters(path, keep_minutes):
    if not os.path.exists(path):
        return []
    if os.stat(path).st_mode & 0o077:
        print(f"warning: {path} holds API secrets; run: chmod 600 {path}", file=sys.stderr, flush=True)
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path)
    names = [n for n in cp.sections() if n.lower() != "energy"]  # [energy] holds energy-log settings
    return [Meter(i, name, cp[name], keep_minutes) for i, name in enumerate(names)]


def load_energy_conf(path):
    """Optional [energy] section of power.conf: price_per_kwh, currency, keep_days."""
    cp = configparser.ConfigParser(interpolation=None)
    if os.path.exists(path):
        cp.read(path)
    sec = next((cp[n] for n in cp.sections() if n.lower() == "energy"), {})
    try:
        price = float(sec.get("price_per_kwh", 0)) or None
        keep = int(sec.get("keep_days", 400))
    except ValueError as e:
        sys.exit(f"power.conf [energy]: {e}")
    return {"price": price, "currency": sec.get("currency", ""), "keep_days": keep}


def load_hosts(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        specs = [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]
    bad = [l for l in specs if "=" not in l]
    if bad:
        sys.exit(f"{path}: expected 'Label=target [options]', got: {bad[0]}")
    return specs or None


def slim(s):
    """The few numbers the history charts need, so the initial load stays small."""
    g = s["gpus"]
    return {
        "ts": s["ts"], "cpu": s["cpu"], "mem": s["mem"]["used"],
        "gpu": [x["util"] for x in g], "gmem": [x["mem_used"] for x in g], "gpow": [x["power"] for x in g],
        "rx": sum(v[0] for v in s["net_io"].values()), "tx": sum(v[1] for v in s["net_io"].values()),
        "rd": sum(v[0] for v in s["disk_io"].values()), "wr": sum(v[1] for v in s["disk_io"].values()),
        "tcpu": s["temp"]["cpu"],
    }


class Hub:
    MAX_SUBS = 64

    def __init__(self, hosts, meters=(), elog=None):
        self.hosts, self.meters, self.elog = hosts, list(meters), elog
        self.subs = set()
        self.lock = threading.Lock()

    def subscribe(self):
        q = queue.Queue(maxsize=200)
        with self.lock:
            if len(self.subs) >= self.MAX_SUBS:
                return None
            self.subs.add(q)
        return q

    def subscribed(self, q):
        with self.lock:
            return q in self.subs

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def publish(self, event, data):
        msg = f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()
        with self.lock:
            for q in list(self.subs):
                try:
                    q.put_nowait(msg)
                except queue.Full:  # a stalled tab; drop it (stream() then closes) rather than buffer forever
                    self.subs.discard(q)

    def set_status(self, h, status, error=""):
        if (h.status, h.error) != (status, error):
            h.status, h.error = status, error
            self.publish("status", h.info())

    def run(self, h):
        with open(SAMPLER, "rb") as f:
            script = f.read()
        backoff = 2
        while True:
            self.set_status(h, "connecting")
            try:
                h.proc = subprocess.Popen(h.cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, start_new_session=True)
                h.proc.stdin.write(script)
                h.proc.stdin.close()
                h.seen = time.monotonic()
                for line in h.proc.stdout:
                    try:
                        s = json.loads(line)
                        row = slim(s)
                    except (ValueError, TypeError, KeyError, AttributeError):
                        continue  # e.g. a remote shell rc file printing to stdout
                    backoff = 2
                    h.seen = time.monotonic()
                    h.last = s
                    h.history.append(row)
                    gpw = [g.get("power") for g in s.get("gpus") or [] if isinstance(g.get("power"), (int, float))]
                    if gpw and self.elog:
                        self.elog.add(f"{h.label} GPU", sum(gpw), "gpu", max(15.0, 5 * h.interval))
                    up = s.get("uptime")
                    h.mark_up(time.time() - up if isinstance(up, (int, float)) and up > 0 else None)
                    self.set_status(h, "up")
                    self.publish("sample", {"id": h.id, "s": s})
                h.proc.wait()
                err = h.proc.stderr.read().decode(errors="replace").strip().splitlines()
                self.set_status(h, "down", err[-1] if err else f"exit {h.proc.returncode}")
            except Exception as e:  # keep the host thread alive whatever happens
                self.kill(h)
                self.set_status(h, "down", f"{type(e).__name__}: {e}")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)

    def run_meter(self, m):
        while True:
            t0 = time.monotonic()
            try:
                r = m.plug.read()
                now = r["ts"] = time.time()
                p, prev = r.get("power"), m.last
                if p is not None and prev and prev.get("power") is not None and now - prev["ts"] < 5 * m.interval:
                    m.energy_wh += (p + prev["power"]) / 2 * (now - prev["ts"]) / 3600  # trapezoid
                r["energy_kwh"] = m.energy_wh / 1000
                m.last = r
                m.history.append({"ts": now, "power": p, "load": r.get("load")})
                if r.get("online") is False:
                    self.set_status(m, "down", "plug is offline in the Tuya cloud (values are stale)")
                else:
                    m.mark_up()
                    if self.elog and p is not None:
                        self.elog.add(m.label, p, "meter", max(15.0, 5 * m.interval), now)
                    self.set_status(m, "up")
                self.publish("power", {"id": m.id, "s": r})
            except Exception as e:  # network or API errors: show them and keep polling
                self.set_status(m, "down", f"{type(e).__name__}: {e}")
            time.sleep(max(1.0, m.interval - (time.monotonic() - t0)))

    def save_online(self):
        """Keep the online times across monitor restarts (keyed by label, since ids follow the config order)."""
        data = {x.label: x.online() for x in list(self.hosts) + self.meters}
        try:
            os.makedirs(os.path.dirname(ONLINE_FILE), exist_ok=True)
            with open(ONLINE_FILE + ".tmp", "w") as f:
                json.dump(data, f)
            os.replace(ONLINE_FILE + ".tmp", ONLINE_FILE)
        except OSError:
            pass

    def load_online(self):
        try:
            with open(ONLINE_FILE) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        for x in list(self.hosts) + self.meters:
            d = data.get(x.label)
            if isinstance(d, dict):
                x.up_since, x.last_up, x.boot = d.get("up_since"), d.get("last_up"), d.get("boot")
                x.resumed = True

    def keep_online(self, every=60):
        while True:
            time.sleep(every)
            self.save_online()

    def watchdog(self, stale):
        """Restart a sampler that has gone quiet (e.g. stuck on a hung mount or a dead link)."""
        while True:
            time.sleep(5)
            for h in self.hosts:
                if h.proc and h.proc.poll() is None and time.monotonic() - h.seen > stale:
                    self.set_status(h, "down", f"no data for {stale:.0f} s; restarting")
                    self.kill(h)

    @staticmethod
    def kill(h):
        if h.proc and h.proc.poll() is None:
            try:
                os.killpg(h.proc.pid, signal.SIGTERM)
            except OSError:
                pass

    def stop(self):
        self.save_online()
        if self.elog:
            self.elog.flush(everything=True)
        for h in self.hosts:
            self.kill(h)


def make_handler(hub):
    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # drop idle or stalled connections instead of holding a thread forever

        def log_message(self, *a):
            pass

        def send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self.send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/state":
                body = {"boot": BOOT_ID,
                        "hosts": [dict(h.info(), history=list(h.history), last=h.last) for h in hub.hosts],
                        "meters": [dict(m.info(), history=list(m.history), last=m.last) for m in hub.meters],
                        "energy": bool(hub.elog)}
                self.send(200, json.dumps(body, separators=(",", ":")).encode(), "application/json")
            elif path == "/api/stream":
                self.stream()
            elif path == "/api/energy" and hub.elog:
                try:
                    span = int(dict(p.partition("=")[::2] for p in urlsplit(self.path).query.split("&")).get("range", 86400))
                    self.reply(200, hub.elog.query(span, hub.energy["price"], hub.energy["currency"]))
                except ValueError as e:
                    self.reply(400, {"error": str(e)})
            elif m := re.fullmatch(r"/api/templog/(h\d+)", path):
                host = next((h for h in hub.hosts if h.id == m[1] and h.templog), None)
                if host is None:
                    return self.reply(404, {"error": "no temperature log for this host"})
                try:
                    span = int(dict(p.partition("=")[::2] for p in urlsplit(self.path).query.split("&")).get("range", 86400))
                    self.reply(200, host.templog.query(span))
                except ValueError as e:
                    self.reply(400, {"error": str(e)})
            else:
                self.send(404, b"not found", "text/plain")

        def reply(self, code, obj):
            self.send(code, json.dumps(obj).encode(), "application/json")

        def do_POST(self):
            m = re.fullmatch(r"/api/power/(h\d+)/(wake|off|sleep|cpu|gpu|umount)", self.path)
            host = next((h for h in hub.hosts if m and h.id == m[1]), None)
            if host is None:
                return self.reply(404, {"error": "no such host"})
            # A JSON content type forces a CORS preflight, which this server never grants, so other
            # web pages cannot post here; the Origin check covers browsers that send it anyway.
            origin = self.headers.get("Origin")
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json" or (
                    origin and urlsplit(origin).netloc != self.headers.get("Host")):
                return self.reply(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if 0 <= n <= 4096 else None
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self.reply(400, {"error": "bad request"})
            try:
                msg = host.power(m[2], body)
            except control.BadPassword as e:
                code, out = 403, {"error": str(e)}
            except (control.ControlError, ValueError, OSError) as e:
                code, out = 409, {"error": str(e)}
            else:
                code, out = 200, {"message": msg}
            print(f"power {m[2]} {host.label!r} from {self.client_address[0]}: {out.get('message') or out['error']}",
                  flush=True)
            self.reply(code, out)

        def stream(self):
            q = hub.subscribe()
            if q is None:
                self.send(503, b"too many viewers", "text/plain")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                # Once publish() has dropped this queue, end the response so the browser reconnects
                # and reloads /api/state instead of sitting on a frozen page.
                while hub.subscribed(q):
                    try:
                        msg = q.get(timeout=15)
                    except queue.Empty:
                        msg = b": keepalive\n\n"
                    self.wfile.write(msg)
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                hub.unsubscribe(q)

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", action="append",
                    help="'Label=local' or 'Label=user@host' (repeatable; overrides hosts.conf)")
    ap.add_argument("--hosts-file", default=HOSTS_CONF, help="default: hosts.conf next to server.py")
    ap.add_argument("--power-file", default=POWER_CONF, help="default: power.conf next to server.py")
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--interval", type=float, default=2.0, help="seconds between samples")
    ap.add_argument("--keep", type=int, default=60, help="minutes of history to keep")
    ap.add_argument("--tls-cert", help="serve HTTPS with this certificate (PEM); needs --tls-key")
    ap.add_argument("--tls-key", help="private key (PEM) for --tls-cert")
    args = ap.parse_args()
    if args.interval <= 0 or args.keep <= 0:
        ap.error("--interval and --keep must be > 0")
    if bool(args.tls_cert) != bool(args.tls_key):
        ap.error("--tls-cert and --tls-key go together")

    keep = max(1, int(args.keep * 60 / args.interval))
    specs = args.host or load_hosts(args.hosts_file) or DEFAULT_HOSTS
    if any("=" not in s for s in specs):
        ap.error("--host expects 'Label=target'")
    hosts = [Host(i, spec, args.interval, keep) for i, spec in enumerate(specs)]
    econf = load_energy_conf(args.power_file)
    hub = Hub(hosts, load_meters(args.power_file, args.keep), energylog.EnergyLog(ENERGY_DIR, econf["keep_days"]))
    hub.energy = econf
    threading.Thread(target=hub.elog.run, daemon=True).start()
    hub.load_online()
    threading.Thread(target=hub.keep_online, daemon=True).start()
    for h in hosts:
        threading.Thread(target=hub.run, args=(h,), daemon=True).start()
    for m in hub.meters:
        threading.Thread(target=hub.run_meter, args=(m,), daemon=True).start()
    for h in hosts:  # read the logs once now, so opening the section later is instant
        if h.templog:
            threading.Thread(target=h.templog.query, args=(max(templog.RANGES),), daemon=True).start()
    threading.Thread(target=hub.watchdog, args=(max(30.0, 5 * args.interval),), daemon=True).start()

    srv = ThreadingHTTPServer((args.bind, args.port), make_handler(hub))
    srv.daemon_threads = True
    scheme = "http"
    if args.tls_cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(os.path.expanduser(args.tls_cert), os.path.expanduser(args.tls_key))
        # handshake in the handler thread, so a slow client cannot block accept()
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
        scheme = "https"

    def shutdown(*_):
        hub.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    names = [h.label for h in hosts] + [f"{m.label} (power)" for m in hub.meters]
    print(f"sysmon on {scheme}://{args.bind}:{args.port}  hosts: {', '.join(names)}", flush=True)
    try:
        srv.serve_forever()
    finally:
        hub.stop()


if __name__ == "__main__":
    main()
