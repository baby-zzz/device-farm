#!/usr/bin/env python3
"""The Android emulator pool and its sharded e2e runner (README.md). Used by the pool service
(android_pool_service.py, which runs `emulator_pool.py run` as a child per job) and by hand on a build Mac.

  emulator_pool.py run --work <checkout> --results <dir> --size N [--tests-file F] [--skip-build --apk A --test-apk T]
      builds the debug APK and the e2e APK of <checkout>/android with Gradle, readies N emulators (boot from the
      AVD's ready snapshot, or a reset to it when already up), installs both APKs, and runs the tests (all of
      app/src/androidTest, or the "Class/test" lines of F) one `am instrument` per test with `pm clear` before each
      (what the Gradle build's AndroidX Test Orchestrator + clearPackageData does), handed out from one queue, longest
      first, to whichever emulator is free. Exit 0 all passed, 1 a test failed, 2 the build or the pool failed.
      The line "AndroidUnitTests/all" in F (the pool's unit mode, README "Unit tests in the pool") adds the JVM unit and Robolectric
      tests: right after the APK build, while the emulators run the e2e tests, a second Gradle build on the same daemon runs
      testDebugUnitTest and koverXmlReportDebug (only that one when F has no e2e test, and no emulator is touched); their JUnit and
      Kover XML go to <results>/unit/ under their paths below the project directory (what SonarQube reads), the Gradle output to
      <results>/unit-gradle.log, the verdict into summary.json as the test AndroidUnitTests/all. A unit run that ends without a
      verdict (Gradle failed with no failed test and no compile error: a lost daemon, memory) makes the run exit 2.
      With DF_ANDROID_DISPATCH_HOSTS (the coordinator, README "Coordinator and workers") the same queue also feeds the emulators of
      the worker services named there (pool_workers.py): each is asked for a session before the build starts (its emulators boot
      meanwhile), gets the APKs built here, and runs the tests this queue hands to its emulators, one at a time, like local ones.
  emulator_pool.py session --dir D --results R --size N
      a worker's side of such a session (the worker service runs it for its coordinator): readies the allowed emulators, waits for
      the APKs in D/apks/, then runs the commands the service writes to D/cmd/ ("run this test on emulator i", "park i", "ready i")
      and writes each one's result next to it; the slots' state in D/state.json. Ends at D/done, or when the coordinator has not
      asked for the session's state for DF_ANDROID_SESSION_IDLE s (default 120: it is gone).
  emulator_pool.py <name> ...   a command a configured plugin added (CONFIG.md "Plugins"), run by that plugin's service routes
  emulator_pool.py boot N       readies N emulators (creates AVDs and ready snapshots when missing) and leaves them up
  emulator_pool.py retire K     stops the pool emulators from slot K on (the memory guard between runs; K >= 1)
  emulator_pool.py stop-all     stops every pool emulator
  emulator_pool.py status       one line per slot: serial, up/down, AVD
  emulator_pool.py pause <serial> [--minutes N] [--reason "..."]   a phone of this host takes no tests and is sent nothing for N minutes
                                (default 60, at most 1440); resume <serial> ends it early; paused lists them (README "Pausing a phone")

Per-test lines: "pool <i>: ✔ Class/test 12.3 s" (✘ failed, ↷ skipped by an assumption, ⟲ to be retried). A failed
test runs once more (DF_ANDROID_ATTEMPTS, default 2): a failure followed by a pass is reported as flaky, not hidden.
A stuck emulator (a test past its time limit and a failed health check, or adb losing the device) is taken out of
the pool: its test goes back to the queue without counting as an attempt, the emulator is killed and booted again
from its snapshot, health-checked, and comes back in when it passes (every DF_ANDROID_PROBE_EVERY s, default 20).
A test without result whose logcat shows the app's startup ANR ("failed to complete startup": the host is overloaded) is such an
infrastructure failure too; that emulator rests DF_ANDROID_OVERLOAD_REST s (30) and is health-checked instead of booted again. A test that
failed or broke its emulator runs again on another host's emulator first, else another emulator, else the same one (README "Failures").
Memory guard (memory_guard.py, README "Memory guard"): before each test is handed out, the runner reads the service's guard state
(DF_ANDROID_STATE/memory-guard.json, or DF_ANDROID_GUARD_FILE): while the host is short of RAM only the first `allowed` emulators that are up
get new tests (at least one); the others finish the test they run and get nothing more. One held back that long (DF_MEM_GUARD_PARK_AFTER
s, default 60) is shut down, and booted again from its snapshot when it is let back in. `run` boots only the allowed emulators at its
start; the others join as the guard lets them.

Environment: ANDROID_HOME, JAVA_HOME, DF_ANDROID_STATE (AVDs, durations; default ~/.device-farm-android-pool), DF_ANDROID_PORT_BASE
(5600; slot i uses console port base+2i), ANDROID_ADB_SERVER_PORT (5137: a server of its own, so another user's adb
on 5037 never sees or kills the pool), DF_ANDROID_IMAGE, DF_ANDROID_DEVICE, DF_ANDROID_RAM_MB, DF_ANDROID_CORES, DF_ANDROID_GPU, DF_ANDROID_CAMERA (back camera:
virtualscene | emulated), DF_ANDROID_NICE, DF_ANDROID_GRADLE_WORKERS, DF_ANDROID_GRADLE_XMX, DF_ANDROID_UNIT_FORKS, DF_ANDROID_UNIT_HEAP.
"""
import argparse
import collections
import contextlib
import datetime
import fcntl
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from xml.sax.saxutils import escape, quoteattr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pool_config  # noqa: E402  (every setting with its default: README "Configuration"; it also puts ../../shared on the path)
import memory_guard  # noqa: E402  (shared/memory_guard.py)


_C = pool_config.load_or_exit()
STATE = os.path.expanduser(_C["state"] or "~/.device-farm-android-pool")
SDK = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or os.path.expanduser("~/Library/Android/sdk")
ADB = os.environ.get("ADB") or (os.path.join(SDK, "platform-tools", "adb") if os.path.isfile(os.path.join(SDK, "platform-tools", "adb")) else shutil.which("adb") or "adb")
EMULATOR = os.path.join(SDK, "emulator", "emulator")
AVDMANAGER = os.path.join(SDK, "cmdline-tools", "latest", "bin", "avdmanager")
CFG = {
    "driver": _C["driver"],
    "redroid_port_base": _C["redroid_port_base"],
    "redroid_prefix": _C["redroid_prefix"],
    "redroid_image": _C["redroid_image"],
    "port_base": _C["port_base"],
    "adb_port": os.environ.get("ANDROID_ADB_SERVER_PORT", "5137"),
    "image": _C["image"],
    "device": _C["device"],
    "ram": _C["ram_mb"],
    "cores": _C["cores"],
    "gpu": _C["gpu"],
    "camera": _C["camera"],
    "nice": _C["nice"],
    "attempts": _C["attempts"],
    "min_timeout": _C["min_timeout"],
    "max_timeout": _C["max_timeout"],
    "probe_every": _C["probe_every"],
    "boot_timeout": _C["boot_timeout"],
    "gradle_workers": _C["gradle_workers"],
    "gradle_xmx": _C["gradle_xmx"],
    # the unit tests' JVMs (-PtestForks, -PtestHeap of the project's build): the CI agent's numbers
    "unit_forks": _C["unit_forks"],
    "unit_heap": _C["unit_heap"],
    "max_infra": _C["max_infra"],
    # an emulator whose app did not finish starting (startup ANR: the host is overloaded) rests this long before its health check
    "overload_rest": _C["overload_rest"],
    # the memory guard's state file (written by the service) and how often a held-back emulator asks again
    "guard_file": _C["guard_file"],
    "gate_every": _C["gate_every"],
    "park_after": float(memory_guard.env_value("DF_MEM_GUARD_PARK_AFTER", "60")),
    # the coordinator: this Mac's label in the log when it dispatches to workers (host_label, set by the service)
    "host_label": _C["host_label"] if _C["dispatch_hosts"].strip() else "",
    # a worker's session: the coordinator is gone after this many seconds without asking for the state; the APKs must arrive within
    "session_idle": _C["session_idle"],
    "session_apk_wait": _C["session_apk_wait"],
    # what the test APK must instrument (a worker installs APKs its coordinator built)
    "app_id": _C["app_id"],
    # phones on this Mac's USB (README "Phones on USB"): adb serials, slots after the emulators
    # worker label -> serial of the phone sharing its battery: the worker takes no new tests while that phone rests (README "Power link")
    "power_links": {str(k): str(v) for k, v in (_C["power_links"] or {}).items()},
    "usb_devices": [d for d in re.split(r"[\s,]+", " ".join(_C["usb_devices"]).strip()) if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", d)],
    # a phone's cool-down (README "Phones on USB"): no tests below `low` % battery or while it is hot (thermal status MODERATE or
    # above, or a battery this warm when the phone has no thermal HAL) until it is back at `resume` % and at most `cool_c` °C
    "phone_battery_low": _C["phone_battery_low"],
    "phone_battery_resume": _C["phone_battery_resume"],
    "phone_hot_c": _C["phone_hot_c"],
    "phone_cool_c": _C["phone_cool_c"],
    "phone_check_every": _C["phone_check_every"],
    # a phone that should charge and does not (README "Phones on USB", "Not charging"): below `charge_below` %, neither charging nor
    # full, and not holding a charge limit on purpose (charging state long-life or adaptive at `hold_min` % or more). It rests, and
    # after `fault_grace` s the pool re-attaches its USB (at most `reattach_tries` times, `reattach_every` s apart); still not
    # charging after that, the phone is "failed": the Grafana alert "Pool phone not charging" asks a person to replug it
    "phone_charge_below": _C["phone_charge_below"],
    "phone_hold_min": _C["phone_hold_min"],
    "phone_fault_grace": _C["phone_fault_grace"],
    "phone_reattach_tries": _C["phone_reattach_tries"],
    "phone_reattach_every": _C["phone_reattach_every"],
}
READY_MARK = "df-ready"
PROJECT = _C["project_dir"]  # the Gradle project's directory in the checkout
SNAPSHOT = f"{_C['resource_prefix']}-ready"
# the unit mode's one "test" (README "Unit tests in the pool"): every JVM unit and Robolectric test of the project, with Kover coverage
UNIT_CLASS = _C["unit_class"]
UNIT_TEST = f"{UNIT_CLASS}/all"
UNIT_RESULTS = _C["unit_results"]
KOVER_XML = os.path.join(*_C["unit_coverage_xml"].split("/")) if _C["unit_coverage_xml"] else ""
TEST_SOURCES = os.path.relpath(_C["test_sources"], _C["project_dir"])  # below the Gradle project (default app/src/androidTest)
APK = os.path.join(*_C["apk"].split("/"))
TEST_APK = os.path.join(*_C["test_apk"].split("/"))
BUILD_TASKS = list(_C["build_tasks"])
UNIT_TASKS = list(_C["unit_tasks"])

_print_lock = threading.Lock()


def say(text):
    with _print_lock:
        print(text, flush=True)


# --- pure helpers (tested) --------------------------------------------------------------------------------------------------
TOP_CLASS = re.compile(r"^((?:(?:abstract|open|internal|public|data|private)\s+)*)class\s+(\w+)", re.M)
TEST_FUN = re.compile(r"@Test\b(?:\([^)]*\))?\s*(?:@[\w.]+(?:\([^)]*\))?\s*)*(?:(?:public|internal|open|override|suspend)\s+)*fun\s+(\w+)\s*\(")
PACKAGE = re.compile(r"^package\s+([\w.]+)", re.M)


def discover_tests(src_dir):
    """{'SimpleClass': {'fqcn': 'pkg.SimpleClass', 'tests': ['testA', ...]}} from the Kotlin/Java sources of androidTest:
    the top-level (column 0) non-abstract classes and the @Test functions in each. A simple name defined twice is left out
    (a request could not say which one it means)."""
    found, dupes = {}, set()
    for root, _, files in os.walk(src_dir):
        for name in sorted(files):
            if not name.endswith((".kt", ".java")):
                continue
            with open(os.path.join(root, name), encoding="utf-8", errors="replace") as f:
                text = f.read()
            pkg = PACKAGE.search(text)
            heads = list(TOP_CLASS.finditer(text))
            for i, head in enumerate(heads):
                modifiers, cls = head.group(1), head.group(2)
                end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
                tests = sorted(set(TEST_FUN.findall(text[head.end():end])))
                if "abstract" in modifiers or "private" in modifiers or not tests:
                    continue
                if cls in found:
                    dupes.add(cls)
                found[cls] = {"fqcn": f"{pkg.group(1)}.{cls}" if pkg else cls, "tests": tests}
    for cls in dupes:
        found.pop(cls, None)
    return found


def parse_instrument(text):
    """The per-test results of `am instrument -r` output: [{'class', 'test', 'status', 'detail'}], status passed | failed |
    skipped (ignored or an assumption failure); plus the run's own end: ('ok' | 'crashed', message)."""
    results, current = [], {}
    key = None
    run_end, message = None, ""
    for line in text.splitlines():
        if line.startswith("INSTRUMENTATION_STATUS: "):
            k, _, v = line[len("INSTRUMENTATION_STATUS: "):].partition("=")
            current[k] = v
            key = k
        elif line.startswith("INSTRUMENTATION_STATUS_CODE: "):
            code = line.split(":", 1)[1].strip()
            if code != "1":  # 1 = test started
                status = {"0": "passed", "-3": "skipped", "-4": "skipped"}.get(code, "failed")
                results.append({"class": current.get("class", ""), "test": current.get("test", ""), "status": status,
                                "detail": current.get("stack", "")[:8000]})
            current, key = {}, None
        elif line.startswith("INSTRUMENTATION_RESULT: "):
            k, _, v = line[len("INSTRUMENTATION_RESULT: "):].partition("=")
            if k in ("shortMsg", "longMsg"):
                message = (message + " " + v).strip()
            key = None
        elif line.startswith("INSTRUMENTATION_CODE: "):
            run_end = "ok" if line.split(":", 1)[1].strip() == "-1" else "crashed"
            key = None
        elif line.startswith("INSTRUMENTATION_FAILED: "):
            run_end, message = "crashed", line
        elif key == "stack":
            current["stack"] = current.get("stack", "") + "\n" + line
    if message and "crash" in message.lower():
        run_end = "crashed"
    return results, (run_end or "crashed", message)


def instrument_outcome(text, fqcn, test):
    """passed | failed | skipped, and a detail, for ONE test's `am instrument -r` output."""
    results, (end, message) = parse_instrument(text)
    for r in results:
        if r["class"] == fqcn and r["test"] == test:
            if r["status"] == "passed" and end != "ok":
                return "failed", f"the instrumentation ended badly after the test: {message}"
            return r["status"], r["detail"]
    return "failed", f"no result for the test ({message or 'no output'})"


def startup_anr(logcat, app_id):
    """The app's process was started but did not finish starting within Android's limit ("ANR in <app>", "Reason: Process
    ProcessRecord{... <pid>:<app>/u0aNNN} failed to complete startup"). On a test that produced no result this is the emulator's
    host being overloaded, not the test: the app never ran its code (a pool host once)."""
    return re.search(r"Reason: Process ProcessRecord\{\S+ \d+:" + re.escape(app_id) + r"/\S+\} failed to complete startup", logcat or "") is not None


def test_timeout(seconds):
    """The time limit of one test: 3 x its recorded duration, within [min_timeout, max_timeout]."""
    return max(CFG["min_timeout"], min(CFG["max_timeout"], 3 * float(seconds or 0)))


def junit_xml(fqcn, cases):
    """A JUnit XML report of one class. cases: [{'test', 'status', 'seconds', 'detail', 'note'}]."""
    failures = sum(1 for c in cases if c["status"] == "failed")
    skipped = sum(1 for c in cases if c["status"] == "skipped")
    total = sum(c["seconds"] for c in cases)
    out = [f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name={quoteattr(fqcn)} tests="{len(cases)}" failures="{failures}" '
           f'errors="0" skipped="{skipped}" time="{total:.3f}">']
    for c in cases:
        out.append(f'  <testcase classname={quoteattr(fqcn)} name={quoteattr(c["test"])} time="{c["seconds"]:.3f}">')
        if c["status"] == "failed":
            first = (c.get("detail") or "failed").strip().splitlines()[0][:300] if (c.get("detail") or "").strip() else "failed"
            out.append(f'    <failure message={quoteattr(first)}>{escape(c.get("detail") or "")}</failure>')
        elif c["status"] == "skipped":
            out.append("    <skipped/>")
        if c.get("note"):
            out.append(f"    <system-out>{escape(c['note'])}</system-out>")
        out.append("  </testcase>")
    out.append("</testsuite>\n")
    return "\n".join(out)


# --- the scheduler (tested with fake slots) ---------------------------------------------------------------------------------
def slot_key(slot):
    """A slot's identity in a run: its host (None: this Mac) and its index there."""
    return getattr(slot, "host", None), slot.index


def slot_name(slot):
    """How a slot appears in the log: "pool 2" on this Mac alone, "<host> pool 2" in a run over several hosts."""
    return getattr(slot, "name", None) or f"pool {slot.index + 1}"


HOLD, WAKE = object(), object()  # _take's answers besides a test: held back by the memory guard / a parked slot let back in


# --- what this host's slots run now (the service's dashboard and /v1/health: "N of M running") -------------------------------
_running, _running_lock = {}, threading.Lock()


def running_file():
    return os.path.join(STATE, "running.json")


def _write_running():
    try:
        os.makedirs(STATE, exist_ok=True)
        tmp = running_file() + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"slots": dict(_running), "pid": os.getpid(), "updated": time.time()}, f)
        os.replace(tmp, running_file())
    except OSError:
        pass


