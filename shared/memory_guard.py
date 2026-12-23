#!/usr/bin/env python3
"""Memory guard of a test pool service (the pool READMEs, "Memory guard").

One file in shared/, used by the Android and the iOS pool (the installers copy it next to each service). The emulator pool and the Simulator pool run side by side on the build hosts; when the
host runs short of RAM, each service on its own takes nodes (emulators, Simulators) out of rotation, one at a time:

  - the signal is the free-memory percentage, `sysctl kern.memorystatus_level`, which an unprivileged account can read:
    the host counts as over-subscribed only at or below DF_MEM_GUARD_MIN_FREE_PCT (15) % free (the default policy: use
    the host's RAM and its fast swap; macOS's own pressure level reaches "warn" long before that). The kernel's pressure level,
    kern.memorystatus_vm_pressure_level (1 normal, 2 warn, 4 critical), counts only when DF_MEM_GUARD_LEVEL is set (0 = off,
    the default). How much swap is in use is not a signal (a Mac runs well with it nearly full); how fast it is read back is one of
    LoadGuard's, below. An unreadable value changes nothing.
  - over-subscribed for DF_MEM_GUARD_SHRINK_AFTER s (30) withholds one more node: it gets no NEW tests
    (a test it runs finishes; nothing is ever interrupted). Again after DF_MEM_GUARD_COOLDOWN s (120) while the pressure stays,
    down to one node: at least one always receives tests, so a run can finish.
  - not over-subscribed for DF_MEM_GUARD_GROW_AFTER s (600) puts one node back, and one more after each further such window, up to
    the configured pool size, never above it.
The service samples every DF_MEM_GUARD_INTERVAL s (5) and writes the decision to a small JSON state file; the pool's dispatcher
reads it before it hands out each test (allowed_from_file). DF_MEM_GUARD=0 turns the guard off (nothing is withheld).

LoadGuard (README "Load cooldown") is the CPU's counterpart, for the whole host: its CPU use averaged DF_LOAD_GUARD_ENTER_PCT (90) %
or more over DF_LOAD_GUARD_WINDOW s (300) puts the host in a cooldown. It gets no new work, what it runs finishes, and it is back
once its CPU use over DF_LOAD_GUARD_RESUME_WINDOW s (60) is below DF_LOAD_GUARD_RESUME_PCT (50) %. The signal is CPU use, not the
load average: Simulators keep the load average at several times the cores on a Mac whose CPU is a quarter idle (it is only shown).
A Mac that keeps reading memory back from swap is in the same cooldown, whatever its CPU says: DF_LOAD_GUARD_SWAP_MB_S (32) MB/s or more
all through DF_LOAD_GUARD_SWAP_WINDOW s (120; a burst, such as a big app coming back, is not enough), until it is below
DF_LOAD_GUARD_SWAP_RESUME_MB_S (8) over the resume window. Its programs wait for the disk, so tests run into their timeouts while the CPU is half idle. macOS only; 0 MB/s turns it off.
Its state is "load" in the memory guard's state and state file. When every host cools down, the dispatchers wait at most
DF_LOAD_GUARD_MAX_WAIT s (600), then use the least loaded one. DF_LOAD_GUARD=0 turns it off.
A release step of a CI job on the host (signing, builds and smoke tests) starts the same cooldown at once, whatever the CPU says,
and holds it until DF_RELEASE_HOLD s (120) after the last one. It is seen in the process list: a CI step of one of DF_RELEASE_USERS
(comma-separated; your project's accounts whose presence means a release job is running, empty by default), accounts that only a release host has. So the release needs no key for the pools. "" turns this part off.

With step_down (the iOS pool) each CPU or swap cooldown also lowers the host's limit by one node, down to one: it was too high for this host.
A release does not. One comes back after each DF_LOAD_GUARD_REGROW s (86400) without another cooldown; 0 = never.
"""
import collections
import ctypes
import json
import os
import pwd
import subprocess
import sys
import threading
import time


