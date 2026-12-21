#!/usr/bin/env python3
"""Why Slow?: shows, at a glance, what is making the computer feel slow.

Linux tracks how often programs have to wait for the processor, for memory
and for the disk ("pressure", /proc/pressure/*). This app shows those three
as bars, names the most likely cause in plain words, and lists apps by how
much processor, disk and memory they use.

Reads only /proc and /sys. No root needed. Limits that come from that:
  * Disk use per app is only visible for your own account's processes.
    Disk use by the system or other accounts shows up in the Disk bar and
    as one "System or other accounts" row, without a program name.
  * Memory for other accounts' processes is a less exact figure (marked *).
"""
import configparser
import os
import re
import sys
import threading
import time
from collections import defaultdict, deque

REFRESH_SECONDS = 3
HISTORY_SECONDS = 300

# Pressure = share of the last 10 s in which some program had to wait (%).
BUSY_AT = 5.0    # amber from here
SLOW_AT = 20.0   # red from here: you will notice it
BAR_FULL_AT = 50.0

RESOURCES = ("cpu", "memory", "io")
RES_LABEL = {"cpu": "Processor", "memory": "Memory", "io": "Disk"}
RES_SLOW_PHRASE = {
    "cpu": "the processor is busy",
    "memory": "memory is short (apps are being swapped)",
    "io": "the disk is busy",
}
RES_PAST_PHRASE = {
    "cpu": "the processor was busy",
    "memory": "memory was short",
    "io": "the disk was busy",
}
SORT_KEY = {"cpu": "cpu", "memory": "mem", "io": "disk"}

UNSEEN_DISK = "System or other accounts (can't see which)"
UNSEEN_CPU = "Short-lived programs and system work"
# Disk rates are averaged over this long: apps' writes are counted when
# made, but reach the disk up to ~30 s later, so short windows mis-assign.
DISK_WINDOW = 20
KERNEL = "Linux kernel"

DESKTOP_DIRS = [
    os.path.expanduser("~/.local/share/applications"),
    "/usr/local/share/applications",
    "/usr/share/applications",
    "/var/lib/flatpak/exports/share/applications",
    "/var/lib/snapd/desktop/applications",
]

# Common causes of a slow desktop, named in plain words.
# job=True: a one-off job; counts as a cause whenever it is running.
# job=False: always running; counts only while it is busy.
# Machine-specific ones go in a causes.json file (see load_local_causes).
KNOWN_CAUSES = [
    dict(label="Déjà Dup backup", icon="document-save-symbolic",
         tip="It speeds up again when the backup finishes.",
         res=("io",), job=True, comms={"deja-dup", "duplicity"}),
    dict(label="System updates", icon="software-update-available-symbolic",
         tip="Let the update finish, and don't turn the computer off meanwhile.",
         res=("io",), job=True,
         # not unattended-upgrades.service: that one is a permanent daemon
         units={"apt-daily.service", "apt-daily-upgrade.service"},
         comms={"apt", "apt-get", "dpkg"}),
    dict(label="File index update", icon="system-search-symbolic",
         tip="It finishes on its own within a few minutes.",
         res=("io",), job=True,
         comms={"updatedb", "updatedb.plocat", "plocate-build"}),
    dict(label="Disk trim", icon="drive-harddisk-symbolic",
         tip="It finishes on its own within a few minutes.",
         res=("io",), job=True, comms={"fstrim"}),
    # Test suites: vitest burns processor, pytest's many small saves (fsync)
    # make everything else queue for the disk even at low MB/s.
    dict(label="Test run (pytest / vitest)", icon="system-run-symbolic",
         tip="It speeds up again when the tests finish.",
         res=("cpu", "io"), job=True,
         progs={"pytest", "py.test", "vitest"}),
]

LOCAL_CAUSE_FILES = [
    "/etc/why-slow/causes.json",                          # for every account
    os.path.expanduser("~/.config/why-slow/causes.json"),  # just for you
]


def add_causes(entries, causes=None):
    """Add causes from a parsed causes.json list. An entry whose label
    already exists adds its units/comms/progs to that cause.

    Entry fields: label (required), res: list of "cpu"/"memory"/"io",
    job: bool, units/comms/progs: lists of names, icon, tip. When merging
    into an existing label only units/comms/progs are used.
    Returns how many entries were used; bad entries are skipped."""
    causes = KNOWN_CAUSES if causes is None else causes
    by_label = {k["label"]: k for k in causes}
    used = 0
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict) or not isinstance(e.get("label"), str):
            continue
        sets = {}
        for f in ("units", "comms", "progs"):
            v = e.get(f, [])
            sets[f] = {x for x in v if isinstance(x, str)} if isinstance(v, list) else set()
        old = by_label.get(e["label"])
        if old:
            for f, v in sets.items():
                old[f] = set(old.get(f, ())) | v
            used += 1
            continue
        res = e.get("res", ["cpu"])
        if isinstance(res, str):
            res = [res]
        if not isinstance(res, list):
            res = []
        res = tuple(r for r in res if r in RESOURCES) or ("cpu",)
        k = dict(label=e["label"], res=res, job=bool(e.get("job", False)),
                 icon=str(e.get("icon") or "system-run-symbolic"),
                 tip=str(e.get("tip") or "It usually settles down on its own."),
                 **sets)
        causes.append(k)
        by_label[k["label"]] = k
        used += 1
    return used


def load_local_causes(paths=LOCAL_CAUSE_FILES):
    import json
    if os.environ.get("WHY_SLOW_NO_LOCAL_CAUSES"):  # tests
        return
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                add_causes(json.load(f))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError) as e:
            print(f"why-slow: ignoring {path}: {e}", file=sys.stderr)


load_local_causes()
_KNOWN_BY_LABEL = {k["label"]: k for k in KNOWN_CAUSES}

# An always-running known cause counts as "busy" above these.
QUIET_CPU = 5.0                 # % of the whole processor
QUIET_DISK = 1024 * 1024        # bytes per second

# Programs that say nothing about which app they belong to.
INTERPRETERS = re.compile(
    r"^(python[0-9.]*|bash|sh|dash|node|nodejs|perl|ruby|java|bun|deno)$")

CLK_TCK = os.sysconf("SC_CLK_TCK")
NCPU = os.cpu_count() or 1
PAGE = os.sysconf("SC_PAGE_SIZE")


# ------------------------------------------------------------ system level

def parse_pressure(text):
    """'some avg10=1.0 avg60=2.0 avg300=3.0 total=4' lines -> some-values."""
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == "some":
            vals = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
            return {k: float(vals.get(k, 0)) for k in ("avg10", "avg60", "avg300")}
    return {"avg10": 0.0, "avg60": 0.0, "avg300": 0.0}


def read_pressure():
    out = {}
    for res in RESOURCES:
        try:
            with open(f"/proc/pressure/{res}") as f:
                out[res] = parse_pressure(f.read())
        except OSError:
            out[res] = None  # kernel without PSI
    return out


def read_meminfo():
    """Return dict of /proc/meminfo values in bytes."""
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts:
                info[key] = int(parts[0]) * 1024
    return info


def memory_summary():
    info = read_meminfo()
    total = info.get("MemTotal", 0)
    available = info.get("MemAvailable", info.get("MemFree", 0))
    swap_total = info.get("SwapTotal", 0)
    return {
        "total": total,
        "used": total - available,
        "available": available,
        "swap_total": swap_total,
        "swap_used": swap_total - info.get("SwapFree", 0),
    }


def read_cpu_times():
    """(busy, total) clock ticks from /proc/stat."""
    with open("/proc/stat") as f:
        vals = [int(v) for v in f.readline().split()[1:]]
    # user nice system idle iowait irq softirq steal (guest is inside user)
    total = sum(vals[:8])
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return total - idle, total


def physical_disks():
    """Names of real disks (not loop, zram, ram, device-mapper)."""
    disks = []
    try:
        names = os.listdir("/sys/block")
    except OSError:
        return disks
    for name in names:
        if re.match(r"^(loop|zram|ram|dm-|md|sr|fd)", name):
            continue
        if os.path.exists(f"/sys/block/{name}/device"):
            disks.append(name)
    return disks