@contextlib.contextmanager
def running(slot, test):
    """Notes in DF_ANDROID_STATE/running.json that this host's slot runs `test` while the block runs. A worker's slot (RemoteSlot,
    on the coordinator) is its own host's business and is not noted here."""
    local = getattr(slot, "worker", None) is None
    if local:
        with _running_lock:
            _running[str(slot.index)] = test
            _write_running()
    try:
        yield
    finally:
        if local:
            with _running_lock:
                _running.pop(str(slot.index), None)
                _write_running()


class Scheduler:
    """One queue of tests, longest first; each slot (emulator) takes the next test when free. slot.run(test, timeout) returns
    (status, seconds, detail) with status passed | failed | skipped | infra; infra (the emulator itself failed) puts the test back
    without counting an attempt and takes the slot out until slot.recover() returns True. A failed test is retried up to
    attempts in all; a test that hit `max_infra` infrastructure failures is failed.
    Memory guard: gate() (None: no guard) is asked before EVERY test is handed out and returns how many slots may receive new tests;
    a slot may take one when fewer than that many slots that are up rank before it (by index), so at least one always does. A held
    back slot keeps nothing from finishing (its running test was never interrupted) and waits; after park_after s held back it is
    parked (slot.park(): the emulator is shut down), and a parked slot that is let back in is readied first (slot.recover()).
    Several hosts (the coordinator, README "Coordinator and workers"): a slot may have a `host` (a worker's label); its gate is then
    gates[host] (that worker's guard) and its rank counts only the slots of the same host. A slot's `name` labels its log lines.
    Elsewhere first: a test that failed or hit an infrastructure failure on a slot runs again on another host's slot when one that
    can take tests (up, not held back, not parked) exists, else on another slot of the same host, and only then on the same slot: an
    overloaded Mac (a pool host once: every test on its three emulators ended in a startup ANR, and the retries went to the same
    emulators) does not decide a test's verdict alone. Such a test waits in the queue for a better slot rather than taking this one."""

    def __init__(self, slots, tests, durations, attempts=2, max_infra=3, probe_every=20.0, log=say, gate=None, gate_every=2.0,
                 park_after=60.0, gates=None, cool_every=10.0, power_links=None, node_pause=None, load_of=None, load_max_wait=600.0):
        self.slots, self.log = list(slots), log
        # load_of(host or None for this one) -> its "load" while the host is in its load cooldown, else None (README "Load cooldown")
        self.load_of, self.load_max_wait = load_of, load_max_wait
        self.load_held = {}  # slots withheld while their host cools down (slot key -> host)
        self.load_wait_since = time.time()  # since when no slot outside a cooling host could take a test
        self.load_released = None  # (host,) used although it is cooling: every host was, for load_max_wait s
        # node_pause(key) -> a running pause entry or None (pause_of): a person paused a node (README "Pausing a node"); None = never
        self.node_pause = node_pause
        self.node_held = {}  # emulator slots withheld while their node is paused (slot key -> why)
        self.power_links = dict(power_links or {})  # worker label -> serial of the phone that shares its battery (README "Power link")
        self.power_held = {}  # workers' slots withheld while their linked phone rests (slot key -> why), and the one-time notes
        self.power_noted = set()
        self.cool_seen = set()  # phones whose cool-down _cooling has read at least once in this run
        self.cool_every = cool_every
        self.resting = {}  # phones in their cool-down (slot key -> why): no new tests
        self.gate, self.gate_every, self.park_after = gate, gate_every, park_after
        self.gates = dict(gates or {})
        self.held = set()  # slots held back by the memory guard (for the log: one line when it changes)
        self.threads = []
        self.feeding = False  # a producer may still add slots (emulators still booting)
        self.attempts, self.max_infra, self.probe_every = attempts, max_infra, probe_every
        self.durations = durations
        order = sorted(tests, key=lambda t: (-float(durations.get(t, 60)), t))
        self.queue = collections.deque(order)
        self.cv = threading.Condition()
        self.in_flight = 0
        self.tries = collections.Counter()
        self.infra = collections.Counter()
        self.history = collections.defaultdict(list)  # test -> [(status, seconds, detail, slot)]
        self.avoid = collections.defaultdict(set)  # test -> slot keys where it failed or the emulator failed under it
        self.final = {}
        self.health = {slot_key(s): "up" for s in slots}
        self.stopped = False

    def finished(self):
        """Nothing is left to hand out or waiting for a result (a producer stops adding slots then)."""
        with self.cv:
            return self.stopped or (not self.queue and not self.in_flight)

    def _permitted(self, slot):
        """The memory guard, before a test is handed to slot (under self.cv): may it receive a new test?"""
        if getattr(slot, "device", False):  # a phone on USB uses none of the host's RAM
            return True
        host = getattr(slot, "host", None)
        gate = self.gates.get(host, self.gate) if host is not None else self.gate
        if gate is None:
            return True
        try:
            allowed = gate()
        except Exception:  # an unreadable guard withholds nothing
            allowed = None
        if allowed is None:
            ok = True
        else:
            rank = sum(1 for s in self.slots if getattr(s, "host", None) == host and s.index < slot.index
                       and not getattr(s, "device", False) and self.health.get(slot_key(s)) == "up")
            ok = rank < max(1, allowed)
        key = slot_key(slot)
        if not ok and key not in self.held:
            self.held.add(key)
            where = f" of {host}" if host else ""
            self.log(f"{slot_name(slot)}: memory pressure: gets no new tests ({max(1, allowed)} emulators{where} receive tests)")
        elif ok and key in self.held:
            self.held.discard(key)
            self.log(f"{slot_name(slot)}: memory pressure lower: receives tests again")
        return ok

    def _can_take(self, slot):
        """(under self.cv) Could slot take a test now or soon: up, not held back by its memory guard, not parked."""
        key = slot_key(slot)
        return (self.health.get(key) == "up" and key not in self.held and key not in self.resting and key not in self.power_held
                and key not in self.node_held and key not in self.load_held
                and not getattr(slot, "parked", False))

    def _eligible(self, test, slot):
        """(under self.cv) May slot take test? Not where the test already failed while a slot elsewhere could take it: another host
        first, then another slot of the same host (class docstring, "Elsewhere first")."""
        avoid = self.avoid.get(test)
        if not avoid:
            return True
        key = slot_key(slot)
        others = [s for s in self.slots if slot_key(s) != key and self._can_take(s)]
        hosts = {k[0] for k in avoid}
        if key[0] in hosts and any(getattr(s, "host", None) not in hosts for s in others):
            return False
        return not (key in avoid and any(slot_key(s) not in avoid for s in others))

    def _read_cooling(self, slot):
        """The one reading of a phone's cool-down (slot.cooling(): why it rests, or None): _cooling and the power link both use it.
        An unreadable phone is the health check's business, not the cool-down's: None."""
        try:
            return slot.cooling()
        except Exception:
            return None

    def _cooling(self, slot):
        """A phone in its cool-down (slot.cooling(): DeviceSlot, or a worker's phone as its session reports it) takes no new test until
        it has charged and cooled; True while it rests (after waiting cool_every s), False when it may take a test."""
        check = getattr(slot, "cooling", None)
        if check is None:
            return False
        why = self._read_cooling(slot)
        key = slot_key(slot)
        with self.cv:
            self.cool_seen.add(key)
            was = key in self.resting
        if bool(why) != was:  # a phone without a PIN sleeps while it rests and is woken for its next test (DeviceSlot.rest/wake)
            try:
                (slot.rest if why else slot.wake)() if hasattr(slot, "rest") else None
            except (OSError, subprocess.SubprocessError):
                pass
            if was and not why and hasattr(slot, "resumed"):  # back from a pause: checked, APKs installed again, before its next test
                ok, detail = slot.resumed()
                if not ok:
                    self.log(f"{slot_name(slot)}: checked after its pause: {detail}")
        with self.cv:
            if not why:
                if self.resting.pop(key, None) is not None:
                    self.log(f"{slot_name(slot)}: charged and cool again: receives tests again")
                return False
            if key not in self.resting:
                self.log(f"{slot_name(slot)}: cooling down ({why}): gets no new tests")
                self.cv.notify_all()  # a test waiting for a slot elsewhere may now take another
            self.resting[key] = why
            if self.stopped or (not self.queue and not self.in_flight):
                return False  # nothing left: _take ends the slot's worker
            self.cv.wait(self.cool_every)
            return True

    def _power_phone(self, host):
        """(under self.cv) The linked phone's slot for worker `host` (a DeviceSlot of this host with the configured adb serial), or None."""
        serial = self.power_links.get(host)
        if not serial:
            return None
        return next((s for s in self.slots if getattr(s, "host", None) is None and getattr(s, "serial", None) == serial), None)

    def _power_rest(self, slot):
        """Power link (README "Power link"): a worker's slot whose linked phone rests (its whole cool-down, CHARGING or DISCHARGING, until
        it is back on duty) takes no new test; True while withheld (after waiting cool_every s). A running test finishes, nothing is
        parked or stopped. Fails open: a phone that is not a slot of this run, is down or whose power cannot be read withholds nothing."""
        host = getattr(slot, "host", None)
        if host is None or host not in self.power_links:
            return False
        key = slot_key(slot)
        with self.cv:
            phone = self._power_phone(host)
            usable = phone is not None and self.health.get(slot_key(phone)) == "up"
            seen = usable and slot_key(phone) in self.cool_seen
            why = self.resting.get(slot_key(phone)) if seen else None
        if usable and not seen:
            # the phone's own thread has not read its cool-down yet (the start of a run): read it here, with the same function
            why = self._read_cooling(phone) if hasattr(phone, "cooling") else None
        with self.cv:
            if not usable and (host, "open") not in self.power_noted:
                self.power_noted.add((host, "open"))
                self.log(f"{host}: power link to phone {self.power_links[host]}: phone not usable in this run, {host} is not withheld")
            if not why:
                if self.power_held.pop(key, None) is not None:
                    if not any(k[0] == host for k in self.power_held):
                        self.log(f"{host}: phone {self.power_links[host]} is back on duty: {host} receives tests again")
                return False
            if key not in self.power_held:
                if not any(k[0] == host for k in self.power_held):
                    self.log(f"{host}: no new tests while phone {self.power_links[host]} rests ({why})")
                self.power_held[key] = why
                self.cv.notify_all()  # a test waiting for another slot may take one now
            if self.stopped or (not self.queue and not self.in_flight):
                return False
            self.cv.wait(self.cool_every)
            return True

    def _node_rest(self, slot):
        """A node a person paused (README "Pausing a node"): the emulator slots of that worker (or, host None, of this coordinator: "local")
        take no new test; True while withheld (after waiting cool_every s). A running test finishes, nothing is parked or stopped, the session
        stays. Phones have their own pause and are not touched. Fails open: an unreadable pause file withholds nothing."""
        if self.node_pause is None or getattr(slot, "device", False):
            return False
        host = getattr(slot, "host", None)
        node = host or "local"
        key = slot_key(slot)
        try:
            entry = self.node_pause(node_key(node))
        except Exception:
            entry = None
        with self.cv:
            if not entry:
                if self.node_held.pop(key, None) is not None and not any(k[0] == host for k in self.node_held):
                    self.log(f"{node}: resumed: receives tests again")
                return False
            if key not in self.node_held:
                if not any(k[0] == host for k in self.node_held):
                    by = f" (by {entry['by']})" if entry.get("by") else ""
                    self.log(f"{node}: paused by the dashboard{by}, no new tests: {pause_text(entry)}")
                self.node_held[key] = pause_text(entry)
                self.cv.notify_all()  # a test waiting for another slot may take one now
            if self.stopped or (not self.queue and not self.in_flight):
                return False
            self.cv.wait(self.cool_every)
            return True

    def _load_rest(self, slot):
        """A host in its load cooldown (README "Load cooldown"): none of its slots, phones included (the host drives them), takes a new test
        until its CPU use is below the resume limit; True while withheld (after waiting cool_every s). A running test finishes, nothing is
        parked or stopped (booting it again would be load). When no other host could take a test for load_max_wait s, the least loaded
        cooling host is used, so a run always ends. Fails open: an unreadable state withholds nothing."""
        if self.load_of is None:
            return False
        loads = {}
        for host in {getattr(s, "host", None) for s in list(self.slots)}:
            try:
                load = self.load_of(host)
            except Exception:
                load = None
            if load:
                loads[host] = load
        host, key = getattr(slot, "host", None), slot_key(slot)
        name = host or "this host"
        with self.cv:
            def could(s):
                k = slot_key(s)
                return (self.health.get(k) == "up" and k not in self.held and k not in self.resting and k not in self.power_held
                        and k not in self.node_held)
            if any(could(s) and getattr(s, "host", None) not in loads for s in self.slots):
                self.load_wait_since, self.load_released = time.time(), None
            elif self.load_released is None or self.load_released[0] not in loads:
                self.load_released = None
                usable = {h: v for h, v in loads.items() if any(could(s) and getattr(s, "host", None) == h for s in self.slots)}
                if usable and time.time() - self.load_wait_since >= self.load_max_wait:
                    pick = memory_guard.least_loaded(usable)
                    self.load_released = (pick,)
                    self.log(f"load cooldown: every host has been overloaded for {self.load_max_wait:.0f} s: {pick or 'this host'}, the least "
                             "loaded, takes tests")
                    self.cv.notify_all()
            if host not in loads or self.load_released == (host,):
                if self.load_held.pop(key, None) is not None and host not in loads and not any(k[0] == key[0] for k in self.load_held):
                    self.log(f"{name}: load cooldown over: receives tests again")
                return False
            if key not in self.load_held:
                if not any(k[0] == key[0] for k in self.load_held):
                    self.log(f"{name}: overloaded ({memory_guard.load_text({'load': loads[host]})}): cooldown, no new tests until its CPU is below "
                             f"{loads[host].get('resume_pct', 50):.0f} %")
                self.load_held[key] = host
                self.cv.notify_all()  # a test waiting for another slot may take one now
            if self.stopped or (not self.queue and not self.in_flight):
                return False
            self.cv.wait(self.cool_every)
            return True

    def _take(self, slot=None):
        """The next test for slot, None when nothing is left, HOLD while the memory guard holds the slot back, WAKE when a parked slot
        is let back in (it is readied before it takes a test)."""
        with self.cv:
            while True:
                if self.stopped:
                    return None
                if not self.queue:
                    if not self.in_flight:
                        return None
                    self.cv.wait()
                    continue
                if slot is None or self._permitted(slot):
                    if getattr(slot, "parked", False):
                        return WAKE
                    test = next((t for t in self.queue if slot is None or self._eligible(t, slot)), None)
                    if test is None:  # only tests that wait for a slot elsewhere: wait for a change (a result, a slot going down)
                        self.cv.wait(self.gate_every)
                        continue
                    self.queue.remove(test)
                    self.in_flight += 1
                    return test
                self.cv.wait(self.gate_every)
                return HOLD

    def _done(self, test, requeue=False, front=False):
        with self.cv:
            self.in_flight -= 1
            if requeue:
                (self.queue.appendleft if front else self.queue.append)(test)
            self.cv.notify_all()

    def _all_down(self):
        return all(h != "up" for h in self.health.values())

    def _worker(self, slot):
        held_since = None
        while True:
            if self.health[slot_key(slot)] != "up":
                if not self._recover(slot):
                    return
            if self._cooling(slot):
                continue
            if self._power_rest(slot):
                continue
            if self._node_rest(slot):
                continue
            if self._load_rest(slot):
                continue
            test = self._take(slot)
            if test is None:
                return
            if test is HOLD:
                held_since = held_since or time.time()
                if (not getattr(slot, "parked", False) and hasattr(slot, "park") and self.park_after >= 0
                        and time.time() - held_since >= self.park_after):
                    slot.park()
                    slot.parked = True
                    self.log(f"{slot_name(slot)}: shut down while the memory guard holds it back (its RAM goes back to the host)")
                continue
            held_since = None
            if test is WAKE:
                slot.parked = False
                ok, why = slot.recover()
                if ok:
                    self.log(f"{slot_name(slot)}: readied again (the memory guard lets it back in)")
                else:
                    with self.cv:
                        self.health[slot_key(slot)] = f"down {why[:80]}"
                continue
            with running(slot, test):
                status, seconds, detail = slot.run(test, test_timeout(self.durations.get(test)))
            self.history[test].append((status, seconds, detail, slot_name(slot)))
            if status in ("failed", "infra"):
                with self.cv:
                    self.avoid[test].add(slot_key(slot))
            if status == "infra":
                self.infra[test] += 1
                if self.infra[test] >= self.max_infra:
                    self.final[test] = ("failed", seconds, f"the emulator failed {self.infra[test]} times under this test: {detail}")
                    self.log(f"{slot_name(slot)}: ✘ {test} {seconds:.1f} s (emulators kept failing under it)")
                    self._done(test)
                else:
                    self.log(f"{slot_name(slot)}: emulator taken out of the pool ({detail}); {test} goes back to the queue")
                    self._done(test, requeue=True, front=True)
                with self.cv:
                    self.health[slot_key(slot)] = f"down {detail[:80]}"
                continue
            self.tries[test] += 1
            if status == "failed" and self.tries[test] < self.attempts:
                self.log(f"{slot_name(slot)}: ⟲ {test} {seconds:.1f} s (failed, runs again)")
                self._done(test, requeue=True)
                continue
            mark = {"passed": "✔", "failed": "✘", "skipped": "↷"}[status]
            self.log(f"{slot_name(slot)}: {mark} {test} {seconds:.1f} s")
            self.final[test] = (status, seconds, detail)
            self._done(test)

    def _recover(self, slot):
        """Health-checks a slot that is out until it comes back, or until nothing is left for it to do."""
        while True:
            with self.cv:
                if self.stopped or (not self.queue and not self.in_flight):
                    return False
            gone = getattr(slot, "gone", None)
            if gone and gone():  # a worker's emulator whose worker has left the run: nothing to probe
                self.log(f"{slot_name(slot)}: out of this run ({getattr(slot, 'why', '') or 'its host left'})")
                return False
            ok, why = slot.recover()
            if ok:
                with self.cv:
                    self.health[slot_key(slot)] = "up"
                self.log(f"{slot_name(slot)}: back in the pool (its health check passed)")
                return True
            self.log(f"{slot_name(slot)}: health check failed ({why}), next try in {self.probe_every:.0f} s")
            with self.cv:
                self.health[slot_key(slot)] = f"down {why[:80]}"
                if self._all_down() and not self.in_flight and not self.feeding:
                    self.log("pool: every emulator is down: the run stops")
                    self.stopped = True
                    self.cv.notify_all()
                    return False
                self.cv.wait(self.probe_every)

    def add(self, slot):
        """A slot that became ready while the run goes on: it starts taking tests at once."""
        with self.cv:
            if slot not in self.slots:
                self.slots.append(slot)
            self.health[slot_key(slot)] = "up"
            thread = threading.Thread(target=self._worker, args=(slot,), daemon=True)
            self.threads.append(thread)
        thread.start()

    def run(self, producer=None):
        """Runs the queue on the slots given and, with a producer (called with self.add, in a thread of its own), on each slot it adds
        as it becomes ready: the first emulator up starts testing while the others still boot."""
        for slot in list(self.slots):
            self.add(slot)
        if producer:
            self.feeding = True
            feeder = threading.Thread(target=producer, args=(self.add,), daemon=True)
            feeder.start()
            feeder.join()
            with self.cv:
                self.feeding = False
                self.cv.notify_all()
        for t in list(self.threads):
            t.join()
        for test in self.queue:  # left over when every emulator went down
            self.final.setdefault(test, ("failed", 0.0, "not run: no emulator left in the pool"))
        return self.final


