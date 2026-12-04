"""Read-only client for a Network UPS Tools (NUT) server, e.g. a Synology "network UPS server". Stdlib only."""
import socket

# ups.status flags -> label
FLAGS = {"OL": "on mains", "OB": "ON BATTERY", "LB": "LOW BATTERY", "CHRG": "charging", "DISCHRG": "discharging",
         "BYPASS": "bypass", "OVER": "OVERLOAD", "TRIM": "trimming voltage", "BOOST": "boosting voltage",
         "RB": "REPLACE BATTERY", "FSD": "FORCED SHUTDOWN", "OFF": "output off", "CAL": "calibrating"}


class NutError(Exception):
    pass


class NutUPS:
    def __init__(self, host, port=3493, ups="ups", nominal_watts=None, timeout=5):
        self.addr, self.ups, self.timeout = (host, port), ups, timeout
        self.nominal_watts = nominal_watts

    def variables(self):
        with socket.create_connection(self.addr, timeout=self.timeout) as s:
            f = s.makefile("rw", encoding="utf-8", errors="replace", newline="\n")
            f.write(f"LIST VAR {self.ups}\n")
            f.flush()
            out = {}
            for line in f:
                line = line.rstrip("\n")
                if line.startswith("ERR"):
                    raise NutError(line)
                if line.startswith("END LIST"):
                    break
                if line.startswith("VAR "):
                    _, _, rest = line.split(" ", 2)
                    name, _, value = rest.partition(" ")
                    out[name] = value.strip('"')
            else:
                raise NutError("connection closed before END LIST")
            f.write("LOGOUT\n")
            f.flush()
            return out

    def read(self):
        v = self.variables()

        def num(k):
            try:
                return float(v[k])
            except (KeyError, ValueError):
                return None

        flags = v.get("ups.status", "").split()
        r = {"online": True, "status": " ".join(flags), "status_text": ", ".join(FLAGS.get(x, x) for x in flags),
             "on_battery": "OB" in flags, "alarm": any(x in flags for x in ("OB", "LB", "OVER", "RB", "FSD")),
             "charge": num("battery.charge"), "load": num("ups.load"), "runtime": num("battery.runtime"),
             "input_voltage": num("input.voltage"), "output_voltage": num("output.voltage"),
             "frequency": num("input.frequency"), "temperature": num("ups.temperature")}
        watts = num("ups.realpower") or num("ups.power")
        if watts is None and r["load"] is not None and self.nominal_watts:
            watts = r["load"] / 100 * self.nominal_watts
            r["power_estimated"] = True
        r["power"] = watts
        return r
