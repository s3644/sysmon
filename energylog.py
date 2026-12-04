"""Saved energy log: turns power readings (W) into energy (Wh) and keeps 5-minute totals on disk.

Every reading is integrated against the previous one from the same source (trapezoid rule; a gap
longer than the source's own limit counts as no data, never as energy). Totals go to one CSV per day,
energy-YYYYMMDD.csv, with rows  time,source,wh,secs,avg_w,max_w  where time is the start of the
5-minute slot (local, YYYY-MM-DD HH:MM). A slot can appear more than once (e.g. written at shutdown
and again after a restart); readers add the rows up. Stdlib only.
"""
import csv
import glob
import os
import re
import threading
import time

SLOT = 300
FILE = re.compile(r"energy-(\d{8})\.csv$")
HEADER = ["time", "source", "wh", "secs", "avg_w", "max_w"]
# range -> grouping of the bars
RANGES = {86400: "hour", 7 * 86400: "day", 30 * 86400: "day", 365 * 86400: "month"}
KEYS = {"hour": "%Y-%m-%d %H", "day": "%Y-%m-%d", "month": "%Y-%m"}


def _slot_start(ts):
    lt = time.localtime(ts)  # slots follow the local clock, so days start at local midnight
    return time.mktime(lt[:4] + (lt.tm_min // 5 * 5, 0) + lt[6:])


class _Slot:
    __slots__ = ("start", "wh", "secs", "wsecs", "max_w")

    def __init__(self, start):
        self.start, self.wh, self.secs, self.wsecs, self.max_w = start, 0.0, 0.0, 0.0, None

    def row(self, source):
        return [time.strftime("%Y-%m-%d %H:%M", time.localtime(self.start)), source, f"{self.wh:.4f}",
                f"{self.secs:.1f}", f"{self.wsecs / self.secs:.1f}" if self.secs else "", "" if self.max_w is None else f"{self.max_w:.1f}"]


class EnergyLog:
    def __init__(self, directory, keep_days=400):
        self.dir, self.keep_days = directory, keep_days
        self.lock = threading.Lock()
        self.prev, self.open, self.kinds = {}, {}, {}  # source -> last (ts, W) / slot being filled / "meter"|"gpu"
        self.cache = {}  # path -> (size, rows)
        os.makedirs(self.dir, exist_ok=True)

    # ----- writing -----
    def add(self, source, watts, kind, max_gap, ts=None):
        """Record one power reading; energy since the source's previous reading goes into the current slot."""
        ts = ts or time.time()
        with self.lock:
            self.kinds[source] = kind
            prev, self.prev[source] = self.prev.get(source), (ts, watts)
            if watts is None or prev is None or prev[1] is None or not 0 < ts - prev[0] <= max_gap:
                return
            dt, mean = ts - prev[0], (watts + prev[1]) / 2
            start = _slot_start(ts)
            s = self.open.get(source)
            if s is None or s.start != start:
                if s is not None:
                    self._write([(source, s)])
                s = self.open[source] = _Slot(start)
            s.wh += mean * dt / 3600
            s.secs += dt
            s.wsecs += mean * dt
            s.max_w = watts if s.max_w is None else max(s.max_w, watts, prev[1])

    def flush(self, everything=False):
        """Write finished slots (all slots, partial ones too, when everything=True, e.g. at shutdown)."""
        now_slot = _slot_start(time.time())
        with self.lock:
            done = [(src, s) for src, s in self.open.items() if everything or s.start < now_slot]
            for src, _ in done:
                del self.open[src]
            self._write(done)

    def _write(self, items):
        by_day = {}
        for src, s in items:
            if s.secs > 0:
                by_day.setdefault(time.strftime("%Y%m%d", time.localtime(s.start)), []).append(s.row(src))
        for day, rows in by_day.items():
            path = os.path.join(self.dir, f"energy-{day}.csv")
            try:
                new = not os.path.exists(path)
                with open(path, "a", newline="") as f:
                    w = csv.writer(f)
                    if new:
                        w.writerow(HEADER)
                    w.writerows(rows)
            except OSError:
                pass

    def prune(self):
        cut = time.strftime("%Y%m%d", time.localtime(time.time() - self.keep_days * 86400))
        for p in glob.glob(os.path.join(self.dir, "energy-*.csv")):
            m = FILE.search(p)
            if m and m[1] < cut:
                try:
                    os.remove(p)
                except OSError:
                    pass

    def run(self, every=60):
        while True:
            time.sleep(every)
            self.flush()
            self.prune()

    # ----- reading -----
    def _rows(self, path):
        size = os.path.getsize(path)
        hit = self.cache.get(path)
        if hit and hit[0] == size:
            return hit[1]
        rows = []
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                try:
                    ts = time.mktime(time.strptime(r["time"], "%Y-%m-%d %H:%M"))
                    rows.append((ts, r["source"], float(r["wh"]), float(r["secs"]),
                                 float(r["max_w"]) if r.get("max_w") else None))
                except (ValueError, KeyError, TypeError):
                    continue
        self.cache[path] = (size, rows)
        return rows

    def query(self, span, price=None, currency=""):
        if span not in RANGES:
            raise ValueError("range must be one of " + ", ".join(map(str, RANGES)))
        group, now = RANGES[span], time.time()
        t0 = self.range_start(group, span, now)
        first_day = time.strftime("%Y%m%d", time.localtime(t0))
        with self.lock:
            paths = sorted(p for p in glob.glob(os.path.join(self.dir, "energy-*.csv"))
                           if (m := FILE.search(p)) and m[1] >= first_day)
            rows = [r for p in paths for r in self._rows(p) if r[0] >= t0]
            rows += [(s.start, src, s.wh, s.secs, s.max_w) for src, s in self.open.items() if s.start >= t0 and s.secs]
            kinds = dict(self.kinds)
            self.cache = {p: v for p, v in self.cache.items() if os.path.exists(p)}
        groups, totals = {}, {}
        today, month = time.strftime("%Y-%m-%d"), time.strftime("%Y-%m")
        for ts, src, wh, secs, mx in rows:
            key = time.strftime(KEYS[group], time.localtime(ts))
            g = groups.setdefault(key, {})
            g[src] = g.get(src, 0.0) + wh
            t = totals.setdefault(src, {"wh": 0.0, "secs": 0.0, "max_w": None, "max_at": None, "first": ts})
            t["wh"] += wh
            t["secs"] += secs
            t["first"] = min(t["first"], ts)
            if mx is not None and (t["max_w"] is None or mx > t["max_w"]):
                t["max_w"], t["max_at"] = mx, ts
        sources = sorted(totals, key=lambda s: (kinds.get(s, "gpu" if s.endswith(" GPU") else "meter") != "meter", s))
        out = {"range": span, "group": group, "price": price, "currency": currency,
               "sources": [{"key": s, "kind": kinds.get(s, "gpu" if s.endswith(" GPU") else "meter")} for s in sources],
               "groups": [{"key": k, "wh": {s: round(v, 2) for s, v in g.items()}} for k, g in sorted(groups.items())],
               "summary": {s: {"kwh": round(t["wh"] / 1000, 3), "avg_w": round(t["wh"] * 3600 / t["secs"], 1) if t["secs"] else None,
                               "max_w": t["max_w"], "max_at": t["max_at"], "hours": round(t["secs"] / 3600, 1),
                               "first": t["first"]} for s, t in totals.items()}}
        out["today"], out["month"] = self.period_totals(today, month)  # for the tiles, whatever the range
        return out

    @staticmethod
    def range_start(group, span, now):
        """Start of the first whole bar: 24 hourly bars, 7 or 30 daily bars (today included), 12 monthly bars."""
        lt = time.localtime(now)
        if group == "hour":
            return time.mktime(lt[:3] + (lt.tm_hour, 0, 0, 0, 0, -1)) - 23 * 3600
        if group == "day":
            first = time.localtime(now - (span // 86400 - 1) * 86400)
            return time.mktime(first[:3] + (0, 0, 0, 0, 0, -1))
        y, m = divmod(lt.tm_year * 12 + lt.tm_mon - 1 - 11, 12)
        return time.mktime((y, m + 1, 1, 0, 0, 0, 0, 0, -1))

    def period_totals(self, today, month):
        """kWh per source for today and for this calendar month."""
        first = month.replace("-", "") + "01"
        with self.lock:
            paths = sorted(p for p in glob.glob(os.path.join(self.dir, "energy-*.csv"))
                           if (m := FILE.search(p)) and m[1] >= first)
            rows = [r for p in paths for r in self._rows(p)]
            rows += [(s.start, src, s.wh, s.secs, s.max_w) for src, s in self.open.items() if s.secs]
        t, m = {}, {}
        for ts, src, wh, *_ in rows:
            day = time.strftime("%Y-%m-%d", time.localtime(ts))
            if day.startswith(month):
                m[src] = m.get(src, 0.0) + wh
            if day == today:
                t[src] = t.get(src, 0.0) + wh
        return ({s: round(v / 1000, 3) for s, v in t.items()}, {s: round(v / 1000, 3) for s, v in m.items()})