# --- adb and the emulators -------------------------------------------------------------------------------------------------
def tool_env():
    env = dict(os.environ)
    env.update(ANDROID_HOME=SDK, ANDROID_SDK_ROOT=SDK, ANDROID_ADB_SERVER_PORT=CFG["adb_port"],
               ADB_LOCAL_TRANSPORT_MAX_PORT=str(CFG["port_base"] + 64),
               ANDROID_AVD_HOME=os.path.join(STATE, "avd"), ANDROID_USER_HOME=os.path.join(STATE, "android-user"))
    env.pop("ANDROID_SERIAL", None)
    return env


def adb(serial, args, timeout=30, check=False):
    cmd = [ADB] + (["-s", serial] if serial else []) + args
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=tool_env())
    except subprocess.TimeoutExpired:
        if check:
            raise RuntimeError(f"adb {' '.join(args[:3])} timed out after {timeout:.0f} s")
        return 124, ""
    if check and done.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args[:3])}: {(done.stderr or done.stdout).strip()[-200:]}")
    return done.returncode, done.stdout


def fingerprint():
    """What a ready snapshot depends on: the emulator and system image revisions and the AVD's hardware."""
    def rev(path):
        try:
            with open(path, encoding="utf-8") as f:
                m = re.search(r"Pkg\.Revision=(\S+)", f.read())
                return m.group(1) if m else "?"
        except OSError:
            return "?"
    image_dir = os.path.join(SDK, *CFG["image"].split(";"))
    return (f"emulator {rev(os.path.join(SDK, 'emulator', 'source.properties'))}, image {CFG['image']} "
            f"{rev(os.path.join(image_dir, 'source.properties'))}, {CFG['device']} {CFG['ram']} MB {CFG['cores']} cores {CFG['gpu']} camera {CFG['camera']}")


