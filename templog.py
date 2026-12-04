"""Reads the daily sensor logs written by a temperature logger and returns them bucketed for the page.

Expects one CSV per day named hwlog-YYYYMMDD.csv with a header row; the columns used are time
(YYYY-MM-DD HH:MM:SS, local), hot_core_c, pkg_c, pkg_w, core_thr, pkg_thr (CPU thermal-throttle
counters, cumulative since boot), gpu_c and gpu_w. Missing columns or empty values are skipped.

Each file is parsed once into 5-minute buckets and cached; on later calls only the lines appended
since then are read, so a refresh costs a few hundred lines. Stdlib only.
"""
import glob
import os
import re
import threading
import time

BASE = 300                                     # seconds per cached bucket
RANGES = {86400: 300, 7 * 86400: 1800, 30 * 86400: 7200}   # range -> display bucket
HOT = 85.0                                     # °C counted as "hot" (the page turns amber here too)
FILE = re.compile(r"hwlog-(\d{8})\.csv$")
FIELDS = ("cpu", "cpu_pkg", "cpu_w", "gpu", "gpu_w")
COLUMNS = {"cpu": "hot_core_c", "cpu_pkg": "pkg_c", "cpu_w": "pkg_w", "gpu": "gpu_c", "gpu_w": "gpu_w"}


def _num(s):
    try:
        return float(s)
    except ValueError:
        return None


def _bucket():
    b = {"n": 0, "secs": 0.0, "cpu_hot": 0.0, "gpu_hot": 0.0, "thr_core": 0, "thr_pkg": 0}
    for f in FIELDS:
        b[f + "_max"], b[f + "_sum"], b[f + "_n"], b[f + "_at"] = None, 0.0, 0, None
    return b


def _merge(into, b):
    for k in ("n", "secs", "cpu_hot", "gpu_hot", "thr_core", "thr_pkg"):
        into[k] += b[k]
    for f in FIELDS:
        into[f + "_sum"] += b[f + "_sum"]
        into[f + "_n"] += b[f + "_n"]
        if b[f + "_max"] is not None and (into[f + "_max"] is None or b[f + "_max"] > into[f + "_max"]):
            into[f + "_max"], into[f + "_at"] = b[f + "_max"], b[f + "_at"]