def read_disk_bytes(disks):
    """(read_bytes, written_bytes) summed over the given disks."""
    rd = wr = 0
    with open("/proc/diskstats") as f:
        for line in f:
            p = line.split()
            if len(p) > 9 and p[2] in disks:
                rd += int(p[5]) * 512
                wr += int(p[9]) * 512
    return rd, wr


def read_uptime():
    """Seconds since boot, on the same clock as process start times."""
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def read_swap_pages():
    sin = sout = 0
    with open("/proc/vmstat") as f:
        for line in f:
            k, _, v = line.partition(" ")
            if k == "pswpin":
                sin = int(v)
            elif k == "pswpout":
                sout = int(v)
    return sin, sout


# ------------------------------------------------------------ app naming

_desktop_names = None
_desktop_dirs = None
_desktop_icons = {}   # display Name -> Icon= value

# Install dirs shared by many programs; never used to identify one app.
GENERIC_DIRS = {
    "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin",
    "/usr/local/sbin", "/snap/bin", "/usr/libexec", "/usr/lib",
    "/usr/games", "/opt/bin",
    os.path.expanduser("~/.local/bin"), os.path.expanduser("~/bin"),
}
_CONFLICT = object()


def _exec_dir(exec_line):
    """Directory of the real program an Exec= line launches, or None."""
    for tok in exec_line.split():
        tok = tok.strip('"')
        if tok == "env" or "=" in tok:
            continue
        if not tok.startswith("/"):
            return None  # PATH lookups differ per account; skip them
        d = os.path.dirname(os.path.realpath(tok))
        return None if d in GENERIC_DIRS else d
    return None


def desktop_names():
    """Map lowercase desktop-file id (without .desktop) -> display Name.

    Also fills _desktop_dirs: program install dir -> display Name, so helper
    processes running from e.g. /opt/example-browser/ get the app name.
    """
    global _desktop_names, _desktop_dirs
    if _desktop_names is not None:
        return _desktop_names
    names = {}
    dirs = {}
    for d in reversed(DESKTOP_DIRS):  # earlier dirs win, so load them last
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for fn in entries:
            if not fn.endswith(".desktop"):
                continue
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                cp.read(os.path.join(d, fn), encoding="utf-8")
                name = cp.get("Desktop Entry", "Name", fallback=None)
                exec_line = cp.get("Desktop Entry", "Exec", fallback="")
                hidden = cp.get("Desktop Entry", "NoDisplay", fallback="")
                icon = cp.get("Desktop Entry", "Icon", fallback="")
            except (configparser.Error, OSError, UnicodeDecodeError):
                continue
            if name:
                names[fn[: -len(".desktop")].lower()] = name
                if hidden.strip().lower() == "true":
                    continue
                if icon.strip():
                    _desktop_icons[name] = icon.strip()
                exec_dir = _exec_dir(exec_line)
                if exec_dir:
                    # A dir claimed by two different apps identifies neither.
                    prev = dirs.get(exec_dir)
                    dirs[exec_dir] = name if prev in (None, name) else _CONFLICT
    _desktop_names = names
    _desktop_dirs = dirs
    return names


def name_for_program_dir(argv0):
    """Display name of the app installed in argv0's directory, or None."""
    if not argv0.startswith("/"):
        return None
    desktop_names()
    try:
        d = os.path.dirname(os.path.realpath(argv0))
    except OSError:
        return None
    name = _desktop_dirs.get(d)
    return None if name is _CONFLICT else name


def _unescape_systemd(s):
    return re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), s)


def app_id_from_cgroup(cgroup_line):
    """Extract an application id from a cgroup path, or None.

    Examples of the last path component:
      app-org.example.Terminal@a1b2c3.service -> org.example.Terminal
      app-org.chromium.Chromium-12345.scope   -> org.chromium.Chromium
      app-syncapp@autostart.service           -> syncapp
    """
    last = cgroup_line.strip().rsplit("/", 1)[-1]
    if not last.startswith("app-"):
        return None
    for suffix in (".service", ".scope"):
        if last.endswith(suffix):
            core = last[4 : -len(suffix)]
            break
    else:
        return None
    if "@" in core:
        core = core.split("@", 1)[0]
    elif last.endswith(".scope"):
        core = re.sub(r"-[0-9A-Za-z]+$", "", core)
    core = _unescape_systemd(core)
    return core or None


def service_from_cgroup(cgroup_line):
    """The plain systemd service a process runs in ('cron.service'), or None.

    Desktop-app units (app-*), template instances (@) and the user manager
    itself say nothing useful, so they give None.
    """
    last = cgroup_line.strip().rsplit("/", 1)[-1]
    if (not last.endswith(".service") or last.startswith("app-")
            or "@" in last):
        return None
    return _unescape_systemd(last)


def desktop_name_for_app(app_id):
    """Display name from a matching .desktop file, or None."""
    names = desktop_names()
    candidates = [app_id, app_id.replace("_", "-")]
    # systemd ids may carry a launcher prefix: app-<launcher>-<id>
    if "-" in app_id:
        candidates.append(app_id.split("-", 1)[1])
    for c in candidates:
        n = names.get(c.lower())
        if n:
            return n
    return None


def fallback_name_for_app(app_id):
    """Last dotted component of the id, prettified."""
    base = app_id.rsplit(".", 1)[-1].replace("_", " ").replace("-", " ")
    return base[:1].upper() + base[1:]


def program_path(argv0):
    """argv0 as a path. Some programs rewrite argv into one spaced string."""
    if " " in argv0 and not os.path.exists(argv0):
        return argv0.split(" ", 1)[0]
    return argv0


def short_name(argv0):
    return os.path.basename(program_path(argv0)) or argv0


def program_words(args):
    """Program names in the first words of a command line, so that
    'python -m pytest' and 'node .../vitest.mjs run' give pytest / vitest,
    while 'vim pytest-notes.md' gives only vim."""
    words = set()
    for i, a in enumerate(args[:3]):
        if i > 0 and args[i - 1] != "-m" and not a.startswith("/"):
            continue  # a plain argument, not a program
        base = os.path.basename(a)
        words.add(base)
        words.add(base.split(".", 1)[0])
        # vitest's worker processes run node_modules/vitest/dist/workers/forks.js
        if "/node_modules/vitest/" in a:
            words.add("vitest")
    return words


def known_cause(unit, comm, args):
    """Label of the known cause this process belongs to, or None."""
    for k in KNOWN_CAUSES:
        if unit and unit in k.get("units", ()):
            return k["label"]
    words = None
    for k in KNOWN_CAUSES:
        if comm in k.get("comms", ()):
            return k["label"]
        if k.get("progs"):
            if words is None:
                words = program_words(args)
            if words & k["progs"]:
                return k["label"]
    return None


def app_name(argv0, cgroup_line, comm, args):
    """(display name, known-cause label or None) for one process."""
    unit = service_from_cgroup(cgroup_line)
    known = known_cause(unit, comm, args)
    if known:
        return known, known
    app_id = app_id_from_cgroup(cgroup_line)
    # Best: the launched app's .desktop entry. Next: the app whose install
    # dir this program lives in (catches apps that mislabel themselves).
    name = desktop_name_for_app(app_id) if app_id else None
    if name is None:
        name = name_for_program_dir(program_path(argv0))
    if name is None and app_id:
        name = fallback_name_for_app(app_id)
    if name is None:
        name = short_name(argv0)
        # "python3" says nothing; the service it runs for does.
        if unit and INTERPRETERS.match(name):
            name = f"{unit[:-len('.service')]} ({name})"
    return name, None


# ------------------------------------------------------------ per process

def _fields(path, keys):
    out = {}
    with open(path) as f:
        for line in f:
            k, _, rest = line.partition(":")
            if k in keys:
                out[k] = int(rest.split()[0]) * 1024
    return out


def process_memory(pid):
    """Return (ram_bytes, swap_bytes, exact) for one process.

    Own processes: proportional share (PSS / SwapPss), so memory shared by
    an app's helper processes is not counted twice. Other accounts' processes
    only expose /status, so use private + shared-memory resident size there.
    """
    try:
        v = _fields(f"/proc/{pid}/smaps_rollup", {"Pss", "SwapPss"})
        if "Pss" in v:
            return v["Pss"], v.get("SwapPss", 0), True
    except (OSError, ValueError, IndexError):
        pass
    try:
        v = _fields(f"/proc/{pid}/status", {"RssAnon", "RssShmem", "VmSwap"})
        return (v.get("RssAnon", 0) + v.get("RssShmem", 0),
                v.get("VmSwap", 0), False)
    except (OSError, ValueError, IndexError):
        return 0, 0, False


