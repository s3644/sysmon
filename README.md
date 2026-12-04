# sysmon — live resource monitor for a few Linux machines

A small web dashboard that shows live CPU, RAM, NVIDIA GPU, disk, network and
process use for one or more Linux machines side by side. It updates every 2 seconds.

- **No dependencies.** It uses only the Python 3 standard library. The page is a
  single HTML file with canvas charts and no external libraries.
- **Agentless.** For remote machines the server pipes `sampler.py` over SSH
  (`ssh host python3 - < sampler.py`), so nothing is installed on them.
- **Handles unified-memory GPUs** (e.g. NVIDIA GB10 / DGX Spark), where
  `nvidia-smi` reports no separate VRAM figures.

Tested on Ubuntu 24.04 (x86_64 and aarch64) with Python 3.12.

## Quick start

```bash
git clone https://github.com/s3644/sysmon.git
cd sysmon
python3 server.py            # then open http://127.0.0.1:8765
```

To add remote machines, list them in `hosts.conf`:

```bash
cp hosts.example.conf hosts.conf   # then edit
```

```ini
# Label=target   ("local", or an SSH destination: user@host or a ~/.ssh/config alias)
Workstation=local
GPU server=user@gpu-server.local
```

Every remote host needs:
- passwordless (key-based) SSH from the machine running the server
- `python3` (3.8 or newer)
- `nvidia-smi` on the PATH, for GPU figures (optional)

## Running it in the background

`bin/sysmon` is a small start/stop wrapper:

```bash
bin/sysmon start      # start detached; log in run/sysmon.log
bin/sysmon status
bin/sysmon log
bin/sysmon restart
bin/sysmon stop
```

To call it as plain `sysmon`, link it onto your PATH:
`ln -s "$PWD/bin/sysmon" ~/.local/bin/sysmon`.

Extra arguments (`bin/sysmon start --port 9000`) apply only to that start. To
keep them across restarts, set `SYSMON_ARGS` in `sysmon.env` (see below).

It does not start on boot. To start it on boot, use a systemd user service or
an `@reboot` crontab entry.

### Sharing on the LAN

By default the server listens on `127.0.0.1` only. To let other computers open
the page:

```bash
cp sysmon.example.env sysmon.env      # sets SYSMON_BIND=0.0.0.0; optional SYSMON_ARGS
bin/sysmon restart                    # then open http://<this-machine-ip>:8765
```

A `SYSMON_BIND=...` given on the command line overrides `sysmon.env`.

There is **no login**. Anyone who can reach the port sees host names, user names
and full process command lines, which can include file paths and any secrets
passed as arguments. Expose it only on a trusted network, or put it behind a
reverse proxy with authentication. The page can change nothing on the machines
except through the optional power buttons (below), and turning a machine off
always needs that machine's password.

## Options

```text
python3 server.py [--host 'Label=target' ...] [--hosts-file PATH] [--power-file PATH]
                  [--bind ADDR] [--port 8765] [--interval 2] [--keep 60]
                  [--tls-cert CERT.pem --tls-key KEY.pem]
```

| Option | Default | Meaning |
|---|---|---|
| `--host` | — | Add a host; repeatable. Overrides `hosts.conf` |
| `--hosts-file` | `hosts.conf` next to `server.py` | Host list file; without one, only the local machine is shown |
| `--power-file` | `power.conf` next to `server.py` | Power meter config (optional) |
| `--bind` | `127.0.0.1` | Listen address |
| `--port` | `8765` | Listen port |
| `--interval` | `2` | Seconds between samples |
| `--keep` | `60` | Minutes of history kept in memory |
| `--tls-cert`, `--tls-key` | — | Serve HTTPS instead of HTTP (PEM files; a self-signed certificate works) |

`bin/sysmon` passes `$SYSMON_ARGS` and any extra arguments to `server.py`.

## UPS via NUT (optional)

A UPS shared by a Network UPS Tools server gets a card above the machines. It
shows status (on mains / **on battery**), battery %, load %, input and output
voltage, UPS temperature, and runtime if the UPS reports it. When the UPS is on
battery or raises another alarm, the browser tab title changes to a warning. A
Synology NAS with the UPS on its USB port can be the NUT server:

1. DSM → **Control Panel → Hardware & Power → UPS**: enable UPS support and
   **Enable network UPS server**.
2. **Permitted DiskStation Devices**: add the IP of the machine running sysmon.
3. Add a `[section]` with `type = nut` to `power.conf` (see `power.example.conf`).

Reading needs no login, and sysmon never sends commands to the UPS. Set
`nominal_watts` to the watt rating printed on the UPS label to show an
approximate output power (load % × rating).

## Synology (or other SNMPv3 device) as a machine card (optional)