class _File:
    def __init__(self, path):
        self.path, self.offset, self.cols, self.buckets = path, 0, None, {}
        self.prev_t = self.prev_thr = None
        self.midnight = {}

    def update(self):
        size = os.path.getsize(self.path)
        if size < self.offset:                  # rewritten: start over
            self.__init__(self.path)
        if size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        end = data.rfind(b"\n") + 1             # only whole lines; a half-written one waits for the next call
        self.offset += end
        for line in data[:end].decode(errors="replace").splitlines():
            row = line.rstrip("\r").split(",")
            if row[0] == "time":
                self.cols = {name: i for i, name in enumerate(row)}
                continue
            if self.cols:
                self._add(row)

    def _ts(self, s):
        day = s[:10]
        if day not in self.midnight:
            self.midnight[day] = time.mktime(time.strptime(day, "%Y-%m-%d"))
        return self.midnight[day] + int(s[11:13]) * 3600 + int(s[14:16]) * 60 + int(s[17:19])

    def _add(self, row):
        try:
            t = self._ts(row[0])
        except (ValueError, IndexError):
            return
        get = lambda name: _num(row[self.cols[name]]) if name in self.cols and self.cols[name] < len(row) else None
        dt = min(max(t - self.prev_t, 0), 30) if self.prev_t is not None else 0  # time this sample stands for
        self.prev_t = t
        key = int(t // BASE * BASE)
        b = self.buckets.get(key)
        if b is None:
            b = self.buckets[key] = _bucket()
        b["n"] += 1
        b["secs"] += dt
        vals = {f: get(c) for f, c in COLUMNS.items()}
        for f, v in vals.items():
            if v is None:
                continue
            b[f + "_sum"] += v
            b[f + "_n"] += 1
            if b[f + "_max"] is None or v > b[f + "_max"]:
                b[f + "_max"], b[f + "_at"] = v, t
        if vals["cpu"] is not None and vals["cpu"] >= HOT:
            b["cpu_hot"] += dt
        if vals["gpu"] is not None and vals["gpu"] >= HOT:
            b["gpu_hot"] += dt
        thr = (get("core_thr"), get("pkg_thr"))
        if self.prev_thr and None not in thr and None not in self.prev_thr:
            for k, now, before in (("thr_core", thr[0], self.prev_thr[0]), ("thr_pkg", thr[1], self.prev_thr[1])):
                b[k] += int(now - before if now >= before else now)   # counters restart at reboot
        self.prev_thr = thr


class TempLog:
    def __init__(self, directory):
        self.dir = os.path.expanduser(directory)
        self.files, self.lock = {}, threading.Lock()

    def _refresh(self):
        paths = {p for p in glob.glob(os.path.join(self.dir, "hwlog-*.csv")) if FILE.search(p)}
        for p in set(self.files) - paths:       # deleted by the logger's own clean-up
            del self.files[p]
        for p in sorted(paths):
            f = self.files.get(p) or self.files.setdefault(p, _File(p))
            try:
                f.update()
            except OSError:
                pass

    def query(self, span, now=None):
        if span not in RANGES:
            raise ValueError("range must be one of " + ", ".join(map(str, RANGES)))
        step, now = RANGES[span], now or time.time()
        t0 = now - span
        with self.lock:
            self._refresh()
            base = [(t, b) for f in self.files.values() for t, b in f.buckets.items() if t + BASE > t0]
        if not base:
            return {"range": span, "step": step, "points": [], "summary": None, "daily": [], "dir_ok": os.path.isdir(self.dir)}
        groups, days, total = {}, {}, _bucket()
        for t, b in base:
            _merge(groups.setdefault(t // step * step, _bucket()), b)
            _merge(days.setdefault(time.strftime("%Y-%m-%d", time.localtime(t)), _bucket()), b)
            _merge(total, b)
        avg = lambda b, f: round(b[f + "_sum"] / b[f + "_n"], 1) if b[f + "_n"] else None
        mx = lambda b, f: None if b[f + "_max"] is None else round(b[f + "_max"], 1)
        points = [{"ts": t + step / 2, "cpu": mx(b, "cpu"), "gpu": mx(b, "gpu"), "cpu_avg": avg(b, "cpu"),
                   "gpu_avg": avg(b, "gpu"), "cpu_w": mx(b, "cpu_w"), "gpu_w": mx(b, "gpu_w"),
                   "thr": b["thr_core"] + b["thr_pkg"]} for t, b in sorted(groups.items())]
        daily = [{"day": d, "cpu": mx(b, "cpu"), "cpu_avg": avg(b, "cpu"), "gpu": mx(b, "gpu"), "gpu_avg": avg(b, "gpu"),
                  "gpu_w": mx(b, "gpu_w"), "cpu_hot": round(b["cpu_hot"]), "gpu_hot": round(b["gpu_hot"]),
                  "thr": b["thr_core"] + b["thr_pkg"], "hours": round(b["secs"] / 3600, 1)}
                 for d, b in sorted(days.items(), reverse=True)]
        summary = {"cpu": {"max": mx(total, "cpu"), "at": total["cpu_at"], "avg": avg(total, "cpu")},
                   "gpu": {"max": mx(total, "gpu"), "at": total["gpu_at"], "avg": avg(total, "gpu")},
                   "gpu_w": {"max": mx(total, "gpu_w"), "at": total["gpu_w_at"]},
                   "cpu_hot": round(total["cpu_hot"]), "gpu_hot": round(total["gpu_hot"]),
                   "thr_core": total["thr_core"], "thr_pkg": total["thr_pkg"],
                   "covered": round(total["secs"]), "first": min(t for t, _ in base), "hot": HOT}
        return {"range": span, "step": step, "points": points, "summary": summary, "daily": daily, "dir_ok": True}