def parse_stat(text):
    """(comm, state, cpu_ticks, starttime, is_kernel_thread) from /proc/pid/stat.

    state "D" = stuck waiting, almost always for the disk.
    """
    comm = text[text.index("(") + 1 : text.rindex(")")]
    rest = text[text.rindex(")") + 2 :].split()
    # rest[0] is field 3 (state); field n is rest[n - 3]
    ticks = int(rest[11]) + int(rest[12])       # utime + stime
    starttime = int(rest[19])
    flags = int(rest[6])
    return comm, rest[0], ticks, starttime, bool(flags & 0x00200000)  # PF_KTHREAD


def process_io(pid):
    """Bytes read + written by this process so far, or None if hidden."""
    try:
        with open(f"/proc/{pid}/io") as f:
            v = {}
            for line in f:
                k, _, rest = line.partition(":")
                v[k] = int(rest)
        return v.get("read_bytes", 0) + v.get("write_bytes", 0)
    except (OSError, ValueError):
        return None


def scan_processes():
    """One reading of every process: {(pid, start): info}."""
    me = os.getuid()
    procs = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = entry
        try:
            with open(f"/proc/{pid}/stat") as f:
                comm, state, ticks, start, kthread = parse_stat(f.read())
        except (OSError, ValueError, IndexError):
            continue
        if kthread:
            procs[(pid, start)] = dict(
                name=KERNEL, known=None, ticks=ticks, io=None,
                ram=0, swap=0, exact=True, waiting=state == "D")
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            continue
        args = [a.decode(errors="replace") for a in raw.split(b"\0")[:4]]
        argv0 = args[0] or comm
        cgroup_line = ""
        try:
            with open(f"/proc/{pid}/cgroup") as f:
                cgroup_line = f.read().splitlines()[-1]
        except (OSError, IndexError):
            pass
        name, known = app_name(argv0, cgroup_line, comm, args)
        try:
            uid = os.stat(f"/proc/{pid}").st_uid
        except OSError:
            continue
        if uid != me and uid >= 1000 and not known:
            name += " (other account)"
        ram, swap, exact = process_memory(pid)
        procs[(pid, start)] = dict(
            name=name, known=known, ticks=ticks, io=process_io(pid),
            ram=ram, swap=swap, exact=exact, waiting=state == "D")
    return procs


# ------------------------------------------------------------ sampling

class Sampler:
    """Takes readings; each call returns rates since the previous call."""

    def __init__(self):
        self.prev = None
        self.window = deque()   # older readings, for averaged disk rates

    def sample(self):
        now = time.monotonic()
        cur = dict(
            t=now,
            uptime=read_uptime(),
            procs=scan_processes(),
            cpu=read_cpu_times(),
            disk=read_disk_bytes(physical_disks()),  # notices new USB disks
            swap=read_swap_pages(),
        )
        prev, self.prev = self.prev, cur
        while self.window and now - self.window[0]["t"] > DISK_WINDOW:
            self.window.popleft()
        old = self.window[0] if self.window else prev
        self.window.append(cur)
        snap = dict(
            pressure=read_pressure(),
            mem=memory_summary(),
            rates=prev is not None,
            cpu_used=None, disk_read=None, disk_write=None,
            swap_in=None, swap_out=None,
        )
        dt = now - prev["t"] if prev else 0
        if prev and dt > 0:
            busy = cur["cpu"][0] - prev["cpu"][0]
            total = cur["cpu"][1] - prev["cpu"][1]
            snap["cpu_used"] = 100.0 * busy / total if total > 0 else 0.0
            ddt = now - old["t"]
            snap["disk_read"] = max(0, cur["disk"][0] - old["disk"][0]) / ddt
            snap["disk_write"] = max(0, cur["disk"][1] - old["disk"][1]) / ddt
            snap["swap_in"] = max(0, cur["swap"][0] - prev["swap"][0]) * PAGE / dt
            snap["swap_out"] = max(0, cur["swap"][1] - prev["swap"][1]) * PAGE / dt
        # Each process's disk baseline: the oldest reading in the window that
        # has it (a /proc race can make one reading miss a process).
        # Processes that started after the oldest reading need none: they
        # count from zero over the whole window.
        baselines = {}
        if prev:
            readings = list(self.window)[:-1] or [prev]   # [0] is `old`
            for i, r in enumerate(readings):
                for key, p in r["procs"].items():
                    if key in baselines:
                        continue
                    if i and _started_after(key, old["uptime"]):
                        continue
                    baselines[key] = dict(io=p["io"], ddt=now - r["t"])
        snap["apps"] = group_apps(
            cur["procs"], prev["procs"] if prev else None, dt,
            baselines if prev else None, now - old["t"] if prev else 0,
            prev["uptime"] if prev else None, old["uptime"] if prev else None)
        if snap["disk_read"] is not None:
            add_unseen_disk(snap["apps"], snap["disk_read"] + snap["disk_write"])
            add_unseen_cpu(snap["apps"], snap["cpu_used"])
        return snap


def _started_after(key, since):
    """Did this process start after a reading taken at `since` (seconds
    since boot)? If not, and that reading missed it (a /proc race), we do
    not know its starting point and must not count its whole lifetime."""
    return since is None or int(key[1]) / CLK_TCK >= since - 0.5


def group_apps(procs, prev_procs, dt, old_procs=None, ddt=0,
               prev_since=None, old_since=None):
    """Add processes up per app. Processor rates are since the previous
    reading (dt s ago); disk rates since an older one (ddt s ago).
    *_since: when those readings were taken, in seconds since boot."""
    if old_procs is None:
        old_procs, ddt, old_since = prev_procs, dt, prev_since
    groups = defaultdict(lambda: dict(
        cpu=None, disk=None, disk_hidden=False, mem=0, swap=0, procs=0,
        approx=False, known=None, waiting=0))
    for key, p in procs.items():
        g = groups[p["name"]]
        g["known"] = p["known"]
        if p["name"] != KERNEL:
            g["procs"] += 1
        if p["waiting"]:
            g["waiting"] += 1
        g["mem"] += p["ram"] + p["swap"]
        g["swap"] += p["swap"]
        if not p["exact"]:
            g["approx"] = True
        if prev_procs is None or dt <= 0:
            continue
        old = prev_procs.get(key)
        # A process new since the last reading: count all its time so far,
        # unless that would claim more than the gap (it started earlier).
        if old or _started_after(key, prev_since):
            base_ticks = old["ticks"] if old else 0
            cpu = (p["ticks"] - base_ticks) / CLK_TCK / dt / NCPU * 100.0
            if not old and cpu > 100.0:
                cpu = 0.0
            g["cpu"] = (g["cpu"] or 0.0) + max(0.0, cpu)
        if p["io"] is None:
            if p["name"] != KERNEL:
                g["disk_hidden"] = True
            continue
        dold = old_procs.get(key)
        if dold is None:
            if not _started_after(key, old_since):
                continue  # missed by that reading; its baseline is unknown
            base = 0      # new since then: all its disk use is in the window
        elif dold["io"] is None:
            continue
        else:
            base = dold["io"]
        span = dold.get("ddt", ddt) if dold else ddt
        if span > 0:
            g["disk"] = (g["disk"] or 0.0) + max(0, p["io"] - base) / span
    apps = []
    for name, g in groups.items():
        if g["mem"] <= 0 and not g["cpu"] and not g["disk"] and name != KERNEL:
            continue
        apps.append(dict(name=name, **g))
    return apps


def add_unseen_disk(apps, disk_total):
    """Disk traffic no visible app accounts for: system or other accounts."""
    seen = sum(a["disk"] or 0.0 for a in apps)
    unseen = disk_total - seen
    if unseen >= 100 * 1024:
        apps.append(dict(name=UNSEEN_DISK, cpu=None, disk=unseen,
                         disk_hidden=False, mem=0, swap=0, procs=0,
                         approx=False, known=None, waiting=0))