def _legacy_env_name(name):
    """COMPATIBILITY (delete with the old service definitions that still set them): the variables were called BZ_MEM_GUARD*, BZ_LOAD_GUARD*
    and BZ_RELEASE_*; the DF_ name wins, the legacy one is read when it is unset."""
    return "BZ_" + name[3:] if name.startswith("DF_") else name


def _env(name, default):
    legacy = _legacy_env_name(name)
    return os.environ.get(name, os.environ.get(legacy, default)) if legacy != name else os.environ.get(name, default)


def env_value(name, default):
    """The environment variable `name` (DF_...) or its legacy name, else `default` (for the runner, which has its own guard settings)."""
    return _env(name, default)


def _env_float(name, default):
    try:
        return float(_env(name, default))
    except ValueError:
        return float(default)


def config_from_env():
    return {
        "enabled": _env("DF_MEM_GUARD", "1") != "0",
        "level": int(_env_float("DF_MEM_GUARD_LEVEL", 0)),
        "min_free_pct": _env_float("DF_MEM_GUARD_MIN_FREE_PCT", 15),
        "interval": _env_float("DF_MEM_GUARD_INTERVAL", 5),
        "shrink_after": _env_float("DF_MEM_GUARD_SHRINK_AFTER", 30),
        "cooldown": _env_float("DF_MEM_GUARD_COOLDOWN", 120),
        "grow_after": _env_float("DF_MEM_GUARD_GROW_AFTER", 600),
    }


SWAP_SLICE = 30  # s: the rate that must stay high is measured over this long
LEVEL_NAMES = {1: "normal", 2: "warn", 4: "critical"}
MAX_WITHHELD = 15  # while the configured size is not known (the iOS pool before its first run)


def read_pressure():
    """(level, free percent) from the kernel, each None when it cannot be read."""
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "kern.memorystatus_level"],
                             capture_output=True, text=True, timeout=10).stdout.split()
        if out:
            values = []
            for text in out[:2]:
                try:
                    values.append(int(text))
                except ValueError:
                    values.append(None)
            values += [None] * (2 - len(values))
            if any(v is not None for v in values):
                return values[0], values[1]
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            total, avail = None, None
            for line in f:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail = int(line.split()[1])
            if total and avail is not None and total > 0:
                return 1, int(round((avail / total) * 100))
    except (OSError, ValueError):
        pass
    return None, None



def load_config_from_env():
    return {
        "enabled": _env("DF_LOAD_GUARD", "1") != "0",
        "enter_pct": _env_float("DF_LOAD_GUARD_ENTER_PCT", 90),
        "window": _env_float("DF_LOAD_GUARD_WINDOW", 300),
        "resume_pct": _env_float("DF_LOAD_GUARD_RESUME_PCT", 50),
        "resume_window": _env_float("DF_LOAD_GUARD_RESUME_WINDOW", 60),
        "max_wait": _env_float("DF_LOAD_GUARD_MAX_WAIT", 600),
        "swap_enter": _env_float("DF_LOAD_GUARD_SWAP_MB_S", 32),
        "swap_window": _env_float("DF_LOAD_GUARD_SWAP_WINDOW", 120),
        "swap_resume": _env_float("DF_LOAD_GUARD_SWAP_RESUME_MB_S", 8),
        "regrow": _env_float("DF_LOAD_GUARD_REGROW", 86400),
        "release_users": _env("DF_RELEASE_USERS", ""),
        "release_hold": _env_float("DF_RELEASE_HOLD", 120),
    }


_mach = {}