class Emulator:
    """Pool slot i: AVD <resource_prefix>-<i>, console port base+2i, serial emulator-<port>."""

    device = False  # a phone on USB (DeviceSlot)
    install_args = ()

    def __init__(self, index):
        self.index = index
        self.port = CFG["port_base"] + 2 * index
        self.serial = f"emulator-{self.port}"
        self.avd = f"{_C['resource_prefix']}-{index}"
        self.avd_dir = os.path.join(STATE, "avd", f"{self.avd}.avd")
        self.name = f"{CFG['host_label']} pool {index + 1}" if CFG["host_label"] else f"pool {index + 1}"
        self.apks = []
        self.classes = {}
        self.target = None
        self.component = None
        self.results = None
        self._proc_lock = threading.Lock()
        self._proc = None
        self.overloaded_at = None  # a startup ANR took it out: recover() lets it rest instead of booting it again

    # lifecycle
    def _ready_path(self):
        """The ready marker: df-ready, or bz-ready written by earlier versions (COMPATIBILITY: so a reinstall keeps the pool's snapshots; delete with the old hosts)."""
        new = os.path.join(self.avd_dir, READY_MARK)
        old = os.path.join(self.avd_dir, "bz-ready")
        return old if (not os.path.exists(new) and os.path.exists(old)) else new

    def avd_ready(self):
        try:
            with open(self._ready_path(), encoding="utf-8") as f:
                return f.read().strip() == fingerprint()
        except OSError:
            return False

    def create_avd(self):
        os.makedirs(os.path.join(STATE, "avd"), exist_ok=True)
        subprocess.run([AVDMANAGER, "create", "avd", "--force", "--name", self.avd, "--package", CFG["image"], "--device", CFG["device"]],
                       input="no\n", capture_output=True, text=True, timeout=120, env=tool_env(), check=True)
        cfg = os.path.join(self.avd_dir, "config.ini")
        with open(cfg, encoding="utf-8") as f:
            mine = {"hw.ramSize", "hw.cpu.ncore", "hw.camera.back", "disk.dataPartition.size", "fastboot.forceColdBoot", "hw.keyboard"}
            lines = [ln for ln in f.read().splitlines() if ln.partition("=")[0].strip() not in mine]
        lines += [f"hw.ramSize={CFG['ram']}", f"hw.cpu.ncore={CFG['cores']}", f"hw.camera.back={CFG['camera']}", "disk.dataPartition.size=4G",
                  "fastboot.forceColdBoot=no", "hw.keyboard=yes"]
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def running(self):
        return self.pids() != []

    def pids(self):
        out = subprocess.run(["pgrep", "-f", "--", f"-avd {self.avd} -port {self.port} "], capture_output=True, text=True).stdout.split()
        return [int(p) for p in out if p.isdigit() and int(p) != os.getpid()]

    def _launch(self, extra):
        log = open(os.path.join(STATE, f"emulator-{self.index}.log"), "ab")
        cmd = ["nice", "-n", str(CFG["nice"]), EMULATOR, "-avd", self.avd, "-port", str(self.port), "-no-window", "-no-audio",
               "-no-boot-anim", "-gpu", CFG["gpu"], "-camera-back", CFG["camera"], "-no-metrics"] + extra
        # its own session: the pool outlives the run (and the run's process group, which a cancel or time limit kills)
        subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, env=tool_env())
        log.close()

    def wait_booted(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            code, out = adb(self.serial, ["shell", "getprop", "sys.boot_completed"], timeout=10)
            if code == 0 and out.strip() == "1":
                return True
            if not self.running():
                return False
            time.sleep(0.5)
        return False

    def kill(self):
        adb(self.serial, ["emu", "kill"], timeout=10)
        deadline = time.time() + 15
        while self.running() and time.time() < deadline:
            time.sleep(0.5)
        for pid in self.pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.5)
        # a killed emulator leaves its locks behind, and the next start would refuse the AVD as "in use"
        for name in os.listdir(self.avd_dir) if os.path.isdir(self.avd_dir) else []:
            if name.endswith(".lock"):
                path = os.path.join(self.avd_dir, name)
                (subprocess.run(["rm", "-rf", path]) if os.path.isdir(path) else os.unlink(path))

    def make_ready_snapshot(self):
        """Cold boot of a fresh AVD, the settings every test run wants, and the named snapshot later boots and resets load."""
        if self.running():
            self.kill()
        self.create_avd()
        t0 = time.time()
        self._launch(["-no-snapshot-load", "-no-snapshot-save"])
        if not self.wait_booted(CFG["boot_timeout"]):
            raise RuntimeError("cold boot did not finish")
        cold = time.time() - t0
        for setting in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
            adb(self.serial, ["shell", "settings", "put", "global", setting, "0"], check=True)
        adb(self.serial, ["shell", "settings", "put", "secure", "show_ime_with_hard_keyboard", "0"])
        adb(self.serial, ["shell", "settings", "put", "global", "package_verifier_user_consent", "-1"])
        time.sleep(15)  # the first boot's background jobs settle before the snapshot is taken
        adb(self.serial, ["emu", "avd", "snapshot", "save", SNAPSHOT], timeout=120, check=True)
        with open(os.path.join(self.avd_dir, READY_MARK), "w", encoding="utf-8") as f:
            f.write(fingerprint())
        say(f"{self.name}: AVD {self.avd} created, cold boot {cold:.1f} s, snapshot {SNAPSHOT} saved")
        return cold

    def boot(self):
        """Up and in the ready state: reset to the snapshot when it runs and answers, else (re)start it from the snapshot (a cold
        boot and a new snapshot when the AVD has none for this emulator and image). Returns (how, seconds)."""
        t0 = time.time()
        if not self.avd_ready():
            self.make_ready_snapshot()
            return "cold boot + snapshot", time.time() - t0
        why = "it was not running"
        if self.running():
            ok, health = self.healthy()
            why = f"it did not answer ({health})"
            if ok:
                code, out = adb(self.serial, ["emu", "avd", "snapshot", "load", SNAPSHOT], timeout=60)
                why = f"the snapshot did not load ({out.strip()[-80:] or code})"
                if code == 0 and "OK" in out:
                    adb(self.serial, ["wait-for-device"], timeout=30)
                    if self.wait_booted(30):
                        return "reset to snapshot", time.time() - t0
                    why = "it did not come back after the snapshot load"
        if self.running():
            self.kill()
        t1 = time.time()
        self._launch(["-snapshot", SNAPSHOT, "-no-snapshot-save"])
        if not self.wait_booted(CFG["boot_timeout"]):
            self.kill()
            raise RuntimeError("boot from snapshot did not finish")
        return f"boot from snapshot ({time.time() - t1:.1f} s; not reset: {why})", time.time() - t0

    def healthy(self):
        """(ok, why): adb reaches it, it finished booting, and the package manager answers, each within a time limit."""
        code, out = adb(self.serial, ["shell", "getprop", "sys.boot_completed"], timeout=10)
        if code != 0 or out.strip() != "1":
            return False, "adb gets no answer" if code else "not booted"
        code, out = adb(self.serial, ["shell", "pm", "path", "android"], timeout=20)
        if code != 0 or "package:" not in out:
            return False, "the package manager does not answer"
        return True, "up"

    def install(self, apks):
        self.apks = apks
        app_id = CFG["app_id"]
        if not app_id:
            raise RuntimeError("the configuration has no app_id (the application id the test APK instruments)")
        for pkg in (f"{app_id}.test", app_id):
            adb(self.serial, ["uninstall", pkg], timeout=60)
        for apk in apks:
            adb(self.serial, ["install", "-r", "-t", *self.install_args, apk], timeout=240, check=True)
        code, out = adb(self.serial, ["shell", "pm", "list", "instrumentation"], timeout=20, check=True)
        m = re.search(r"instrumentation:(\S+/\S+) \(target=(\S+)\)", out)
        if not m:
            raise RuntimeError("the test APK has no instrumentation")
        # only the app's own test APK (a worker installs what its coordinator built: nothing else is run there)
        if m.group(2) != app_id or not m.group(1).startswith(f"{app_id}.test/"):
            raise RuntimeError(f"the test APK instruments {m.group(2)}, not {app_id}")
        self.component, self.target = m.group(1), m.group(2)

    # the Scheduler's slot interface
    def run(self, test, timeout):
        """One test in a fresh process with cleared app data. Returns (status, seconds, detail); infra when the emulator failed."""
        cls, _, name = test.partition("/")
        fqcn = self.classes[cls]
        t0 = time.time()
        code, _ = adb(self.serial, ["shell", "pm", "clear", self.target], timeout=30)
        if code != 0:
            return "infra", time.time() - t0, "pm clear failed"
        adb(self.serial, ["logcat", "-c"], timeout=15)
        cmd = [ADB, "-s", self.serial, "shell", "am", "instrument", "-w", "-r", "-e", "class", f"{fqcn}#{name}", self.component]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=tool_env())
        with self._proc_lock:
            self._proc = proc
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            seconds = time.time() - t0
            ok, why = self.healthy()
            self.save_logcat(test, "timeout")
            if not ok:
                return "infra", seconds, f"stuck: {why} after {timeout:.0f} s"
            adb(self.serial, ["shell", "am", "force-stop", self.target], timeout=20)
            return "failed", seconds, f"the test did not finish within {timeout:.0f} s"
        finally:
            with self._proc_lock:
                self._proc = None
        seconds = time.time() - t0
        if "device offline" in out or f"device '{self.serial}' not found" in out or "no devices/emulators" in out:
            return "infra", seconds, "adb lost the emulator"
        status, detail = instrument_outcome(out, fqcn, name)
        if status == "failed":
            ok, why = self.healthy()
            logcat = self.save_logcat(test, "failed")
            if not ok:
                return "infra", seconds, f"the emulator failed under the test: {why}"
            if detail.startswith("no result for the test") and startup_anr(logcat, self.target or CFG["app_id"]):
                self.overloaded_at = time.time()
                return "infra", seconds, "the app did not finish starting (ANR: failed to complete startup): the emulator's host is overloaded"
        return status, seconds, detail

    def save_logcat(self, test, why):
        """Saves the logcat of a failed test (when there is a results directory) and returns it."""
        _, out = adb(self.serial, ["logcat", "-d", "-t", "4000"], timeout=30)
        if not self.results:
            return out
        d = os.path.join(self.results, "logcat")
        os.makedirs(d, exist_ok=True)
        host = f"{CFG['host_label']}-" if CFG["host_label"] else ""  # the coordinator's own, next to its workers' (pool_workers.copy_logcat)
        with open(os.path.join(d, f"{test.replace('/', '.')}-{why}-{host}pool{self.index + 1}-{int(time.time())}.txt"), "w", encoding="utf-8") as f:
            f.write(out)
        return out

    def park(self):
        """The memory guard holds this emulator back and it is idle: shut down (recover() readies it again)."""
        self.kill()

    def recover(self):
        if self.overloaded_at is not None:  # a startup ANR: the emulator is fine, its host is busy; rest, then check it
            rest = CFG["overload_rest"] - (time.time() - self.overloaded_at)
            self.overloaded_at = None
            if rest > 0:
                time.sleep(rest)
            ok, why = self.healthy()
            if ok:
                say(f"{self.name}: rested {max(0.0, rest):.0f} s after a startup ANR, health check passed")
                return ok, why
        try:
            self.kill()
            how, seconds = self.boot()
            self.install(self.apks)
            pre_run_hook(self)
            ok, why = self.healthy()
            if ok:
                say(f"{self.name}: {how} in {seconds:.1f} s, APKs installed")
            return ok, why
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            return False, str(error)[:200]


class ReDroidSlot(Emulator):
    """Pool slot i as a Docker ReDroid container on 127.0.0.1:<port>."""

    def __init__(self, index):
        super().__init__(index)
        self.port = CFG["redroid_port_base"] + index
        self.serial = f"127.0.0.1:{self.port}"
        self.container = f"{CFG['redroid_prefix']}-{index}"
        self.image = CFG["redroid_image"]

    def avd_ready(self):
        return True

    def running(self):
        res = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", self.container],
                             capture_output=True, text=True)
        return res.returncode == 0 and res.stdout.strip() == "true"

    def kill(self):
        subprocess.run(["docker", "stop", self.container], capture_output=True)
        adb(None, ["disconnect", self.serial], timeout=10)

    def boot(self):
        t0 = time.time()
        was_running = self.running()
        if not was_running:
            res = subprocess.run(["docker", "inspect", self.container], capture_output=True)
            if res.returncode != 0:
                cmd = [
                    "docker", "run", "-d",
                    "--name", self.container,
                    "--privileged",
                    "-v", "/dev/binderfs:/dev/binderfs",
                    "-p", f"{self.port}:5555",
                    self.image,
                    "androidboot.redroid_width=1080",
                    "androidboot.redroid_height=1920",
                    "androidboot.redroid_dpi=420",
                    "androidboot.redroid_gpu_mode=guest",
                ]
                subprocess.run(cmd, check=True, capture_output=True)
            else:
                subprocess.run(["docker", "start", self.container], check=True, capture_output=True)

        adb(None, ["connect", self.serial], timeout=15)
        deadline = time.time() + 60
        while time.time() < deadline:
            code, out = adb(self.serial, ["shell", "getprop", "sys.boot_completed"], timeout=10)
            if code == 0 and out.strip() == "1":
                break
            time.sleep(0.5)
        else:
            raise RuntimeError(f"ReDroid container {self.container} did not finish booting")

        for setting in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
            adb(self.serial, ["shell", "settings", "put", "global", setting, "0"], timeout=10)
        adb(self.serial, ["shell", "settings", "put", "secure", "show_ime_with_hard_keyboard", "0"], timeout=10)
        adb(self.serial, ["shell", "settings", "put", "global", "package_verifier_user_consent", "-1"], timeout=10)

        how = "warm container" if was_running else "started container"
        return how, time.time() - t0

    def recover(self):
        try:
            subprocess.run(["docker", "restart", self.container], check=True, capture_output=True)
            how, sec = self.boot()
            self.install(self.apks)
            pre_run_hook(self)
            ok, why = self.healthy()
            return ok, why
        except Exception as e:
            return False, str(e)[:200]


THERMAL_MODERATE = 2  # PowerManager.THERMAL_STATUS_MODERATE: the phone throttles noticeably


BATTERY_CHARGING, BATTERY_FULL = 2, 5  # BatteryManager.BATTERY_STATUS_*: 3 discharging, 4 not charging
CHARGING_STATE_HOLD = (4, 5)  # BatteryManager.CHARGING_STATE_LONG_LIFE, _ADAPTIVE: a charge limit the phone keeps on purpose


def parse_power(battery, thermal):
    """A phone's power state from `dumpsys battery` and `dumpsys thermalservice`: {"battery": present, "level": %, "temp": °C,
    "thermal": status, or None when the phone has no thermal HAL (it then always says 0), "plugged": AC, USB, wireless or dock
    powered, "status": BatteryManager status, "charging_state": the phone's charging state (Android 15+, else None)}."""
    def num(key, text):
        m = re.search(rf"^\s*{key}: (-?\d+)\s*$", text or "", re.M)
        return int(m.group(1)) if m else None
    level, scale, temp = num("level", battery), num("scale", battery) or 100, num("temperature", battery)
    hal = "HAL Ready: false" not in (thermal or "")
    return {"battery": bool(re.search(r"^\s*present: true\s*$", battery or "", re.M)),
            "level": None if level is None else round(100 * level / scale),
            "temp": None if temp is None else temp / 10,
            "thermal": num("Thermal Status", thermal) if hal else None,
            "plugged": bool(re.search(r"^\s*(AC|USB|Wireless|Dock) powered: true\s*$", battery or "", re.M)),
            "status": num("status", battery),
            "charging_state": num("Charging state", battery)}


def charging(power):
    """Is the phone charging (or full)? What the dashboard's badge of a resting phone says: CHARGING or DISCHARGING."""
    return power.get("status") in (BATTERY_CHARGING, BATTERY_FULL)