def add_unseen_cpu(apps, cpu_used):
    """Processor time no listed app accounts for: programs that started and
    ended between two readings (builds, installs, test helpers), and
    interrupts."""
    if cpu_used is None:
        return
    unseen = cpu_used - sum(a["cpu"] or 0.0 for a in apps)
    if unseen >= 3.0:
        apps.append(dict(name=UNSEEN_CPU, cpu=unseen, disk=None,
                         disk_hidden=False, mem=0, swap=0, procs=0,
                         approx=False, known=None, waiting=0))


# ------------------------------------------------------------ verdict

def level(value):
    if value is None:
        return "unknown"
    if value >= SLOW_AT:
        return "slow"
    if value >= BUSY_AT:
        return "busy"
    return "ok"


def _doing_something(a):
    """A job counts unless we can see it sitting idle."""
    if (a["cpu"] or 0) >= 1.0 or (a["disk"] or 0) >= 100 * 1024 or a["waiting"]:
        return True
    return a["disk_hidden"] and not a["disk"]


def active_causes(apps):
    """Known causes that are working now: jobs not sitting idle, and
    always-running ones while they are busy."""
    out = []
    for a in apps:
        k = _KNOWN_BY_LABEL.get(a["known"])
        if not k:
            continue
        if k["job"]:
            if _doing_something(a):
                out.append(a)
        elif (a["cpu"] or 0) >= QUIET_CPU or (a["disk"] or 0) >= QUIET_DISK:
            out.append(a)
    return out


def _plain(name, res):
    if name == UNSEEN_DISK:
        return "something run by the system or another account"
    if name == KERNEL and res == "cpu":
        return "the Linux kernel itself"
    if name == UNSEEN_CPU:
        return "programs that start and stop quickly (a build or install?)"
    return name


def culprit(res, apps):
    """Plain-words name of the most likely cause for one resource, or None.

    A known cause (backup, updates ...) wins unless an ordinary app clearly
    uses more: its share must be at least a quarter of the top app's, or
    unknown (a system job whose disk use we cannot see).
    """
    key = SORT_KEY[res]
    ranked = sorted((a for a in apps if a[key]), key=lambda a: a[key], reverse=True)
    top_value = ranked[0][key] if ranked else 0
    causes = [a for a in active_causes(apps)
              if res in _KNOWN_BY_LABEL[a["known"]]["res"]]
    causes.sort(key=lambda a: a[key] or 0, reverse=True)
    for c in causes:
        # Waiting on the disk counts: many small saves (fsync) slow the disk
        # for everyone while moving few bytes.
        unseen = c[key] is None or (res == "io" and c["disk_hidden"] and not c["disk"])
        if (unseen or c[key] >= 0.25 * top_value
                or (res == "io" and c["waiting"])):
            return c["name"]
    if not ranked:
        return None
    return _plain(ranked[0]["name"], res)


def diagnose(pressure, apps, swapping=False):
    """What is going on, as data for the window and for verdict().

    state: "unknown" (no PSI), "ok", "recent" (was busy in the last 5 min),
    "busy" (5-20 % waiting) or "slow". worst/who/also as in verdict().
    """
    have = {r: p for r, p in pressure.items() if p}
    d = dict(state="unknown", worst=None, who=None, also=[], recent=None,
             value=0.0)
    if not have:
        return d
    worst = max(have, key=lambda r: have[r]["avg10"])
    mem = have.get("memory")
    if swapping and mem and mem["avg10"] >= BUSY_AT:
        worst = "memory"
    if have[worst]["avg10"] >= BUSY_AT:
        d.update(worst=worst, who=culprit(worst, apps), value=have[worst]["avg10"],
                 also=[r for r in RESOURCES if r != worst and r in have
                       and have[r]["avg10"] >= SLOW_AT])
        d["state"] = "slow" if d["value"] >= SLOW_AT or d["also"] else "busy"
        return d
    recent = max(have, key=lambda r: have[r]["avg300"])
    d["state"] = "recent" if have[recent]["avg300"] >= BUSY_AT else "ok"
    if d["state"] == "recent":
        d["recent"] = recent
    return d


OK_TIP = "If it still feels slow, the cause may be one app or the network."
GENERIC_TIP = {
    "cpu": "If you don't need the app at the top of the list right now, closing it helps.",
    "memory": "Closing apps or browser tabs you aren't using frees memory.",
    "io": "This usually passes once the app finishes saving or copying.",
}
RES_TITLE = {"cpu": "The processor is busy", "memory": "Memory is running short",
             "io": "The disk is busy"}


def hero_text(d):
    """(level, eyebrow, title, subtitle, tip) for the status card."""
    if d["state"] == "unknown":
        return ("ok", "UNKNOWN", "Can't tell",
                "This computer doesn't report waiting times.", "")
    if d["state"] == "ok":
        return ("ok", "ALL GOOD", "Running smoothly",
                "Nothing is holding your computer back right now.", OK_TIP)
    if d["state"] == "recent":
        return ("ok", "ALL GOOD", "Running smoothly again",
                f"A few minutes ago {RES_PAST_PHRASE[d['recent']]}.", OK_TIP)
    worst, who = d["worst"], d["who"]
    eyebrow = "SLOWED DOWN" if d["state"] == "slow" else "A LITTLE SLOW"
    if who:
        sub = f"Most likely cause: {who}."
    else:
        sub = "No single app stands out."
    for r in d["also"]:
        sub += f" Also, {RES_SLOW_PHRASE[r]}."
    k = _KNOWN_BY_LABEL.get(who)
    if k and worst in k["res"]:
        tip = k["tip"]
    elif who == "something run by the system or another account":
        tip = "Something in the background is saving or copying files. It usually passes."
    elif who and who.startswith("programs that start and stop"):
        tip = "Something is starting many short programs, like a build or an install."
    else:
        tip = GENERIC_TIP[worst]
    return (d["state"], eyebrow, RES_TITLE[worst], sub, tip)


def verdict(pressure, apps, swapping=False):
    """(headline, worst resource or None, culprit or None).

    swapping: memory is being moved to and from swap right now. Then memory
    is the real cause even if the disk shows more waiting (swapping makes
    the disk wait too).
    """
    have = {r: p for r, p in pressure.items() if p}
    if not have:
        return "This computer does not report waiting times (no PSI).", None, None
    worst = max(have, key=lambda r: have[r]["avg10"])
    mem = have.get("memory")
    if swapping and mem and mem["avg10"] >= BUSY_AT:
        worst = "memory"
    if have[worst]["avg10"] >= BUSY_AT:
        who = culprit(worst, apps)
        also = [r for r in RESOURCES
                if r != worst and r in have and have[r]["avg10"] >= SLOW_AT]
        return (slow_headline(worst, who, have[worst]["avg10"], also),
                worst, who)
    recent = max(have, key=lambda r: have[r]["avg300"])
    if have[recent]["avg300"] >= BUSY_AT:
        return (f"Fine right now. In the last few minutes "
                f"{RES_PAST_PHRASE[recent]}."), None, None
    return "Nothing is holding things up right now.", None, None


def slow_headline(worst, who, value=SLOW_AT, also=()):
    """also: other resources at SLOW_AT or more, so any of them makes it
    plainly 'Slow'."""
    lead = "Slow because" if value >= SLOW_AT or also else "A bit slow because"
    text = f"{lead} {RES_SLOW_PHRASE[worst]}"
    text += f": {who}." if who else "."
    for r in also:
        text += f" Also, {RES_SLOW_PHRASE[r]}."
    return text


def steady_culprit(recent, worst, who):
    """Most frequent culprit for `worst` among recent (worst, who) readings,
    so the headline does not flip between two causes every few seconds.
    Ties go to the newest reading."""
    counts = {}
    for i, (res, w) in enumerate(recent):
        if res == worst and w:
            n, _ = counts.get(w, (0, 0))
            counts[w] = (n + 1, i)
    if not counts:
        return who
    return max(counts, key=lambda w: counts[w])


