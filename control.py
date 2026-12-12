"""Power control for monitored hosts: Wake-on-LAN, shutdown, and CPU clock / GPU power limits,
each with a password typed into the page.

Nothing here stores a password. Each request carries it; it is handed to sudo on stdin (locally or
over SSH) or to the Synology DSM login API (over verified HTTPS), then dropped. Stdlib only.
"""
import http.client
import json
import re
import shlex
import socket
import ssl
import subprocess
import urllib.parse

MAC = re.compile(r"[0-9a-f]{2}([:-]?[0-9a-f]{2}){5}", re.I)
DSM_AUTH_ERRORS = {401: "account disabled", 402: "permission denied", 403: "2-step verification code required",
                   404: "wrong 2-step verification code", 406: "2-step verification must be set up first",
                   407: "this address is blocked by DSM (too many failed logins)", 408: "password expired",
                   409: "password expired", 410: "password must be changed"}


class ControlError(Exception):
    pass


class BadPassword(ControlError):
    pass


def wake(mac, broadcast="255.255.255.255", port=9):
    """Send a Wake-on-LAN magic packet (three times, since UDP may drop one)."""
    if not MAC.fullmatch(mac):
        raise ValueError(f"not a MAC address: {mac!r}")
    packet = b"\xff" * 6 + bytes.fromhex(re.sub("[:-]", "", mac)) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            s.sendto(packet, (broadcast, port))