def read_cpu_ticks():
    """(busy, total) CPU ticks of the whole host since boot, or None: Linux /proc/stat, macOS host_statistics (no privileges, no process
    started: `top` would add to the load it measures). macOS's counters are 32 bits wide and wrap (LoadGuard.sample)."""
    try:
        with open("/proc/stat", encoding="ascii") as f:
            v = [int(x) for x in f.readline().split()[1:9]]  # user nice system idle iowait irq softirq steal
        return sum(v) - v[3] - v[4], sum(v)
    except (OSError, ValueError, IndexError):
        pass
    try:
        if "host" not in _mach:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            lib.mach_host_self.restype = ctypes.c_uint32
            lib.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
            _mach.update(lib=lib, host=lib.mach_host_self())
        ticks, count = (ctypes.c_uint32 * 4)(), ctypes.c_uint32(4)  # HOST_CPU_LOAD_INFO: user, system, idle, nice
        if _mach["lib"].host_statistics(_mach["host"], 3, ctypes.byref(ticks), ctypes.byref(count)) != 0:
            return None
        return (ticks[0] + ticks[1] + ticks[3]) % 2 ** 32, sum(ticks) % 2 ** 32
    except (OSError, AttributeError):
        return None


def read_swap_ins():
    """Bytes read back from swap since boot, or None: macOS host_statistics64 (vm_stat's "Swapins", no process started). Not on Linux:
    a worker there may swap to compressed RAM, where a high rate says little."""
    if sys.platform != "darwin":
        return None
    try:
        if "host64" not in _mach:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            lib.mach_host_self.restype = ctypes.c_uint32
            lib.host_statistics64.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
            _mach.update(lib64=lib, host64=lib.mach_host_self())
        info, count = (ctypes.c_uint32 * 38)(), ctypes.c_uint32(38)  # HOST_VM_INFO64: struct vm_statistics64, swapins at byte 112
        if _mach["lib64"].host_statistics64(_mach["host64"], 4, ctypes.byref(info), ctypes.byref(count)) != 0 or count.value < 30:
            return None
        return ctypes.c_uint64.from_buffer(info, 112).value * os.sysconf("SC_PAGE_SIZE")
    except (OSError, AttributeError, ValueError):
        return None