class EpisodeLog:
    """Past slowdowns, for the "Earlier" list. Brief dips (under SLOW_AT and
    shorter than min_len s) are dropped; the same resource busy again within
    merge_gap s continues the earlier entry instead of adding a new one.
    The cause shown is the one named most often during the entry."""

    def __init__(self, keep=5, merge_gap=60, min_len=15):
        self.done = deque(maxlen=keep)
        self.cur = None
        self.merge_gap = merge_gap
        self.min_len = min_len

    def note(self, t, worst, who, value):
        if not worst:
            self._close()
            return
        # One entry per stretch of the same resource being busy; if the
        # likely cause changes during it, the most frequent one is shown.
        if self.cur and self.cur["res"] == worst:
            self._extend(self.cur, t, who, value)
            return
        self._close()
        last = self.done[-1] if self.done else None
        if last and last["res"] == worst and t - last["end"] <= self.merge_gap:
            self.cur = self.done.pop()
            self._extend(self.cur, t, who, value)
        else:
            self.cur = dict(res=worst, who=who, start=t, end=t, peak=value,
                            votes={who: 1})

    @staticmethod
    def _extend(e, t, who, value):
        e["end"] = t
        e["peak"] = max(e["peak"], value)
        e["votes"][who] = e["votes"].get(who, 0) + 1
        e["who"] = max(e["votes"], key=lambda w: (w is not None, e["votes"][w]))

    def _close(self):
        c, self.cur = self.cur, None
        if c and (c["peak"] >= SLOW_AT or c["end"] - c["start"] >= self.min_len):
            self.done.append(c)

    def past(self):
        return list(self.done)


# ------------------------------------------------------------ formatting

def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{n:.0f} {unit}"
            return f"{n:.1f} {unit}"
        n /= 1024


def human_rate(n):
    return human(n) + "/s"


def resource_detail(res, snap):
    """The small line under each bar."""
    p = snap["pressure"].get(res)
    if p is None:
        return "not reported"
    text = (f"waiting {p['avg10']:.0f}% of the time now, "
            f"{p['avg300']:.0f}% over 5 min")
    if res == "cpu" and snap["cpu_used"] is not None:
        text += f"  ·  {snap['cpu_used']:.0f}% used"
    elif res == "io" and snap["disk_read"] is not None:
        text += (f"  ·  reading {human_rate(snap['disk_read'])}, "
                 f"writing {human_rate(snap['disk_write'])}")
    elif res == "memory":
        m = snap["mem"]
        text += f"  ·  {human(m['available'])} free of {human(m['total'])}"
        if m["swap_total"]:
            text += f", swap {human(m['swap_used'])}"
        if snap["swap_in"] is not None and snap["swap_in"] + snap["swap_out"] >= 1024 * 1024:
            text += f" (moving {human_rate(snap['swap_in'] + snap['swap_out'])})"
    return text


def icon_for_app(a):
    """Icon name (or file path) for an app row."""
    k = _KNOWN_BY_LABEL.get(a["known"])
    if k:
        return k["icon"]
    if a["name"] == KERNEL:
        return "applications-system-symbolic"
    if a["name"] == UNSEEN_DISK:
        return "drive-harddisk-symbolic"
    if a["name"] == UNSEEN_CPU:
        return "system-run-symbolic"
    desktop_names()
    base = a["name"].removesuffix(" (other account)")
    return _desktop_icons.get(base) or "application-x-executable-symbolic"


def is_swapping(snap):
    return (snap["swap_in"] or 0) + (snap["swap_out"] or 0) >= 1024 * 1024


def sort_apps(apps, key):
    return sorted(apps, key=lambda a: (a[key] or 0, a["mem"]), reverse=True)


def cell_cpu(a):
    return f"{a['cpu']:.0f}%" if a["cpu"] is not None and a["cpu"] >= 0.5 else ""


def cell_disk(a):
    if a["disk"] is not None and a["disk"] >= 100 * 1024:
        return human_rate(a["disk"])
    if a["waiting"] and a["name"] != KERNEL:
        return "waiting"
    if a["disk_hidden"] and not a["disk"]:
        return "·"
    return ""


def cell_mem(a):
    if a["mem"] <= 0:
        return ""
    return human(a["mem"]) + (" *" if a["approx"] else "")


# ------------------------------------------------------------ GUI