def network_serial(serial):
    """An adb serial of a phone reached over the network (adb over TCP, "<host>:<port>"), not over USB: no cable the pool could re-attach."""
    return bool(re.fullmatch(r"[^\s:]+:\d+", serial or ""))


def holding(power):
    """Is a plugged-in phone keeping a charge limit on purpose? Long-life or adaptive charging at phone_hold_min % or more. Such a
    phone lets its battery drift a little below the limit for hours before it charges again, so this is as charged as it gets."""
    level = power.get("level")
    return bool(power.get("plugged") and power.get("charging_state") in CHARGING_STATE_HOLD
                and level is not None and level >= CFG["phone_hold_min"])


def charge_fault(power):
    """"" or why a phone that should charge does not: below phone_charge_below %, neither charging nor full, and not holding a
    charge limit on purpose (holding, like a Pixel limited to 80 %). A phone
    paused for its temperature (charging state too cold or too hot) is the cool-down's business, not a fault."""
    level, status, state = power.get("level"), power.get("status"), power.get("charging_state")
    if not power.get("battery") or level is None or status is None or charging(power) or level >= CFG["phone_charge_below"]:
        return ""
    if state in (2, 3) or holding(power):
        return ""
    return "plugged in but not charging" if power.get("plugged") else "not plugged in"


def cool_down(power, cooling):
    """(cooling, why) for a phone, cooling = it is resting now. It starts below phone_battery_low %, when hot (thermal status
    MODERATE or above, or the battery at phone_hot_c °C) or when it does not charge (charge_fault), and ends only at
    phone_battery_resume % (or holding its charge limit, which may sit below that) with the phone cool again (status below
    MODERATE, battery at most phone_cool_c °C) and charging where it should. A phone without a battery or a level never rests."""
    level, temp, thermal = power.get("level"), power.get("temp"), power.get("thermal")
    if not power.get("battery") or level is None:
        return False, ""
    hot = (thermal is not None and thermal >= THERMAL_MODERATE) or (temp is not None and temp >= CFG["phone_hot_c"])
    cool = (thermal is None or thermal < THERMAL_MODERATE) and (temp is None or temp <= CFG["phone_cool_c"])
    fault = charge_fault(power)
    if cooling:
        if (level >= CFG["phone_battery_resume"] or holding(power)) and cool and not fault:
            return False, ""
    elif not hot and not fault and level >= CFG["phone_battery_low"]:
        return False, ""
    now = (f"battery {level} %" + (f", {temp:.1f} °C" if temp is not None else "") + (f", thermal status {thermal}" if thermal else "")
           + (f", {fault}" if fault else ""))
    return True, f"{now}; tests again at {CFG['phone_battery_resume']:.0f} % and {CFG['phone_cool_c']:.0f} °C"


# --- a timed pause of a phone (README "Pausing a phone") -----------------------------------------------------------------------
PAUSE_DEFAULT_MINUTES, PAUSE_MAX_MINUTES, PAUSE_REASON_MAX = 60, 1440, 200
SERIAL_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
NODE_KEY_RE = re.compile(r"node:[A-Za-z0-9._-]{1,64}")  # a coordinator's pause of a node (README "Pausing a node"): the same file, the same expiry


def node_key(label):
    """The pause file's key for a node of the coordinator's dashboard: a worker's label, or "local" for the coordinator's own emulators."""
    return f"node:{label}"
EMULATOR_SERIAL_RE = re.compile(r"emulator-\d+|(127\.0\.0\.1|localhost):\d+")  # the pool's own emulators and ReDroid containers


def pauses_file():
    return os.path.join(STATE, "pauses.json")


