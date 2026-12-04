#!/usr/bin/env python3
"""Sample a Synology NAS over SNMPv3 and print the same JSON lines as sampler.py.

Runs on the monitoring machine (not on the NAS):
  python3 snmp_sampler.py --conf ~/.config/sysmon/synology-snmp.conf --interval 2
The conf file holds host, user, auth_password, priv_password (SHA + AES only).
"""
import argparse
import configparser
import json
import os
import sys
import time

import snmp

SYS = "1.3.6.1.4.1.6574.1"            # SYNOLOGY-SYSTEM-MIB
DISK = "1.3.6.1.4.1.6574.2.1.1"       # SYNOLOGY-DISK-MIB diskTable
RAID = "1.3.6.1.4.1.6574.3.1.1"       # SYNOLOGY-RAID-MIB raidTable
SIO = "1.3.6.1.4.1.6574.101.1.1"      # SYNOLOGY-STORAGEIO-MIB
UCD_MEM, UCD_LOAD, UCD_CPU = "1.3.6.1.4.1.2021.4", "1.3.6.1.4.1.2021.10.1.3", "1.3.6.1.4.1.2021.11"
HR_STORAGE, HR_CPU = "1.3.6.1.2.1.25.2.3.1", "1.3.6.1.2.1.25.3.3.1.2"
IF_NAME, IF_IN, IF_OUT = "1.3.6.1.2.1.31.1.1.1.1", "1.3.6.1.2.1.31.1.1.1.6", "1.3.6.1.2.1.31.1.1.1.10"

DISK_STATUS = {1: "Normal", 2: "Initialized", 3: "Not initialized", 4: "System partition failed", 5: "Crashed"}
DISK_HEALTH = {1: "Normal", 2: "Warning", 3: "Critical", 4: "Failing"}
RAID_STATUS = {1: "Normal", 2: "Repairing", 3: "Migrating", 4: "Expanding", 5: "Deleting", 6: "Creating",
               7: "RaidSyncing", 8: "RaidParityChecking", 9: "RaidAssembling", 10: "Canceling",
               11: "Degraded", 12: "Crashed", 13: "DataScrubbing", 14: "RaidDeploying",
               15: "RaidUnDeploying", 16: "RaidMountCache", 17: "RaidUnmountCache",
               18: "RaidExpandingUnfinishedSHR", 19: "RaidConvertSHRToPool", 20: "RaidMigrateSHR1ToSHR2",
               21: "RaidUnknownStatus"}
# CPU counters (ssCpuRaw*): user, nice, system, idle, wait, kernel, interrupt, softirq
CPU_RAW = [f"{UCD_CPU}.{n}.0" for n in (50, 51, 52, 53, 54, 55, 56, 61)]


def s(v):
    return v.decode(errors="replace") if isinstance(v, bytes) else v