def run_gui():
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, Gio, GLib, Gtk, Pango

    GLib.set_prgname("why-slow")  # Wayland app_id = desktop file name

    # Only @theme_* colours are used: they exist in every GTK3 theme, so the
    # window looks right in both accounts, light or dark.
    css = Gtk.CssProvider()
    css.load_from_data(b"""
    @define-color ws_ok #2ec27e;
    @define-color ws_busy #e5a50a;
    @define-color ws_slow #e5484d;
    .ws-card {
        background-color: alpha(@theme_fg_color, 0.045);
        border: 1px solid alpha(@theme_fg_color, 0.07);
        border-radius: 16px;
        padding: 16px 18px;
    }
    .ws-hero { border-radius: 20px; padding: 22px 24px; }
    .ws-hero.ok   { background-color: alpha(@ws_ok, 0.13);   border-color: alpha(@ws_ok, 0.35); }
    .ws-hero.busy { background-color: alpha(@ws_busy, 0.14); border-color: alpha(@ws_busy, 0.40); }
    .ws-hero.slow { background-color: alpha(@ws_slow, 0.14); border-color: alpha(@ws_slow, 0.45); }
    .ws-badge { border-radius: 999px; min-width: 60px; min-height: 60px; }
    .ws-badge.ok   { background-color: @ws_ok;   color: #ffffff; }
    .ws-badge.busy { background-color: @ws_busy; color: #1a1a1a; }
    .ws-badge.slow { background-color: @ws_slow; color: #ffffff; }
    .ws-eyebrow { font-size: 8.5pt; font-weight: 800; letter-spacing: 1.5px; }
    .ws-eyebrow.ok { color: mix(@ws_ok, @theme_fg_color, 0.35); }
    .ws-eyebrow.busy { color: mix(@ws_busy, @theme_fg_color, 0.35); }
    .ws-eyebrow.slow { color: mix(@ws_slow, @theme_fg_color, 0.35); }
    .ws-hero-title { font-size: 21pt; font-weight: 800; }
    .ws-hero-sub { font-size: 12pt; }
    .ws-tip { font-size: 10.5pt; opacity: 0.72; }
    .ws-card-title { font-weight: 700; font-size: 10.5pt; opacity: 0.85; }
    .ws-big { font-size: 20pt; font-weight: 800; font-feature-settings: "tnum"; }
    .ws-unit { font-size: 10pt; opacity: 0.6; }
    .ws-pill { border-radius: 999px; padding: 2px 10px; font-size: 8.5pt; font-weight: 800; }
    .ws-pill.ok   { background-color: alpha(@ws_ok, 0.18);   color: mix(@ws_ok, @theme_fg_color, 0.35); }
    .ws-pill.busy { background-color: alpha(@ws_busy, 0.20); color: mix(@ws_busy, @theme_fg_color, 0.35); }
    .ws-pill.slow { background-color: alpha(@ws_slow, 0.20); color: mix(@ws_slow, @theme_fg_color, 0.35); }
    .ws-pill.unknown { background-color: alpha(@theme_fg_color, 0.10); }
    .ws-dim { font-size: 9.5pt; opacity: 0.65; }
    .ws-section { font-size: 12.5pt; font-weight: 800; }
    .ws-row { padding: 9px 10px; border-radius: 12px; }
    .ws-row.culprit { background-color: alpha(@theme_selected_bg_color, 0.16); }
    .ws-name { font-weight: 600; }
    .ws-value { font-weight: 700; font-feature-settings: "tnum"; }
    levelbar.ws-share trough {
        min-height: 5px; padding: 0; border: none; border-radius: 5px;
        background-color: alpha(@theme_fg_color, 0.08);
    }
    levelbar.ws-share block.filled {
        min-height: 5px; border: none; border-radius: 5px;
        background-color: @theme_selected_bg_color;
    }
    levelbar.ws-share block.empty { background: none; border: none; }
    .ws-seg button { padding: 4px 14px; font-weight: 600; }
    .ws-dot { border-radius: 999px; min-width: 8px; min-height: 8px; }
    .ws-dot.ok   { background-color: @ws_ok; }
    .ws-dot.busy { background-color: @ws_busy; }
    .ws-dot.slow { background-color: @ws_slow; }
    """)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    RGB = {"ok": (0.18, 0.76, 0.49), "busy": (0.90, 0.65, 0.04),
           "slow": (0.90, 0.28, 0.30), "unknown": (0.6, 0.6, 0.6)}
    PILL_WORD = {"ok": "FINE", "busy": "BUSY", "slow": "SLOW", "unknown": "—"}
    RES_ICON = {"cpu": "computer-symbolic", "memory": "media-flash-symbolic",
                "io": "drive-harddisk-symbolic"}
    HERO_ICON = {"ok": "emblem-ok-symbolic", "busy": "dialog-warning-symbolic",
                 "slow": "dialog-warning-symbolic"}
    HIST_LEN = HISTORY_SECONDS // REFRESH_SECONDS
    ROWS_SHORT = 10
    ROWS_MAX = 60
    theme = Gtk.IconTheme.get_default()

    def set_level_class(widget, lv):
        ctx = widget.get_style_context()
        for c in ("ok", "busy", "slow", "unknown"):
            ctx.remove_class(c)
        ctx.add_class(lv)

    def label(text="", cls=(), xalign=0.0, wrap=False, ellipsize=False):
        lb = Gtk.Label(label=text, xalign=xalign)
        for c in cls:
            lb.get_style_context().add_class(c)
        if wrap:
            lb.set_line_wrap(True)
            lb.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        if ellipsize:
            lb.set_ellipsize(Pango.EllipsizeMode.END)
        return lb

    _icon_cache = {}

    def gicon_for(name):
        if name in _icon_cache:
            return _icon_cache[name]
        icon = None
        if name.startswith("/"):
            if os.access(name, os.R_OK):
                icon = Gio.FileIcon.new(Gio.File.new_for_path(name))
        elif theme.has_icon(name):
            icon = Gio.ThemedIcon.new(name)
        if icon is None:
            icon = Gio.ThemedIcon.new("application-x-executable-symbolic")
        _icon_cache[name] = icon
        return icon

    class Sparkline(Gtk.DrawingArea):
        """Smooth area chart of how much programs waited, last 5 minutes."""

        def __init__(self):
            super().__init__()
            self.values = deque(maxlen=HIST_LEN)
            self.set_size_request(-1, 44)
            self.set_hexpand(True)
            self.set_tooltip_text(
                "How much programs had to wait, over the last 5 minutes "
                "(since this window opened). The dashed line is where it "
                "starts to feel slow.")
            self.connect("draw", self._draw)

        def push(self, v):
            self.values.append(v)
            self.queue_draw()

        def _draw(self, widget, cr):
            import cairo
            w = widget.get_allocated_width()
            h = widget.get_allocated_height()
            fg = widget.get_style_context().get_color(Gtk.StateFlags.NORMAL)

            def y(v):
                return h - 2 - min(v, BAR_FULL_AT) / BAR_FULL_AT * (h - 6)

            # "feels slow" line
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.18)
            cr.set_line_width(1)
            cr.set_dash([3, 3])
            cr.move_to(0, y(SLOW_AT))
            cr.line_to(w, y(SLOW_AT))
            cr.stroke()
            cr.set_dash([])
            vals = list(self.values)
            if len(vals) < 2:
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.15)
                cr.move_to(0, h - 2)
                cr.line_to(w, h - 2)
                cr.stroke()
                return False
            step = w / (HIST_LEN - 1)
            pts = [(w - step * (len(vals) - 1 - i), y(v)) for i, v in enumerate(vals)]
            r, g, b = RGB[level(vals[-1])]

            def path():
                cr.move_to(*pts[0])
                for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                    mx = (x0 + x1) / 2
                    cr.curve_to(mx, y0, mx, y1, x1, y1)

            path()
            cr.line_to(pts[-1][0], h)
            cr.line_to(pts[0][0], h)
            cr.close_path()
            grad = cairo.LinearGradient(0, 0, 0, h)
            grad.add_color_stop_rgba(0, r, g, b, 0.45)
            grad.add_color_stop_rgba(1, r, g, b, 0.03)
            cr.set_source(grad)
            cr.fill()
            path()
            cr.set_source_rgba(r, g, b, 0.95)
            cr.set_line_width(2)
            cr.stroke()
            return False

    class ResourceCard(Gtk.Box):
        def __init__(self, res):
            super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.get_style_context().add_class("ws-card")
            top = Gtk.Box(spacing=8)
            img = Gtk.Image.new_from_icon_name(RES_ICON[res], Gtk.IconSize.MENU)
            img.set_opacity(0.8)
            top.pack_start(img, False, False, 0)
            top.pack_start(label(RES_LABEL[res], ("ws-card-title",)), False, False, 0)
            self.pill = label("", ("ws-pill",))
            self.pill.set_valign(Gtk.Align.CENTER)
            top.pack_end(self.pill, False, False, 0)
            self.pack_start(top, False, False, 0)

            big = Gtk.Box(spacing=6)
            self.big = label("–", ("ws-big",))
            self.unit = label("", ("ws-unit",), ellipsize=True)
            self.unit.set_valign(Gtk.Align.END)
            self.unit.set_margin_bottom(5)
            big.pack_start(self.big, False, False, 0)
            big.pack_start(self.unit, True, True, 0)
            self.pack_start(big, False, False, 0)

            self.spark = Sparkline()
            self.pack_start(self.spark, False, False, 2)
            self.wait = label("", ("ws-dim",), ellipsize=True)
            self.extra = label("", ("ws-dim",), ellipsize=True)
            self.pack_start(self.wait, False, False, 0)
            self.pack_start(self.extra, False, False, 0)

        def update(self, lv, big, unit, wait, extra, v):
            self.pill.set_text(PILL_WORD[lv])
            set_level_class(self.pill, lv)
            self.big.set_text(big)
            self.unit.set_text(unit)
            self.wait.set_text(wait)
            self.extra.set_text(extra)
            self.extra.set_tooltip_text(extra)
            if v is not None:
                self.spark.push(v)

    class AppRow(Gtk.Box):
        def __init__(self):
            super().__init__(spacing=12)
            self.get_style_context().add_class("ws-row")
            self.icon = Gtk.Image()
            self.icon.set_pixel_size(30)
            self.pack_start(self.icon, False, False, 0)
            mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            mid.set_valign(Gtk.Align.CENTER)
            self.name = label("", ("ws-name",), ellipsize=True)
            self.sub = label("", ("ws-dim",), ellipsize=True)
            mid.pack_start(self.name, False, False, 0)
            mid.pack_start(self.sub, False, False, 0)
            self.pack_start(mid, True, True, 0)
            right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            right.set_valign(Gtk.Align.CENTER)
            right.set_size_request(130, -1)
            self.value = label("", ("ws-value",), xalign=1.0)
            self.share = Gtk.LevelBar()
            self.share.get_style_context().add_class("ws-share")
            for off in (Gtk.LEVEL_BAR_OFFSET_LOW, Gtk.LEVEL_BAR_OFFSET_HIGH,
                        Gtk.LEVEL_BAR_OFFSET_FULL):
                self.share.remove_offset_value(off)
            right.pack_start(self.value, False, False, 0)
            right.pack_start(self.share, False, False, 0)
            self.pack_start(right, False, False, 0)
            self._icon = None

        def update(self, a, key, top, is_culprit):
            icon = icon_for_app(a)
            if icon != self._icon:
                self.icon.set_from_gicon(gicon_for(icon), Gtk.IconSize.DND)
                self.icon.set_pixel_size(30)
                self._icon = icon
            self.name.set_text(a["name"])
            self.name.set_tooltip_text(a["name"])
            ctx = self.get_style_context()
            (ctx.add_class if is_culprit else ctx.remove_class)("culprit")

            cpu, disk, mem = cell_cpu(a), cell_disk(a), cell_mem(a)
            main = {"cpu": cpu, "disk": disk, "mem": mem}[key]
            if key == "disk" and main == "·":
                main = "can't see"
            elif key == "disk" and main == "waiting":
                main = "waiting for disk"
            self.value.set_text(main or "–")
            v = a[key] or 0
            self.share.set_value(min(1.0, v / top) if top > 0 else 0)

            bits = []
            if key != "cpu" and cpu:
                bits.append(f"Processor {cpu}")
            if key != "disk" and disk not in ("", "·"):
                bits.append("Waiting for disk" if disk == "waiting" else f"Disk {disk}")
            if key != "mem" and mem:
                bits.append(f"Memory {mem}")
            if a["procs"] > 1:
                bits.append(f"{a['procs']} processes")
            if a["name"] == UNSEEN_DISK:
                bits = ["Programs whose disk use is hidden from this account"]
            elif a["name"] == UNSEEN_CPU:
                bits = ["Programs too short-lived to show up on their own"]
            self.sub.set_text("  ·  ".join(bits))

    class Window(Gtk.Window):
        def __init__(self):
            super().__init__(title="Why Slow?")
            self.set_default_size(760, 760)
            self.set_icon_name("utilities-system-monitor")
            self._busy = False
            self._last = None
            self.sampler = Sampler()
            self.user_sort = None
            self.show_all_rows = False
            self.episodes = EpisodeLog()
            self.recent = deque(maxlen=max(1, 15 // REFRESH_SECONDS))

            header = Gtk.HeaderBar(title="Why Slow?", show_close_button=True)
            header.set_subtitle("Checking…")
            self.header = header
            help_btn = Gtk.MenuButton()
            help_btn.set_image(Gtk.Image.new_from_icon_name(
                "help-about-symbolic", Gtk.IconSize.BUTTON))
            help_btn.set_tooltip_text("What do these mean?")
            pop = Gtk.Popover()
            help_text = label("", wrap=True)
            help_text.set_max_width_chars(48)
            help_text.set_markup(
                "<b>How to read this</b>\n\n"
                "A computer feels slow when programs have to <b>wait</b>: for the "
                "processor, for memory, or for the disk. The three cards show how "
                "much waiting is happening right now.\n\n"
                "<span foreground='#2ec27e'>●</span> <b>Fine</b>: under 5 % of the time\n"
                "<span foreground='#e5a50a'>●</span> <b>Busy</b>: you may notice small delays\n"
                "<span foreground='#e5484d'>●</span> <b>Slow</b>: over 20 %, clearly noticeable\n\n"
                "The list below shows which apps use the most of whatever is "
                "busiest. The highlighted row is the most likely cause.\n\n"
                "<small>Disk use of programs run by the system or other accounts "
                "is hidden from this account; it is shown together as one row. "
                "Memory marked * is an estimate. Waiting can lag up to 20 s "
                "behind.</small>")
            help_text.set_margin_top(14)
            help_text.set_margin_bottom(14)
            help_text.set_margin_start(16)
            help_text.set_margin_end(16)
            help_text.show()
            pop.add(help_text)
            help_btn.set_popover(pop)
            header.pack_end(help_btn)
            self.set_titlebar(header)

            scroll = self.scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.add(scroll)
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            page.set_margin_top(18)
            page.set_margin_bottom(22)
            page.set_margin_start(20)
            page.set_margin_end(20)
            scroll.add(page)

            # --- status card
            hero = self.hero = Gtk.Box(spacing=20)
            hero.get_style_context().add_class("ws-card")
            hero.get_style_context().add_class("ws-hero")
            badge = self.badge = Gtk.Box()
            badge.get_style_context().add_class("ws-badge")
            badge.set_valign(Gtk.Align.CENTER)
            badge.set_halign(Gtk.Align.START)
            badge.set_size_request(60, 60)
            self.badge_icon = Gtk.Image()
            self.badge_icon.set_pixel_size(30)
            self.badge_icon.set_halign(Gtk.Align.CENTER)
            self.badge_icon.set_valign(Gtk.Align.CENTER)
            badge.set_center_widget(self.badge_icon)
            hero.pack_start(badge, False, False, 0)
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            words.set_valign(Gtk.Align.CENTER)
            self.eyebrow = label("", ("ws-eyebrow",))
            self.title = label("Checking…", ("ws-hero-title",), wrap=True)
            self.subtitle = label("", ("ws-hero-sub",), wrap=True)
            self.tip = label("", ("ws-tip",), wrap=True)
            for w_ in (self.eyebrow, self.title, self.subtitle, self.tip):
                words.pack_start(w_, False, False, 0)
            hero.pack_start(words, True, True, 0)
            page.pack_start(hero, False, False, 0)

            # --- three resource cards
            cards = Gtk.Box(spacing=12, homogeneous=True)
            self.cards = {}
            for res in RESOURCES:
                c = ResourceCard(res)
                self.cards[res] = c
                cards.pack_start(c, True, True, 0)
            page.pack_start(cards, False, False, 0)

            # --- earlier slowdowns
            self.earlier_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.earlier_card.get_style_context().add_class("ws-card")
            self.earlier_card.pack_start(
                label("Earlier slowdowns", ("ws-section",)), False, False, 0)
            self.earlier_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.earlier_card.pack_start(self.earlier_rows, False, False, 0)
            self.earlier_card.pack_start(
                label("Since this window was opened.", ("ws-dim",)), False, False, 0)
            self.earlier_card.set_no_show_all(True)
            page.pack_start(self.earlier_card, False, False, 0)

            # --- apps
            apps = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            apps.get_style_context().add_class("ws-card")
            head = Gtk.Box(spacing=12)
            self.apps_title = label("What's using your computer", ("ws-section",),
                                    ellipsize=True)
            head.pack_start(self.apps_title, True, True, 0)
            seg = Gtk.Box()
            seg.get_style_context().add_class("linked")
            seg.get_style_context().add_class("ws-seg")
            self.seg = {}
            group = None
            for key, text in (("auto", "Auto"), ("cpu", "Processor"),
                              ("disk", "Disk"), ("mem", "Memory")):
                b = Gtk.RadioButton.new_with_label_from_widget(group, text)
                b.set_mode(False)
                group = group or b
                b.connect("toggled", self._on_seg, key)
                seg.pack_start(b, False, False, 0)
                self.seg[key] = b
            self.seg["auto"].set_tooltip_text(
                "Sort by whatever is busiest right now")
            self._syncing = False
            head.pack_end(seg, False, False, 0)
            apps.pack_start(head, False, False, 0)
            self.follow = label("", ("ws-dim",))
            apps.pack_start(self.follow, False, False, 0)

            self.rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            self.rows = []
            for _ in range(ROWS_MAX):
                r = AppRow()
                r.show_all()            # children visible; the row itself
                r.set_no_show_all(True)  # is shown/hidden by _fill_list
                r.hide()
                self.rows.append(r)
                self.rows_box.pack_start(r, False, False, 0)
            apps.pack_start(self.rows_box, False, False, 0)
            self.empty = label("", ("ws-dim",), xalign=0.5)
            self.empty.set_margin_top(10)
            self.empty.set_margin_bottom(10)
            self.empty.set_no_show_all(True)
            apps.pack_start(self.empty, False, False, 0)
            self.more = Gtk.Button(label="Show all")
            self.more.set_relief(Gtk.ReliefStyle.NONE)
            self.more.set_halign(Gtk.Align.CENTER)
            self.more.connect("clicked", self._on_more)
            apps.pack_start(self.more, False, False, 0)
            page.pack_start(apps, False, False, 0)

            self.refresh()
            # Rates need two readings; take the second one soon.
            GLib.timeout_add(1000, lambda: self.refresh() and False)
            GLib.timeout_add_seconds(REFRESH_SECONDS, self.refresh)

        # ---- events
        def _on_seg(self, button, key):
            if self._syncing or not button.get_active():
                return
            self.user_sort = None if key == "auto" else key
            if self._last:
                self._fill_list(*self._last)

        def _on_more(self, _b):
            self.show_all_rows = not self.show_all_rows
            if self._last:
                self._fill_list(*self._last)

        # ---- sampling
        def refresh(self):
            if not self._busy:
                self._busy = True
                threading.Thread(target=self._collect, daemon=True).start()
            return True

        def _collect(self):
            try:
                snap, err = self.sampler.sample(), None
            except Exception as e:  # keep the window alive on odd /proc races
                snap, err = None, str(e)
            GLib.idle_add(self._apply, snap, err)

        def _apply(self, snap, err):
            self._busy = False
            if snap is None:
                self.title.set_text("Couldn't read the system")
                self.subtitle.set_text(err)
                return False
            d = diagnose(snap["pressure"], snap["apps"], is_swapping(snap))
            self.recent.append((d["worst"], d["who"]))
            if d["worst"]:
                d["who"] = steady_culprit(self.recent, d["worst"], d["who"])
            self._show_hero(d)
            self.episodes.note(time.time(), d["worst"], d["who"], d["value"])
            self._show_earlier()
            for res in RESOURCES:
                self._show_card(res, snap)
            self.header.set_subtitle(
                "Live  ·  updated " + time.strftime("%H:%M:%S"))
            self._last = (snap, d)
            self._fill_list(snap, d)
            return False

        def _show_hero(self, d):
            lv, eyebrow, title, sub, tip = hero_text(d)
            lv = lv if lv in ("ok", "busy", "slow") else "ok"
            set_level_class(self.hero, lv)
            set_level_class(self.badge, lv)
            set_level_class(self.eyebrow, lv)
            self.badge_icon.set_from_icon_name(HERO_ICON[lv], Gtk.IconSize.DND)
            self.badge_icon.set_pixel_size(30)
            self.eyebrow.set_text(eyebrow)
            self.title.set_text(title)
            self.subtitle.set_text(sub)
            self.tip.set_text(tip)

        def _show_card(self, res, snap):
            p = snap["pressure"].get(res)
            v = p["avg10"] if p else None
            lv = level(v)
            wait = f"Waiting {v:.0f}% of the time" if p else "Waiting not reported"
            wait_tip = (f"Programs had to wait for the {RES_LABEL[res].lower()} "
                        f"{v:.0f}% of the last 10 seconds, and "
                        f"{p['avg300']:.0f}% of the last 5 minutes." if p else None)
            if res == "cpu":
                used = snap["cpu_used"]
                big = f"{used:.0f}%" if used is not None else "–"
                unit, extra = "in use", f"{NCPU} cores"
            elif res == "memory":
                m = snap["mem"]
                frac = m["used"] / m["total"] * 100 if m["total"] else 0
                big, unit = f"{frac:.0f}%", "in use"
                extra = f"{human(m['available'])} free"
                if m["swap_total"]:
                    extra += f" · swap {human(m['swap_used'])}"
            else:
                if snap["disk_read"] is None:
                    big, unit, extra = "–", "", ""
                else:
                    total = snap["disk_read"] + snap["disk_write"]
                    num, _, u = human_rate(total).partition(" ")
                    big, unit = num, u
                    extra = (f"Reading {human_rate(snap['disk_read'])} · "
                             f"writing {human_rate(snap['disk_write'])}")
            self.cards[res].update(lv, big, unit, wait, extra, v)
            self.cards[res].wait.set_tooltip_text(wait_tip)

        def _show_earlier(self):
            past = self.episodes.past()
            sig = [(e["res"], e["who"], e["start"], int(e["end"] // 60),
                    level(e["peak"])) for e in past]
            if sig == getattr(self, "_earlier_sig", None):
                return
            self._earlier_sig = sig
            for child in self.earlier_rows.get_children():
                self.earlier_rows.remove(child)
            if not past:
                self.earlier_card.hide()
                return
            for e in reversed(past):
                a = time.strftime("%H:%M", time.localtime(e["start"]))
                b = time.strftime("%H:%M", time.localtime(e["end"]))
                row = Gtk.Box(spacing=10)
                dot = Gtk.Box()
                dot.get_style_context().add_class("ws-dot")
                set_level_class(dot, level(e["peak"]) if e["peak"] >= BUSY_AT else "busy")
                dot.set_valign(Gtk.Align.CENTER)
                row.pack_start(dot, False, False, 0)
                when = label(a if a == b else f"{a}–{b}", ("ws-value",))
                when.set_width_chars(11)
                row.pack_start(when, False, False, 0)
                text = RES_PAST_PHRASE[e["res"]].capitalize()
                if e["who"]:
                    text += f": {e['who']}"
                row.pack_start(label(text, ellipsize=True), True, True, 0)
                self.earlier_rows.pack_start(row, False, False, 0)
            self.earlier_rows.show_all()
            self.earlier_card.set_no_show_all(False)
            self.earlier_card.show_all()
            self.earlier_card.set_no_show_all(True)

        def _fill_list(self, snap, d):
            auto = SORT_KEY[d["worst"]] if d["worst"] else "cpu"
            key = self.user_sort or auto
            self._syncing = True
            self.seg[self.user_sort or "auto"].set_active(True)
            self._syncing = False
            what = {"cpu": "processor", "disk": "disk", "mem": "memory"}[key]
            self.apps_title.set_text(f"What's using the {what}")
            if self.user_sort:
                self.follow.set_text("Sorted by your choice. Click Auto to follow "
                                     "whatever is busiest.")
            elif d["worst"]:
                self.follow.set_text(
                    f"Sorted by {what}, because that is what's busy right now.")
            else:
                self.follow.set_text("Sorted by processor use.")

            cell = {"cpu": cell_cpu, "disk": cell_disk, "mem": cell_mem}[key]
            # Only apps with a noticeable amount; "·" (can't see) is not one.
            ranked = sort_apps(snap["apps"], key)
            apps = [a for a in ranked if cell(a) not in ("", "·")]
            culprit_name = d["who"] if d["worst"] and SORT_KEY[d["worst"]] == key else None

            def is_culprit(a):
                return culprit_name is not None and (
                    a["name"] == culprit_name
                    or _plain(a["name"], d["worst"]) == culprit_name)

            # The cause named at the top always comes first in the list, even
            # when its use is small or can't be seen (a system job).
            if culprit_name:
                found = [a for a in ranked if is_culprit(a)][:1]
                apps = found + [a for a in apps if not found or a is not found[0]]
            self.empty.set_visible(not apps)
            self.empty.set_text(
                f"Nothing is using the {what} noticeably right now."
                if snap["cpu_used"] is not None else "Measuring…")
            top = max((a[key] or 0 for a in apps), default=0)
            limit = ROWS_MAX if self.show_all_rows else ROWS_SHORT
            for i, row in enumerate(self.rows):
                if i < min(limit, len(apps)):
                    a = apps[i]
                    row.update(a, key, top, is_culprit(a))
                    row.show()
                else:
                    row.hide()
            hidden = len(apps) - ROWS_SHORT
            if hidden > 0:
                self.more.set_label("Show fewer" if self.show_all_rows
                                    else f"Show {min(hidden, ROWS_MAX - ROWS_SHORT)} more")
                self.more.show()
            else:
                self.more.hide()

    win = Window()
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    shot = os.environ.get("WHY_SLOW_SNAPSHOT")
    if shot:  # development aid: save how the window looks, then quit
        win.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
        def save():
            import cairo
            child = win.get_child().get_child().get_child()  # scroll > viewport > page
            alloc = child.get_allocation()
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, alloc.width, alloc.height)
            cr = cairo.Context(surf)
            cr.set_source_rgba(0.106, 0.106, 0.106, 1)
            cr.paint()
            child.draw(cr)
            surf.write_to_png(shot)
            Gtk.main_quit()
            return False
        GLib.timeout_add_seconds(int(os.environ.get("WHY_SLOW_SNAPSHOT_AFTER", "8")), save)
    Gtk.main()


# ------------------------------------------------------------ text mode

def run_text(limit=12):
    sampler = Sampler()
    sampler.sample()
    time.sleep(2)
    snap = sampler.sample()
    head, worst, _ = verdict(snap["pressure"], snap["apps"], is_swapping(snap))
    print(head)
    print()
    for res in RESOURCES:
        p = snap["pressure"].get(res)
        lv = level(p["avg10"] if p else None)
        print(f"{RES_LABEL[res]:<10} {lv:<7} {resource_detail(res, snap)}")
    key = SORT_KEY[worst] if worst else "cpu"
    print()
    print(f"{'':4}{'App':<44}{'Processor':>10}{'Disk':>13}{'Memory':>12}")
    for i, a in enumerate(sort_apps(snap["apps"], key)[:limit], 1):
        print(f"{i:3}. {a['name'][:43]:<44}{cell_cpu(a):>10}"
              f"{cell_disk(a):>13}{cell_mem(a):>12}")


if __name__ == "__main__":
    if "--text" in sys.argv:
        run_text()
    else:
        run_gui()