`snmp_sampler.py` polls a device over SNMPv3 from the monitoring machine and
produces the same data as `sampler.py`, so it gets a normal machine card. For a
Synology it shows CPU, RAM, volumes, disk and network I/O, and a **NAS health**
section with system, power and fan status, pool and volume status, and each
drive's temperature and health. No account with shell access is needed on the
NAS.

1. DSM → **Control Panel → Terminal & SNMP → SNMP**: enable **SNMPv3** with
   SHA authentication and AES privacy (leave SNMPv1/v2c off).
2. Copy `snmp.example.conf` somewhere private (e.g. `~/.config/sysmon/nas.conf`),
   fill it in, and `chmod 600` it.
3. Add a line to `hosts.conf`: `NAS=snmp:~/.config/sysmon/nas.conf`.

This needs the Python `cryptography` package for AES (`python3-cryptography` on
Debian/Ubuntu). Everything else is standard library. Only authPriv with SHA-1 and
AES-128 is implemented.

## Wake and turn off (optional)

Add options after the target in `hosts.conf` to give a card **Wake** and **Turn off** buttons:

```text
GPU server=user@gpu-server.local wake=aa:bb:cc:dd:ee:ff wake_via=192.168.1.255 off=ssh
NAS=snmp:~/.config/sysmon/nas.conf wake=aa:bb:cc:dd:ee:01 off=dsm:https://192.168.1.10:5001 cert_name=nas.example.com
```

| Option | Meaning |
|---|---|
| `wake=<MAC>` | Wake sends a Wake-on-LAN magic packet to this MAC (enabled while the card is not live) |
| `wake_via=<address>` | Broadcast address for the packet (default `255.255.255.255`; use the LAN's, e.g. `192.168.1.255`, on a machine with several networks) |
| `off=ssh` | Turn off asks for the **sudo password** of the SSH account and runs `sudo systemctl poweroff` over SSH |
| `sleep=ssh` | **Sleep** asks for the sudo password and suspends the machine once (`systemctl suspend`, 3 s later), even if suspend is otherwise blocked; idle sleep stays off. For machines that can wake from sleep but not from power-off |
| `off=dsm:https://host:port` | Turn off asks for a **Synology DSM administrator** account and password (and a 2-step code if the account uses one), then calls DSM's shutdown API |
| `cert_name=<name>` | Name to check the DSM HTTPS certificate against when the URL uses an IP address |

How the passwords are handled:

- **Never stored.** The password travels with the one request, goes to `sudo` on its
  standard input (never on a command line) or to the DSM login over certificate-checked
  HTTPS, and is then dropped. The server log records who asked and the outcome, never the password.
- **Lockout:** five wrong passwords in a row lock that machine's Turn off for five minutes.
- **Only from the page itself.** Requests must be JSON from the page's own origin, so
  other web sites cannot trigger them.
- **Plain HTTP sends the password unencrypted** across your network. The popup warns about
  this; serve HTTPS with `--tls-cert`/`--tls-key` (e.g. in `SYSMON_ARGS`) to avoid it.

### CPU clock and GPU power limits

Add `limits=sudo` to a local or SSH host to put a **Limit** button on its CPU and GPU boxes:

```text
Workstation=local limits=sudo
```

- **CPU:** caps every core's maximum clock (`scaling_max_freq`, any cpufreq driver). Cores rated
  below the cap keep their own maximum; "No limit" restores each core's rated maximum.
- **GPU:** sets an NVIDIA GPU's power limit (`nvidia-smi -pl`) within the range the driver
  reports; "Default" restores the factory value. The button appears only when the GPU reports
  that range (some GPUs, e.g. unified-memory ones, do not).
- Each change asks for the machine's **sudo password**, handled as for Turn off (never stored,
  same lockout), and is checked against the range the machine itself last reported.
- Limits last until the machine restarts.

### Page tabs

Add `tab=<Name>` to a host to show it on its own tab at the top of the page (underscores
become spaces, e.g. `tab=Office_server`). Hosts without it, and the power meters and energy
log, stay on the first tab, **Lab**. With only one tab the bar is hidden. Each tab carries a
dot: green when all its machines are live, amber while one is connecting, red when one is
down. The open tab is remembered and can be bookmarked (`#Office%20server`).

### Saved temperature log

If a logger on the monitor's own machine writes one CSV per day, add `templog=<dir>` to the
local host and its card gets a collapsible **Temperature log** section:

```text
Workstation=local limits=sudo templog=~/logs
```