def release_step_runs(users):
    """Whether a CI step (Jenkins-style durable-task wrapper) of one of these accounts (comma-separated) runs on this host: its wrapper works in a ".../durable-<id>"
    directory. No process is started on a host without the accounts; an unreadable process list says no."""
    present = []
    for user in filter(None, (u.strip() for u in users.split(","))):
        try:
            present.append(pwd.getpwnam(user).pw_name)
        except KeyError:
            pass
    if not present:
        return False
    try:
        out = subprocess.run(["/bin/ps", "-ww", "-U", ",".join(present), "-o", "command="], capture_output=True, text=True, errors="replace", timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "/durable-" in out


class LoadGuard:
    """Whether this host is in its load cooldown (module docstring)."""

    def __init__(self, source=read_cpu_ticks, clock=time.monotonic, log=None, config=None, release=release_step_runs, swap=read_swap_ins):
        self.cfg = dict(load_config_from_env(), **(config or {}))
        self.release = release
        self.release_seen = self.release_since = None  # the last release step (clock), and since when releases hold the host (time)
        self.source, self.clock, self.log = source, clock, log or (lambda text: print(text, flush=True))
        self.samples = collections.deque()  # (time, busy ticks, total ticks) since the last change
        self.last = None
        self.busy = self.total = 0
        self.cooling_since = None
        self.swap, self.swap_samples, self.swapping_since = swap, collections.deque(), None  # (time, bytes read back from swap)
        self.swap_high_since = None  # since when (clock) the rate has stayed at the limit or above
        self.lock = threading.Lock()

    def _mean(self, window):
        """CPU use in % over the last `window` s, None until the samples reach that far back."""
        if not self.samples:
            return None
        end = self.samples[-1]
        start = next((s for s in reversed(self.samples) if end[0] - s[0] >= window), None)
        if start is None or end[2] <= start[2]:
            return None
        return 100.0 * (end[1] - start[1]) / (end[2] - start[2])

    def sample_release(self):
        """Looks once whether a release step runs here; between two steps and stages the hold keeps the host free."""
        runs, now = self.cfg["enabled"] and self.release(self.cfg["release_users"]), self.clock()
        with self.lock:
            if runs:
                self.release_seen = now
                if self.release_since is None:
                    self.release_since = time.time()
                    self.log("load guard: a release runs on this host: no new work until it is over (what runs finishes)")
            elif self.release_since is not None and (not self.cfg["enabled"] or now - self.release_seen >= self.cfg["release_hold"]):
                self.log(f"load guard: the release is over: takes new work again (after {time.time() - self.release_since:.0f} s)")
                self.release_since = None

    def overloaded(self):
        """In a cooldown of its own (CPU or swap), not a release's."""
        return self.cooling_since is not None or self.swapping_since is not None

    def sample(self):
        """Reads the CPU and the swap once. Returns "cooldown", "resume" or None; both signals at once are one cooldown."""
        self.sample_release()
        before = self.overloaded()
        self._sample_cpu()
        self._sample_swap()
        after = self.overloaded()
        return None if before == after else "cooldown" if after else "resume"

    def _swap_rate(self, window):
        """MB/s read back from swap over the last `window` s, None until the samples reach that far back."""
        if not self.swap_samples:
            return None
        end = self.swap_samples[-1]
        start = next((s for s in reversed(self.swap_samples) if end[0] - s[0] >= window), None)
        return None if start is None or end[0] <= start[0] else (end[1] - start[1]) / (end[0] - start[0]) / 1e6

    def _sample_swap(self):
        """An unreadable counter ends the cooldown, like an unreadable CPU."""
        read, now = self.swap(), self.clock()
        with self.lock:
            if not self.cfg["enabled"] or self.cfg["swap_enter"] <= 0 or read is None:
                self.swap_samples.clear()
                self.swapping_since = self.swap_high_since = None
                return
            self.swap_samples.append((now, read))
            keep = max(SWAP_SLICE, self.cfg["resume_window"])
            while len(self.swap_samples) > 2 and now - self.swap_samples[1][0] >= keep:
                self.swap_samples.popleft()
            if self.swapping_since is None:
                rate = self._swap_rate(SWAP_SLICE)
                if rate is None or rate < self.cfg["swap_enter"]:
                    self.swap_high_since = None
                    return
                if self.swap_high_since is None:
                    self.swap_high_since = now
                if now - self.swap_high_since >= self.cfg["swap_window"]:
                    self.swapping_since = time.time()
                    self.log(f"load guard: {rate:.0f} MB/s read back from swap, high for {self.cfg['swap_window']:.0f} s: cooldown, no new work until "
                             f"it is below {self.cfg['swap_resume']:.0f} MB/s (what runs finishes)")
                return
            rate = self._swap_rate(self.cfg["resume_window"])
            if rate is None or rate >= self.cfg["swap_resume"]:
                return
            self.log(f"load guard: {rate:.0f} MB/s read back from swap over {self.cfg['resume_window']:.0f} s: the swap holds nothing back any "
                     f"more (after {time.time() - self.swapping_since:.0f} s)")
            self.swapping_since = self.swap_high_since = None

    def _sample_cpu(self):
        """An unreadable CPU ends its cooldown: it must not hold a host for ever."""
        ticks, now = self.source(), self.clock()
        with self.lock:
            if not self.cfg["enabled"] or ticks is None:
                self.samples.clear()
                self.last = self.cooling_since = None
                return
            if self.last is not None:
                self.busy += (ticks[0] - self.last[0]) % 2 ** 32
                self.total += (ticks[1] - self.last[1]) % 2 ** 32
            self.last = ticks
            self.samples.append((now, self.busy, self.total))
            keep = max(self.cfg["window"], self.cfg["resume_window"])
            while len(self.samples) > 2 and now - self.samples[1][0] >= keep:
                self.samples.popleft()
            if self.cooling_since is None:
                mean = self._mean(self.cfg["window"])
                if mean is None or mean < self.cfg["enter_pct"]:
                    return
                self.cooling_since = time.time()
                self.log(f"load guard: CPU {mean:.0f} % over {self.cfg['window']:.0f} s: cooldown, no new work until it is below "
                         f"{self.cfg['resume_pct']:.0f} % (what runs finishes)")
                return
            mean = self._mean(self.cfg["resume_window"])
            if mean is None or mean >= self.cfg["resume_pct"]:
                return
            self.log(f"load guard: CPU {mean:.0f} % over {self.cfg['resume_window']:.0f} s: takes new work again "
                     f"(cooldown of {time.time() - self.cooling_since:.0f} s)")
            self.cooling_since = None
            last = self.samples[-1]
            self.samples.clear()  # the busy minutes before the cooldown must not start the next one
            self.samples.append(last)

    def snapshot(self):
        with self.lock:
            span = self.samples[-1][0] - self.samples[0][0] if self.samples else 0
            cpu = self._mean(min(self.cfg["resume_window"], span)) if span > 0 else None
            swap_span = self.swap_samples[-1][0] - self.swap_samples[0][0] if self.swap_samples else 0
            swap = self._swap_rate(min(self.cfg["resume_window"], swap_span)) if swap_span > 0 else None
            try:
                load1 = round(os.getloadavg()[0], 1)
            except OSError:
                load1 = None
            return {"enabled": self.cfg["enabled"], "cpu_pct": None if cpu is None else round(cpu), "load1": load1, "cores": os.cpu_count(),
                    "cooling": self.overloaded() or self.release_since is not None,
                    "since": self.release_since or min(filter(None, (self.cooling_since, self.swapping_since)), default=None),
                    "swap_in_mb_s": None if swap is None else round(swap, 1), "swapping": self.swapping_since is not None,
                    "release": self.release_since is not None, "resume_pct": self.cfg["resume_pct"]}


def load_cooldown(memory):
    """The "load" of a guard state or of a /v1/health "memory" while that host cools down, else None (also for an older service)."""
    load = (memory or {}).get("load") if isinstance(memory, dict) else None
    return load if isinstance(load, dict) and load.get("cooling") is True else None


def load_text(memory):
    """"CPU 97 %, load 812 on 14 cores" for the dashboards and logs, "" when the host does not say."""
    load = (memory or {}).get("load") if isinstance(memory, dict) else None
    if not isinstance(load, dict):
        return ""
    parts = ["a release runs here"] if load.get("release") else []
    if load.get("cpu_pct") is not None:
        parts.append(f"CPU {load['cpu_pct']} %")
    if load.get("load1") is not None:
        parts.append(f"load {load['load1']:.0f} on {load.get('cores') or '?'} cores")
    if load.get("swapping"):
        parts.append(f"{load.get('swap_in_mb_s') or 0:.0f} MB/s read back from swap")
    return ", ".join(parts)


def least_loaded(loads):
    """Of {host: "load" of a cooling host}, one without a release, then one that does not swap, then the lowest CPU use, then the lowest load average per core."""
    def rank(host):
        load = loads[host] or {}
        cpu, load1 = load.get("cpu_pct"), load.get("load1")
        return (bool(load.get("release")), bool(load.get("swapping")), 100 if cpu is None else cpu, (load1 or 0) / (load.get("cores") or 1), str(host))
    return min(loads, key=rank)


class MemoryGuard:
    """How many of the configured pool's nodes may receive new tests. `size` is the configured pool size (None: not known yet; the
    guard then only counts how many it withholds, and a caller applies that to its own size with allowed())."""

    def __init__(self, size=None, source=read_pressure, clock=time.monotonic, log=None, config=None, load=None, step_down=False, state=None):
        self.load = load  # the host's LoadGuard, sampled and written with this guard
        self.step_down = step_down  # each cooldown (CPU or swap) lowers the limit by one node
        kept = state if step_down and isinstance(state, dict) else {}  # the last state file: the lowered limit survives a restart
        self.cooldowns, self.cooldown_at = max(0, int(kept.get("cooldowns") or 0)), kept.get("cooldown_at")
        self.cfg = dict(config_from_env(), **(config or {}))
        self.size = size
        self.source, self.clock, self.log = source, clock, log or (lambda text: print(text, flush=True))
        self.withheld = 0
        self.level = None
        self.free_pct = None
        self.elevated_since = None
        self.normal_since = None
        self.last_change = None
        self.lock = threading.Lock()

    def note_size(self, size):
        """A pool size this service was asked to use: the largest one seen is the configured size (iOS: the coordinator's plan)."""
        with self.lock:
            if size and (self.size is None or size > self.size):
                self.size = size

    def set_size(self, size):
        """The pool size the coordinator's dispatcher chose for this Mac (learned from the runs, up to its configured count + 2): the
        Simulators it boots are the pool, also above the configured count."""
        with self.lock:
            if size and size > 0:
                self.size = size
                if self.withheld > size - 1:
                    self.withheld = max(0, size - 1)

    def held(self):
        """The nodes kept from new tests: the memory guard's and those the cooldowns took off the limit; at least one node stays."""
        held = self.withheld + self.cooldowns
        return min(held, max(0, self.size - 1)) if self.size is not None else min(held, MAX_WITHHELD)

    def note_load(self, step, now=None):
        """After each sample of the LoadGuard (its result): a cooldown lowers the limit by one, a long time without one gives one back."""
        if not self.step_down:
            return
        now = time.time() if now is None else now
        with self.lock:
            limit = self.size - 1 if self.size is not None else MAX_WITHHELD
            if step == "cooldown":
                self.cooldown_at = now
                if self.cooldowns < limit:
                    self.cooldowns += 1
                    self.log(f"load guard: this cooldown lowers the limit by one: {self.allowed_text()} receive new tests")
            elif self.cooldowns and self.load.cfg["regrow"] > 0 and now - (self.cooldown_at or 0) >= self.load.cfg["regrow"]:
                if not self.load.overloaded():
                    self.cooldowns, self.cooldown_at = min(self.cooldowns, max(1, limit)) - 1, now
                    self.log(f"load guard: no cooldown for {self.load.cfg['regrow'] / 3600:.0f} h: {self.allowed_text()} receive new tests (one back)")

    def _elevated(self):
        # None (change nothing) when none of the configured signals could be read
        use_level, use_free = self.cfg["level"] > 0, self.cfg["min_free_pct"] > 0
        if not ((use_level and self.level is not None) or (use_free and self.free_pct is not None)):
            return None
        if self.cfg["level"] > 0 and self.level is not None and self.level >= self.cfg["level"]:
            return True
        if self.cfg["min_free_pct"] > 0 and self.free_pct is not None and self.free_pct <= self.cfg["min_free_pct"]:
            return True
        return False

    def sample(self):
        """Reads the pressure once and takes one step when a window has passed. Returns "shrink", "grow" or None."""
        level, free = self.source()
        now = self.clock()
        with self.lock:
            self.level, self.free_pct = level, free
            if not self.cfg["enabled"]:
                self.withheld = 0
                return None
            if self.size is not None:
                self.withheld = min(self.withheld, max(0, self.size - 1))
            elevated = self._elevated()
            if elevated is None:  # unreadable: no information, no step, and the windows start again
                self.elevated_since = self.normal_since = None
                return None
            if elevated:
                self.normal_since = None
                if self.elevated_since is None:
                    self.elevated_since = now
                # the floor: one node keeps receiving tests (a size not known yet: at most MAX_WITHHELD, applied by allowed(size))
                floor_reached = self.size - self.withheld - self.cooldowns <= 1 if self.size is not None else self.withheld >= MAX_WITHHELD
                if (not floor_reached and now - self.elevated_since >= self.cfg["shrink_after"]
                        and (self.last_change is None or now - self.last_change >= self.cfg["cooldown"])):
                    self.withheld += 1
                    self.last_change = now
                    self.log(f"memory guard: pressure {self._describe()} for {now - self.elevated_since:.0f} s: "
                             f"{self.allowed_text()} receive new tests (one more withheld; a running test finishes)")
                    return "shrink"
                return None
            self.elevated_since = None
            if self.normal_since is None:
                self.normal_since = now
            if (self.withheld > 0 and now - self.normal_since >= self.cfg["grow_after"]
                    and (self.last_change is None or now - self.last_change >= self.cfg["grow_after"])):
                self.withheld -= 1
                self.last_change = now
                self.log(f"memory guard: pressure normal for {now - self.normal_since:.0f} s: {self.allowed_text()} receive new tests "
                         f"(one back in rotation)")
                return "grow"
            return None

    def _describe(self):
        name = LEVEL_NAMES.get(self.level, str(self.level))
        return f"{name} (level {self.level}, {self.free_pct if self.free_pct is not None else '?'} % free)"

    def allowed(self, size=None):
        """The nodes of a pool of `size` (default the configured size) that may receive new tests: at least 1, never above size."""
        size = size if size is not None else self.size
        if size is None:
            return None
        return max(1, size - self.withheld - self.cooldowns) if size >= 1 else size

    def allowed_text(self):
        return f"{self.allowed()} of {self.size}" if self.size else f"all but {self.held()}"

    def snapshot(self):
        load = {"load": self.load.snapshot()} if self.load else {}
        with self.lock:
            return {**load, "enabled": self.cfg["enabled"], "level": self.level, "free_pct": self.free_pct,
                    "pressure": LEVEL_NAMES.get(self.level, "unknown") if self.level is not None else "unknown",
                    "size": self.size, "withheld": self.held(), "cooldowns": self.cooldowns, "cooldown_at": self.cooldown_at,
                    "allowed": self.allowed(), "updated": time.time()}

    def write(self, path):
        data = self.snapshot()
        tmp = f"{path}.tmp{os.getpid()}"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, path)
        except OSError:
            pass
        return data