def sudo_run(target, password, argv, timeout=20):
    """Run argv as root on target ("local" or an SSH destination); the password reaches sudo on stdin only."""
    sudo = ["sudo", "-S", "-k", "-p", "", "--", *argv]
    cmd = sudo if target == "local" else ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                                          "--", target, shlex.join(sudo)]
    try:
        p = subprocess.run(cmd, input=password + "\n", capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ControlError("no answer from the machine")
    low = p.stderr.lower()
    if "incorrect password" in low or "try again" in low or "no password was provided" in low:
        raise BadPassword("wrong sudo password")
    if "not in the sudoers" in low or "not allowed to execute" in low:
        raise ControlError("this account may not use sudo")
    return p


def _last_line(p):
    lines = [l.strip() for l in (p.stdout + "\n" + p.stderr).splitlines() if l.strip()]
    return lines[-1] if lines else f"exit {p.returncode}"


def ssh_poweroff(target, password):
    """Run `sudo systemctl poweroff` on an SSH target."""
    p = sudo_run(target, password, ["systemctl", "poweroff"])
    if p.returncode == 0 or "closed by remote host" in p.stderr.lower():  # the link may drop as it goes down
        return "shutting down"
    raise ControlError(_last_line(p))


ONCE = "/run/systemd/sleep.conf.d/zz-sysmon-sleep-once.conf"


def ssh_suspend(target, password):
    """Put an SSH target to sleep once (systemctl suspend, started 3 s later so this SSH call returns first).

    Machines that block sleep in /etc/systemd/sleep.conf.d (AllowSuspend=no, e.g. DGX Spark) keep that
    block: a drop-in in /run (read after /etc, gone at reboot) allows this one sleep and is removed as
    soon as the machine wakes, or after 60 s if it never went down. So the machine never sleeps on idle.
    """
    # waits for the kernel's suspend counters to change (the system slept and woke), then drops the allowance
    after = ("s=/sys/power/suspend_stats; c() { echo $(( $(cat $s/success) + $(cat $s/fail) )); }; n=$(c); "
             f"systemctl suspend || {{ rm -f {ONCE}; exit 1; }}; i=0; "
             "while [ $i -lt 120 ] && [ $(c) -eq $n ]; do sleep 0.5; i=$((i+1)); done; "
             f"rm -f {ONCE}")
    script = (f"mkdir -p {ONCE.rsplit('/', 1)[0]} && printf '[Sleep]\\nAllowSuspend=yes\\n' > {ONCE} || exit 1; "
              "r=$(busctl call org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager "
              "CanSuspend 2>&1); case \"$r\" in *yes*) ;; "
              f"*) rm -f {ONCE}; echo \"this machine cannot sleep (logind CanSuspend: $r)\"; exit 3;; esac; "
              f"systemd-run --quiet --collect --on-active=3 sh -c {shlex.quote(after)} || {{ rm -f {ONCE}; exit 1; }}")
    p = sudo_run(target, password, ["sh", "-c", script])
    if p.returncode:
        raise ControlError(_last_line(p))
    return "going to sleep in 3 s"


def unmount_gone(target, password, mount):
    """Lazily unmount a filesystem whose drive was unplugged without unmounting (umount -l)."""
    if not mount.startswith("/") or mount == "/":
        raise ValueError(f"not a mount point: {mount!r}")
    p = sudo_run(target, password, ["umount", "-l", mount])
    if p.returncode:
        raise ControlError(_last_line(p))
    return f"{mount} unmounted"


def set_cpu_limit(target, password, khz):
    """Cap every core's clock at khz (0 = no cap: each core's own rated maximum). Lasts until reboot."""
    khz = int(khz)
    if khz and not 100_000 <= khz <= 10_000_000:
        raise ValueError(f"CPU limit out of range: {khz} kHz")
    # cores rated below the cap keep their own maximum; none goes below its minimum
    script = ("for p in /sys/devices/system/cpu/cpufreq/policy*; do m=$(cat $p/cpuinfo_max_freq); "
              f"n=$(cat $p/cpuinfo_min_freq); v={khz}; "
              'if [ $v -eq 0 ] || [ $v -gt $m ]; then v=$m; fi; if [ $v -lt $n ]; then v=$n; fi; '
              'echo $v > $p/scaling_max_freq || exit 1; done')
    p = sudo_run(target, password, ["sh", "-c", script])
    if p.returncode:
        raise ControlError(_last_line(p))
    return f"CPU limit set to {khz / 1e6:.1f} GHz" if khz else "CPU limit removed"


def set_gpu_power(target, password, index, watts):
    """Set an NVIDIA GPU's power limit (nvidia-smi -pl). Lasts until reboot or driver reload."""
    index, watts = int(index), int(watts)
    p = sudo_run(target, password, ["nvidia-smi", "-i", str(index), "-pl", str(watts)])
    if p.returncode:
        raise ControlError(_last_line(p))
    return f"GPU {index} power limit set to {watts} W"


class _HTTPS(http.client.HTTPSConnection):
    """HTTPS to an address while checking the certificate against another name (a NAS reached by its LAN IP)."""

    def __init__(self, host, port, cert_name, context, timeout):
        super().__init__(host, port, context=context, timeout=timeout)
        self.cert_name, self.ctx = cert_name, context

    def connect(self):
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self.ctx.wrap_socket(sock, server_hostname=self.cert_name)


def dsm_shutdown(url, account, password, otp="", cert_name=None, verify=True, timeout=15):
    """Log in to Synology DSM (an administrator account), request shutdown, log out."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        raise ValueError(f"DSM URL must be https://host:port, got {url!r}")
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE

    def call(params):
        conn = _HTTPS(u.hostname, u.port or 5001, cert_name or u.hostname, ctx, timeout)
        try:
            conn.request("POST", "/webapi/entry.cgi", urllib.parse.urlencode(params),
                         {"Content-Type": "application/x-www-form-urlencoded"})
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    try:
        r = call({"api": "SYNO.API.Auth", "version": "6", "method": "login", "account": account,
                  "passwd": password, "session": "sysmon", "format": "sid", **({"otp_code": otp} if otp else {})})
    except ssl.SSLError as e:
        raise ControlError(f"DSM certificate check failed: {e}")
    except (OSError, ValueError) as e:
        raise ControlError(f"cannot reach DSM: {e}")
    if not r.get("success"):
        code = r.get("error", {}).get("code")
        if code == 400:
            raise BadPassword("wrong DSM account or password")
        raise ControlError(DSM_AUTH_ERRORS.get(code, f"DSM login error {code}"))
    sid = r["data"]["sid"]
    try:
        r = call({"api": "SYNO.Core.System", "version": "1", "method": "shutdown", "_sid": sid})
    except (http.client.RemoteDisconnected, ConnectionError):
        return "shutdown sent (DSM closed the connection)"
    except (OSError, ValueError) as e:
        raise ControlError(f"DSM shutdown request failed: {e}")
    if r.get("success"):
        return "shutting down"
    code = r.get("error", {}).get("code")
    try:
        call({"api": "SYNO.API.Auth", "version": "6", "method": "logout", "session": "sysmon", "_sid": sid})
    except (OSError, ValueError):
        pass
    raise ControlError("DSM refused: this account is not an administrator" if code == 105
                       else f"DSM refused shutdown (error {code})")