@contextlib.contextmanager
def _pauses_locked():
    """The pause file is changed by the service's threads, the runner's processes and the host CLI: one lock file for all of them."""
    os.makedirs(STATE, exist_ok=True)
    fd = os.open(os.path.join(STATE, "pauses.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read_pauses():
    try:
        with open(pauses_file(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("until"), (int, float))} if isinstance(data, dict) else {}


def _write_pauses(data):
    """Atomically, owner-only: a pause is the owner's note, not for other users of the Mac."""
    os.makedirs(STATE, exist_ok=True)
    tmp = pauses_file() + f".{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, pauses_file())


def load_pauses(now=None):
    """{serial: {"until" (epoch s), "reason", "by", "since"}} of the pauses that have not ended; expired entries are dropped from the
    file (best effort: a read-only state dir only costs a rewrite attempt per call)."""
    now = time.time() if now is None else now
    data = _read_pauses()
    live = {k: v for k, v in data.items() if v["until"] > now}
    if len(live) != len(data):
        try:
            with _pauses_locked():
                _write_pauses({k: v for k, v in _read_pauses().items() if v["until"] > now})
        except OSError:
            pass
    return live


def pause_of(serial, now=None):
    """The running pause of the phone with this adb serial, or None."""
    return load_pauses(now).get(serial)


def pause_view(entry):
    """What /v1/health and the dashboard say about a pause: {"until" (ISO 8601 UTC), "reason", "by"}, or None."""
    if not entry:
        return None
    until = datetime.datetime.fromtimestamp(entry["until"], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"until": until, "reason": str(entry.get("reason") or ""), "by": str(entry.get("by") or "")}


def set_pause(serial, minutes=None, reason="", by="", now=None):
    """Pauses the phone for `minutes` (default 60, at most 24 h); a new pause replaces the old one. Raises ValueError for a bad serial,
    a duration outside 1..1440 minutes or a reason that is too long. Returns the entry."""
    now = time.time() if now is None else now
    minutes = PAUSE_DEFAULT_MINUTES if minutes is None else minutes
    if not isinstance(serial, str) or not (SERIAL_RE.fullmatch(serial) or NODE_KEY_RE.fullmatch(serial)):
        raise ValueError("invalid-serial")
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes < 1:
        raise ValueError("invalid-minutes")
    if minutes > PAUSE_MAX_MINUTES:
        raise ValueError("too-long")
    reason = re.sub(r"[\x00-\x1f\x7f]", " ", str(reason or "")).strip()
    if len(reason) > PAUSE_REASON_MAX:
        raise ValueError("reason-too-long")
    entry = {"until": now + minutes * 60, "reason": reason, "by": re.sub(r"[^A-Za-z0-9._:@ -]", "", str(by or ""))[:64], "since": now}
    with _pauses_locked():
        data = {k: v for k, v in _read_pauses().items() if v["until"] > now}
        data[serial] = entry
        _write_pauses(data)
    return entry


def clear_pause(serial, now=None):
    """Ends the phone's pause early; True when there was one."""
    now = time.time() if now is None else now
    with _pauses_locked():
        data = {k: v for k, v in _read_pauses().items() if v["until"] > now}
        was = serial in data
        data.pop(serial, None)
        _write_pauses(data)
    return was


def pause_text(entry):
    """"paused until 2026-12-16 14:30 UTC (manual soak test)" for the slot's cool-down line and the dashboard."""
    view = pause_view(entry)
    return f"paused until {view['until'][:16].replace('T', ' ')} UTC" + (f" ({view['reason']})" if view["reason"] else "")


class DeviceSlot(Emulator):
    """Pool slot i as a phone on USB (README "Phones on USB"), adb serial `serial`. Never booted, reset, rebooted, shut down or wiped:
    the pool installs and clears only the app and its test APK, for user 0 (a work profile stays untouched), keeps the screen on while
    the phone is plugged in and turns animations off. A locked phone (secure lock screen) is down until someone unlocks it. A phone
    without a lock credential (secure() False) rests between runs and in its cool-down: screen off (an AMOLED panel kept lit burns
    in), woken again before its next test; a phone with a PIN keeps its screen on, since a locked phone needs a person."""

    device = True
    install_args = ("--user", "0")

    def __init__(self, index, serial):
        super().__init__(index)
        self.port, self.serial, self.avd, self.avd_dir = None, serial, None, ""
        self.cool_checked, self.cool_why = 0.0, None
        self.power_state, self.charge = {}, "ok"  # the last power reading and charge watch (cooling, watch_charge)
        self.model = ""  # adb's model ("Nexus 6P") once adb listed the phone: the slot's name in the log
        self.pending_ready = False  # it was paused when the run readied it, or while it ran: resumed() checks it before its next test
        self.lock_credential = None  # secure(): has the phone a PIN, pattern or password (known after the first check)
        label = f"{CFG['host_label']} " if CFG["host_label"] else ""
        self.name = f"{label}pool {index + 1} (phone)"

    def avd_ready(self):
        return True

    def pids(self):
        return []

    def running(self):
        code, out = adb(self.serial, ["get-state"], timeout=10)
        return code == 0 and out.strip() == "device"

    def state(self):
        """adb's state of the phone: device, unauthorized, offline, or missing. Also notes its model and names the slot after it
        ("<host> Nexus 6P")."""
        _, out = adb(None, ["devices", "-l"], timeout=10)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == self.serial:
                model = next((p[len("model:"):].replace("_", " ") for p in parts[2:] if p.startswith("model:")), "")
                if model and model != self.model:
                    self.model = model
                    label = f"{CFG['host_label']} " if CFG["host_label"] else ""
                    self.name = f"{label}{model}"
                return parts[1]
        return "missing"

    def secure(self):
        """Has the phone a lock credential (PIN, pattern, password)? Asked once; unknown counts as yes (the screen stays on)."""
        if self.lock_credential is None:
            code, out = adb(self.serial, ["shell", "locksettings", "verify"], timeout=15)
            if code == 0 and "verified successfully" in out:
                self.lock_credential = False
            elif "lock credential" in out:
                self.lock_credential = True
            else:
                return True
        return self.lock_credential

    def paused(self):
        """The running pause of this phone (README "Pausing a phone"), or None. While it lasts the pool sends the phone nothing."""
        return pause_of(self.serial)

    def resumed(self):
        """The phone's pause has ended after it joined a run (or the run readied it paused): check it like a phone back from its
        cool-down, with its APKs installed again (the normal install uninstalls whatever app a person put there). (ok, why)."""
        if not self.pending_ready or self.paused():
            return True, "up"
        self.pending_ready = False
        return self.recover()

    def rest(self):
        """Screen off until the next test (a phone without a lock credential only: one with a PIN would need a person to unlock it)."""
        if self.paused():
            return False
        if self.secure():
            return False
        adb(self.serial, ["shell", "svc", "power", "stayon", "false"], timeout=15)
        adb(self.serial, ["shell", "input", "keyevent", "KEYCODE_SLEEP"], timeout=15)
        return True

    def wake(self):
        """Screen on and the keyguard dismissed, kept on while plugged in (AC, USB, wireless: stay_on_while_plugged_in 7, so the lock
        screen never comes back between tests), before tests."""
        if self.paused():
            return
        adb(self.serial, ["shell", "settings", "put", "global", "stay_on_while_plugged_in", "7"], timeout=15)
        adb(self.serial, ["shell", "input", "keyevent", "KEYCODE_WAKEUP"], timeout=15)
        adb(self.serial, ["shell", "wm", "dismiss-keyguard"], timeout=15)

    def locked(self):
        _, out = adb(self.serial, ["shell", "dumpsys", "window"], timeout=20)
        return bool(re.search(r"isKeyguardShowing=true|mDreamingLockscreen=true", out))

    def kill(self):
        """Nothing of a phone is ever shut down: the app's process stops, that is all (nothing at all while it is paused)."""
        if self.target and not self.paused():
            adb(self.serial, ["shell", "am", "force-stop", self.target], timeout=20)

    def park(self):
        self.kill()

    def make_ready_snapshot(self):
        raise RuntimeError("a phone has no snapshot")

    def power(self):
        _, battery = adb(self.serial, ["shell", "dumpsys", "battery"], timeout=20)
        _, thermal = adb(self.serial, ["shell", "dumpsys", "thermalservice"], timeout=20)
        return parse_power(battery, thermal)

    def _cool_file(self):
        return os.path.join(STATE, f"phone-{self.serial}.json")

    def _load_state(self):
        try:
            with open(self._cool_file(), encoding="utf-8") as f:
                kept = json.load(f)
            return kept if isinstance(kept, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self, kept):
        try:
            os.makedirs(STATE, exist_ok=True)
            tmp = self._cool_file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(kept, f)
            os.replace(tmp, self._cool_file())
        except OSError:
            pass

    def reattach_usb(self):
        """Makes the phone attach to the Mac again, as if replugged, without a reboot: switches its USB function to MTP and back to
        what it was (adb stays on throughout), which re-enumerates it and lets its charger start again. Run on the phone in the
        background, since adb's connection drops meanwhile; True when adb sees the phone again."""
        _, out = adb(self.serial, ["shell", "svc", "usb", "getFunctions"], timeout=15)
        functions = ",".join(f for f in re.findall(r"[a-z]+", out or "") if f in ("mtp", "ptp", "rndis", "midi", "ncm"))
        script = f"svc usb setFunctions mtp; sleep 3; svc usb setFunctions {functions}".rstrip()
        adb(self.serial, ["shell", f"nohup sh -c '{script}' >/dev/null 2>&1 &"], timeout=15)
        time.sleep(8)
        code, _ = adb(self.serial, ["wait-for-device"], timeout=90)
        return code == 0

    def watch_charge(self, power, kept, now, act=True):
        """A phone that does not charge (charge_fault): after phone_fault_grace s its USB is re-attached (reattach_usb), at most
        phone_reattach_tries times, phone_reattach_every s apart; when it still does not charge after the last one, kept["charge"] is
        "failed" (the alert's metric). Updates kept; returns the fault ("" while it charges). act=False (the phone is paused, README
        "Pausing a phone"): the fault is recorded and, after the grace, the phone is "failed" so a person is alerted, but its USB is not
        re-attached."""
        fault = charge_fault(power)
        if not fault:
            if kept.get("charge") in ("discharging", "failed"):
                say(f"{self.name}: charging again")
            for key in ("fault_since", "tries", "tried_at"):
                kept.pop(key, None)
            kept["charge"] = "ok"
            return ""
        network = network_serial(self.serial)  # on the network: no USB to re-attach, its charger is a person's job
        if kept.get("charge") not in ("discharging", "failed"):
            say(f"{self.name}: {fault} (battery {power.get('level')} %): rests; "
                + ("it is on the network, so the pool cannot re-attach a cable: check its charger" if network else "the pool re-attaches its USB"))
        kept.setdefault("fault_since", now)
        kept["charge"] = kept.get("charge") if kept.get("charge") == "failed" else "discharging"
        tries, last = int(kept.get("tries") or 0), float(kept.get("tried_at") or 0)
        due = (now - kept["fault_since"] >= CFG["phone_fault_grace"]) if tries == 0 else (now - last >= CFG["phone_reattach_every"])
        if due and tries < CFG["phone_reattach_tries"] and act and not network:
            back = self.reattach_usb()
            kept["tries"], kept["tried_at"] = tries + 1, now
            say(f"{self.name}: re-attached its USB (try {tries + 1} of {CFG['phone_reattach_tries']})"
                + ("" if back else "; adb does not see it yet"))
        elif due and kept["charge"] != "failed":
            kept["charge"] = "failed"
            say(f"{self.name}: still {fault}: needs a person (check its charger and cable)" if network else
                f"{self.name}: still {fault} after {tries} USB re-attaches: needs a person (unplug and plug it in again)" if act else
                f"{self.name}: {fault} while paused (its USB is not re-attached): needs a person (unplug and plug it in again)")
        return fault

    def cooling(self, now=None):
        """None, or why the phone rests (cool_down): read at most every phone_check_every s, and a phone that does not charge has its
        USB re-attached (watch_charge). Whether it rests and its charge watch are kept in DF_ANDROID_STATE/phone-<serial>.json, so a phone
        that stopped at 49 % does not take tests again at 60 % in the next run. Also notes self.power_state and self.charge.
        A paused phone (README "Pausing a phone") rests with "paused until ..."; its battery and thermal state are still read and kept (a
        24 h pause never hides a charging fault), but nothing is changed on it: no screen action, no USB re-attach."""
        now = time.time() if now is None else now
        pause = pause_of(self.serial, now)
        if pause:
            self.pending_ready = True
        shown = (lambda why: pause_text(pause) + (f"; {why}" if why else "")) if pause else (lambda why: why)
        if self.cool_checked and now - self.cool_checked < CFG["phone_check_every"]:
            return shown(self.cool_why)
        self.cool_checked = now
        kept = self._load_state()
        before = dict(kept)
        try:
            power = self.power()
        except (OSError, subprocess.SubprocessError):
            return shown(self.cool_why)
        self.power_state = power
        self.watch_charge(power, kept, now, act=not pause)
        resting, why = cool_down(power, bool(kept.get("cooling")))
        if resting != bool(kept.get("cooling")):
            kept.update({"cooling": resting, "since": now, "why": why})
        elif resting:
            kept["why"] = why
        kept["charging"] = charging(power)
        self.charge = kept.get("charge", "ok")
        if kept != before:
            self._save_state(kept)
        self.cool_why = why if resting else None
        return shown(self.cool_why)

    def boot(self):
        t0 = time.time()
        pause = self.paused()
        if pause:
            raise RuntimeError(f"phone {self.serial}: {pause_text(pause)}")
        state = self.state()
        if state != "device":
            why = {"unauthorized": "USB debugging is not authorized for the pool's adb key: accept the prompt on the phone (Always allow)",
                   "missing": "not on USB (or another adb server holds it)"}.get(state, state)
            raise RuntimeError(f"phone {self.serial}: {why}")
        code, out = adb(self.serial, ["shell", "getprop", "sys.boot_completed"], timeout=10)
        if code != 0 or out.strip() != "1":
            raise RuntimeError(f"phone {self.serial}: not booted")
        # no animations for Espresso; then awake while plugged in (wake)
        for setting in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
            adb(self.serial, ["shell", "settings", "put", "global", setting, "0"], timeout=10)
        adb(self.serial, ["shell", "settings", "put", "global", "package_verifier_user_consent", "-1"], timeout=10)
        adb(self.serial, ["shell", "settings", "put", "global", "verifier_verify_adb_installs", "0"], timeout=10)
        adb(self.serial, ["shell", "settings", "put", "secure", "show_ime_with_hard_keyboard", "0"], timeout=10)
        self.wake()
        time.sleep(1)
        if self.locked():
            raise RuntimeError(f"phone {self.serial}: locked; unlock it once (it then stays awake while plugged in)")
        return "phone on USB", time.time() - t0

    def healthy(self):
        ok, why = super().healthy()
        if ok and self.locked():
            return False, "the phone is locked"
        return ok, why

    def recover(self):
        """A phone is never rebooted: check it, wake it, and install the APKs again."""
        self.overloaded_at = None
        try:
            self.boot()
            if self.apks:
                self.install(self.apks)
            pre_run_hook(self)
            return self.healthy()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            return False, str(error)[:200]


def make_slot(index):
    return ReDroidSlot(index) if CFG["driver"] == "redroid" else Emulator(index)


def device_slots(base, serials=None):
    """The phones on USB as slots base, base+1, ... (after the emulators)."""
    return [DeviceSlot(base + j, serial) for j, serial in enumerate(CFG["usb_devices"] if serials is None else serials)]


# --- the run -------------------------------------------------------------------------------------------------------------------
def load_durations(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {k: float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_durations(path, durations, final):
    for test, (status, seconds, _) in final.items():
        if status == "passed" and seconds > 0:
            old = durations.get(test)
            durations[test] = round(seconds if old is None else 0.5 * old + 0.5 * seconds, 1)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(durations, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def gradle_build(work):
    android = os.path.join(work, PROJECT)
    with open(os.path.join(android, "local.properties"), "w", encoding="utf-8") as f:
        f.write(f"sdk.dir={SDK}\n")
    cmd = gradle_args() + BUILD_TASKS
    t0 = time.time()
    say(f"build: {' '.join(cmd[3:])}")
    code = subprocess.call(cmd, cwd=android, env=tool_env(), stdin=subprocess.DEVNULL)
    say(f"build: {'done' if code == 0 else 'FAILED'} in {time.time() - t0:.1f} s")
    return code == 0, [os.path.join(android, APK), os.path.join(android, TEST_APK)]


def gradle_args():
    return ["nice", "-n", str(CFG["nice"]), "./gradlew", "--configuration-cache", "--build-cache", f"--max-workers={CFG['gradle_workers']}",
            f"-Dorg.gradle.jvmargs=-Xmx{CFG['gradle_xmx']} -XX:MaxMetaspaceSize=768m -Dfile.encoding=UTF-8",
            "-Dorg.gradle.daemon.idletimeout=900000", "-Pkotlin.compiler.execution.strategy=in-process"]


def unit_reports(android):
    """The unit tests' JUnit directories below the project directory (relative paths), the modules' build/test-results/testDebugUnitTest."""
    found = []
    for root, dirs, _ in os.walk(android):
        dirs[:] = [d for d in dirs if d not in (".gradle", ".git", "src", "intermediates", "tmp", "outputs", "generated")]
        rel = os.path.relpath(root, android)
        if rel.replace(os.sep, "/").endswith(UNIT_RESULTS):
            found.append(rel)
            dirs[:] = []
    return sorted(found)


def junit_counts(directory):
    """(tests, [failed "Class.test"]) over the JUnit XML files of a directory."""
    import xml.etree.ElementTree as ET
    total, failed = 0, []
    for name in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
        if not name.endswith(".xml"):
            continue
        try:
            root = ET.parse(os.path.join(directory, name)).getroot()
        except (ET.ParseError, OSError):
            continue
        for case in root.iter("testcase"):
            total += 1
            if case.find("failure") is not None or case.find("error") is not None:
                failed.append(f"{case.get('classname', '?').rpartition('.')[2]}.{case.get('name', '?')}")
    return total, failed


COMPILE_ERROR = re.compile(r"^e: |Compilation error|Execution failed for task '[^']*:compile[A-Za-z]*(Unit)?Test[A-Za-z]*'", re.M)


def gradle_unit(work, results):
    """the unit tasks of <work>/<project_dir>; their reports into <results>/unit/. Returns (status, seconds, detail):
    passed, failed (a test failed or the tests did not compile: a verdict) or infra (Gradle failed otherwise: no verdict)."""
    android = os.path.join(work, PROJECT)
    for rel in unit_reports(android):  # the checkout is reused: never report an earlier run's results
        shutil.rmtree(os.path.join(android, rel), ignore_errors=True)
    try:
        if KOVER_XML:
            os.unlink(os.path.join(android, KOVER_XML))
    except OSError:
        pass
    properties = [p.format(unit_forks=CFG["unit_forks"], unit_heap=CFG["unit_heap"], state=STATE) for p in _C["unit_properties"]]
    cmd = gradle_args() + ["--continue"] + properties + UNIT_TASKS
    t0 = time.time()
    say(f"unit: {' '.join(cmd[3:])}")
    log_path = os.path.join(results, "unit-gradle.log")
    with open(log_path, "wb") as log:
        code = subprocess.call(cmd, cwd=android, env=tool_env(), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    seconds = time.time() - t0
    out = os.path.join(results, "unit")
    total, failed = 0, []
    for rel in unit_reports(android):
        n, f = junit_counts(os.path.join(android, rel))
        total, failed = total + n, failed + f
        shutil.copytree(os.path.join(android, rel), os.path.join(out, rel), dirs_exist_ok=True)
    if (KOVER_XML and os.path.isfile(os.path.join(android, KOVER_XML))):
        os.makedirs(os.path.dirname(os.path.join(out, KOVER_XML)), exist_ok=True)
        shutil.copy2(os.path.join(android, KOVER_XML), os.path.join(out, KOVER_XML))
    with open(log_path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    tail = "\n".join(text.strip().splitlines()[-40:])
    if code == 0 and total:
        say(f"unit: {total} tests passed in {seconds:.1f} s")
        return "passed", seconds, ""
    if failed:
        say(f"unit: {len(failed)} of {total} tests FAILED in {seconds:.1f} s: {', '.join(failed[:10])}" + (" ..." if len(failed) > 10 else ""))
        return "failed", seconds, "failed: " + ", ".join(failed[:50]) + "\n\n" + tail
    if code != 0 and COMPILE_ERROR.search(text):
        say(f"unit: the unit tests did not compile ({seconds:.1f} s)")
        return "failed", seconds, "the unit tests did not compile\n\n" + tail
    say(f"unit: no verdict: Gradle exited {code} with {total} test results in {seconds:.1f} s (see unit-gradle.log)")
    return "infra", seconds, f"Gradle exited {code} without a test verdict\n\n" + tail


def pre_run_hook(slot):
    """hooks.d/pre-run (README "Configuration"), once per device when it is warmed up for a test session, before any test: its non-zero
    exit or timeout raises RuntimeError, so the device is not readied (an infrastructure failure: its tests go to another device).
    A slot that readied once in this process is not hooked again (a recovery after a failure, a parked emulator let back in: only the
    first warm-up of the session runs it). No hook, no change."""
    if getattr(slot, "_pre_run_done", False):
        return
    pool_config.run_hook(_C, "pre-run", {"DF_RUN_ID": os.environ.get("DF_RUN_ID", ""), "DF_DEVICE_SERIAL": slot.serial}, log=say)
    slot._pre_run_done = True


def ready_pool(size, apks, results, on_ready=None, devices=()):
    """Boots/resets the emulators side by side (and readies the phones `devices`, slots made by device_slots) and installs the APKs;
    calls on_ready(slot) for each as soon as it is ready, and returns the ones that came up."""
    emulators = [make_slot(i) for i in range(size)]
    slots = emulators + list(devices)
    up, lock = [], threading.Lock()
    t0 = time.time()

    def one(slot):
        try:
            if slot_paused(slot):  # README "Pausing a phone": nothing is sent to it; it joins as resting
                slot.apks, slot.results, slot.pending_ready = apks, results, True
                say(f"{slot.name}: {slot.serial} {pause_text(slot_paused(slot))}: left alone, joins when the pause ends")
                with lock:
                    up.append(slot)
                if on_ready:
                    on_ready(slot)
                return
            how, seconds = slot.boot()
            t1 = time.time()
            if apks:
                slot.install(apks)
            pre_run_hook(slot)
            slot.results = results
            say(f"{slot.name}: {slot.serial} {how} in {seconds:.1f} s" + (f", APKs installed in {time.time() - t1:.1f} s" if apks else ""))
            with lock:
                up.append(slot)
            if on_ready:
                on_ready(slot)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            say(f"{slot.name}: could not be readied: {str(error)[:200]}")

    if not any(s.avd_ready() for s in emulators) and size > 1:
        one(slots[0])  # the first AVD's cold boot alone: the others then boot while the build machine is less busy
        rest = slots[1:]
    else:
        rest = slots
    threads = [threading.Thread(target=one, args=(s,)) for s in rest]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    phones = f" (with {len(devices)} phones)" if devices else ""
    say(f"{CFG['host_label'] or 'pool'}: {len(up)} of {len(slots)} emulators{phones} ready in {time.time() - t0:.1f} s")
    return sorted(up, key=lambda s: s.index)


def guard_gate(size):
    """The memory guard, as the Scheduler asks it before each test: the service's state file (missing or stale: no limit)."""
    path = CFG["guard_file"] or os.path.join(STATE, "memory-guard.json")
    return lambda: memory_guard.allowed_from_file(path, size)


def guard_path():
    return CFG["guard_file"] or os.path.join(STATE, "memory-guard.json")


def local_load():
    """This host's "load" while it is in its load cooldown (README "Load cooldown"), else None (no or stale state: no cooldown)."""
    return memory_guard.load_cooldown(memory_guard.read_state(guard_path()))


def wait_for_load(what, stopped=None, tick=2.0):
    """Before a host starts new work (booting emulators for a run): waits while it is in its load cooldown, at most max_wait s."""
    limit, t0, said = memory_guard.load_config_from_env()["max_wait"], time.time(), False
    while time.time() - t0 < limit and not (stopped and stopped.is_set()):
        load = local_load()
        if not load:
            break
        if not said:
            said = True
            say(f"{what}: this host is overloaded ({memory_guard.load_text({'load': load})}): waiting for its cooldown, at most {limit:.0f} s")
        time.sleep(tick)
    if said:
        say(f"{what}: starting after {time.time() - t0:.0f} s")


def parked_slot(index, apks, results, classes):
    """An emulator that joins the run held back by the memory guard: shut down at once when it still runs from an earlier run (it is
    idle: no run had it since), readied (boot from the snapshot, APKs) when the guard lets it in."""
    slot = make_slot(index)
    slot.apks, slot.results, slot.classes = apks, results, classes
    if slot.running():
        slot.kill()
        say(f"{slot.name}: shut down: the memory guard holds it back")
    slot.parked = True
    return slot


def cmd_run(args):
    os.makedirs(args.results, exist_ok=True)
    os.makedirs(STATE, exist_ok=True)
    adb(None, ["start-server"], timeout=30)
    catalogue = discover_tests(os.path.join(args.work, PROJECT, TEST_SOURCES))
    if args.tests_file:
        with open(args.tests_file, encoding="utf-8") as f:
            tests = [ln.strip() for ln in f if ln.strip()]
    else:
        tests = [f"{c}/{t}" for c, info in sorted(catalogue.items()) for t in info["tests"]]
    unit = UNIT_TEST in tests
    tests = [t for t in tests if t != UNIT_TEST]
    unknown = [t for t in tests if t.partition("/")[0] not in catalogue or t.partition("/")[2] not in catalogue[t.partition("/")[0]]["tests"]]
    if unknown:
        say(f"run: unknown tests: {', '.join(unknown[:5])}")
        return 2
    classes = {c: info["fqcn"] for c, info in catalogue.items()}
    if not tests:  # the unit tests alone: no APK, no emulator
        return run_unit_only(args)
    # the coordinator: the workers' sessions start before the build, so their emulators boot (or reset) while this Mac builds
    workers = start_workers(classes)
    previous = None
    if workers:
        def on_term(signum, frame):  # the service stops the run (cancel, time limit): the workers' sessions end with it
            for w in workers:
                w.cancel()
            os._exit(75)
        try:
            previous = signal.signal(signal.SIGTERM, on_term)
        except ValueError:  # not the main thread
            pass
    try:
        return run_tests(args, tests, classes, workers, unit=unit)
    finally:
        for w in workers:
            w.cancel()  # a no-op for a session that finished; a cancelled or failed run leaves nothing running on the workers
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def start_workers(classes):
    """The coordinator's workers (DF_ANDROID_DISPATCH_HOSTS): a session is asked of each now; [] on a Mac that is not the coordinator."""
    hosts = pool_config.load_or_exit()["dispatch_hosts"]  # read when asked: the service sets it for each run
    if not hosts.strip():
        return []
    import pool_workers  # next to this file; only the coordinator uses it
    return pool_workers.start_sessions(hosts, classes, log=say)


def run_unit_only(args):
    status, seconds, detail = gradle_unit(args.work, args.results)
    write_reports(args.results, {UNIT_TEST: (status, seconds, detail)}, {})
    return {"passed": 0, "failed": 1}.get(status, 2)


def run_tests(args, tests, classes, workers, unit=False):
    if args.skip_build:
        apks = [args.apk, args.test_apk]
    else:
        ok, apks = gradle_build(args.work)
        if not ok:
            return 2
    # the unit tests: a second Gradle build on the same (now idle) daemon, while the emulators run the e2e tests
    unit_result = []
    unit_thread = threading.Thread(target=lambda: unit_result.append(gradle_unit(args.work, args.results)), daemon=True) if unit else None
    if unit_thread:
        unit_thread.start()
    durations_path = os.path.join(STATE, "durations.json")
    durations = load_durations(durations_path)
    here = CFG["host_label"] or "pool"
    phones = device_slots(args.size)
    total = args.size + len(phones) + sum(w.size for w in workers)
    mine = f"{here} {args.size}" + (f" + {len(phones)} phone{'s' if len(phones) != 1 else ''}" if phones else "")
    where = f" ({', '.join([mine] + [f'{w.label} {w.size}' for w in workers])})" if workers or phones else ""
    say(f"run: {len(tests)} tests on up to {total} emulators{where}; each starts testing as soon as it is ready")
    t1 = time.time()
    gate = guard_gate(args.size)
    loads_of = {w.label: w for w in workers}
    scheduler = Scheduler([], tests, durations, attempts=CFG["attempts"], max_infra=CFG["max_infra"], probe_every=CFG["probe_every"],
                          cool_every=min(10.0, CFG["phone_check_every"]),
                          gate=gate, gate_every=CFG["gate_every"], park_after=CFG["park_after"], gates={w.label: w.allowed for w in workers},
                          power_links=CFG["power_links"], node_pause=pause_of,
                          load_of=lambda host: loads_of[host].load() if host in loads_of else local_load(),
                          load_max_wait=memory_guard.load_config_from_env()["max_wait"])
    local = {"ready": 0, "held": 0}

    def produce_local(add):
        def ready(slot):
            slot.classes = classes
            local["ready"] += 1
            add(slot)
        if args.size:
            wait_for_load(here)
        # the memory guard: only the emulators allowed now are readied; the others join parked and are booted when it lets them in
        first = min(args.size, gate())
        if first < args.size:
            say(f"{here}: memory pressure: {first} of {args.size} emulators readied, the others join when the guard lets them in")
        ready_pool(first, apks, args.results, on_ready=ready, devices=phones)
        for i in range(first, args.size):
            local["held"] += 1
            add(parked_slot(i, apks, args.results, classes))

    def produce(add):
        threads = [threading.Thread(target=produce_local, args=(add,), daemon=True)]
        threads += [threading.Thread(target=w.feed, args=(apks, add, scheduler), daemon=True) for w in workers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if workers:
            parts = [f"{here} {local['ready']}" + (f" (+{local['held']} held back by its memory guard)" if local["held"] else "")]
            parts += [w.describe() for w in workers]
            ready = local["ready"] + sum(w.ready for w in workers)
            say(f"android-pool: {ready} of {total} emulators ready in {time.time() - t1:.1f} s ({', '.join(parts)})")

    final = scheduler.run(produce)
    wall = time.time() - t1
    slots = scheduler.slots
    # the last test's app (a camera stream, a monitor) would keep a warm emulator busy until the next run: stop it everywhere
    for slot in slots:
        end_of_run(slot)
    finishers = [threading.Thread(target=w.finish, args=(args.results,), daemon=True) for w in workers]
    for t in finishers:
        t.start()
    for t in finishers:
        t.join(timeout=180)
    if unit_thread:
        unit_thread.join()
        final = dict(final)
        final[UNIT_TEST] = unit_result[0] if unit_result else ("infra", 0.0, "the unit tests' Gradle build did not report")
    if not slots:
        say("run: no emulator came up")
        return 2
    save_durations(durations_path, durations, {k: v for k, v in final.items() if k != UNIT_TEST})
    flaky = write_reports(args.results, final, classes, scheduler.history)
    failed = sorted(t for t, (s, _, _) in final.items() if s == "failed")
    passed = sum(1 for s, _, _ in final.values() if s == "passed")
    skipped = sum(1 for s, _, _ in final.values() if s == "skipped")
    say(f"run: {passed} passed, {len(failed)} failed, {skipped} skipped of {len(final)} in {wall:.1f} s on {len(slots)} emulators")
    for t in flaky:
        say(f"run: flaky {t} (failed, then passed)")
    for t in failed:
        say(f"run: FAILED {t}: {(final[t][2] or '').strip().splitlines()[0][:300] if (final[t][2] or '').strip() else ''}")
    if failed or len(final) < len(tests) + (1 if unit else 0):
        return 1
    return 2 if final.get(UNIT_TEST, ("passed",))[0] == "infra" else 0


# --- a worker's session (the coordinator drives its emulators) ------------------------------------------------------------------
class Session:
    """The worker's side of a coordinator's run (README "Coordinator and workers"). The service writes the coordinator's requests as
    files into `dir`: classes.json ({"Class": "fqcn"}) at the start, apks/app.apk + apks/test.apk + apks/ready when they arrive,
    cmd/<seq>.json per command ({"slot": i, "test": "Class/test", "timeout": s} | {"slot": i, "action": "park" | "ready"}), done at
    the end, and touches alive whenever the coordinator reads the session's state. This writes state.json ({"slots": {"<i>": "booting"
    | "waiting for the APKs" | "up" | "busy" | "parked" | "down <why>"}, "apks": bool}) and cmd/<seq>.result.json. One command at a
    time per emulator, in the order they came."""

    def __init__(self, directory, results, size, make_slot=None, clock=time.time, devices=None):
        self.dir, self.results, self.size = directory, results, size
        self.devices = device_slots(size) if devices is None else list(devices)  # phones on USB: slots size, size+1, ...
        self.make_slot = make_slot or (ReDroidSlot if CFG["driver"] == "redroid" else Emulator)
        self.clock = clock
        with open(os.path.join(directory, "classes.json"), encoding="utf-8") as f:
            self.classes = json.load(f)
        self.slots = {}
        self.states = {}
        self.queues = {}
        self.lock = threading.Lock()
        self.apks = None
        self.apks_ready = threading.Event()
        self.taken = set()
        self.busy = 0
        self.stopped = threading.Event()
        os.makedirs(os.path.join(directory, "cmd"), exist_ok=True)

    # state
    def set_state(self, index, text):
        with self.lock:  # written under the lock: an older state never replaces a newer one
            self.states[str(index)] = text
            data = {"slots": dict(self.states), "apks": self.apks is not None, "updated": time.time()}
            tmp = os.path.join(self.dir, "state.json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, os.path.join(self.dir, "state.json"))

    def result(self, seq, payload):
        tmp = os.path.join(self.dir, "cmd", f"{seq}.result.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, os.path.join(self.dir, "cmd", f"{seq}.result.json"))

    # emulators
    def prepare(self, slot, boot=True):
        """Boot (or reset) the emulator, then, once the APKs are here, install them: up."""
        try:
            if slot_paused(slot):  # README "Pausing a phone": left alone, readied when the pause ends
                slot.pending_ready = True
                self.set_state(slot.index, f"cooling {slot.cooling()}")
                say(f"{slot.name}: {pause_text(slot_paused(slot))}: left alone")
                return
            if boot:
                self.set_state(slot.index, "booting")
                if not getattr(slot, "device", False):
                    wait_for_load(slot.name, self.stopped)  # its slots join the run once the host's load cooldown is over
                    if self.stopped.is_set():
                        return
                how, seconds = slot.boot()
                say(f"{slot.name}: {slot.serial} {how} in {seconds:.1f} s")
            if not self.apks_ready.is_set():
                self.set_state(slot.index, "waiting for the APKs")
                while not self.apks_ready.wait(1):
                    if self.stopped.is_set():
                        return
            t0 = time.time()
            slot.install(self.apks)
            say(f"{slot.name}: APKs installed in {time.time() - t0:.1f} s")
            pre_run_hook(slot)
            self.set_state(slot.index, "up")
            self.check_phone(slot)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            say(f"{slot.name}: could not be readied: {str(error)[:200]}")
            self.set_state(slot.index, f"down {str(error)[:80]}")

    def execute(self, slot, seq, cmd):
        index = slot.index
        if cmd.get("action") == "park":
            slot.kill()
            self.set_state(index, "parked")
            say(f"{slot.name}: shut down (the coordinator holds it back for this Mac's memory guard)")
            return {"done": True, "ok": True}
        if cmd.get("action") == "ready":
            if self.apks is None:
                return {"done": True, "ok": False, "detail": "the APKs have not arrived"}
            self.set_state(index, "booting")
            ok, why = slot.recover()
            self.set_state(index, "up" if ok else f"down {why[:80]}")
            return {"done": True, "ok": bool(ok), "detail": why}
        test = cmd["test"]
        # a phone that began its cool-down after the coordinator last read the state still runs this one test
        if self.states.get(str(index)) not in ("up", "busy") and not self.states.get(str(index), "").startswith("cooling "):
            return {"done": True, "status": "infra", "seconds": 0.0, "detail": f"emulator {index + 1} is not up ({self.states.get(str(index))})"}
        self.set_state(index, "busy")
        with running(slot, test):
            status, seconds, detail = slot.run(test, float(cmd.get("timeout") or 300))
        self.set_state(index, "up" if status != "infra" else f"down {detail[:80]}")
        mark = {"passed": "✔", "failed": "✘", "skipped": "↷", "infra": "⚠"}.get(status, "?")
        say(f"{slot.name}: {mark} {test} {seconds:.1f} s")
        return {"done": True, "status": status, "seconds": seconds, "detail": detail}

    def check_phone(self, slot):
        """A phone that is up or cooling: its state "cooling <why>" while it rests (DeviceSlot.cooling), else "up"; the coordinator
        gives a cooling phone no tests (RemoteSlot.cooling)."""
        if not getattr(slot, "device", False) or not hasattr(slot, "cooling"):
            return
        state = self.states.get(str(slot.index), "")
        if state != "up" and not state.startswith("cooling "):
            return
        try:
            why = slot.cooling()
        except Exception:
            why = None
        new = f"cooling {why}" if why else "up"
        if new == "up" and getattr(slot, "pending_ready", False) and not self.apks_ready.is_set():
            return  # back from a pause before the APKs arrived: stays resting until it can be readied
        if new != state:
            try:
                (slot.rest if why else slot.wake)() if hasattr(slot, "rest") else None
            except (OSError, subprocess.SubprocessError):
                pass
            if new == "up" and getattr(slot, "pending_ready", False):  # back from a pause: checked, APKs installed again
                slot.apks = self.apks
                ok, detail = slot.resumed()
                if not ok:
                    self.set_state(slot.index, f"down {str(detail)[:80]}")
                    say(f"{slot.name}: checked after its pause: {detail}")
                    return
            self.set_state(slot.index, new)
            say(f"{slot.name}: " + (f"cooling down ({why})" if why else "charged and cool again"))

    def slot_loop(self, slot):
        q = self.queues[slot.index]
        phone = getattr(slot, "device", False)
        while True:
            try:
                item = q.get(timeout=CFG["phone_check_every"]) if phone else q.get()
            except queue.Empty:
                self.check_phone(slot)
                continue
            if item is None:
                return
            seq, cmd = item
            try:
                payload = self.execute(slot, seq, cmd)
            except Exception as error:  # the session answers every command
                payload = {"done": True, "status": "infra", "seconds": 0.0, "ok": False, "detail": f"the worker failed: {str(error)[:200]}"}
            if phone:
                self.check_phone(slot)  # before the result: the coordinator reads the new state with it
            self.result(seq, payload)
            with self.lock:
                self.busy -= 1

    def poll_commands(self):
        d = os.path.join(self.dir, "cmd")
        try:
            entries = sorted(os.listdir(d))
        except OSError:
            return
        for name in entries:
            m = re.fullmatch(r"(\d{6})\.json", name)
            if not m or name in self.taken:
                continue
            self.taken.add(name)
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    cmd = json.load(f)
                index = int(cmd["slot"])
                slot = self.slots[index]
            except (OSError, ValueError, KeyError, TypeError):
                self.result(m.group(1), {"done": True, "status": "infra", "seconds": 0.0, "ok": False, "detail": "invalid command"})
                continue
            with self.lock:
                self.busy += 1
            self.queues[index].put((m.group(1), cmd))

    def poll_apks(self):
        d = os.path.join(self.dir, "apks")
        if self.apks is None and os.path.exists(os.path.join(d, "ready")):
            self.apks = [os.path.join(d, "app.apk"), os.path.join(d, "test.apk")]
            for slot in self.slots.values():
                slot.apks = self.apks
            self.apks_ready.set()
            say(f"session: the coordinator's APKs arrived ({sum(os.path.getsize(p) for p in self.apks) // 1048576} MB)")

    def idle_for(self):
        try:
            seen = os.path.getmtime(os.path.join(self.dir, "alive"))
        except OSError:
            seen = self.started
        return self.clock() - max(seen, self.started)

    def run(self, gate=None, tick=0.2):
        self.started = self.clock()
        allowed = min(self.size, gate()) if gate else self.size
        phones = f" and {len(self.devices)} phones" if self.devices else ""
        say(f"session: {self.size} emulators{phones}, {allowed} emulators allowed by the memory guard; waiting for the coordinator's APKs")
        for i in range(self.size + len(self.devices)):
            slot = self.make_slot(i) if i < self.size else self.devices[i - self.size]
            slot.classes, slot.results = self.classes, self.results
            self.slots[i] = slot
            self.queues[i] = queue.Queue()
            threading.Thread(target=self.slot_loop, args=(slot,), daemon=True).start()
            if i < allowed or getattr(slot, "device", False):  # a phone uses no RAM of this Mac: always readied
                threading.Thread(target=self.prepare, args=(slot,), daemon=True).start()
            else:
                if slot.running():
                    slot.kill()
                self.set_state(i, "parked")
        reason = "the coordinator ended it"
        while True:
            if os.path.exists(os.path.join(self.dir, "done")):
                break
            self.poll_apks()
            self.poll_commands()
            with self.lock:
                busy = self.busy
            if not busy and self.idle_for() > CFG["session_idle"]:
                reason = f"the coordinator has not asked for {CFG['session_idle']:.0f} s"
                break
            if self.apks is None and self.clock() - self.started > CFG["session_apk_wait"]:
                reason = "the APKs did not arrive"
                break
            time.sleep(tick)
        self.stopped.set()
        for q in self.queues.values():
            q.put(None)
        say(f"session: ended ({reason})")
        return 0 if reason == "the coordinator ended it" else 3


def slot_paused(slot):
    """The running pause of `slot` when it is a phone (DeviceSlot), else None (an emulator, a worker's slot, a test's fake)."""
    return slot.paused() if isinstance(slot, DeviceSlot) else None


def end_of_run(slot):
    """After a run: the last test's app is stopped and cleared (it would keep a warm emulator busy), and a phone without a PIN sleeps
    until the next run. A paused phone (README "Pausing a phone") gets none of it: a person's app on it stays as it is."""
    if slot_paused(slot):
        return
    if isinstance(slot, Emulator) and slot.target:
        adb(slot.serial, ["shell", "am", "force-stop", slot.target], timeout=20)
        adb(slot.serial, ["shell", "pm", "clear", slot.target], timeout=30)
    if isinstance(slot, DeviceSlot):
        slot.rest()


def cmd_session(args):
    os.makedirs(args.results, exist_ok=True)
    os.makedirs(STATE, exist_ok=True)
    adb(None, ["start-server"], timeout=30)
    session = Session(args.dir, args.results, args.size)
    code = session.run(gate=guard_gate(args.size))
    for slot in session.slots.values():  # nothing of the last test keeps a warm emulator busy
        end_of_run(slot)
    return code


# --- plugins (CONFIG.md "Plugins") ----------------------------------------------------------------------------------------------
COMMANDS = {}  # name -> (add_arguments(subparser), handler(args) -> exit code): sub-commands a plugin adds to this runner


def add_command(name, add_arguments, handler):
    """For a plugin's register_runner(ep): `emulator_pool.py <name> ...`; its exit code is the handler's, an exception is exit 2 (no verdict)."""
    if name in COMMANDS or name in ("run", "session", "boot", "retire", "stop-all", "status", "pause", "resume", "paused"):
        raise ValueError(f"runner command {name!r} is taken")
    COMMANDS[name] = (add_arguments, handler)


def load_plugins():
    """Imports the configured plugins (the same ones as the service's) and lets those that have a register_runner(ep) add commands."""
    try:
        modules = pool_config.load_plugins(_C)
    except pool_config.ConfigError as error:
        raise SystemExit(f"emulator_pool: configuration: {error}")
    for module in modules:
        if hasattr(module, "register_runner"):
            module.register_runner(sys.modules[__name__])
    return modules


def write_reports(results, final, classes, history=None):
    """JUnit XML per class (results/junit) and summary.json; returns the flaky tests (a failed attempt before the pass)."""
    by_class = collections.defaultdict(list)
    flaky = []
    for test, (status, seconds, detail) in sorted(final.items()):
        cls, _, name = test.partition("/")
        earlier = [h for h in (history or {}).get(test, []) if h[0] in ("failed", "infra")]
        note = ""
        if earlier:
            note = "\n".join(f"attempt on {h[3] if isinstance(h[3], str) else f'pool {h[3] + 1}'}: {h[0]} after {h[1]:.1f} s: "
                             f"{(h[2] or '').strip()[:2000]}" for h in earlier)
            if status == "passed" and any(h[0] == "failed" for h in earlier):
                flaky.append(test)
        by_class[cls].append({"test": name, "status": status, "seconds": seconds, "detail": detail if status != "passed" else "",
                              "note": note})
    d = os.path.join(results, "junit")
    os.makedirs(d, exist_ok=True)
    for cls, cases in by_class.items():
        if cls == UNIT_CLASS:  # its JUnit is Gradle's own, in results/unit/
            continue
        fqcn = classes.get(cls, cls)
        with open(os.path.join(d, f"TEST-{fqcn}.xml"), "w", encoding="utf-8") as f:
            f.write(junit_xml(fqcn, cases))
    with open(os.path.join(results, "summary.json"), "w", encoding="utf-8") as f:
        json.dump({t: {"status": s, "seconds": round(sec, 1), "flaky": t in flaky} for t, (s, sec, _) in final.items()}, f, indent=1, sort_keys=True)
    return flaky


def cmd_pause(args):
    """pause <serial> [--minutes N] [--reason ...] | resume <serial> | paused: a timed pause of a phone of this host (README "Pausing a
    phone"). Changes only the pause file in DF_ANDROID_STATE; it never touches adb or the phone. Run as the role account with DF_ANDROID_STATE and
    DF_ANDROID_USB_DEVICES as the service has them."""
    if args.cmd == "paused":
        pauses = load_pauses()
        for serial in sorted(pauses):
            view = pause_view(pauses[serial])
            say(f"{serial} paused until {view['until']} by {view['by'] or '?'}" + (f": {view['reason']}" if view["reason"] else ""))
        if not pauses:
            say("no phone is paused")
        return 0
    serial = args.serial
    if not SERIAL_RE.fullmatch(serial):
        say(f"{serial!r} is not an adb serial")
        return 2
    if serial not in CFG["usb_devices"]:
        if EMULATOR_SERIAL_RE.fullmatch(serial):
            say(f"{serial} is an emulator of the pool, not a phone")
        elif CFG["usb_devices"]:
            say(f"{serial} is not a phone of this host (DF_ANDROID_USB_DEVICES: {' '.join(CFG['usb_devices'])})")
        else:
            say(f"{serial}: this host has no phones (set DF_ANDROID_USB_DEVICES as the service has it)")
        return 1
    if args.cmd == "resume":
        say(f"{serial}: pause ended; checked before its next test" if clear_pause(serial) else f"{serial} was not paused")
        return 0
    by = "cli:" + (os.environ.get("SUDO_USER") or os.environ.get("USER") or "?")
    try:
        entry = set_pause(serial, args.minutes, args.reason, by)
    except ValueError as error:
        say(f"{serial}: not paused ({error}; 1 to {PAUSE_MAX_MINUTES} minutes, a reason of at most {PAUSE_REASON_MAX} characters)")
        return 2
    say(f"{serial}: {pause_text(entry)}; the pool sends it nothing until then (a test it runs now finishes first)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Android emulator pool")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--work", required=True)
    run.add_argument("--results", required=True)
    run.add_argument("--size", type=int, default=3)
    run.add_argument("--tests-file")
    run.add_argument("--skip-build", action="store_true")
    run.add_argument("--apk")
    run.add_argument("--test-apk")
    session = sub.add_parser("session")
    session.add_argument("--dir", required=True)
    session.add_argument("--results", required=True)
    session.add_argument("--size", type=int, default=2)
    if not COMMANDS:
        load_plugins()
    for name, (add_arguments, _) in COMMANDS.items():
        add_arguments(sub.add_parser(name))
    boot = sub.add_parser("boot")
    boot.add_argument("size", type=int)
    retire = sub.add_parser("retire")
    retire.add_argument("keep", type=int)
    sub.add_parser("stop-all")
    sub.add_parser("status")
    pause = sub.add_parser("pause")
    pause.add_argument("serial")
    pause.add_argument("--minutes", type=int, default=PAUSE_DEFAULT_MINUTES)
    pause.add_argument("--reason", default="")
    resume = sub.add_parser("resume")
    resume.add_argument("serial")
    sub.add_parser("paused")
    args = parser.parse_args(argv)
    if args.cmd in ("pause", "resume", "paused"):
        return cmd_pause(args)
    if args.cmd == "run":
        try:
            return cmd_run(args)
        except Exception:  # the pool itself failed: no verdict on the tests (exit 2, the service's "error")
            import traceback
            traceback.print_exc()
            return 2
    if args.cmd == "session":
        try:
            return cmd_session(args)
        except Exception:
            import traceback
            traceback.print_exc()
            return 2
    if args.cmd in COMMANDS:
        try:
            return COMMANDS[args.cmd][1](args)
        except Exception:
            import traceback
            traceback.print_exc()
            return 2
    if args.cmd == "boot":
        os.makedirs(STATE, exist_ok=True)
        adb(None, ["start-server"], timeout=30)
        return 0 if len(ready_pool(args.size, [], None)) == args.size else 1
    if args.cmd == "retire":
        # the memory guard between runs (the service calls it only while no run goes): the emulators from slot `keep` on are shut down
        stopped = []
        for i in range(max(1, args.keep), 32):
            e = make_slot(i)
            if e.running():
                e.kill()
                stopped.append(str(i + 1))
        say(f"retired (memory guard): {' '.join(stopped) if stopped else 'none was running'}")
        return 0
    if args.cmd == "stop-all":
        stopped = 0
        for i in range(32):
            e = make_slot(i)
            if e.running():
                e.kill()
                stopped += 1
        if CFG["usb_devices"]:  # the pool's adb server keeps the phones' USB connections (another user's server would take them)
            say(f"stopped {stopped} emulators; the adb server stays up for the phones")
            return 0
        adb(None, ["kill-server"], timeout=15)
        say(f"stopped {stopped} emulators")
        return 0
    if args.cmd == "status":
        for i in range(32):
            e = make_slot(i)
            if e.running() or (hasattr(e, "avd_dir") and os.path.isdir(e.avd_dir)):
                say(f"{i} {e.serial} {'up' if e.running() else 'down'} {getattr(e, 'container', getattr(e, 'avd', 'slot'))} {'ready' if e.avd_ready() else 'no snapshot'}")
        for phone in device_slots(0):
            state = phone.state()
            cooling = phone.cooling() if state == "device" or phone.paused() else None
            say(f"{phone.index} {phone.serial} {state} phone {phone.model or '?'}" + (f" cooling down ({cooling})" if cooling else ""))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