def read_state(path, max_age=60.0, now=None):
    """The guard state a service wrote, or None when it is missing, unreadable or older than max_age (the service is not running:
    nothing is withheld)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or (now if now is not None else time.time()) - float(data.get("updated", 0)) > max_age:
        return None
    return data


def withheld_from_file(path, max_age=60.0):
    data = read_state(path, max_age) if path else None
    try:
        return max(0, int((data or {}).get("withheld", 0)))
    except (TypeError, ValueError):
        return 0


def allowed_from_file(path, size, max_age=60.0):
    """Before each test: how many of `size` nodes may receive new tests (size when there is no fresh guard state)."""
    return max(1, size - withheld_from_file(path, max_age)) if size >= 1 else size


def run_loop(guard, path, on_sample=None, stop=None):
    """The service's guard thread: sample, write the state file, then on_sample(guard, step) (e.g. retire idle withheld nodes)."""
    while not (stop and stop.is_set()):
        try:
            if guard.load:
                guard.note_load(guard.load.sample())
            step = guard.sample()
            guard.write(path)
            if on_sample:
                on_sample(guard, step)
        except Exception as error:  # the guard must never take the service down
            guard.log(f"memory guard: {str(error)[:200]}")
        if stop:
            stop.wait(guard.cfg["interval"])
        else:
            time.sleep(guard.cfg["interval"])


def start(guard, path, on_sample=None):
    stop = threading.Event()
    threading.Thread(target=run_loop, args=(guard, path, on_sample, stop), daemon=True).start()
    return stop