- Files must be named `hwlog-YYYYMMDD.csv` with a header row. The columns used are `time`
  (`YYYY-MM-DD HH:MM:SS`, local), `hot_core_c`, `pkg_c`, `pkg_w`, `core_thr` and `pkg_thr`
  (the kernel's cumulative `thermal_throttle` counters), `gpu_c` and `gpu_w`; others are ignored.
- The section shows 24 h, 7 days or 30 days: peak CPU (hottest core) and GPU temperature and
  power per 5 min / 30 min / 2 h, the time spent at 85 °C or more, CPU heat-throttle events
  (increases of the counters, which restart at boot), and a by-day table.
- `templog.py` reads each file once and then only the lines added since; the server never
  writes or deletes the files (keeping and pruning them is the logger's job).

Sleep works only when ordered; it never makes a machine sleep on idle. Some systems
block suspend on purpose (NVIDIA DGX Spark ships `nvidia-no-systemd-suspend`, which sets
`AllowSuspend=no` in `/etc/systemd/sleep.conf.d/` so headless units do not put themselves
to sleep). Sleep leaves that block in place: it writes a one-time allowance to
`/run/systemd/sleep.conf.d/zz-sysmon-sleep-once.conf` (read after `/etc`, wiped at
reboot), suspends, and deletes the allowance as soon as the machine wakes (or after 60 s
if it never went down). Nothing needs to be set up on the machine.

Wake-on-LAN must also be enabled on the machine: in the firmware (BIOS/UEFI), and for
Linux in the network settings (`nmcli c modify <conn> 802-3-ethernet.wake-on-lan magic`).
On a Synology: Control Panel → Hardware & Power → General → Enable WOL on LAN 1. The
machine that runs `server.py` has no Turn off button, because nothing could wake it again.

## Power meter (optional): Tuya smart plug

If the machines share a power strip or UPS plugged into a Tuya / Smart Life
energy-monitoring plug, the page can show a **Power** panel above them. It shows
total watts, voltage, current, energy used since the server started, and how much
of the total the GPUs draw (from `nvidia-smi`).

There are two ways to read the plug. Both are **read-only**: nothing in this program
can switch a plug.

- **Over the LAN (`type = tuya-local`, recommended).** The server talks to the plug
  directly (Tuya protocol 3.3, 3.4 or 3.5, detected automatically), every 5 s by
  default. No internet, no cloud quota, no expiry. Before each reading it asks the
  plug to re-measure, because a plain query returns the plug's last stored values.
  It needs the plug's **local key**, fetched once from the Tuya IoT platform (steps
  1–3 below, then **Cloud → API Explorer → Device Management → Get device details**),
  and a fixed IP for the plug (a DHCP reservation in the router). Re-pairing the
  plug in the app changes the key.
- **Through Tuya Cloud (`type = tuya-cloud`).** Needs internet and an IoT Core
  subscription; readings every 30 s by default.

One-time setup (the cloud project is needed for both, to get the device ID and key):

1. Create a free account at [iot.tuya.com](https://iot.tuya.com).
2. Create a project under **Cloud → Development** (type *Smart Home*). Choose the
   data centre that serves your Smart Life app account's country.
3. In the project, go to **Devices → Link App Account** and scan the QR code with
   the Smart Life / Tuya Smart app (**Me** → scan icon). The plug then appears
   under **All Devices**; copy its **Device ID**.
4. Copy the **Access ID** and **Access Secret** from the project's **Overview**.
5. Create the config and keep it private:

   ```bash
   cp power.example.conf power.conf
   chmod 600 power.conf
   # fill in access_id, access_secret, device_id, endpoint
   bin/sysmon restart
   ```

Endpoints: `cn`, `us`, `us-e`, `eu`, `eu-w`, `in`, `sg`, or a full `https://` URL.

Notes:

- Cloud: each poll is one API call (the online flag adds one call every 5 minutes).
  Check your project's API quota on iot.tuya.com before lowering `interval`.
- Cloud: Tuya's free IoT Core trial has a request quota and must be renewed from
  time to time. When it runs out, the panel shows the API error; LAN mode avoids this.
- The energy figure is integrated from the power readings by this server. It
  resets when the server restarts and is not a billing-grade meter.
- `power.conf` is git-ignored. It is read only by the server and never sent to
  the page.

## Energy log

The server turns every power reading into energy and keeps it in `run/energy/`
(git-ignored), one CSV per day (`energy-YYYYMMDD.csv`, 5-minute totals per source), for
400 days by default. Sources: each power meter that reports watts (plug, or a UPS with
`nominal_watts`), and each machine's GPUs as reported by `nvidia-smi`. Energy between two
readings uses the trapezoid rule; a gap longer than five intervals counts as no data, not as
energy.

The **Energy log** card shows today's and this month's kWh per source, and a collapsible
history: kWh per hour (24 h), per day (7 or 30 days) or per month (12 months) as bars, with
average and peak watts and a table. Add an `[energy]` section to `power.conf` for cost:

```ini
[energy]
price_per_kwh = 4.2
currency = THB
keep_days = 400
```

GPU energy is part of the plug's total (the plug feeds everything behind it), so the cost is
worked out from meters only.

## What the page shows

For each machine:

| Section | Contents |
|---|---|
| Tiles | Three groups. **CPU:** model, usage, clock (mean GHz, fastest core, rated max, or the cap when one is set), temperature. **GPU:** model, usage and clock, temperature, VRAM, power vs limit. Optional **Limit** buttons (see below). **Memory & system:** RAM, NVMe / system / disk temperatures. Temperatures turn amber at 85 °C and red at 95 °C |
| Charts | CPU, RAM, GPU %, GPU power, network in/out, disk read/write. Choose 5, 15 or 60 min; hover a chart for exact values |
| CPU cores | One cell per core, darker = busier |
| Disks | Used space per mounted filesystem. Amber ≥ 85 %, red ≥ 95 % |
| GPU processes | PID, name and GPU memory per process |
| Processes | Top 10 by CPU or by RAM (toggle at the top) |

A status pill shows whether each machine is live. If the SSH link drops, the
panel greys out and shows the error, and the server reconnects with backoff
(2 s up to 30 s). A sampler that stops sending data for 30 s (or 5 intervals,
whichever is longer) is killed and restarted. The theme follows the OS setting; the ◐ button switches
between light and dark.

Under the pill, every card shows how long the device has been online or offline:

- **Computers:** "Online 2 d 1 h · since …" from the machine's own uptime (boot time).
- **Plug, UPS:** time the monitor has seen it answering without a break (they report no uptime).
- **When down:** "Offline 12 min · last seen …", from the last data the monitor received.
- These times are saved to `run/online.json` (git-ignored), so restarting the monitor keeps
  them, provided it is back within 10 minutes; after a longer stop the plug and UPS count
  again from when they next answer.

On machines with several GPUs, the tiles, charts and GPU-process table show the
first GPU only.

## Notes

- **History is in memory only.** It is lost when the server restarts. An open
  page refills from the server when it reconnects.
- **Sampling cost is small:** about 1 % of one core per machine, mostly from
  reading `/proc` and calling `nvidia-smi`.
- **CPU temperature** comes from `coretemp`, `k10temp` or `zenpower`. Where none
  exists (many ARM boards), it falls back to the hottest ACPI thermal zone.
- **Disks** lists local filesystems only (ext4, xfs, btrfs, zfs, f2fs, NTFS, FAT,
  exFAT). Network mounts are skipped because `statvfs` on an unreachable NFS or
  CIFS share can hang.
- **Hidden network interfaces:** `lo`, `docker*`, `veth*`, `br-*`, `virbr*` and
  `tailscale*`.

## Files

| File | Role |
|---|---|
| `sampler.py` | Runs on each machine and prints one JSON line of metrics per interval (Linux `/proc`, `/sys`, `nvidia-smi`) |
| `server.py` | Starts one sampler per host (local or over SSH), keeps history, and serves the page plus a Server-Sent Events stream (`/api/state`, `/api/stream`) and the power endpoint (`POST /api/power/<host>/wake\|off\|sleep\|cpu\|gpu`) |
| `index.html` | The dashboard |
| `tuya.py` | Minimal Tuya Cloud client (HMAC-signed requests, token refresh, spec-based scaling) |
| `tuya_local.py` | Read-only Tuya LAN client (protocol 3.3 / 3.4 / 3.5, session-key handshake, status queries only) |
| `nut.py` | Read-only NUT client for UPS status |
| `energylog.py` | Saved energy log: integrates power readings into 5-minute kWh totals in daily CSV files, and answers the Energy log card |
| `templog.py` | Reads the daily sensor CSV files for the Temperature log section (`templog=`), cached and read incrementally |
| `control.py` | Wake-on-LAN; shutdown or sleep over SSH + sudo, or shutdown via the Synology DSM API; CPU clock and GPU power limits via sudo (password supplied per request) |
| `snmp.py` | Minimal SNMPv3 client (USM: HMAC-SHA-96 + AES-128-CFB; GET and GETBULK walk) |
| `snmp_sampler.py` | Samples a Synology (or similar) over SNMPv3 in `sampler.py`'s output format |
| `bin/sysmon` | Start/stop wrapper; reads `sysmon.env` and writes to `run/` |
| `hosts.example.conf`, `sysmon.example.env`, `power.example.conf`, `snmp.example.conf` | Templates for the private config files |

To check a sampler on its own:

```bash
python3 sampler.py --interval 1 | head -1
ssh user@host python3 -u - --interval 1 < sampler.py | head -1
```

## License

Apache License 2.0. See [LICENSE](LICENSE).