def table(client, base):
    """Walk a table into {row_index: {column: value}}."""
    rows = {}
    for oid, v in client.walk(base).items():
        col, idx = oid[len(base) + 1:].split(".", 1)
        rows.setdefault(idx, {})[int(col)] = s(v)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--conf", required=True)
    ap.add_argument("--interval", type=float, default=2.0)
    args = ap.parse_args()
    cp = configparser.ConfigParser(interpolation=None)
    with open(os.path.expanduser(args.conf)) as f:
        cp.read_string("[snmp]\n" + f.read())
    c = cp["snmp"]
    for k in ("auth_protocol", "priv_protocol"):
        if c.get(k, "").upper() not in ("", "SHA", "SHA1", "AES", "AES128"):
            sys.exit(f"{args.conf}: only SHA authentication and AES-128 privacy are supported")
    cl = snmp.SNMPv3(c["host"], c["user"], c["auth_password"], c["priv_password"], port=c.getint("port", 161))

    # Static parts, read once
    st = cl.get("1.3.6.1.2.1.1.5.0", f"{SYS}.5.1.0", f"{SYS}.5.3.0")
    host = s(st.get("1.3.6.1.2.1.1.5.0", c["host"]))
    model = " · ".join(x for x in (s(st.get(f"{SYS}.5.1.0", "")), s(st.get(f"{SYS}.5.3.0", ""))) if x)
    storage = {i: r for i, r in table(cl, HR_STORAGE).items()
               if str(r.get(3, "")).startswith("/volume") and "/@" not in r.get(3, "")}
    ifs = {i: n for i, n in ((o.rsplit(".", 1)[1], s(v)) for o, v in cl.walk(IF_NAME).items())
           if n.startswith("eth")}
    sio = {o.rsplit(".", 1)[1]: s(v) for o, v in cl.walk(f"{SIO}.2").items()}
    scalars = (CPU_RAW + [f"{UCD_MEM}.{n}.0" for n in (3, 4, 5, 6, 14, 15)]
               + [f"{UCD_LOAD}.{n}" for n in (1, 2, 3)]
               + ["1.3.6.1.2.1.25.1.1.0", "1.3.6.1.2.1.25.1.6.0"]
               + [f"{SYS}.{n}" for n in ("1.0", "2.0", "3.0", "4.1.0", "4.2.0", "5.4.0")])
    counters = ([f"{IF_IN}.{i}" for i in ifs] + [f"{IF_OUT}.{i}" for i in ifs]
                + [f"{SIO}.12.{i}" for i in sio] + [f"{SIO}.13.{i}" for i in sio])

    def poll():
        v = {}
        oids = scalars + counters
        for k in range(0, len(oids), 20):  # keep each request well under one UDP packet
            v.update(cl.get(*oids[k:k + 20]))
        return v

    prev, t_prev = poll(), time.monotonic()
    raw0, cpu = [prev.get(o, 0) for o in CPU_RAW], 0.0
    tick, nas, disks = 0, None, []
    while True:
        time.sleep(args.interval)
        cur, t_now = poll(), time.monotonic()
        dt = t_now - t_prev
        # snmpd refreshes these counters only every few seconds: keep the last value until they move
        raw1 = [cur.get(o, 0) for o in CPU_RAW]
        total = sum(raw1) - sum(raw0)
        if total > 0:
            idle = (raw1[3] - raw0[3]) + (raw1[4] - raw0[4])
            cpu, raw0 = round(100.0 * (1 - idle / total), 1), raw1
        kb = lambda n: int(cur.get(f"{UCD_MEM}.{n}.0", 0)) * 1024
        mem_total, free, buffers, cached = kb(5), kb(6), kb(14), kb(15)
        rate = lambda o: max(0, round((cur.get(o, 0) - prev.get(o, 0)) / dt)) if o in prev and o in cur else 0

        if tick % 15 == 0:  # slow-changing tables
            cores = [int(v) for v in cl.walk(HR_CPU).values()]
            drives = table(cl, DISK)
            raids = table(cl, RAID)
            sizes = cl.get(*[f"{HR_STORAGE}.{n}.{i}" for i in storage for n in (4, 5, 6)]) if storage else {}
            disks = []
            for i, r in storage.items():
                unit = sizes.get(f"{HR_STORAGE}.4.{i}", 0)
                disks.append({"mount": r[3], "total": sizes.get(f"{HR_STORAGE}.5.{i}", 0) * unit,
                              "used": sizes.get(f"{HR_STORAGE}.6.{i}", 0) * unit})
            temps = [d.get(6) for d in drives.values() if isinstance(d.get(6), int) and d.get(6) > 0]
            nas = {
                "drives": [{"name": d.get(12) or d.get(2), "model": d.get(3), "role": d.get(7), "temp": d.get(6),
                            "status": DISK_STATUS.get(d.get(5), str(d.get(5))),
                            "health": DISK_HEALTH.get(d.get(13), None),
                            "life": d.get(11) if isinstance(d.get(11), int) and d.get(11) >= 0 else None}
                           for d in drives.values()],
                "raids": [{"name": r.get(2), "status": RAID_STATUS.get(r.get(3), str(r.get(3))),
                           "total": r.get(5), "free": r.get(4)} for r in raids.values()],
            }
            disk_temp = max(temps) if temps else None
        ok = lambda n: {1: "Normal", 2: "Failed"}.get(cur.get(f"{SYS}.{n}"), "Unknown")
        nas.update(system=ok("1.0"), power=ok("3.0"), system_fan=ok("4.1.0"), cpu_fan=ok("4.2.0"),
                   update_available=cur.get(f"{SYS}.5.4.0") == 1)
        sample = {
            "host": host, "ts": time.time(), "cpu_model": model, "ncpu": len(cores) or 1,
            "uptime": cur.get("1.3.6.1.2.1.25.1.1.0", 0) / 100,
            "cpu": cpu, "cores": [float(x) for x in cores],
            "load": [float(s(cur.get(f"{UCD_LOAD}.{n}", b"0"))) for n in (1, 2, 3)],
            "mem": {"total": mem_total, "used": max(0, mem_total - free - buffers - cached),
                    "avail": free + buffers + cached, "cache": buffers + cached,
                    "swap_total": kb(3), "swap_used": max(0, kb(3) - kb(4))},
            "temp": {"cpu": None, "nvme": None, "system": cur.get(f"{SYS}.2.0"), "disk": disk_temp},
            "gpus": [],
            "disk_io": {sio[i]: [rate(f"{SIO}.12.{i}"), rate(f"{SIO}.13.{i}")] for i in sio},
            "net_io": {ifs[i]: [rate(f"{IF_IN}.{i}"), rate(f"{IF_OUT}.{i}")] for i in ifs},
            "procs_cpu": [], "procs_mem": [], "nproc": cur.get("1.3.6.1.2.1.25.1.6.0", 0),
            "disks": disks, "nas": nas,
        }
        sys.stdout.write(json.dumps(sample, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        prev, t_prev = cur, t_now
        tick += 1


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    except snmp.SNMPError as e:
        sys.exit(f"snmp: {e}")
