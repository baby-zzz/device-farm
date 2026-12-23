#!/usr/bin/env python3
"""HTTPS service that runs one host's share of the iOS UI tests on a warm Simulator pool (ios-pool/scripts/pool-test.sh), for
callers that must not be trusted with a shell: CI builds, which run branch code on the build Mac.

Two modes, one per Mac:
  - worker (default): "run THESE planned tests of THIS commit on N Simulators" (the share the coordinator sends it);
  - coordinator (DF_IOS_DISPATCH_HOSTS set, on the primary Mac): the one entrypoint. "Run this commit's UI tests" (optionally some
    classes, skips, coverage): it queues the request (first in, first out), splits the tests over all Simulators of all Macs by
    recorded durations (ios-pool/scripts/pool-dispatch.sh: its own pool plus each other Mac's worker service) and returns the merged results.
Results are memoized per test class (coordinator): a class that passed is stored under the content key of what the tests read (the
same tests of the same Xcode, runtimes and coverage setting need not run again), a later request for the same content, from CI
or a hook, runs only the classes without a stored pass and gets the stored bundles of the others, and is answered from the store
("cached": true) when every class has one. Failed tests are never replayed; they run again.
What a caller can ask: "run THESE tests of THIS commit". Nothing else:
  - the commit is fetched by the service itself from the repository and must be an ancestor of origin/main (a leaked API key
    can only start runs of code that is already on main, never code the caller supplies);
  - the plan is validated: test names must exist in that commit's UI test sources, sizes and names are bounded;
  - one run at a time, the others wait in a bounded queue, a time limit per run, a process group killed on timeout; no shell, no
    file upload.
Device lane (README "Device lane"): the classes listed in the `device_labels_file` of the project run on a real iPhone when the coordinator
has a device worker (DF_IOS_DEVICE_URL) that reports the phone available, serially, beside the Simulator part of the run; when the phone
is away they run on the Simulators (a fallback, not a failure). The device worker is this same file started with DF_IOS_DEVICE=1 as a
LaunchAgent in the GUI session of the account that owns the device signing (CoreDevice is per GUI session): loopback only, trees from the
coordinator's key only (POST /v1/trees, then POST /v1/runs {"tree", "classes", "skip", "coverage"}), never a commit, never a plan, one
run at a time; a run it cannot start answers status "unavailable" (exit 77) and the coordinator falls back.
Keys: Authorization: Bearer <key>; the service keeps only SHA-256 hashes (DF_IOS_KEYS, JSON). TLS with a self-signed
certificate the client pins; DF_IOS_TLS=0 (loopback only) exists for the tests.

  POST /v1/runs            worker: {"commit": "<40 hex>", "size": N, "plan": [[sim, "Class/test", seconds], ...],
                            "runtime": "iOS-27-2", "deviceType": "iPhone-18-Pro", "coverage": "NO"}
                           coordinator: {"commit": "<40 hex>", "classes": ["XUITests"], "skip": ["XUITests/testY"], "coverage": "NO",
                            "unit": true}  "unit": the commit's unit tests too, as one more item of the same run (<unit_target>/all:
                           the whole unit test target in one xcodebuild run on a pool Simulator, planned, watched and memoized like a
                           UI test class), so a caller such as a CI server boots no Simulator of its own; a worker's plan may hold that item
                           -> 202 {"id", "status": "queued", "position"} | 429 queue-full
  POST /v1/runs/<id>/tail  a worker run started with "tail": true (its plan may be empty): {"sim": i, "batch": k, "tests": [...]} hands
                           Simulator i its batch k (in order, this run's tests only), {"done": true} ends the queue; only the key that
                           started the run, only while it runs; {"offline": i} takes Simulator i out (its unit stopped, health-checked
                           until it passes). GET /v1/runs/<id> then carries "tail": {"idle": {"<sim>": batches taken}, "health":
                           {"<sim>": "up" | "down <reason>"}, "done"}. pool-schedule.py serve on the coordinator is the caller (pool-test.sh's tail mode, IOS_POOL_TAIL_DIR)
  DELETE /v1/runs/<id>     cancel: a queued run leaves the queue, a running one has its process group stopped (the coordinator's
                           clients cancel the workers' shares the same way); only the key that started a run may cancel it -> 200 {"status": "cancelled"}
  GET  /v1/runs/<id>       status (queued with its position, running, passed, failed, timeout, error), exit code, the end of the log
  GET  /v1/runs/<id>/log   the whole log; with ?offset=N only the bytes after N (X-Log-Offset: the next offset), for a log that scrolls
  GET  /v1/runs/<id>/results   tar.gz of the result bundles and the per-Simulator logs
  POST /v1/uploads?coverage=YES|NO&skip=A/b,C&unit=1   (key role "upload": the pre-push/post-commit hooks; "branch": a CI build Mac
                           (a trusted CI agent), for a branch commit that POST /v1/runs refuses as not on main) body: tar.gz of the `key_paths`
                           of a commit; runs the UI tests (unit=1: and the unit tests, as "unit": true) of THAT
                           tree across the Simulators of all the Macs -> 202 {"id", "content", "status"} (status "passed" at once when a
                           stored result matches). Code that is not on main then runs as this role account on every pool Mac (the
                           operator's decision, so that a CI build Mac needs no Simulator of its own)
  GET  /v1/results/<content>?coverage=YES&skip=A/b   what the service knows about the tests of a content key: {"state":
                           "passed|running|queued|failed|none", "id"}; the key is `key_scheme` over the git object ids of the
                           first of `key_paths` per top-level entry (minus `key_exclude`) and of the other key_paths (the client's `key <rev>` computes it)
  POST /v1/trees           (key role "coordinator", a worker only) body: tar.gz as an upload; answers {"tree": id}. POST /v1/runs then takes
                           {"tree": id, "size", "plan", ...} instead of a commit: the coordinator's way to run a hook's upload on a worker
  GET  / or /ui            Web dashboard (unprotected): pool state, active run, connected simulators, memory, statistics, recent runs and error log
  GET  /v1/ui-state        JSON state of the UI dashboard (unprotected)
  POST /v1/device/pause    {"minutes": 60, "reason": "soak test"}: takes the phone out of CI for a while (README "Pausing the phone"): the device
                           worker reports it away ("paused until <time>: <reason>", plus "paused": {until, reason, by, since}), so the
                           labelled classes run on the Simulators; max 1440 minutes, default 60. Device worker: key role "coordinator";
                           coordinator: key role "upload", forwarded to the worker. DELETE /v1/device/pause resumes at once.
                           Host CLI as the device account: ios_pool_service.py pause [--minutes N] [--reason TEXT] | resume | status
                           A run asks for the paused phone anyway with "use_paused_device": true (POST /v1/uploads?use_paused_device=1, role "upload"
                           only; POST /v1/runs refuses it for every key): never a normal CI run.
  POST /v1/nodes/pause     {"node": "<local | worker URL>", "minutes": 60, "reason": "maintenance"}: coordinator only, key role "upload" (like the phone's
                           pause; README "Pausing a node"): the Mac gets no new tests from the next dispatch on. DELETE /v1/nodes/pause?node=<node> resumes.
                           GET /v1/health lists them as "paused_nodes"; the dashboard rows carry Pause / Resume buttons (the phone's too).
  GET  /v1/health          {"ok": true, "busy": false, "queued": 0, "mode": "worker|coordinator", "memory": {"pressure", "level",
                           "withheld", "size", "allowed", ...}}  (no key; "withheld": the Simulators the memory guard keeps from new tests)
Memory guard (memory_guard.py next to this file, README "Memory guard"): the service samples the Mac's memory pressure and withholds
Simulators while it is short of RAM; the coordinator's dispatcher reads this Mac's guard (IOS_POOL_GUARD_FILE) and each worker's
/v1/health before it plans and before each tail batch. Withheld Simulators are shut down while no run goes.
Run as an unprivileged role account (install.sh); the code itself is root-owned so a run cannot change it.
"""
import collections
import concurrent.futures
import fnmatch
import hashlib
import hmac
import html
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))


def _add_code_paths(here):
    """The shared modules sit in ../../shared (a checkout) or next to this file (an installed copy): the same shim as the Android pool's."""
    for d in (here, os.path.join(here, "..", "..", "shared")):
        d = os.path.abspath(d)
        if os.path.isdir(d) and d not in sys.path:
            sys.path.insert(0, d)


_add_code_paths(HERE)
import memory_guard  # noqa: E402  (shared/memory_guard.py, also used by the Android pool)
import df_config  # noqa: E402  (shared/df_config.py: stdlib only)
import df_oidc  # noqa: E402  (the dashboard's OIDC sign-in, README "Signing in"; shared/df_oidc.py)
import df_localauth  # noqa: E402  (the break-glass local sign-in, README "Break-glass local sign-in"; shared/df_localauth.py)
import df_favicon  # noqa: E402  (the dashboard's optional icon, README "The dashboard's icon"; shared/df_favicon.py)


# --- COMPATIBILITY WITH THE NAMES OF EARLIER VERSIONS (the only place; remove it with the BZ_* names after one release) -------------------------
def legacy_compat():
    """What earlier versions called things: (prefix of the old variables, {key: old variable that does not follow the prefix}, the old
    variable of the state directory, the old folder name of the device worker's state under ~/Library/Application Support). The loader
    reads the DF_IOS_ name first and falls back to these (CONFIG.md "How a setting is read")."""
    names = {
        "tls_key": "BZ_POOL_TLS_KEY", "timeout": "BZ_POOL_RUN_TIMEOUT", "keep": "BZ_POOL_KEEP_RUNS",
        "device_udid": "BZ_DEVICE_UDID", "devicectl": "BZ_DEVICE_DEVICECTL", "device_lock_check": "BZ_DEVICE_LOCK_CHECK",
        "device_script": "BZ_DEVICE_SCRIPT", "device_probe_timeout": "BZ_DEVICE_PROBE_TIMEOUT", "ideviceinfo": "BZ_DEVICE_IDEVICEINFO",
        "idevicediagnostics": "BZ_DEVICE_IDEVICEDIAGNOSTICS", "phone_battery_low": "BZ_DEVICE_BATTERY_LOW",
        "phone_battery_resume": "BZ_DEVICE_BATTERY_RESUME", "phone_hot_c": "BZ_DEVICE_HOT_C", "phone_cool_c": "BZ_DEVICE_COOL_C",
        "phone_charge_below": "BZ_DEVICE_CHARGE_BELOW", "phone_hold_min": "BZ_DEVICE_HOLD_MIN", "phone_failed_after": "BZ_DEVICE_FAILED_AFTER",
        "phone_every": "BZ_DEVICE_POWER_EVERY", "device_app_profile": "BZ_DEVICE_APP_PROFILE", "device_tests_profile": "BZ_DEVICE_TESTS_PROFILE",
        "device_team": "BZ_DEVICE_TEAM",
    }
    return "BZ_POOL_", names, "BZ_POOL_HOME", "bz-device-worker"


LEGACY_PREFIX, LEGACY_NAMES, LEGACY_HOME_VAR, LEGACY_WORKER_DIR = legacy_compat()
WORKER_DIR = "device-farm-ios-worker"  # the device worker's state folder under ~/Library/Application Support (installers' DEVICE_STATE_NAME)
# The state directory: from the environment only (the config file lives in it).
HOME = os.environ.get("DF_IOS_HOME") or os.environ.get(LEGACY_HOME_VAR) or "/var/lib/device-farm/ios-pool"
# Every setting: a generic built-in default (no project, host, path or account of any one installation: a project's values are in its own
# config file, CONFIG.md), overridden by the JSON file DF_IOS_CONFIG / <state>/pool.conf, overridden by DF_IOS_<KEY> in the environment.
# An empty path default below means "under the state directory" (or next to this code) and is filled in by load_config().
DEFAULTS = {
    "listen": "0.0.0.0:8443",
    "cert": "",
    "tls_key": "",
    "keys": "",
    "repo": "",  # the git URL commits are fetched from (required for runs of commits; uploads need none)
    "branch": "main",
    "ssh_key": "",  # the read-only deploy key; "" = the service account's default ssh identity
    "timeout": 1500,
    "keep": 5,
    "tls": True,
    "fetch_timeout": 120,
    # coordinator: pool-dispatch.sh host specs ("local:6:1.2:iOS-27-2 https://host:8443|6|1|iOS-27-2"), the key and pinned
    # certificate for the worker services, the queue bound and the whole dispatch's time limit
    "dispatch_hosts": "",
    "worker_key_file": "",
    "worker_cacert": "",
    "max_queue": 8,
    "memo_keep": 20,
    # merges result bundles into one (coverage runs): the command, then the bundles and --output-path <out>
    "merge_cmd": ["xcrun", "xcresulttool", "merge"],
    # the memory guard shuts withheld Simulators down with this between runs
    "simctl": ["xcrun", "simctl"],
    # device lane, coordinator: the device worker's URL (https://127.0.0.1:8445; empty = no device lane), the key and the pinned certificate
    "device_url": "",
    "device_key_file": "",
    "device_cacert": "",
    # more phones: one device worker each, as "<name>=<url>" (or just a URL: the name is then derived from host and port); the key and the pinned
    # certificate of the worker "<name>" are <state>/device-key-<name> and <state>/device-cert-<name>.pem. `device_url` stays the first phone
    # (name "device", the files above), so an installation with one phone needs no change.
    "device_urls": [],
    "device_poll": 3.0,
    # device lane, device worker (device=1): the phone, how to ask CoreDevice, and the script that builds and runs on it
    "device": False,
    "device_udid": "",
    "devicectl": ["xcrun", "devicectl"],
    "device_lock_check": True,
    "device_script": "",
    "device_probe_timeout": 20,
    # the phone's power (README "Device lane", "Power"): read with libimobiledevice over lockdown, read-only; the cool-down (below
    # battery_low % or hot: no tests until battery_resume % and cool), the not-charging fault (below charge_below %, plugged in, neither
    # charging nor full, and not under hold_min %'s charge limit) and how long a fault lasts before it is "failed" (the alert)
    "ideviceinfo": ["ideviceinfo"],
    "idevicediagnostics": ["idevicediagnostics"],
    "phone_battery_low": 50.0,
    "phone_battery_resume": 80.0,
    "phone_hot_c": 42.0,
    "phone_cool_c": 37.0,
    "phone_charge_below": 90.0,
    "phone_hold_min": 75.0,
    "phone_failed_after": 600.0,
    "phone_every": 30.0,
    "metrics_file": "",
    "device_app_profile": "",  # names of the installed development provisioning profiles of the app and of the test targets ({app_profile}, {tests_profile} below)
    "device_tests_profile": "",
    "device_team": "",  # the Apple team id of the signing identity ({team} below; DEVELOPMENT_TEAM is set when it is not empty)
    "device_build_settings": [],  # extra xcodebuild settings (NAME=VALUE) of a device build: a project that selects its signing with build settings of its own; {app_profile}, {tests_profile}, {team} are filled in
    "host_label": "",
    # the project: what the tests read (content key), where they are, what the scripts build
    "key_scheme": "device-farm-ios-v1",  # the first line of the content key's text: a new string re-tests everything
    "key_paths": ["ios"],                # what the tests read: the first is listed per top-level entry; all are uploaded (repository-relative)
    "key_exclude": [],                   # entries of the first path left out of the key and of uploads
    "work_subdir": "ios",                # where xcodebuild and the scripts run, inside the work tree
    "ui_tests_glob": "",                 # the UI test sources, repository-relative (required), e.g. ios/AppUITests/*UITests.swift
    "device_labels_file": "",            # the classes that run on the phone, one per line (repository-relative; "" = none, the device lane runs nothing)
    "scripts_dir": "",                   # pool-dispatch.sh, pool-test.sh and their helpers: "" = <code dir>/scripts (installed root-owned), absolute = that directory, relative = inside the work tree
    "hooks_dir": "",                     # "" = <code dir>/hooks.d (installed root-owned), passed to the scripts as DF_HOOKS_DIR
    "xcode_project": "",                 # required: the Xcode project file name, the scheme, the UI and unit test targets, the app's bundle id
    "xcode_scheme": "",
    "ui_target": "",
    "unit_target": "",
    "app_id": "",
    "probe_test": "",                    # required: a short, reliable UI test (Class/test): the scripts warm up and probe a Simulator with it
    "ui_lock_dir": "/Users/Shared/device-farm-locks/ios-ui.lock",  # the lock the UI phases (and other jobs on the Mac that must not run beside them) share; passed to the scripts as DF_IOS_UI_LOCK_DIR
    "durations_seed": "",                # JSON of per-class durations that seeds the plan: "" = <code dir>/durations-seed.json when it exists (installed root-owned), else test counts; DF_IOS_DURATIONS_SEED
    "simulator_prefix": "DF Pool",       # the pool Simulators are named "<prefix> <n>" (passed to the scripts as DF_IOS_SIM_PREFIX)
    "favicon": "",  # a path to the dashboard's icon (.ico .png .svg .jpg .jpeg .gif, at most 1 MB, not group- or world-writable); "" = none (CONFIG.md "favicon")
    "dashboard_title": "Pool | iOS",  # title of the dashboard page and the issuer name of the local sign-in
    "metric_prefix": "df_ios_pool",      # the textfile metrics' name prefix
    # the dashboard's names for the Macs of the coordinator's worker URLs {"<host>": "<label>"}; a host without one shows its own name
    "host_labels": {},
    # dashboard sign-in (README "Signing in"; df_oidc.py): "" = off, no buttons and no sign-in link
    "oidc_issuer": "",  # the provider's issuer URL, e.g. https://id.example.com/realms/farm
    "oidc_client_id": "device-farm-dashboard",  # a public client (PKCE, no secret)
    "oidc_admin_claim": "groups",  # the userinfo claim that says who is an administrator ...
    "oidc_admin_value": "",  # ... and the value it must contain ("" = nobody)
    "public_url": "",  # this service's external base URL (the redirect URI is built from it, never from the Host header)
    "local_admin": False,  # the break-glass local sign-in (username, password, TOTP; README "Break-glass local sign-in", df_localauth.py)
    "allowed_origins": [],  # extra exact origins accepted for the sign-in form and for the cookie-authenticated pause calls (the direct https address)
    "trusted_proxies": [],  # peers whose X-Real-IP / X-Forwarded-For is believed for the sign-in rate limit (the reverse proxy)
}


def code_path(name, checkout_dir):
    """Where a file or folder of the pool's own code is: next to this file (an installed copy, root-owned), else in the checkout's
    layout (ios-pool/<checkout_dir>/<name> beside ios-pool/service/), else the installed path anyway."""
    installed = os.path.join(HERE, name)
    if os.path.exists(installed):
        return installed
    checkout = os.path.abspath(os.path.join(HERE, "..", checkout_dir, name if checkout_dir != name else ""))
    return checkout if os.path.exists(checkout) else installed


def load_config():
    config = df_config.load(DEFAULTS, "DF_IOS_", LEGACY_PREFIX, "DF_IOS_CONFIG", state_dir=HOME, legacy_names=LEGACY_NAMES)
    under_home = {"cert": ("tls", "cert.pem"), "tls_key": ("tls", "key.pem"), "keys": ("keys.json",), "worker_key_file": ("worker-key",),
                  "worker_cacert": ("worker-cert.pem",), "device_key_file": ("device-key",), "device_cacert": ("device-cert.pem",)}
    for key, parts in under_home.items():
        if not config[key]:
            config[key] = os.path.join(HOME, *parts)
    for key, name in (("scripts_dir", "scripts"), ("hooks_dir", "hooks.d")):
        if not config[key]:
            config[key] = code_path(name, name)  # installed root-owned next to the code, so a commit never chooses what runs as the pool account
    if not config["durations_seed"] and os.path.isfile(os.path.join(HERE, "durations-seed.json")):
        config["durations_seed"] = os.path.join(HERE, "durations-seed.json")
    if not config["device_script"]:
        config["device_script"] = code_path("device-test.sh", "device-worker")
    return config


# What a run cannot do without (no default names a project): checked when the service starts, with every missing key named.
REQUIRED_PROJECT_KEYS = ("xcode_project", "xcode_scheme", "ui_target", "unit_target", "app_id", "probe_test", "ui_tests_glob")


def missing_project_settings(config=None):
    config = CONFIG if config is None else config
    return [key for key in REQUIRED_PROJECT_KEYS if not config.get(key)]


CONFIG = load_config()
OIDC = df_oidc.Oidc.from_config(CONFIG)
LOCAL = df_localauth.LocalAuth.from_config(CONFIG, HOME)
DEVICE_LABELS = CONFIG["device_labels_file"]  # the classes that run on the phone, one per line ('#' comments)
PAUSE_DEFAULT_MINUTES, PAUSE_MAX_MINUTES = 60, 24 * 60  # the phone's timed pause (README "Pausing the phone")
PAUSE_ROLES = ("upload", "oidc")  # coordinator: who may pause or resume the phone (the developers' hook keys: they already have a shell on the build Macs; "oidc": a signed-in administrator, df_oidc)
PAUSED_RUN_ROLES = ("upload",)  # who may ask for the paused phone for a run (never "branch": CI's branch builds)
DEVICE_UNAVAILABLE_EXIT = 77  # the device script's exit code for "the phone could not run it" (not a test failure)
MAX_BODY = 64 * 1024
MAX_SIZE = 16
NAME = re.compile(r"[A-Za-z0-9_]+(/[A-Za-z0-9_]+)?")
COMMIT = re.compile(r"[0-9a-f]{40}")
RUNTIME = re.compile(r"iOS-[0-9]+-[0-9]+")
DEVICE = re.compile(r"iPhone-[A-Za-z0-9-]+")
RUN_ID = re.compile(r"[0-9a-f]{12}")
# The unit tests as one item of a run (the request's "unit": true): a fixed name, never code or names the caller supplies
UNIT_CLASS, UNIT_TEST = CONFIG["unit_target"], "all"


def with_unit(tests):
    """The tests a plan may name: the commit's UI tests plus the unit tests' single item."""
    return dict(tests, **{UNIT_CLASS: {UNIT_TEST}})
CONTENT = re.compile(r"[0-9a-f]{64}")
# What the tests read, the key of their content (the `key_paths` setting): every path a test result depends on. A client that computes
# the key itself, or uploads the tree, must list the same paths (the scripts' DF_IOS_UPLOAD_PATHS, README "Content keys").
UI_PATHS = list(CONFIG["key_paths"])
WORK_SUBDIR = CONFIG["work_subdir"]  # inside the work tree: where xcodebuild and the scripts run, and where build/ (DerivedData, durations) stays
TESTS_DIR = os.path.dirname(CONFIG["ui_tests_glob"])  # the UI test sources
TESTS_PATTERN = os.path.basename(CONFIG["ui_tests_glob"])
MAX_UPLOAD = 150 * 1024 * 1024
MAX_UNPACKED = 600 * 1024 * 1024

_queue = collections.deque()  # run ids waiting, first in first out
_cv = threading.Condition()   # guards _queue and _state; the worker thread runs one job at a time
_state = {"run": None, "req": None, "jobs": {}, "proc": None, "cancelled": set(), "retired": None}
HOST_LABEL = CONFIG["host_label"] or socket.gethostname().split(".")[0]
_errors = collections.deque(maxlen=100)
_errors_lock = threading.Lock()
_boot_time = time.time()


def record_error(message, level="error", run_id=None, details=None):
    with _errors_lock:
        _errors.append({
            "time": time.time(),
            "iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "level": level,
            "message": str(message)[:500],
            "run_id": run_id,
            "details": str(details)[:1000] if details else None
        })


# --- the memory guard -------------------------------------------------------------------------------------------------------
def local_pool_size(hosts):
    """This Mac's Simulator count in the coordinator's host specs ("local:6:1.2:iOS-27-2 ..."), else None (a worker learns its size from
    the coordinator's requests)."""
    for spec in hosts.split():
        parts = spec.split(":")
        if parts[0] == "local" and len(parts) > 1 and parts[1].isdigit():
            return int(parts[1])
    return None


def guard_file():
    return os.path.join(HOME, "memory-guard.json")


def local_size_file():
    return os.path.join(HOME, "local-size.json")


def learned_local_size():
    """The coordinator's count the dispatcher chose for its last run (pool-schedule.py counts, IOS_POOL_LOCAL_SIZE_FILE), else None."""
    try:
        with open(local_size_file(), encoding="utf-8") as f:
            size = int(json.load(f).get("size") or 0)
        return size if size > 0 else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def initial_pool_size():
    """The coordinator's count (the learned one, else its configured one), else the size a worker last noted (its guard state survives
    a restart), else None."""
    size = local_pool_size(CONFIG["dispatch_hosts"])
    if size is not None:
        size = learned_local_size() or size
    if size is None:
        try:
            with open(guard_file(), encoding="utf-8") as f:
                size = int(json.load(f).get("size") or 0) or None
        except (OSError, ValueError, TypeError, AttributeError):
            size = None
    return size


# with the host's load cooldown, each of which lowers the limit by one (README "Load cooldown")
GUARD = memory_guard.MemoryGuard(size=initial_pool_size(), load=memory_guard.LoadGuard(), step_down=True, state=memory_guard.read_state(guard_file(), max_age=float("inf")))


def retire_simulators(keep):
    """Shuts down the booted pool Simulators above `keep` ("<simulator_prefix> <n>", n > keep; pool-test.sh boots them again when a run's size
    asks for them). Only while no run goes. Returns the names shut down."""
    try:
        listing = subprocess.run(CONFIG["simctl"] + ["list", "devices", "booted", "-j"], capture_output=True, text=True, timeout=120)
        devices = json.loads(listing.stdout or "{}").get("devices", {})
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    stopped = []
    for group in devices.values():
        for d in group:
            m = re.fullmatch(re.escape(CONFIG["simulator_prefix"]) + r" ([0-9]+)", d.get("name", ""))
            if m and int(m.group(1)) > keep and d.get("state", "Booted") == "Booted":
                subprocess.run(CONFIG["simctl"] + ["shutdown", d["udid"]], capture_output=True, timeout=120)
                stopped.append(d["name"])
    return sorted(stopped)


def memory_sample(guard, step):
    """After each sample of the guard: the coordinator's pool follows the count its dispatcher chose (also above the configured one);
    while no run goes, the Simulators it withholds are shut down (once per decision and run)."""
    if local_pool_size(CONFIG["dispatch_hosts"]) is not None:
        learned = learned_local_size()
        if learned and learned != guard.size:
            guard.set_size(learned)
    allowed = guard.allowed()
    with _cv:
        due = _state["run"] is None and not _queue and guard.held() > 0 and allowed is not None and _state["retired"] != allowed
        if due:
            _state["retired"] = allowed
    if due:
        stopped = retire_simulators(allowed)
        if stopped:
            guard.log(f"memory guard: shut down {', '.join(stopped)} (withheld, no run going)")


class Refused(Exception):
    def __init__(self, status, error, detail=""):
        super().__init__(error)
        self.status, self.error, self.detail = status, error, detail


# --- validation (pure, tested) ------------------------------------------------------------------------------------------------
def load_keys(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("keys", [])
    except (OSError, ValueError):
        return []


def authenticate(header, keys):
    """The key entry for 'Bearer <key>', else None; constant-time comparison of hashes."""
    if not header or not header.startswith("Bearer "):
        return None
    digest = hashlib.sha256(header[7:].strip().encode()).hexdigest()
    found = None
    for entry in keys:
        if hmac.compare_digest(digest, str(entry.get("sha256", ""))):
            found = entry
    return found


def available_tests(tests_dir):
    """{'Class': {'testA', ...}} from the Swift sources of a commit."""
    found = {}
    try:
        names = sorted(os.listdir(tests_dir))
    except OSError:
        return found
    for file in names:
        if fnmatch.fnmatch(file, TESTS_PATTERN):
            with open(os.path.join(tests_dir, file), encoding="utf-8", errors="replace") as f:
                found[file[: -len(".swift")]] = set(re.findall(r"func (test\w+)\(", f.read()))
    return found


def validate_request(body, tests):
    """The parsed, bounded request, or Refused(400)."""
    if not isinstance(body, dict):
        raise Refused(400, "invalid", "body must be an object")
    commit = body.get("commit")
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise Refused(400, "invalid-commit", "a full 40-character lowercase commit id is required")
    size = body.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= MAX_SIZE:
        raise Refused(400, "invalid-size", f"size must be an integer from 1 to {MAX_SIZE}")
    runtime = body.get("runtime", "iOS-27-2")
    device = body.get("deviceType", "iPhone-18-Pro")
    coverage = body.get("coverage", "NO")
    if not (isinstance(runtime, str) and RUNTIME.fullmatch(runtime)) or not (isinstance(device, str) and DEVICE.fullmatch(device)) or coverage not in ("YES", "NO"):
        raise Refused(400, "invalid-environment", "runtime, deviceType or coverage is not allowed")
    tail = body.get("tail", False)
    if not isinstance(tail, bool):
        raise Refused(400, "invalid-plan", "tail must be true or false")
    plan = body.get("plan")
    # in tail mode a Simulator may start with nothing planned: its tests come as batches (POST /v1/runs/<id>/tail)
    if not isinstance(plan, list) or (not plan and not tail) or len(plan) > 500:
        raise Refused(400, "invalid-plan", "plan must be a list of [simulator, test, seconds]")
    lines = []
    for item in plan:
        if not (isinstance(item, list) and len(item) == 3):
            raise Refused(400, "invalid-plan", "every plan entry is [simulator, test, seconds]")
        sim, name, seconds = item
        if not isinstance(sim, int) or isinstance(sim, bool) or not 0 <= sim < size:
            raise Refused(400, "invalid-plan", "a simulator index is outside the pool")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise Refused(400, "invalid-plan", "a test name has characters that are not allowed")
        cls, _, test = name.partition("/")
        if cls not in tests or (test and test not in tests[cls]):
            raise Refused(400, "unknown-test", f"{name} is not a UI test of this commit")
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not 0 <= seconds <= 3600:
            raise Refused(400, "invalid-plan", "seconds must be a number from 0 to 3600")
        lines.append(f"{sim} {name} {int(seconds)}")
    return {"commit": commit, "size": size, "runtime": runtime, "device": device, "coverage": coverage, "plan_lines": lines, "tail": tail,
            "tests": {c: sorted(names) for c, names in tests.items()}}


def validate_dispatch_request(body, tests):
    """Coordinator request: the commit, optional classes and skips (names of THIS commit's tests), coverage."""
    if not isinstance(body, dict):
        raise Refused(400, "invalid", "body must be an object")
    commit = body.get("commit")
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise Refused(400, "invalid-commit", "a full 40-character lowercase commit id is required")
    coverage = body.get("coverage", "NO")
    if coverage not in ("YES", "NO"):
        raise Refused(400, "invalid-environment", "coverage is not allowed")
    classes, skip = body.get("classes", []), body.get("skip", [])
    unit = body.get("unit", False)
    if not isinstance(unit, bool):
        raise Refused(400, "invalid-plan", "unit must be true or false")
    use_paused = body.get("use_paused_device", False)
    if not isinstance(use_paused, bool):
        raise Refused(400, "invalid", "use_paused_device must be true or false")
    for field, names in (("classes", classes), ("skip", skip)):
        if not isinstance(names, list) or len(names) > 200:
            raise Refused(400, "invalid-plan", f"{field} must be a list")
        for name in names:
            if not isinstance(name, str) or not NAME.fullmatch(name) or (field == "classes" and "/" in name):
                raise Refused(400, "invalid-plan", "a test name has characters that are not allowed")
            cls, _, test = name.partition("/")
            if cls not in tests or (test and test not in tests[cls]):
                raise Refused(400, "unknown-test", f"{name} is not a UI test of this commit")
    return {"mode": "dispatch", "commit": commit, "classes": classes, "skip": skip, "coverage": coverage, "unit": unit, "use_paused_device": use_paused}


def validate_device_request(body, tests):
    """Device worker request: classes (whole classes of THIS tree's UI tests), skips, coverage. Never a plan, a commit or a path."""
    if not isinstance(body, dict):
        raise Refused(400, "invalid", "body must be an object")
    coverage = body.get("coverage", "NO")
    if coverage not in ("YES", "NO"):
        raise Refused(400, "invalid-environment", "coverage is not allowed")
    use_paused = body.get("use_paused_device", False)
    if not isinstance(use_paused, bool):
        raise Refused(400, "invalid", "use_paused_device must be true or false")
    classes, skip = body.get("classes"), body.get("skip", [])
    if not isinstance(classes, list) or not classes or len(classes) > 50:
        raise Refused(400, "invalid-plan", "classes must be a non-empty list")
    if not isinstance(skip, list) or len(skip) > 200:
        raise Refused(400, "invalid-plan", "skip must be a list")
    for field, names in (("classes", classes), ("skip", skip)):
        for name in names:
            if not isinstance(name, str) or not NAME.fullmatch(name) or (field == "classes" and "/" in name):
                raise Refused(400, "invalid-plan", "a test name has characters that are not allowed")
            cls, _, test = name.partition("/")
            if cls not in tests or (test and test not in tests[cls]):
                raise Refused(400, "unknown-test", f"{name} is not a UI test of this commit")
    return {"mode": "device", "commit": None, "classes": list(classes), "skip": list(skip), "coverage": coverage, "use_paused_device": use_paused}


# --- git: the commit must be on main ----------------------------------------------------------------------------------------
GIT_TIMEOUT = 60


def git(args, cwd=None, timeout=GIT_TIMEOUT, env=None):
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)


def ensure_commit_on_main(commit, bare):
    """Fetches main and checks that the commit is one of its ancestors (or main itself). Raises Refused(403/502)."""
    env = dict(os.environ)
    env["GIT_SSH_COMMAND"] = f"ssh -i {CONFIG['ssh_key']} -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not os.path.isdir(bare):
        os.makedirs(os.path.dirname(bare), exist_ok=True)
        git(["init", "--bare", "-q", bare])
        git(["-C", bare, "remote", "add", "origin", CONFIG["repo"]])
    ref = f"refs/heads/{CONFIG['branch']}"
    fetched = git(["-C", bare, "fetch", "--prune", "-q", "origin", f"+{ref}:{ref}"], timeout=CONFIG["fetch_timeout"], env=env)
    if fetched.returncode != 0:
        raise Refused(502, "fetch-failed", fetched.stderr.strip()[-300:])
    if git(["-C", bare, "cat-file", "-e", f"{commit}^{{commit}}"]).returncode != 0:
        raise Refused(403, "not-on-main", "the commit is not in the repository's main history")
    if git(["-C", bare, "merge-base", "--is-ancestor", commit, ref]).returncode != 0:
        raise Refused(403, "not-on-main", "the commit is not an ancestor of main")


# --- content keys and the result memo -----------------------------------------------------------------------------------------
# Inputs of the UI tests that they never read and that are too big to upload (store screenshots, say, over the upload cap): the
# `key_exclude` setting. They are left out of the hooks' uploads and of the content key.
UI_KEY_EXCLUDE = tuple(CONFIG["key_exclude"])


def content_key(oids):
    """The content key (CONFIG key_scheme): sha256 over the git object ids of the tests' inputs: each top-level entry of the first of
    `key_paths` except UI_KEY_EXCLUDE, then the other key paths ("-" when a path is absent). `oids` is [(path, oid)]."""
    text = CONFIG["key_scheme"] + "\n" + "".join(f"{p} {o}\n" for p, o in oids)
    return hashlib.sha256(text.encode()).hexdigest()


def ui_oids(run, tree):
    """The key's [(path, oid)] of `tree` (a commit or a tree id); `run(args)` runs git and returns a CompletedProcess."""
    oids = []
    listing = run(["ls-tree", f"{tree}:{UI_PATHS[0]}"])
    if listing.returncode == 0 and listing.stdout.strip():
        for line in listing.stdout.splitlines():
            meta, _, name = line.partition("\t")
            path = f"{UI_PATHS[0]}/{name}"
            if path not in UI_KEY_EXCLUDE:
                oids.append((path, meta.split()[2]))
    else:
        oids.append((UI_PATHS[0], "-"))
    for p in UI_PATHS[1:]:
        r = run(["rev-parse", "--verify", "-q", f"{tree}:{p}"])
        oids.append((p, r.stdout.strip() if r.returncode == 0 else "-"))
    return oids


def ui_key_commit(bare, commit):
    return content_key(ui_oids(lambda args: git(["-C", bare] + args), commit))


def ui_key_dir(path):
    """The key of an unpacked tree: its git object ids, computed with a throwaway repository (same ids as the commit it came from)."""
    gitdir = tempfile.mkdtemp(prefix="df-ios-key-")
    try:
        env = dict(os.environ, GIT_DIR=gitdir, GIT_WORK_TREE=path, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
        for args in (["init", "-q"], ["config", "core.autocrlf", "false"], ["config", "core.filemode", "true"], ["add", "-A", "-f", "--", "."]):
            subprocess.run(["git"] + args, env=env, capture_output=True, timeout=300, check=True)
        tree = subprocess.run(["git", "write-tree"], env=env, capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        return content_key(ui_oids(lambda args: subprocess.run(["git"] + args, env=env, capture_output=True, text=True, timeout=60), tree))
    finally:
        shutil.rmtree(gitdir, ignore_errors=True)


_env_cache = {}


def env_fingerprint():
    """What else decides whether a stored pass still holds: Xcode, and the hosts and runtimes the tests are split over."""
    if "v" not in _env_cache:
        try:
            xcode = subprocess.run(["xcodebuild", "-version"], capture_output=True, text=True, timeout=60).stdout.replace("\n", " ")
        except (OSError, subprocess.SubprocessError):
            xcode = "unknown"
        _env_cache["v"] = hashlib.sha256(f"{xcode}|{CONFIG['dispatch_hosts']}".encode()).hexdigest()[:16]
    return _env_cache["v"]


# The memo (coordinator), per test class: memo-v2/<content>-<coverage>.json holds, for one content key and coverage setting, the tests
# of that content ({"Class": ["testA", ...]}), the environment fingerprint, the last run's outcome, and per class the run whose
# result passed every test of that class the run was asked for ({"run", "skip": the class' tests that run skipped, "finished"}).
# A run's result bundles and log are stored once, in memo-v2/runs/<run>/, as long as a class record points at them. A request is
# answered per class: the classes with a stored pass that skipped nothing the request runs come from the store, only the others run
# (pool-dispatch.sh with those classes), and the stored bundles of the reused classes are added to that run's results. A class
# passes in a run when the run passed, or (a run that failed) when every test of that class it was asked for has a "✔ Class/test"
# line in its log (pool-test.sh's per-test lines, a retried test's ✘ followed by its ✔ included). A pass of a class is never
# replaced by a narrower one (more skips), and a failure never removes a pass.
_memo_lock = threading.RLock()
PASSED_LINE = re.compile(r"✔ (\w+)/(\w+) [0-9.]+ s\s*$")


def memo_dir():
    return os.path.join(HOME, "memo-v2")


def memo_path(content, coverage, dest="simulator"):
    """One record per content key, coverage setting and destination kind: a pass on the phone is never a Simulator pass, nor the reverse."""
    return os.path.join(memo_dir(), f"{content}-{coverage}{'-device' if dest == 'device' else ''}.json")


def memo_run_dir(run_id):
    return os.path.join(memo_dir(), "runs", run_id)


def memo_read(content, coverage, dest="simulator"):
    """The record of a content key, coverage setting and destination kind in the current environment, else None."""
    try:
        with open(memo_path(content, coverage, dest), encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("env") == env_fingerprint() else None


def tests_map(tests):
    """{'Class': {'testA'}} (available_tests) as stored: sorted lists."""
    return {c: sorted(names) for c, names in sorted(tests.items())}


def needed_tests(tests, classes, skip):
    """What a request runs, per class: {'Class': ['testA', ...]} for the requested classes (all when none are named) minus the skipped
    tests, as pool-durations.py plans it; a class left with nothing to run is not needed."""
    skip = set(skip)
    needed = {}
    for c in classes or sorted(tests):
        want = [t for t in sorted(tests.get(c, ())) if f"{c}/{t}" not in skip]
        if want:
            needed[c] = want
    return needed


def incomplete_bundles(folder):
    """The result bundles (*.xcresult) in a folder that Xcode did not finish writing (no Info.plist, as after a killed or stuck Simulator
    leg): xccov and xcresulttool cannot open them, so a pass whose coverage sits in one cannot be reused."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [n for n in names if n.endswith(".xcresult") and os.path.isdir(os.path.join(folder, n)) and not os.path.isfile(os.path.join(folder, n, "Info.plist"))]


def memo_plan(rec, needed):
    """(cached, missing): the class records that answer the needed classes, and the classes that must run. A stored pass of a class
    answers when it skipped none of the tests the request runs in that class."""
    cached, missing = {}, []
    stored = (rec or {}).get("classes", {})
    for c, want in needed.items():
        entry = stored.get(c)
        run_dir_ = memo_run_dir(entry.get("run", "-")) if entry else ""
        # a stored run with a bundle Xcode never finished is not reused (the class runs again): its coverage would be missing from the report
        if entry and not set(entry.get("skip", [])) & set(want) and os.path.isdir(run_dir_) and not incomplete_bundles(run_dir_):
            cached[c] = entry
        else:
            missing.append(c)
    return cached, missing


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def link_stored_results(sources, results):
    """The stored result files (bundles, per-Simulator logs) of the given runs into a run's results directory (hard links)."""
    os.makedirs(results, exist_ok=True)
    for source in sources:
        base = memo_run_dir(source)
        for name in sorted(os.listdir(base)):
            if name == "run.log" or os.path.exists(os.path.join(results, name)):
                continue
            path = os.path.join(base, name)
            if os.path.isdir(path):
                shutil.copytree(path, os.path.join(results, name), copy_function=_link_or_copy)
            else:
                _link_or_copy(path, os.path.join(results, name))


def sources_of(cached):
    """The stored runs behind a set of class records, newest first."""
    order = sorted(cached.values(), key=lambda e: -float(e.get("finished", 0)))
    return list(dict.fromkeys(e["run"] for e in order))


def passed_classes(log_text, ran, status):
    """The classes of `ran` ({'Class': [tests asked for]}) that passed in a run: all of them when it passed, else those whose every
    test has a ✔ line in the log."""
    if status == "passed":
        return set(ran)
    passed = set()
    for line in log_text.splitlines():
        m = PASSED_LINE.search(line)
        if m:
            passed.add(f"{m.group(1)}/{m.group(2)}")
    return {c for c, want in ran.items() if all(f"{c}/{t}" in passed for t in want)}


def memo_record(run_id, request, status):
    """Stores what a finished dispatch found, per class and destination kind: the Simulator classes in the Simulator record, the classes
    that ran on the phone in the device record (a class that fell back to the Simulators ran there: request["ran"]). Returns the classes kept."""
    ran_device = request.get("ran_device") or {}
    kept = []
    if request["ran"] or not ran_device:
        kept += _memo_store(run_id, request, status, "simulator", request["ran"], request.get("reused", {}))
    if ran_device:
        kept += _memo_store(run_id, request, status, "device", ran_device, request.get("reused_device", {}))
    return sorted(kept)


def _memo_store(run_id, request, status, dest, ran, reused):
    """One destination's record: its results are kept when at least one class passed; the classes it reused from the store then point at
    this run too (its results hold their bundles), so a later request is answered by as few stored runs as possible."""
    content, coverage, tests = request["content"], request["coverage"], request["tests"]
    try:
        with open(os.path.join(run_dir(run_id), "log"), encoding="utf-8", errors="replace") as f:
            log_text = f.read()
    except OSError:
        log_text = ""
    now = time.time()
    with _memo_lock:
        rec = memo_read(content, coverage, dest) or {"env": env_fingerprint(), "classes": {}}
        rec["tests"] = tests
        rec["destination"] = dest
        rec["labelled"] = sorted(request.get("labelled") or [])
        accepted = {}
        for c in passed_classes(log_text, ran, status):
            accepted[c] = {"run": run_id, "skip": sorted(set(tests.get(c, [])) - set(ran[c])), "finished": now, "destination": dest}
        if accepted:
            for c, entry in reused.items():
                accepted.setdefault(c, {"run": run_id, "skip": entry.get("skip", []), "finished": now, "destination": dest})
        stored = rec.setdefault("classes", {})
        kept = {}
        for c, entry in accepted.items():
            old = stored.get(c)
            # never narrower: a stored pass that skipped fewer tests of the class stays
            if old and not set(entry["skip"]) <= set(old.get("skip", [])):
                continue
            kept[c] = entry
        if kept and incomplete_bundles(os.path.join(run_dir(run_id), "results")):
            kept = {}  # an unfinished result bundle in this run: its passes are not stored, the next request runs those classes again
        if kept:
            target = memo_run_dir(run_id)
            if not os.path.isdir(target):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copytree(os.path.join(run_dir(run_id), "results"), target, copy_function=_link_or_copy)
                shutil.copy2(os.path.join(run_dir(run_id), "log"), os.path.join(target, "run.log"))
            stored.update(kept)
        rec["last"] = {"run": run_id, "status": status, "finished": now}
        os.makedirs(memo_dir(), exist_ok=True)
        tmp = memo_path(content, coverage, dest) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        os.replace(tmp, memo_path(content, coverage, dest))
        memo_prune()
    return list(kept)


def memo_prune():
    """Keeps the newest `memo_keep` records and only the stored runs they point at; removes the old one-slot memo (memo/)."""
    shutil.rmtree(os.path.join(HOME, "memo"), ignore_errors=True)
    d = memo_dir()
    try:
        records = sorted((e for e in os.listdir(d) if e.endswith(".json")), key=lambda e: os.path.getmtime(os.path.join(d, e)))
    except OSError:
        return
    # the newest `memo_keep` content keys: a key's Simulator and device records go together
    stems = list(dict.fromkeys(e[: -len("-device.json")] if e.endswith("-device.json") else e[: -len(".json")] for e in reversed(records)))
    keep_stems = set(stems[: CONFIG["memo_keep"]])
    stem_of = lambda e: e[: -len("-device.json")] if e.endswith("-device.json") else e[: -len(".json")]  # noqa: E731
    for old in [e for e in records if stem_of(e) not in keep_stems]:
        os.unlink(os.path.join(d, old))
    referenced = set()
    for name in [e for e in records if stem_of(e) in keep_stems]:
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                referenced.update(e.get("run") for e in json.load(f).get("classes", {}).values())
        except (OSError, ValueError):
            continue
    try:
        stored_runs = os.listdir(os.path.join(d, "runs"))
    except OSError:
        return
    for run in stored_runs:
        if run not in referenced:
            shutil.rmtree(os.path.join(d, "runs", run), ignore_errors=True)


def base_env():
    """The environment of the scripts a run starts: no secrets, only what the scripts need (README "Interface for the service"): the Xcode names,
    the Simulator prefix, the hooks directory, the durations seed, the UI lock and the upload paths. DF_IOS_PROJECT_ENV is empty on purpose: the
    installed scripts read no project file (a commit never chooses what they run), the service's configuration is the only source."""
    env = {"HOME": os.environ.get("HOME", os.path.expanduser("~")), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
            "DF_IOS_PROJECT": CONFIG["xcode_project"], "DF_IOS_SCHEME": CONFIG["xcode_scheme"], "DF_IOS_UI_TARGET": CONFIG["ui_target"],
            "DF_IOS_UNIT_TARGET": CONFIG["unit_target"], "DF_IOS_APP_ID": CONFIG["app_id"],
            "DF_IOS_PROBE_TEST": CONFIG["probe_test"], "DF_IOS_SIM_PREFIX": CONFIG["simulator_prefix"], "DF_HOOKS_DIR": CONFIG["hooks_dir"],
            "DF_IOS_PROJECT_ENV": "", "DF_IOS_UI_LOCK_DIR": CONFIG["ui_lock_dir"],
            "DF_IOS_UPLOAD_PATHS": " ".join(CONFIG["key_paths"]), "DF_IOS_UPLOAD_EXCLUDE": " ".join(CONFIG["key_exclude"])}
    if CONFIG["durations_seed"]:
        env["DF_IOS_DURATIONS_SEED"] = CONFIG["durations_seed"]
    return env


def script_path(work, name):
    """pool-dispatch.sh / pool-test.sh: CONFIG scripts_dir, inside the work tree when relative, an installed copy when absolute."""
    folder = CONFIG["scripts_dir"]
    return os.path.join(folder, name) if os.path.isabs(folder) else os.path.join(work, folder, name)


def serve_from_memo(content, coverage, cached, role):
    """A run answered from the store: its own run directory with the stored bundles and logs of the runs behind the classes (merged into one
    bundle for a coverage run when there are several), status passed and cached."""
    run_id = uuid.uuid4().hex[:12]
    rd = run_dir(run_id)
    os.makedirs(rd, exist_ok=True)
    with _memo_lock:
        sources = sources_of(cached)
        link_stored_results(sources, os.path.join(rd, "results"))
        with open(os.path.join(rd, "log"), "wb") as log:
            for source in sources:
                if len(sources) > 1:
                    log.write(f"---- stored run {source} ----\n".encode())
                with open(os.path.join(memo_run_dir(source), "run.log"), "rb") as f:
                    shutil.copyfileobj(f, log)
            log.write(f"\ndf-ios-pool: answered from the stored result of run {', '.join(sources)} (same content, environment and coverage; "
                      f"{len(cached)} classes): nothing ran\n".encode())
    if coverage == "YES" and len(sources) > 1:
        merge_result_bundles(run_id, os.path.join(rd, "results"), base_env())
    write_status(run_id, status="passed", exit=0, cached=True, content=content, source=sources[0], sources=sources, role=role, finished=time.time())
    return run_id


def answer_or_plan(request, content, tests, role, labelled=()):
    """The memo's part of a coordinator request (a commit or an upload): ("cached", run id) when the store answers all of it, else
    ("new", run id) for a run directory made for it, after adding to the request what the run must do (only the classes without a
    stored pass) and what it reuses. The reused runs' result files are linked into that run's results at once, so a prune while it
    waits cannot take them.
    `labelled`: the classes of the device lane (device-tests.txt). While the phone is available they are answered by, and run for, the
    device record; while it is away they are ordinary Simulator classes (a fallback is not a failure, and its pass is a Simulator pass)."""
    tests = tests_map(tests)
    needed = needed_tests(tests, request["classes"], request["skip"])
    use_paused = bool(request.get("use_paused_device")) and bool(labelled) and any_paused_phone_usable()
    on_device = [c for c in needed if c in set(labelled)] if labelled and device_available(use_paused) else []
    sim_needed = {c: w for c, w in needed.items() if c not in on_device}
    dev_needed = {c: needed[c] for c in on_device}
    run_id = uuid.uuid4().hex[:12]
    with _memo_lock:
        cached, missing = memo_plan(memo_read(content, request["coverage"]), sim_needed)
        cached_dev, missing_dev = memo_plan(memo_read(content, request["coverage"], "device"), dev_needed) if dev_needed else ({}, [])
        if use_paused and dev_needed:
            # asked for on the paused phone, for a soak or a manual session: a stored device pass answers nothing, it runs
            cached_dev, missing_dev = {}, list(dev_needed)
            request["paused_run"] = True
        if needed and not missing and not missing_dev:
            return "cached", serve_from_memo(content, request["coverage"], dict(cached, **cached_dev), role)
        os.makedirs(run_dir(run_id), exist_ok=True)
        request.update(content=content, tests=tests, ran={c: needed[c] for c in missing}, reused=cached, labelled=sorted(c for c in labelled if c in tests))
        if labelled and device_configured():
            # labelled classes that run on the Simulators now (the phone is away) are fallbacks, said so in the report
            reason = device_reason()
            request["fell_back"] = {c: reason for c in missing if c in labelled}
            # the device lane is on: the Simulator classes are named explicitly (an empty list would mean every class, the device's too)
            request.update(explicit=True, ran_device={c: needed[c] for c in missing_dev}, reused_device=cached_dev)
            request["classes"] = missing
        elif cached:
            request["classes"] = missing
        for entries in (cached, cached_dev):
            if entries:
                link_stored_results(sources_of(entries), os.path.join(run_dir(run_id), "results"))
    return "new", run_id


def lookup_state(content, coverage, skip):
    """What the service knows about a content key: passed (every class stored), running or queued (in flight), failed (last run), none.
    A device-lane class counts as stored when its device pass is (phone available) or its Simulator pass is (phone away, or a
    fallback run while it was away: it passed, and the hooks ask whether the content's UI tests passed, not where)."""
    rec = memo_read(content, coverage)
    rec_dev = memo_read(content, coverage, "device")
    base = rec or rec_dev
    if base and base.get("tests"):
        needed = needed_tests(base["tests"], [], skip)
        needed.pop(UNIT_CLASS, None)  # the hooks ask about the UI tests; a CI run's unit tests are not theirs
        labelled = set(base.get("labelled") or []) if device_available() else set()
        sim_needed = {c: w for c, w in needed.items() if c not in labelled}
        cached, missing = memo_plan(rec, sim_needed)
        cached_dev, missing_dev = memo_plan(rec_dev, {c: w for c, w in needed.items() if c in labelled})
        if missing_dev:
            fallback, missing_dev = memo_plan(rec, {c: needed[c] for c in missing_dev})
            cached_dev.update(fallback)
        if needed and not missing and not missing_dev:
            return {"state": "passed", "id": sources_of(dict(cached, **cached_dev))[0], "cached": True}
    with _cv:
        current = _state["req"]
        if current and current.get("content") == content and current.get("coverage") == coverage and _state["run"]:
            return {"state": "running", "id": _state["run"]}
        for run_id in _queue:
            req = _state["jobs"].get(run_id) or {}
            if req.get("content") == content and req.get("coverage") == coverage:
                return {"state": "queued", "id": run_id}
    for last_rec in (rec, rec_dev):
        last = (last_rec or {}).get("last") or {}
        if last.get("status") not in (None, "passed"):
            return {"state": "failed", "id": last.get("run"), "status": last.get("status")}
    return {"state": "none"}


def unpack_upload(archive, dest):
    """Safe extraction of a tar.gz of the UI_PATHS (the `key_paths`): regular files and directories only,
    nothing outside those paths, bounded size. Raises Refused(400)."""
    total = 0
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            name = os.path.normpath(m.name)
            if name.startswith(("/", "..")) or ".." in name.split(os.sep):
                raise Refused(400, "invalid-upload", "a path leaves the upload")
            if not (m.isreg() or m.isdir()):
                raise Refused(400, "invalid-upload", "only files and directories are allowed")
            if not any(name == p or name.startswith(p + os.sep) or p.startswith(name + os.sep) for p in UI_PATHS):
                raise Refused(400, "invalid-upload", f"{name} is not one of {', '.join(UI_PATHS)}")
            total += m.size
            if total > MAX_UNPACKED:
                raise Refused(400, "invalid-upload", "the upload is too large when unpacked")
        for m in members:
            m.mode = (m.mode & 0o777) | 0o600 if m.isreg() else 0o755
            m.uid = m.gid = 0
            m.uname = m.gname = ""
        tar.extractall(dest, members=members)


# --- a run ----------------------------------------------------------------------------------------------------------------
def run_dir(run_id):
    return os.path.join(HOME, "runs", run_id)


def tail_dir(run_id):
    """A tail-mode run's batches: the coordinator writes batch-<sim>-<n>.txt (POST /v1/runs/<id>/tail), pool-test.sh writes idle-<sim>
    (the number of batches that Simulator finished, once its planned share is done) and stops a Simulator at "done"."""
    return os.path.join(run_dir(run_id), "tail")


def save_request(run_id, request):
    """What the tail endpoint checks a batch against: tail mode, the pool size, the run's tests."""
    with open(os.path.join(run_dir(run_id), "request.json"), "w", encoding="utf-8") as f:
        json.dump({"tail": request.get("tail", False), "size": request.get("size", 0), "tests": request.get("tests", {})}, f)


def tail_state(run_id):
    """{"idle": {"<sim>": batches finished}} of a tail-mode run, or None."""
    d = tail_dir(run_id)
    if not os.path.isdir(d):
        return None
    idle, health = {}, {}
    for name in os.listdir(d):
        m = re.fullmatch(r"(idle|health)-([0-9]+)", name)
        if m:
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    text = f.read().strip()
                if m.group(1) == "idle":
                    idle[m.group(2)] = int(text or 0)
                else:
                    health[m.group(2)] = text[:120]
            except (OSError, ValueError):
                continue
    return {"idle": idle, "health": health, "done": os.path.exists(os.path.join(d, "done"))}


def add_tail(run_id, owner, body):
    """POST /v1/runs/<id>/tail: {"sim", "batch", "tests"} hands one Simulator its next batch, {"offline": sim} takes it out of the pool
    (the coordinator's watchdog: pool-test.sh stops its unit and health-checks it until it can come back), {"done": true} ends the queue.
    Only the key that started the run, only while it runs, only its own tests, each batch number once and in order."""
    try:
        with open(os.path.join(run_dir(run_id), "status.json"), encoding="utf-8") as f:
            status = json.load(f)
        with open(os.path.join(run_dir(run_id), "request.json"), encoding="utf-8") as f:
            request = json.load(f)
    except (OSError, ValueError):
        raise Refused(404, "not-found")
    if status.get("role") != owner:
        raise Refused(403, "forbidden", "only the key that started a run may add to its tail")
    if not request.get("tail") or not os.path.isdir(tail_dir(run_id)):
        raise Refused(409, "not-tail", "the run is not in tail mode or has not started")
    if status.get("status") != "running":
        raise Refused(409, "finished", "the run is not running")
    if not isinstance(body, dict):
        raise Refused(400, "invalid")
    d = tail_dir(run_id)
    if body.get("done") is True:
        open(os.path.join(d, "done"), "w").close()
        return {"done": True}
    if "offline" in body:
        sim = body["offline"]
        if not isinstance(sim, int) or isinstance(sim, bool) or not 0 <= sim < request["size"]:
            raise Refused(400, "invalid-plan", "a simulator index is outside the pool")
        n = sum(1 for name in os.listdir(d) if re.fullmatch(rf"offline-{sim}-[0-9]+", name)) + 1
        open(os.path.join(d, f"offline-{sim}-{n}"), "w").close()
        return {"offline": sim, "n": n}
    sim, batch, tests = body.get("sim"), body.get("batch"), body.get("tests")
    if not isinstance(sim, int) or isinstance(sim, bool) or not 0 <= sim < request["size"]:
        raise Refused(400, "invalid-plan", "a simulator index is outside the pool")
    existing = sum(1 for n in os.listdir(d) if re.fullmatch(rf"batch-{sim}-[0-9]+\.txt", n))
    if batch != existing + 1:
        raise Refused(409, "out-of-order", f"the next batch of simulator {sim} is {existing + 1}")
    if not isinstance(tests, list) or not tests or len(tests) > 200:
        raise Refused(400, "invalid-plan", "tests must be a list of 1 to 200 names")
    for name in tests:
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise Refused(400, "invalid-plan", "a test name has characters that are not allowed")
        cls, _, test = name.partition("/")
        if cls not in request["tests"] or (test and test not in request["tests"][cls]):
            raise Refused(400, "unknown-test", f"{name} is not a UI test of this run")
    path = os.path.join(d, f"batch-{sim}-{batch}.txt")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write("\n".join(tests) + "\n")
    os.replace(path + ".tmp", path)
    return {"sim": sim, "batch": batch}


def write_status(run_id, **fields):
    path = os.path.join(run_dir(run_id), "status.json")
    current = {}
    try:
        with open(path, encoding="utf-8") as f:
            current = json.load(f)
    except (OSError, ValueError):
        pass
    current.update(fields)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(current, f)
    os.replace(tmp, path)
    if "status" in fields:
        st = fields["status"]
        if st in ("error", "failed", "timeout"):
            record_error(f"Run {run_id} {st} (exit {fields.get('exit', current.get('exit', '?'))})",
                         level="error" if st == "error" else "fail",
                         run_id=run_id,
                         details=fields.get("error") or current.get("error"))
        elif st == "cancelled":
            record_error(f"Run {run_id} cancelled", level="warn", run_id=run_id)


def prune_runs():
    runs = os.path.join(HOME, "runs")
    try:
        entries = sorted((e for e in os.listdir(runs) if RUN_ID.fullmatch(e)), key=lambda e: os.path.getmtime(os.path.join(runs, e)))
    except OSError:
        return
    for old in entries[: max(0, len(entries) - CONFIG["keep"])]:
        shutil.rmtree(os.path.join(runs, old), ignore_errors=True)


def trees_dir():
    return os.path.join(HOME, "trees")


def prune_trees():
    """Uploaded trees that no run took (or that outlived their run): gone after two hours."""
    try:
        for entry in os.listdir(trees_dir()):
            path = os.path.join(trees_dir(), entry)
            if time.time() - os.path.getmtime(path) > 7200:
                shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def clear_stale_index_lock(work):
    """Removes the index.lock a killed git (its time limit, a service restart) left in the work tree: with it every later checkout fails and
    the Mac tests no commit. Only the run that has the work tree uses git there, and each command is killed after GIT_TIMEOUT, so an older lock has no owner."""
    found = git(["rev-parse", "--git-path", "index.lock"], cwd=work)
    lock = os.path.join(work, found.stdout.strip())
    try:
        if found.returncode != 0 or time.time() - os.path.getmtime(lock) <= GIT_TIMEOUT:
            return
        os.remove(lock)
    except FileNotFoundError:
        return
    print(f"checkout: removed a stale {lock}", flush=True)


def checkout(commit):
    """The one fixed work tree at the commit (so DerivedData and the learned durations in ios/build stay)."""
    bare = os.path.join(HOME, "repo.git")
    work = os.path.join(HOME, "src")
    if not os.path.isdir(work):
        git(["-C", bare, "worktree", "prune"])
        added = git(["-C", bare, "worktree", "add", "--detach", "-f", work, commit])
        if added.returncode != 0:
            raise RuntimeError(added.stderr.strip()[-300:])
    else:
        clear_stale_index_lock(work)
        checked = git(["checkout", "--force", "--detach", commit], cwd=work)
        if checked.returncode != 0:
            raise RuntimeError(checked.stderr.strip()[-300:])
        git(["clean", "-fdq", f"--exclude={WORK_SUBDIR}/build"], cwd=work)
    return work


def sync_upload(upload_dir):
    """The uploaded tree in the main work tree (src), so its DerivedData, compile cache and Simulators are the ones every run uses:
    each UI path is synced by content (rsync --checksum: an unchanged file is not touched, so Xcode rebuilds only what changed) and
    ios/build stays. The next run of a commit does `git checkout --force` and `git clean`, which put the tracked files back and remove
    what the upload added. Before any commit has run there is no src: the upload gets a tree of its own."""
    work = os.path.join(HOME, "src")
    if not os.path.isdir(work):
        work = os.path.join(HOME, "upload-src")
        os.makedirs(work, exist_ok=True)
        done = subprocess.run(["rsync", "-a", "--delete", "--checksum", "--exclude", f"/{WORK_SUBDIR}/build/", upload_dir.rstrip("/") + "/", work + "/"], capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            raise RuntimeError("rsync: " + done.stderr.strip()[-200:])
        return work
    for path in UI_PATHS:
        source = os.path.join(upload_dir, path)
        target = os.path.join(work, path)
        if os.path.isdir(source):
            os.makedirs(target, exist_ok=True)
            cmd = ["rsync", "-a", "--delete", "--checksum", "--exclude", "/build/", source.rstrip("/") + "/", target + "/"]
        elif os.path.isfile(source):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            cmd = ["rsync", "-a", "--checksum", source, target]
        else:
            continue
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            raise RuntimeError("rsync: " + done.stderr.strip()[-200:])
    return work


# --- the device lane ----------------------------------------------------------------------------------------------------------
# Labelled classes (`device_labels_file`) run on a real iPhone through the device worker (this file with DF_IOS_DEVICE=1,
# a LaunchAgent in the GUI session that owns the device signing, loopback only); everything else is as before. The coordinator asks the
# worker about the phone (GET /v1/health), sends it the tree (POST /v1/trees) and a run of whole classes, follows the run into its own log
# and takes the result bundle. When the phone cannot run it (away at the start, or the script says so with exit 77) the classes run on the
# Simulators instead: a fallback, reported per class, never a failure.
def parse_device_labels(text):
    """The class names of a device-tests.txt: one per line, '#' starts a comment, blank lines and anything that is not a class name ignored."""
    names = []
    for line in (text or "").splitlines():
        name = line.split("#", 1)[0].strip()
        if re.fullmatch(r"[A-Za-z0-9_]+", name) and name not in names:
            names.append(name)
    return names


def labelled_classes(text, tests):
    """The labelled classes that exist in these tests, when the coordinator has a device lane at all (else none: nothing changes)."""
    if not device_configured():
        return []
    return [c for c in parse_device_labels(text) if c in tests]


def device_configured():
    return bool(CONFIG["device_url"] or CONFIG["device_urls"])


def parse_device_state(listing, lock, udid):
    """The phone's state from `devicectl list devices` and `devicectl device info lockState` JSON (dicts; lock None when not asked or
    unanswered): {"available", "state": "available"|"away", "reason", "name", "model", "os", "udid"}."""
    info = {"available": False, "state": "away", "reason": "", "name": "", "model": "", "os": "", "udid": udid}
    found = None
    for d in ((listing or {}).get("result") or {}).get("devices") or []:
        hw = d.get("hardwareProperties") or {}
        if udid and udid in (hw.get("udid"), d.get("identifier")):
            found = d
            break
    if not found:
        info["reason"] = "the phone is not attached"
        return info
    hw, dp, cp = found.get("hardwareProperties") or {}, found.get("deviceProperties") or {}, found.get("connectionProperties") or {}
    info.update(name=dp.get("name") or "", model=hw.get("marketingName") or hw.get("productType") or "", os=dp.get("osVersionNumber") or "")
    if cp.get("tunnelState") == "unavailable" or cp.get("pairingState") not in (None, "paired"):
        info["reason"] = "the phone is not reachable" if cp.get("tunnelState") == "unavailable" else "the phone is not paired"
        return info
    if lock is None:
        info["reason"] = "the phone does not answer"
        return info
    if ((lock or {}).get("result") or {}).get("passcodeRequired"):
        info["reason"] = "the phone is locked"
        return info
    info.update(available=True, state="available", reason="")
    return info


def _devicectl_json(args, timeout):
    """Runs devicectl with --json-output to a temporary file; the parsed JSON, or None when it failed or timed out."""
    fd, path = tempfile.mkstemp(prefix="df-ios-devicectl-", suffix=".json")
    os.close(fd)
    try:
        subprocess.run(CONFIG["devicectl"] + args + ["--json-output", path, "--timeout", str(timeout)], capture_output=True, text=True, timeout=timeout + 10)
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# --- the phone's power: cool-down, not charging ---------------------------------------------------------------------------------
# The phone's battery is read read-only over lockdown (`ideviceinfo -q com.apple.mobile.battery`, `idevicediagnostics ioregentry
# AppleSmartBattery` for the temperature); it works while the phone is locked. A phone below phone_battery_low % or hot takes no tests
# until it is back at phone_battery_resume % and cool, and neither does one that is plugged in and does not charge (a charger that
# stopped drained the Android pool's Nexus 6P flat). The state is kept in HOME/phone-state.json so it outlives a run and a restart.
# iOS has no way to re-attach a phone's USB or restart its charging without touching it, and the pool never reboots the phone: a fault
# that lasts phone_failed_after s becomes "failed", which the Grafana alert "iOS pool phone not charging" reports to a person.
def parse_battery(info, ioreg=""):
    """The phone's power from `ideviceinfo -q com.apple.mobile.battery` text ("Key: value" lines) and, optionally, the `idevicediagnostics
    ioregentry AppleSmartBattery` plist: {"battery", "level", "charging", "full", "plugged", "temp" (°C or None)}, or None when the
    battery answer has no level."""
    values = dict(re.findall(r"^(\w+): (\S+)\s*$", info or "", re.M))
    try:
        level = int(values["BatteryCurrentCapacity"])
    except (KeyError, ValueError):
        return None
    temp = None
    m = re.search(r"<key>Temperature</key>\s*<integer>(-?\d+)</integer>", ioreg or "")
    if m and 0 < int(m.group(1)) / 100 < 100:  # centi-degrees
        temp = int(m.group(1)) / 100
    return {"battery": values.get("HasBattery", "true") == "true", "level": level, "charging": values.get("BatteryIsCharging") == "true",
            "full": values.get("FullyCharged") == "true", "plugged": values.get("ExternalConnected") == "true", "temp": temp}


def charge_fault(power):
    """"" or why a phone that should charge does not: below phone_charge_below %, neither charging nor full, and not holding a charge
    limit on purpose (not charging at phone_hold_min % or more is taken for iOS's 80 % optimized charging)."""
    if not power or not power.get("battery") or power.get("level") is None or power.get("charging") or power.get("full"):
        return ""
    if power["level"] >= CONFIG["phone_charge_below"] or power["level"] >= CONFIG["phone_hold_min"]:
        return ""
    return "plugged in but not charging" if power.get("plugged") else "not plugged in"


def cool_down(power, cooling):
    """(cooling, why): cooling = the phone rests now. It starts below phone_battery_low %, when the battery is at phone_hot_c °C or more
    or when it does not charge (charge_fault), and ends only at phone_battery_resume % with the battery at most phone_cool_c °C and
    charging where it should. A phone without a battery or a level never rests."""
    if not power or not power.get("battery") or power.get("level") is None:
        return False, ""
    level, temp, fault = power["level"], power.get("temp"), charge_fault(power)
    hot = temp is not None and temp >= CONFIG["phone_hot_c"]
    cool = temp is None or temp <= CONFIG["phone_cool_c"]
    if cooling:
        if level >= CONFIG["phone_battery_resume"] and cool and not fault:
            return False, ""
    elif not hot and not fault and level >= CONFIG["phone_battery_low"]:
        return False, ""
    now = f"battery {level} %" + (f", {temp:.1f} °C" if temp is not None else "") + (f", {fault}" if fault else "")
    return True, f"{now}; tests again at {CONFIG['phone_battery_resume']:.0f} % and {CONFIG['phone_cool_c']:.0f} °C"


def watch_charge(power, kept, now):
    """The charge watch: a fault starts kept["fault_since"] and makes kept["charge"] "discharging"; after phone_failed_after s it is
    "failed" (nothing re-attaches an iPhone's USB safely, so a person is asked); charging again resets it to "ok". Updates kept and
    returns the fault ("" while the phone charges)."""
    fault = charge_fault(power)
    if not fault:
        kept.pop("fault_since", None)
        kept["charge"] = "ok"
        return ""
    kept.setdefault("fault_since", now)
    if kept.get("charge") != "failed":
        kept["charge"] = "failed" if now - kept["fault_since"] >= CONFIG["phone_failed_after"] else "discharging"
    return fault


def _power_file():
    return os.path.join(HOME, "phone-state.json")


# --- the timed pause (README "Pausing the phone"): its own file, written by the CLI as the device account and by the worker's API ------
def _pause_file():
    return os.path.join(HOME, "phone-pause.json")


def load_pause(now=None):
    """The active pause {"until", "reason", "by", "since"} (epoch seconds), or None: no file, a damaged one or an expired one."""
    now = time.time() if now is None else now
    try:
        with open(_pause_file(), encoding="utf-8") as f:
            kept = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(kept, dict) or isinstance(kept.get("until"), bool) or not isinstance(kept.get("until"), (int, float)) or kept["until"] <= now:
        return None
    return {"until": kept["until"], "reason": str(kept.get("reason") or "")[:120], "by": str(kept.get("by") or "")[:64], "since": kept.get("since")}


def parse_pause_request(body):
    """(minutes, reason) of a pause request: minutes default 60 and at most 1440 (a longer pause is refused, never cut short), reason text."""
    if not isinstance(body, dict):
        raise Refused(400, "invalid", "body must be an object")
    minutes = body.get("minutes", PAUSE_DEFAULT_MINUTES)
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes != minutes or minutes <= 0:
        raise Refused(400, "invalid-minutes", "minutes must be a positive number")
    if minutes > PAUSE_MAX_MINUTES:
        raise Refused(400, "pause-too-long", f"a pause lasts at most {PAUSE_MAX_MINUTES} minutes (24 hours); pause again later")
    reason = body.get("reason", "manual use")
    if not isinstance(reason, str):
        raise Refused(400, "invalid-reason", "reason must be text")
    reason = re.sub(r"[\x00-\x1f\x7f]+", " ", reason).strip()[:120] or "manual use"
    return minutes, reason


def pause_text(pause):
    """'paused until 14:30: soak test' (the day too when it is not today)."""
    until = time.localtime(pause["until"])
    same_day = time.strftime("%Y-%m-%d", until) == time.strftime("%Y-%m-%d")
    return f"paused until {time.strftime('%H:%M' if same_day else '%a %H:%M', until)}: {pause['reason']}"


def set_pause(minutes, reason, by, now=None):
    """Writes the pause (atomically, owner-only, like the phone's state) and drops the cached probe; returns it."""
    now = time.time() if now is None else now
    by = re.sub(r"[^A-Za-z0-9_.@:-]", "_", str(by or ""))[:64]
    pause = {"until": now + minutes * 60, "reason": reason, "by": by, "since": now}
    os.makedirs(HOME, exist_ok=True)
    tmp = _pause_file() + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(pause, f)
    os.replace(tmp, _pause_file())
    _probe_cache.update(at=0.0, value=None)
    return pause


def clear_pause():
    """Resumes now; True when a pause was in the way (active or not)."""
    _probe_cache.update(at=0.0, value=None)
    try:
        os.unlink(_pause_file())
        return True
    except OSError:
        return False


# --- node pauses (README "Pausing a node"): the coordinator's own file, one entry per dispatch host ---------------------------------
_node_pause_lock = threading.Lock()


def _node_pause_file():
    return os.path.join(HOME, "node-pauses.json")


def dispatch_targets():
    """The coordinator's dispatch hosts that can be paused: {"local" | worker URL | ssh target: label}."""
    return {h["target"]: h["label"] for h in parse_ios_dispatch_spec(CONFIG["dispatch_hosts"])}


def load_node_pauses(now=None):
    """The active pauses {node: {"until", "reason", "by", "since"}}: expired, malformed or damaged entries (or file) are dropped."""
    now = time.time() if now is None else now
    try:
        with open(_node_pause_file(), encoding="utf-8") as f:
            kept = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for node, p in (kept.items() if isinstance(kept, dict) else []):
        if isinstance(p, dict) and not isinstance(p.get("until"), bool) and isinstance(p.get("until"), (int, float)) and p["until"] > now:
            out[str(node)] = {"until": p["until"], "reason": str(p.get("reason") or "")[:120], "by": str(p.get("by") or "")[:64], "since": p.get("since")}
    return out


def _write_node_pauses(pauses):
    os.makedirs(HOME, exist_ok=True)
    tmp = _node_pause_file() + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(pauses, f)
    os.replace(tmp, _node_pause_file())


def set_node_pause(node, minutes, reason, by, now=None):
    """Pauses one dispatch host (atomically, owner-only): it gets no new tests from the next dispatch on. Returns the pause."""
    now = time.time() if now is None else now
    by = re.sub(r"[^A-Za-z0-9_.@:-]", "_", str(by or ""))[:64]
    pause = {"until": now + minutes * 60, "reason": reason, "by": by, "since": now}
    with _node_pause_lock:
        pauses = load_node_pauses(now)
        pauses[node] = pause
        _write_node_pauses(pauses)
    _ios_workers_cache["at"] = 0.0
    print(f"df-ios-pool: node {node} paused by {by or '?'} until {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(pause['until']))}: {reason}", flush=True)
    return pause


def clear_node_pause(node, by=""):
    """Resumes one host now; True when a pause was in the way."""
    with _node_pause_lock:
        pauses = load_node_pauses()
        was = pauses.pop(node, None) is not None
        if was:
            _write_node_pauses(pauses)
    _ios_workers_cache["at"] = 0.0
    print(f"df-ios-pool: node {node} resumed by {by or '?'}" + ("" if was else " (was not paused)"), flush=True)
    return was


def load_phone_state():
    try:
        with open(_power_file(), encoding="utf-8") as f:
            kept = json.load(f)
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def save_phone_state(kept):
    try:
        os.makedirs(HOME, exist_ok=True)
        tmp = _power_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(kept, f)
        os.replace(tmp, _power_file())
    except OSError:
        pass


def read_power():
    """The phone's power now (parse_battery), or None when it cannot be read (not attached, not paired, the tools missing)."""
    udid = CONFIG["device_udid"]
    if not udid:
        return None
    try:
        info = subprocess.run(CONFIG["ideviceinfo"] + ["-u", udid, "-q", "com.apple.mobile.battery"], capture_output=True, text=True, timeout=15)
        if info.returncode != 0:
            return None
        try:
            ioreg = subprocess.run(CONFIG["idevicediagnostics"] + ["-u", udid, "ioregentry", "AppleSmartBattery"], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            ioreg = ""  # no temperature then
        return parse_battery(info.stdout, ioreg)
    except (OSError, subprocess.SubprocessError):
        return None


_power_cache = {"at": 0.0, "value": None, "read": False}
_power_lock = threading.Lock()


def phone_check(watch, ttl=25.0, now=None):
    """Reads the phone's power (at most every ttl s) and, with watch, runs the charge watch and the cool-down and keeps them in the state
    file; without watch (a run is going) it only reads, so a drain during a run does not flip the state mid-run. Returns {"power", "cooling",
    "why", "charge", "charging"} (power None when unreadable: the kept state stands)."""
    now = time.time() if now is None else now
    with _power_lock:
        if not _power_cache["read"] or now - _power_cache["at"] >= ttl:
            _power_cache.update(at=now, value=read_power(), read=True)
        power = _power_cache["value"]
        kept = load_phone_state()
        before = dict(kept)
        if power is not None and watch:
            fault = watch_charge(power, kept, now)
            resting, why = cool_down(power, bool(kept.get("cooling")))
            if resting != bool(kept.get("cooling")):
                kept.update(cooling=resting, since=now, why=why)
                print(f"phone: {'rests: ' + why if resting else 'charged and cool again'}", flush=True)
            elif resting:
                kept["why"] = why
            if fault and before.get("charge", "ok") == "ok":
                print(f"phone: {fault} (battery {power['level']} %)", flush=True)
            if kept.get("charge") == "failed" and before.get("charge") != "failed":
                print("phone: still not charging after the grace time: needs a person (unplug and plug it in again)", flush=True)
            if power.get("battery"):
                kept["charging"] = bool(power.get("charging") or power.get("full"))
            if kept != before:
                save_phone_state(kept)
        return {"power": power, "cooling": bool(kept.get("cooling")), "why": kept.get("why", "") if kept.get("cooling") else "",
                "charge": kept.get("charge", "ok"), "charging": bool(kept.get("charging", (power or {}).get("charging")))}


def phone_metrics(info, label="", now=None):
    """The phone's textfile metrics for node_exporter (CONFIG metrics_file): `info` is probe_device's. <metric_prefix>_device_charge_failed is
    what the alert "iOS pool phone not charging" reads."""
    def clean(v):
        return re.sub(r'[\\"\n]', "_", str(v or ""))[:64]
    P = CONFIG["metric_prefix"]
    power = info.get("power") or {}
    labels = f'host="{clean(label or HOST_LABEL)}",udid="{clean(info.get("udid"))}",model="{clean(info.get("model"))}"'
    lines = [f"# HELP {P}_device_up 1 when the phone is attached and its power can be read",
             f"# TYPE {P}_device_up gauge", f"{P}_device_up{{{labels}}} {1 if info.get('power') else 0}"]
    if isinstance(power.get("level"), (int, float)):
        lines += [f"# HELP {P}_device_battery_percent battery level", f"# TYPE {P}_device_battery_percent gauge",
                  f"{P}_device_battery_percent{{{labels}}} {power['level']}"]
    if isinstance(power.get("temp"), (int, float)):
        lines += [f"# HELP {P}_device_temperature_celsius battery temperature", f"# TYPE {P}_device_temperature_celsius gauge",
                  f"{P}_device_temperature_celsius{{{labels}}} {power['temp']}"]
    charge = info.get("charge")
    lines += [f"# HELP {P}_device_cooling 1 while the phone rests (takes no tests)", f"# TYPE {P}_device_cooling gauge",
              f"{P}_device_cooling{{{labels}}} {1 if info.get('cooling') else 0}",
              f"# HELP {P}_device_paused 1 while the phone is paused for CI (a timed pause: it takes no CI tests)", f"# TYPE {P}_device_paused gauge",
              f"{P}_device_paused{{{labels}}} {1 if info.get('paused') else 0}",
              f"# HELP {P}_device_not_charging 1 while the phone should charge and does not", f"# TYPE {P}_device_not_charging gauge",
              f"{P}_device_not_charging{{{labels}}} {1 if charge in ('discharging', 'failed') else 0}",
              f"# HELP {P}_device_charge_failed 1 when the phone still does not charge after the grace time",
              f"# TYPE {P}_device_charge_failed gauge", f"{P}_device_charge_failed{{{labels}}} {1 if charge == 'failed' else 0}",
              f"# HELP {P}_device_updated_seconds when the pool last read the phone", f"# TYPE {P}_device_updated_seconds gauge",
              f"{P}_device_updated_seconds {int(time.time() if now is None else now)}"]
    return "\n".join(lines) + "\n"


def write_metrics(path, text):
    """Atomically (a temporary file beside it, so the directory must be writable); a pre-created file the service owns in a directory it
    cannot write to is rewritten in place."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except OSError:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def phone_loop(once=False):
    """Every phone_every s: the phone's power, with the charge watch and the cool-down only while no run is going (during a run the
    state stands), and the textfile metrics when `metrics_file` is set. Never dies: the next round tries again."""
    while True:
        try:
            with _cv:
                idle = _state["run"] is None
            info = probe_device(ttl=0, watch=idle)
            if CONFIG["metrics_file"]:
                write_metrics(CONFIG["metrics_file"], phone_metrics(info))
        except Exception as error:
            print(f"phone: {str(error)[:200]}", flush=True)
        if once:
            return
        time.sleep(CONFIG["phone_every"])


_probe_cache = {"at": 0.0, "value": None}


def probe_device(ttl=5.0, watch=True):
    """The phone's state as the device worker sees it (never raises; cached a few seconds: the dashboard and the coordinator both ask). A
    phone that rests (phone_check) is "away" with that reason, so its classes run on the Simulators. Also "power", "charge" and "cooling"."""
    udid = CONFIG["device_udid"]
    if _probe_cache["value"] is not None and time.time() - _probe_cache["at"] < ttl:
        return _probe_cache["value"]
    timeout = CONFIG["device_probe_timeout"]
    listing = _devicectl_json(["list", "devices"], timeout)
    if listing is None:
        info = {"available": False, "state": "away", "reason": "devicectl did not answer", "name": "", "model": "", "os": "", "udid": udid}
    else:
        pre = parse_device_state(listing, {}, udid)  # attached and reachable? ({} = lock not asked yet)
        lock = None
        if pre["available"] or pre["reason"] in ("the phone does not answer", "the phone is locked"):
            # `device info lockState` talks to the phone: no answer in time means not answering; a lock check can be turned off
            lock = _devicectl_json(["device", "info", "lockState", "--device", udid], timeout) if CONFIG["device_lock_check"] else {}
        info = parse_device_state(listing, lock, udid)
    check = phone_check(watch, ttl=0 if ttl == 0 else CONFIG["phone_every"] - 5)
    info.update(power=check["power"], charge=check["charge"], cooling=check["cooling"], charging=check["charging"])
    if info["available"] and check["cooling"]:
        info.update(available=False, state="away", reason="the phone rests: " + (check["why"] or "charging"))
    # a timed pause (the cool-down and the charge watch above went on underneath): away for CI; `paused_usable` says an explicit request
    # for the paused phone could still run on it (it is attached, unlocked, cool and charged)
    pause = load_pause()
    info.update(paused=pause, paused_usable=bool(pause) and info["available"])
    if pause:
        info.update(available=False, state="away", reason=pause_text(pause))
    _probe_cache.update(at=time.time(), value=info)
    return info


def phones():
    """The configured device workers, first `device_url` (name "device", its key and certificate under their own names) then `device_urls`:
    [{"name", "url", "key_file", "cacert"}]. Read from CONFIG on every call, like the rest of the settings."""
    found = []
    if CONFIG["device_url"]:
        found.append({"name": "device", "url": CONFIG["device_url"], "key_file": CONFIG["device_key_file"], "cacert": CONFIG["device_cacert"]})
    for item in CONFIG["device_urls"]:
        name, sep, url = item.partition("=")
        if not sep or "://" in name:
            name, url = "", item
        if not name:
            name = urllib.parse.urlparse(url).netloc
        name = re.sub(r"[^A-Za-z0-9_]+", "-", name).strip("-") or "phone"
        if any(f["name"] == name for f in found):
            continue
        found.append({"name": name, "url": url, "key_file": os.path.join(HOME, f"device-key-{name}"), "cacert": os.path.join(HOME, f"device-cert-{name}.pem")})
    return found


def find_phone(name):
    """The phone called `name`; with no name the only phone (None when there are several, or none)."""
    every = phones()
    if not name:
        return every[0] if len(every) == 1 else None
    return next((p for p in every if p["name"] == name), None)


def _device_ssl(phone):
    if not phone["url"].startswith("https://"):
        return None
    if os.path.exists(phone["cacert"]):
        ctx = ssl.create_default_context(cafile=phone["cacert"])
        ctx.check_hostname = False  # pinned by the certificate itself; loopback
        return ctx
    return ssl._create_unverified_context()


def device_call(phone, method, path, body=None, data=None, content_type="application/json", timeout=20, raw=False):
    """A request to the device worker of `phone`: (status, parsed JSON | bytes), or raises OSError/URLError when it does not answer."""
    payload = data if data is not None else (None if body is None else json.dumps(body).encode())
    req = urllib.request.Request(phone["url"] + path, data=payload, method=method)
    try:
        with open(phone["key_file"], encoding="utf-8") as f:
            req.add_header("Authorization", "Bearer " + f.read().strip())
    except OSError:
        pass
    if payload is not None:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_device_ssl(phone)) as r:
            blob = r.read()
            return r.status, (blob if raw else json.loads(blob or b"{}"))
    except urllib.error.HTTPError as e:
        blob = e.read()
        try:
            return e.code, json.loads(blob or b"{}")
        except ValueError:
            return e.code, {}


_device_cache = {}  # phone name -> {"at", "value"}


def reset_device_cache():
    """Forget every cached answer of the device workers (after a pause call, so the dashboard and the next run see the change at once)."""
    _device_cache.clear()


def device_status(phone, ttl=10.0):
    """What the coordinator knows of one phone: {"id", "configured", "available", "busy", "state", "reason", "name", "model", "os", "url"}."""
    cached = _device_cache.get(phone["name"])
    if cached and cached["value"] is not None and time.time() - cached["at"] < ttl:
        return cached["value"]
    info = {"id": phone["name"], "configured": True, "available": False, "busy": False, "state": "away", "reason": "", "name": "", "model": "", "os": "", "url": phone["url"]}
    try:
        status, data = device_call(phone, "GET", "/v1/health", timeout=CONFIG["device_probe_timeout"] + 15)
        if status != 200:
            info["reason"] = f"the device worker answered HTTP {status}"
        else:
            device = data.get("device") or {}
            info.update(busy=bool(data.get("busy")), available=bool(device.get("available")), state=device.get("state", "away"), reason=device.get("reason", ""),
                        name=device.get("name", ""), model=device.get("model", ""), os=device.get("os", ""),
                        power=device.get("power"), charge=device.get("charge", "ok"), cooling=bool(device.get("cooling")), charging=bool(device.get("charging")),
                        paused=device.get("paused") or None, paused_usable=bool(device.get("paused_usable")))
    except (OSError, urllib.error.URLError, ValueError) as error:
        info["reason"] = "the device worker is not reachable (its account not logged in?)"
        info["error"] = str(error)[:100]
    _device_cache[phone["name"]] = {"at": time.time(), "value": info}
    return info


def device_statuses(ttl=10.0):
    """[(phone, status)] for every configured phone, asked in parallel (each answer may take its probe timeout)."""
    every = phones()
    if len(every) <= 1:
        found = [(p, device_status(p, ttl)) for p in every]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(every)) as pool:
            found = list(zip(every, pool.map(lambda p: device_status(p, ttl), every)))
    cooling = {urllib.parse.urlparse(t).hostname: load for t, load in overloaded_hosts().items()} if every and CONFIG["dispatch_hosts"] else {}
    return [(p, overloaded_phone(s, cooling.get(urllib.parse.urlparse(p["url"]).hostname))) for p, s in found]


def overloaded_phone(status, load):
    """A phone whose Mac is in its load cooldown takes no new tests (the Mac builds for it and drives it); its classes go to the Simulators."""
    if not load or not status.get("available"):
        return status
    return dict(status, available=False, overloaded=True, reason=f"its Mac is overloaded ({memory_guard.load_text({'load': load})})")


def paused_phone_usable(status):
    """The phone is paused but otherwise fine: a run that explicitly asks for the paused phone may use it."""
    return bool(status.get("paused")) and bool(status.get("paused_usable"))


def eligible_phones(use_paused=False, ttl=10.0):
    """[(phone, status)] that can take a run now: attached, unlocked, answering. A run that explicitly asks for the paused phone (use_paused)
    gets the paused phones that are otherwise fine, and only them; with none, or without the request, the available ones."""
    statuses = device_statuses(ttl)
    if use_paused:
        paused = [(p, s) for p, s in statuses if paused_phone_usable(s)]
        if paused:
            return paused
    return [(p, s) for p, s in statuses if s.get("available")]


def device_available(use_paused=False):
    """Whether some phone can take a run now: the device lane is configured and a worker says its phone is attached, unlocked and answering.
    A paused phone only when the run explicitly asks for it (use_paused) and the phone is otherwise fine."""
    return device_configured() and bool(eligible_phones(use_paused))


def any_paused_phone_usable():
    return device_configured() and any(paused_phone_usable(s) for _, s in device_statuses())


def device_reason():
    """Why the lane has no phone, for the fallback line and the report: the one phone's reason, or each phone's with its name."""
    statuses = device_statuses()
    if len(statuses) == 1:
        return statuses[0][1].get("reason") or "the phone is away"
    return "; ".join(f"{s.get('name') or p['name']}: {s.get('reason') or 'away'}" for p, s in statuses) or "the phone is away"


def split_classes(classes, parts):
    """`classes` {name: tests} dealt to `parts` phones: biggest class first to the phone with the fewest tests so far (a class is never split).
    Returns `parts` dicts, some possibly empty."""
    out = [dict() for _ in range(parts)]
    load = [0] * parts
    for name in sorted(classes, key=lambda c: (-len(classes[c]), c)):
        i = load.index(min(load))
        out[i][name] = classes[name]
        load[i] += max(1, len(classes[name]))
    return out


def pack_tree(root, archive):
    """The tree the tests read (the `key_paths`, without the work directory's build/ and the `key_exclude` entries) as a tar.gz, regular files only
    (what unpack_upload accepts): the coordinator hands it to the device worker, which fetches nothing itself."""
    skipped = {os.path.join(WORK_SUBDIR, "build")} | {os.path.normpath(x) for x in UI_KEY_EXCLUDE}
    with tarfile.open(archive, "w:gz") as tar:
        for path in UI_PATHS:
            full = os.path.join(root, path)
            if os.path.isfile(full) and not os.path.islink(full):
                tar.add(full, arcname=path, recursive=False)
            elif os.path.isdir(full):
                for here, dirs, files in os.walk(full):
                    rel = os.path.relpath(here, root)
                    dirs[:] = sorted(d for d in dirs if os.path.join(rel, d) not in skipped and not os.path.islink(os.path.join(here, d)))
                    for name in sorted(files):
                        f = os.path.join(here, name)
                        if os.path.isfile(f) and not os.path.islink(f):
                            tar.add(f, arcname=os.path.join(rel, name), recursive=False)


def append_log(run_id, text):
    with open(os.path.join(run_dir(run_id), "log"), "ab") as log:
        log.write(text.encode())


def extract_device_results(blob, results):
    """The device worker's results.tgz (result bundles and logs under results/) into this run's results; only plain names, files and directories."""
    tmp = tempfile.NamedTemporaryFile(suffix=".tgz", delete=False)
    try:
        tmp.write(blob)
        tmp.close()
        with tarfile.open(tmp.name, "r:gz") as tar:
            members = []
            for m in tar.getmembers():
                name = os.path.normpath(m.name)
                if name.startswith(("/", "..")) or ".." in name.split(os.sep) or not (m.isreg() or m.isdir()):
                    continue
                if name == "results" or not name.startswith("results" + os.sep):
                    continue
                m.name = name[len("results") + 1:]
                members.append(m)
            tar.extractall(results, members=members)
    finally:
        os.unlink(tmp.name)


class PhoneLeg:
    """One phone's part of the device lane of a dispatch run: classes {'Class': [tests]} on one device worker, in a thread. `fallback` is the set of
    classes that must run on the Simulators after all (with `reason`), `code` the device run's exit code when it ran."""

    def __init__(self, run_id, request, work, results, phone, info, classes):
        self.run_id, self.request, self.work, self.results = run_id, request, work, results
        self.phone, self.info, self.classes = phone, info, dict(classes)
        self.code, self.fallback, self.reason, self.thread = None, {}, "", None
        self.partial = b""  # the log's last, unfinished line, so two phones' lines never mix mid-line

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self

    def _fall_back(self, reason):
        self.fallback, self.reason, self.code = dict(self.classes), reason, None
        append_log(self.run_id, f"device: unavailable ({reason}): {', '.join(sorted(self.classes))} run on the Simulators\n")

    def finish(self):
        if self.thread:
            self.thread.join()
        return self

    def _cancelled(self):
        with _cv:
            return self.run_id in _state["cancelled"]

    def _run(self):
        try:
            self._attempt()
        except Exception as error:  # the lane failing is not the tests failing
            if self.code is None:
                self._fall_back(f"the device lane failed: {str(error)[:120]}")
            else:
                self.code = 75

    def _attempt(self):
        phone = self.phone
        archive = os.path.join(run_dir(self.run_id), f"device-tree-{phone['name']}.tgz")
        pack_tree(self.work, archive)
        try:
            with open(archive, "rb") as f:
                status, sent = device_call(phone, "POST", "/v1/trees", data=f.read(), content_type="application/gzip", timeout=300)
        finally:
            os.unlink(archive)
        if status != 201:
            return self._fall_back(f"the device worker refused the tree (HTTP {status})")
        body = {"tree": sent["tree"], "classes": sorted(self.classes), "skip": self.request.get("skip", []), "coverage": self.request["coverage"]}
        if self.request.get("use_paused_device") and paused_phone_usable(self.info):
            body["use_paused_device"] = True
        status, started = device_call(phone, "POST", "/v1/runs", body=body)
        if status != 202:
            return self._fall_back(f"the device worker refused the run (HTTP {status} {started.get('error', '')})")
        device_run = started["id"]
        append_log(self.run_id, f"device: run {device_run} on {self.info.get('name') or 'the phone'} ({self.info.get('model', '')}, iOS {self.info.get('os', '')}): "
                                f"{', '.join(sorted(self.classes))}\n")
        offset, deadline, final = 0, time.time() + max(60, CONFIG["timeout"] - 60), None
        misses = 0
        while True:
            time.sleep(CONFIG["device_poll"])
            if self._cancelled():
                device_call(phone, "DELETE", f"/v1/runs/{device_run}", timeout=15)
                self.code = 75
                return
            if time.time() > deadline:
                device_call(phone, "DELETE", f"/v1/runs/{device_run}", timeout=15)
                append_log(self.run_id, "device: time limit reached, the device run was stopped\n")
                self.code = 75
                return
            try:
                offset = self._copy_log(device_run, offset)
                status, info = device_call(phone, "GET", f"/v1/runs/{device_run}", timeout=20)
                misses = 0
            except (OSError, urllib.error.URLError, ValueError):
                misses += 1
                if misses >= 10:
                    self.code = 75
                    append_log(self.run_id, "device: lost contact with the device worker\n")
                    return
                continue
            if status == 200 and info.get("status") not in ("queued", "starting", "running"):
                final = info
                break
        self._copy_log(device_run, offset, last=True)
        if final.get("status") == "unavailable":
            return self._fall_back(final.get("reason") or "the phone could not run it")
        try:
            status, blob = device_call(phone, "GET", f"/v1/runs/{device_run}/results", timeout=300, raw=True)
            if status == 200:
                extract_device_results(blob, self.results)
        except (OSError, urllib.error.URLError, tarfile.TarError, ValueError) as error:
            append_log(self.run_id, f"device: could not fetch the results: {str(error)[:120]}\n")
        self.code = 0 if final.get("status") == "passed" else (75 if final.get("status") in ("timeout", "cancelled", "error") else 1)

    def _copy_log(self, device_run, offset, last=False):
        status, blob = device_call(self.phone, "GET", f"/v1/runs/{device_run}/log?offset={offset}", timeout=20, raw=True)
        if status == 200 and blob:
            data = self.partial + blob
            cut = len(data) if last else data.rfind(b"\n") + 1  # whole lines only, the rest waits for the next read
            self.partial = data[cut:]
            if cut:
                with open(os.path.join(run_dir(self.run_id), "log"), "ab") as log:
                    log.write(data[:cut])
            return offset + len(blob)
        return offset


class DeviceLeg:
    """The device part of a dispatch run: the labelled classes {'Class': [tests]} dealt over the phones that can take a run now (`split_classes`),
    each phone's part (PhoneLeg) in a thread beside the Simulator part. After `finish()`: `fallback` the classes that must run on the Simulators
    after all (`fallback_reasons` says why, each), `code` the combined exit code of the parts that ran, `assignment` {class: the phone's status}."""

    def __init__(self, run_id, request, work, results):
        self.run_id, self.request, self.work, self.results = run_id, request, work, results
        self.classes = dict(request.get("ran_device") or {})
        self.parts, self.assignment, self.info = [], {}, {}
        self._fallback, self._reasons = {}, {}

    def start(self):
        """Checks the phones once more, now; none can take it: everything falls back at once. Else each phone's share goes in a thread."""
        if not self.classes:
            return self
        chosen = eligible_phones(bool(self.request.get("use_paused_device")), ttl=0)
        if not chosen:
            reason = device_reason()
            self._fallback, self._reasons = dict(self.classes), {c: reason for c in self.classes}
            append_log(self.run_id, f"device: unavailable ({reason}): {', '.join(sorted(self.classes))} run on the Simulators\n")
            return self
        self.info = chosen[0][1]
        for (phone, info), share in zip(chosen, split_classes(self.classes, len(chosen))):
            if share:
                self.assignment.update({c: info for c in share})
                self.parts.append(PhoneLeg(self.run_id, self.request, self.work, self.results, phone, info, share).start())
        return self

    @property
    def thread(self):
        return bool(self.parts)

    def finish(self):
        for part in self.parts:
            part.finish()
        return self

    @property
    def fallback(self):
        return dict(self._fallback, **{c: t for part in self.parts for c, t in part.fallback.items()})

    @property
    def fallback_reasons(self):
        return dict(self._reasons, **{c: part.reason for part in self.parts for c in part.fallback})

    @property
    def reason(self):
        return "; ".join(sorted(set(self.fallback_reasons.values())))

    @property
    def code(self):
        ran = [part.code for part in self.parts if part.code is not None]
        return combine_codes(ran) if ran else None


def combine_codes(codes):
    """One exit code for the parts of a run: a failure wins over 'not fully tested' (75), which wins over 0."""
    codes = [c for c in codes if c is not None]
    if len(codes) == 1:
        return codes[0]
    if any(c not in (0, 75) for c in codes):
        return 1
    return 75 if 75 in codes else 0


def destination_report(request, device_info, assignment=None):
    """Where each class of a run went: {"Class": {"destination": "device"|"simulator"|"stored", ...}} and the line for the log. `assignment`
    {class: the phone's status} names the phone of each device class when the lane had several; `device_info` is the one for the rest."""
    report = {}
    for c in sorted(request.get("ran") or {}):
        entry = {"destination": "simulator"}
        if c in (request.get("fell_back") or {}):
            entry.update(fallback=True, reason=request["fell_back"][c])
        report[c] = entry
    for c in sorted(request.get("ran_device") or {}):
        report[c] = {"destination": "device", "device": (assignment or {}).get(c, device_info).get("name") or ""}
        if request.get("paused_run"):
            report[c]["paused"] = True
    for c, e in sorted((request.get("reused") or {}).items()):
        report[c] = {"destination": "stored", "stored_on": e.get("destination", "simulator")}
    for c, e in sorted((request.get("reused_device") or {}).items()):
        report[c] = {"destination": "stored", "stored_on": "device"}
    return report


def destination_line(report, device_info, assignment=None):
    parts = []
    for c, e in report.items():
        if e["destination"] == "device":
            info = (assignment or {}).get(c, device_info)
            where = f"device ({info.get('name') or 'phone'}, {info.get('model', '')}, iOS {info.get('os', '')}{', paused phone, asked for' if e.get('paused') else ''})"
        elif e["destination"] == "stored":
            where = f"stored pass ({e['stored_on']})"
        else:
            where = f"simulator (fallback: {e['reason']})" if e.get("fallback") else "simulator"
        parts.append(f"{c} {where}")
    return "df-ios-pool: destinations: " + "; ".join(parts) + "\n"


def device_build_settings():
    """`device_build_settings` with {app_profile}, {tests_profile} and {team} filled in: one xcodebuild setting per item."""
    values = {"app_profile": CONFIG["device_app_profile"], "tests_profile": CONFIG["device_tests_profile"], "team": CONFIG["device_team"]}
    out = []
    for item in CONFIG["device_build_settings"]:
        for name, value in values.items():
            item = item.replace("{" + name + "}", value)
        out.append(item)
    return out


def execute_device(run_id, request):
    """One job on the device worker: the coordinator's tree in a fixed work directory, the device script (xcodebuild test on the phone), the
    result bundle. Everything it made except DerivedData is deleted afterwards. A phone that cannot run it ends the run "unavailable" (exit 77)."""
    work = os.path.join(HOME, "work", "src")
    try:
        rd = run_dir(run_id)
        results = os.path.join(rd, "results")
        os.makedirs(results, exist_ok=True)
        state = probe_device(ttl=0)
        if not state["available"] and request.get("use_paused_device") and state.get("paused_usable"):
            append_log(run_id, f"device: the phone is {state['reason']}; running on it because this run asked for it\n")
            state = dict(state, available=True)
        if not state["available"]:
            append_log(run_id, f"device: unavailable: {state['reason']}\n")
            write_status(run_id, status="unavailable", exit=DEVICE_UNAVAILABLE_EXIT, reason=state["reason"], device=state, finished=time.time())
            return
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        done = subprocess.run(["rsync", "-a", "--delete", "--exclude", f"/{WORK_SUBDIR}/build/", request["upload_dir"].rstrip("/") + "/", work + "/"], capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            raise RuntimeError("rsync: " + done.stderr.strip()[-200:])
        write_status(run_id, status="running", started=time.time(), device=state)
        with _cv:
            _state["retired"] = None
        env = dict(base_env(), DEVICE_UDID=CONFIG["device_udid"], DERIVED_DATA=os.path.join(HOME, "DerivedData"), RESULTS_DIR=results, IOS_COVERAGE=request["coverage"],
                   DF_IOS_DEVICE_CLASSES=" ".join(request["classes"]), DF_IOS_DEVICE_SKIP=" ".join(request["skip"]), DF_IOS_DEVICE_STAMP=run_id,
                   DF_IOS_DEVICE_TEAM=CONFIG["device_team"], DF_IOS_DEVICE_BUILD_SETTINGS="\n".join(device_build_settings()))
        code = run_process(run_id, ["bash", CONFIG["device_script"]], os.path.join(work, WORK_SUBDIR), env)
        with _cv:
            was_cancelled = run_id in _state["cancelled"]
            _state["cancelled"].discard(run_id)
        if was_cancelled:
            status = "cancelled"
        elif code == DEVICE_UNAVAILABLE_EXIT:
            status = "unavailable"
        else:
            status = "passed" if code == 0 else ("timeout" if code == 75 else "failed")
        extra = {"reason": "the phone could not run the tests (see the log)"} if status == "unavailable" else {}
        write_status(run_id, status=status, exit=75 if was_cancelled else code, finished=time.time(), **extra)
    except Exception as error:
        write_status(run_id, status="error", exit=75, error=str(error)[:300], finished=time.time())
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if request.get("upload_root"):
            shutil.rmtree(request["upload_root"], ignore_errors=True)
        prune_runs()


STOP_GRACE = 20  # seconds a stopped run's process group has to clean up (cancel its legs on the other Macs) before SIGKILL


def run_process(run_id, cmd, cwd, env):
    """Runs cmd with its output in the run's log; SIGTERM, then SIGKILL, to its process group at the time limit. Returns its exit code.
    Whatever is left of the group when cmd ends (a stopped run whose leader exited at once, a leg still blocked in a hung xcodebuild,
    which defers bash's SIGTERM) gets STOP_GRACE seconds and is then killed: a straggler kept the UI lock and Simulators of the next runs."""
    with open(os.path.join(run_dir(run_id), "log"), "ab") as log:  # appended: the device leg of a dispatch writes into it too
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        with _cv:
            _state["proc"] = proc
        try:
            return proc.wait(timeout=CONFIG["timeout"])
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=STOP_GRACE)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
            log.write(b"\ndf-ios-pool: time limit reached, the run was stopped\n")
            return 75
        finally:
            _drain_group(proc, STOP_GRACE)
            with _cv:
                _state["proc"] = None


def merge_result_bundles(run_id, results, env):
    """A coverage run's per-Simulator result bundles as ONE bundle (xcresulttool merge keeps every test result and all the coverage): the
    caller reads one bundle instead of seventeen (coverage generation costs a pass over each), and the stored result is smaller. The
    separate bundles stay when the merge fails, so the caller still has everything."""
    bundles = sorted(n for n in os.listdir(results) if n.startswith("TestResults-") and n.endswith(".xcresult") and os.path.isdir(os.path.join(results, n)))
    if len(bundles) < 2:
        return
    merged = f"TestResults-{run_id}-ui.xcresult"
    cmd = CONFIG["merge_cmd"] + [os.path.join(results, n) for n in bundles] + ["--output-path", os.path.join(results, merged)]
    note = ""
    try:
        done = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
        if done.returncode == 0 and os.path.isdir(os.path.join(results, merged)):
            for n in bundles:
                shutil.rmtree(os.path.join(results, n), ignore_errors=True)
            note = f"df-ios-pool: merged {len(bundles)} result bundles into {merged}"
        else:
            shutil.rmtree(os.path.join(results, merged), ignore_errors=True)
            note = f"df-ios-pool: could not merge the result bundles, keeping them separate: {(done.stderr or done.stdout).strip()[-200:]}"
    except (OSError, subprocess.SubprocessError) as error:
        shutil.rmtree(os.path.join(results, merged), ignore_errors=True)
        note = f"df-ios-pool: could not merge the result bundles, keeping them separate: {str(error)[:200]}"
    with open(os.path.join(run_dir(run_id), "log"), "ab") as log:
        log.write(("\n" + note + "\n").encode())


def overloaded_hosts(workers=None):
    """{dispatch target: "load"} of the pool's Macs in their load cooldown (README "Load cooldown")."""
    out = {}
    for w in probe_ios_workers() if workers is None else workers:
        load = memory_guard.load_cooldown(w.get("memory")) if w.get("ok") else None
        if load:
            out[w["url"]] = load
    return out


def hosts_without_tests(run_id, tick=5.0):
    """The dispatch targets a run leaves out: the paused Macs and those in their load cooldown. While every Mac that could take tests cools
    down the run waits, at most max_wait s, and then gets the least loaded one. None when the run was cancelled meanwhile."""
    limit, t0, waiting = GUARD.load.cfg["max_wait"], time.time(), False
    while True:
        with _cv:
            if run_id in _state["cancelled"]:
                return None
        paused = set(load_node_pauses())
        workers = [w for w in probe_ios_workers() if w.get("ok") and w["url"] not in paused]
        cooling = overloaded_hosts(workers)
        if cooling and len(cooling) == len(workers):
            if time.time() - t0 < limit:
                if not waiting:
                    waiting = True
                    append_log(run_id, f"df-ios-pool: every Mac is overloaded: the run waits for a cooldown to end, at most {limit:.0f} s\n")
                time.sleep(tick)
                continue
            used = memory_guard.least_loaded(cooling)
            del cooling[used]
            append_log(run_id, f"df-ios-pool: every Mac is still overloaded after {limit:.0f} s: {used}, the least loaded, runs the tests\n")
        for target, load in sorted(cooling.items()):
            append_log(run_id, f"df-ios-pool: {target} is overloaded ({memory_guard.load_text({'load': load})}): in its load cooldown, left out like a "
                               "paused host\n")
        return paused | set(cooling)


def execute(run_id, request):
    """One job, on the worker thread: check out the commit, run pool-test.sh with the plan (worker) or pool-dispatch.sh across the
    Macs (coordinator), record the outcome and collect the result bundles."""
    if request.get("mode") == "device":
        return execute_device(run_id, request)
    try:
        rd = run_dir(run_id)
        work = sync_upload(request["upload_dir"]) if request.get("source") == "upload" else checkout(request["commit"])
        base = base_env()
        results = os.path.join(rd, "results")
        os.makedirs(results, exist_ok=True)
        write_status(run_id, status="running", started=time.time())
        with _cv:
            _state["retired"] = None
        if request.get("mode") != "dispatch":
            GUARD.note_size(request["size"])
        if request.get("mode") == "dispatch":
            env = dict(base, IOS_POOL_HOSTS=CONFIG["dispatch_hosts"], IOS_POOL_COMMIT=request.get("commit") or "-", IOS_COVERAGE=request["coverage"],
                       IOS_POOL_SKIP=" ".join(request["skip"]), IOS_POOL_LOCAL_MIN_FREE_GB="0", DF_IOS_POOL_TIMEOUT=str(CONFIG["timeout"] - 60),
                       DF_IOS_POOL_KEY_FILE=CONFIG["worker_key_file"], DF_IOS_POOL_CACERT=CONFIG["worker_cacert"], IOS_POOL_GUARD_FILE=guard_file(),
                       IOS_POOL_LOCAL_SIZE_FILE=local_size_file())
            if request.get("source") == "upload":
                # an uploaded tree is not on GitHub, so a worker Mac cannot fetch it: the dispatcher sends it the tree itself
                env["IOS_POOL_TREE"] = request["upload_dir"]
            device_info = {}

            def dispatch(classes):
                """One pool-dispatch.sh run of these classes across the Simulators, its result bundles and logs into the run's results."""
                left_out = hosts_without_tests(run_id)
                if left_out is None:
                    return 75
                started = time.time()
                code = run_process(run_id, ["bash", script_path(work, "pool-dispatch.sh")] + classes, os.path.join(work, WORK_SUBDIR),
                                   dict(env, IOS_POOL_PAUSED=" ".join(sorted(left_out))))
                build = os.path.join(work, WORK_SUBDIR, "build")  # what this dispatch produced: result bundles and per-Simulator logs
                for name in os.listdir(build) if os.path.isdir(build) else []:
                    path = os.path.join(build, name)
                    # a name already in the results is a reused stored bundle (linked there when the run was queued), not this run's
                    if name.startswith(("TestResults-", "pool-run-")) and os.path.getmtime(path) >= started - 1 and not os.path.exists(os.path.join(results, name)):
                        (shutil.copytree if os.path.isdir(path) else shutil.copy2)(path, os.path.join(results, name))
                return code

            # the device lane: the labelled classes go to the phone in a thread beside the Simulator part (when it is away they join the Simulator part)
            leg = DeviceLeg(run_id, request, work, results).start() if request.get("ran_device") else None
            if leg:
                device_info = leg.info
                if leg.fallback:
                    request.setdefault("fell_back", {}).update(leg.fallback_reasons)
                    request["ran"] = dict(request["ran"], **leg.fallback)
                    request["ran_device"] = {c: t for c, t in request["ran_device"].items() if c not in leg.fallback}
            # with the unit tests, or the device lane on, the classes to run are always named (UNIT_CLASS among them): an empty list would mean every UI class
            if request.get("unit") or request.get("explicit"):
                classes = sorted(request.get("ran") or {})
            else:
                classes = request["classes"]
            codes = [dispatch(classes) if classes or not request.get("explicit") else None]
            if leg and leg.thread:
                leg.finish()
                if leg.fallback:
                    # a phone dropped out after the start: its classes run on the Simulators now
                    request.setdefault("fell_back", {}).update(leg.fallback_reasons)
                    request["ran"] = dict(request["ran"], **leg.fallback)
                    request["ran_device"] = {c: t for c, t in request["ran_device"].items() if c not in leg.fallback}
                    codes.append(dispatch(sorted(leg.fallback)))
                codes.append(leg.code)
            code = combine_codes(codes)
            assignment = leg.assignment if leg else {}
            report = destination_report(request, device_info, assignment)
            request["destinations"] = report
            if leg or request.get("reused_device"):
                append_log(run_id, "\n" + destination_line(report, device_info, assignment))
            if request["coverage"] == "YES":
                merge_result_bundles(run_id, results, base)
        else:
            plan_file = os.path.join(rd, "plan.txt")
            with open(plan_file, "w", encoding="utf-8") as f:
                f.write("\n".join(request["plan_lines"]) + "\n")
            env = dict(base, IOS_POOL_PLAN_FILE=plan_file, IOS_POOL_SIZE=str(request["size"]), IOS_POOL_RUNTIME=request["runtime"],
                       IOS_POOL_DEVICE_TYPE=request["device"], IOS_COVERAGE=request["coverage"], IOS_POOL_STAMP=run_id,
                       DERIVED_DATA=os.path.join(HOME, "DerivedData"), RESULTS_DIR=results)
            if request.get("tail"):
                os.makedirs(tail_dir(run_id), exist_ok=True)
                env["IOS_POOL_TAIL_DIR"] = tail_dir(run_id)
            code = run_process(run_id, ["bash", script_path(work, "pool-test.sh")], os.path.join(work, WORK_SUBDIR), env)
        with _cv:
            was_cancelled = run_id in _state["cancelled"]
            _state["cancelled"].discard(run_id)
        status = "cancelled" if was_cancelled else "passed" if code == 0 else ("timeout" if code == 75 else "failed")
        if request.get("reused"):
            note = (f"df-ios-pool: {len(request['reused'])} classes came from stored passes of the same content "
                    f"({', '.join(sorted(request['reused']))}; run {', '.join(sources_of(request['reused']))}), "
                    f"this run tested {', '.join(sorted(request['ran']))}\n")
            with open(os.path.join(rd, "log"), "ab") as log:
                log.write(("\n" + note).encode())
        if request.get("content") and not was_cancelled and status in ("passed", "failed"):
            # stored before the status says so: a caller that sees "passed" and asks again is answered from the store
            kept = memo_record(run_id, request, status)
            if status == "failed" and kept:
                with open(os.path.join(rd, "log"), "ab") as log:
                    log.write(f"df-ios-pool: stored as passed for the next run: {', '.join(kept)}\n".encode())
        write_status(run_id, status=status, exit=75 if was_cancelled else code, finished=time.time(), **({"destinations": request["destinations"]} if request.get("destinations") else {}))
    except Exception as error:  # the run failed to start: the caller treats it as not run
        write_status(run_id, status="error", exit=75, error=str(error)[:300], finished=time.time())
    finally:
        if request.get("upload_root"):
            shutil.rmtree(request["upload_root"], ignore_errors=True)
        prune_runs()


def worker_loop():
    while True:
        with _cv:
            while not _queue:
                _cv.wait()
            run_id = _queue.popleft()
            _state["run"] = run_id
            request = _state["jobs"].pop(run_id)
            _state["req"] = request
        execute(run_id, request)
        with _cv:
            _state["run"] = None
            _state["req"] = None


_worker_thread = None


def start_worker():
    """Starts the one worker that runs the queue, unless it already runs: one run at a time, however often a server is made."""
    global _worker_thread
    if _worker_thread is None or not _worker_thread.is_alive():
        _worker_thread = threading.Thread(target=worker_loop, daemon=True)
        _worker_thread.start()


def cancel_run(run_id, owner):
    """Cancels a queued or running run of this key. Returns the new status, or raises Refused (404 unknown, 403 not the owner, 409 finished)."""
    path = os.path.join(run_dir(run_id), "status.json")
    try:
        with open(path, encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        raise Refused(404, "not-found")
    if status.get("role") != owner:
        raise Refused(403, "forbidden", "only the key that started a run may cancel it")
    with _cv:
        if run_id in _queue:
            _queue.remove(run_id)
            queued = _state["jobs"].pop(run_id, None) or {}
            if queued.get("upload_root"):
                shutil.rmtree(queued["upload_root"], ignore_errors=True)
            write_status(run_id, status="cancelled", exit=75, finished=time.time())
            return "cancelled"
        if _state["run"] == run_id:
            _state["cancelled"].add(run_id)
            proc = _state["proc"]
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                threading.Timer(STOP_GRACE, lambda: _kill_group(proc)).start()
            return "cancelling"
    raise Refused(409, "finished", "the run has already finished")


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _group_alive(proc):
    proc.poll()  # reaps the leader, which otherwise stays in the group as a zombie
    return _signal_group(proc, 0)


def _kill_group(proc):
    """SIGKILL to the whole process group, also when its leader has already exited (its children may not have)."""
    _signal_group(proc, signal.SIGKILL)
    proc.poll()


def _drain_group(proc, grace):
    """Waits up to `grace` seconds for the rest of the process group to finish (a leg's trap cancelling its run on another Mac), then kills it."""
    deadline = time.time() + grace
    while _group_alive(proc) and time.time() < deadline:
        time.sleep(0.2)
    if _group_alive(proc):
        _kill_group(proc)


def stop_for_shutdown(grace=15):
    """The service is being stopped (launchd's SIGTERM: a reinstall, a reboot): the running run's process group gets SIGTERM, as for a cancel, so
    a coordinator's dispatcher cancels the runs it started on the other Macs (pool-remote-run.sh's trap) instead of leaving them running there
    for nobody; after `grace` seconds it is killed. The run is recorded as cancelled. Returns the run id, or None when nothing ran."""
    with _cv:
        run_id, proc = _state["run"], _state["proc"]
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        _drain_group(proc, grace)
    if run_id:
        write_status(run_id, status="cancelled", exit=75, finished=time.time())
    return run_id


def queue_position(run_id):
    with _cv:
        return list(_queue).index(run_id) + 1 if run_id in _queue else 0


_ios_workers_cache = {"at": 0.0, "value": []}
_ios_workers_lock = threading.Lock()


def host_label_fallback(host):
    """A worker's name on the dashboard when no host_labels entry names it: the first label of a host name, an address as it is."""
    return host if re.fullmatch(r"[0-9.]+|[0-9a-fA-F:]*:[0-9a-fA-F:]*", host) else host.split(".")[0]


def parse_ios_dispatch_spec(spec):
    hosts = []
    for token in (spec or "").split():
        if token.startswith(("https://", "http://")):
            url, rest = token.split("|", 1) if "|" in token else (token, "")
            parts = rest.split("|") if "|" in token else []
            size = int(parts[0]) if parts and parts[0].isdigit() else 1
            parsed = urllib.parse.urlparse(url)
            host_ip = parsed.hostname or url
            label = CONFIG["host_labels"].get(host_ip) or host_label_fallback(host_ip)
            hosts.append({"target": url, "url": url, "size": size, "local": False, "label": label})
        elif token.startswith("local:"):
            parts = token.split(":")
            size = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
            hosts.append({"target": "local", "url": "local", "size": size, "local": True, "label": f"{HOST_LABEL} (local)"})
        else:
            parts = token.split(":")
            size = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
            hosts.append({"target": parts[0], "url": parts[0], "size": size, "local": False, "label": parts[0]})
    return hosts


DISPATCH_EXTRA = 2  # how many Simulators above a Mac's configured count a run may use (scripts/pool-schedule.py choose_counts)


def probe_ios_workers(ttl=10.0):
    with _ios_workers_lock:
        if time.time() - _ios_workers_cache["at"] < ttl:
            return _ios_workers_cache["value"]
        hosts = parse_ios_dispatch_spec(CONFIG["dispatch_hosts"])
        if not hosts:
            _ios_workers_cache["value"] = []
            _ios_workers_cache["at"] = time.time()
            return []

        cafile = CONFIG["worker_cacert"] if os.path.exists(CONFIG["worker_cacert"]) else None
        out = []
        for h in hosts:
            if h["local"]:
                mem = GUARD.snapshot()
                size = GUARD.size or h["size"]  # the count the dispatcher boots, also above the configured one
                out.append({
                    "label": h["label"],
                    "url": "local",
                    "role": "coordinator",
                    "ok": True,
                    "size": size,
                    "allowed": GUARD.allowed() or size,
                    "busy": _state["run"] is not None,
                    "running": running_count(),
                    "queued": len(_queue),
                    "memory": mem
                })
            else:
                info = {"label": h["label"], "url": h["url"], "role": "worker", "ok": False, "size": h["size"], "allowed": 0}
                try:
                    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl._create_unverified_context()
                    if not cafile:
                        ctx.check_hostname = False
                    req = urllib.request.Request(h["url"] + "/v1/health")
                    with urllib.request.urlopen(req, timeout=3.0, context=ctx) as r:
                        if r.status == 200:
                            data = json.loads(r.read())
                            mem = data.get("memory") or {}
                            # a worker's pool: the largest count the dispatcher sent it (its guard's size), also above the configured one, but
                            # never above what a run may use now (pool-schedule.py: configured + 2): the worker remembers a higher old limit
                            size = min(max(h["size"], int(mem.get("size") or 0)), h["size"] + DISPATCH_EXTRA) if mem else h["size"]
                            info.update({
                                "ok": True,
                                "busy": bool(data.get("busy")),
                                "running": data.get("running"),
                                "queued": data.get("queued", 0),
                                "size": size,
                                "allowed": min(size, mem.get("allowed", size), max(1, size - int(mem.get("withheld") or 0))) if mem else size,
                                "memory": mem
                            })
                except Exception as err:
                    record_error(f"Worker {h['label']} ({h['url']}) health check failed", level="warn")
                    info["error"] = str(err)[:100]
                out.append(info)
        _ios_workers_cache["value"] = out
        _ios_workers_cache["at"] = time.time()
        return out


def memo_count():
    memo_dir = os.path.join(HOME, "memo-v2")
    try:
        return sum(1 for f in os.listdir(memo_dir) if f.endswith(".json"))
    except OSError:
        return 0


def get_recent_runs(limit=10):
    runs_dir = os.path.join(HOME, "runs")
    try:
        entries = [e for e in os.listdir(runs_dir) if RUN_ID.fullmatch(e)]
    except OSError:
        return []
    entries.sort(key=lambda e: os.path.getmtime(os.path.join(runs_dir, e)), reverse=True)
    out = []
    for run_id in entries[:limit]:
        status_file = os.path.join(runs_dir, run_id, "status.json")
        try:
            with open(status_file, encoding="utf-8") as f:
                data = json.load(f)
            data["id"] = run_id
            if "finished" in data:
                start = data.get("started") or data.get("queued")
                if start:
                    data["duration"] = round(data["finished"] - start, 1)
            out.append(data)
        except (OSError, ValueError):
            continue
    return out


def running_count():
    """How many of this host's Simulators the active run uses (the ones with tests planned; all of them in tail mode, where tests come in
    batches; 1 on the device worker), 0 when idle: the dashboard's "N of M running"."""
    with _cv:
        active, req = _state["run"] is not None, _state.get("req") or {}
    if not active:
        return 0
    if CONFIG["device"]:
        return 1
    size = int(req.get("size") or GUARD.size or 1)
    if req.get("tail"):
        return size
    sims = {line.split()[0] for line in req.get("plan_lines") or [] if line.split()}
    return min(len(sims), size) or 1


def node_phase(n):
    """A resting phone's CHARGING (charging or full) or DISCHARGING, else None: what its status badge shows instead of BUSY or IDLE."""
    if n.get("paused"):
        return "PAUSED"
    if n.get("overloaded"):  # its Mac is in its load cooldown
        return "COOLDOWN"
    if not n.get("cooling"):
        return None
    return "CHARGING" if n.get("charging") else "DISCHARGING"


def status_badge(n):
    """A node's status badge: a resting phone's CHARGING or DISCHARGING, else BUSY or IDLE."""
    phase = node_phase(n)
    if phase == "PAUSED":
        return '<span class="badge badge-paused"><span class="dot"></span>PAUSED</span>'
    if phase == "COOLDOWN":
        why = "release" if ((n.get("memory") or {}).get("load") or {}).get("release") else "load"
        return f'<span class="badge badge-discharging"><span class="dot"></span>COOLDOWN ({why})</span>'
    if phase == "CHARGING":
        return '<span class="badge badge-charging"><span class="dot"></span>CHARGING</span>'
    if phase == "DISCHARGING":
        return '<span class="badge badge-discharging"><span class="dot"></span>DISCHARGING</span>'
    return '<span class="badge badge-working"><span class="dot"></span>BUSY</span>' if n.get("busy") else '<span class="badge badge-idle">IDLE</span>'


def running_text(n):
    """"N of M running" for a node that reports it, M being what it can run now ("" otherwise); "N running" when M is 0 or N is above it."""
    if n.get("running") is None:
        return ""
    cap, _ = capacity_numbers(n)
    if isinstance(cap, int) and cap > 0 and isinstance(n["running"], int) and n["running"] <= cap:
        return f"{n['running']} of {cap} running"
    return f"{n['running']} running"


def capacity_numbers(n):
    """(what the node can run now, by how much that is below its own slot count): the memory guard or a load cooldown can hold slots back."""
    size, allowed = n.get("size"), n.get("allowed")
    if isinstance(size, int) and isinstance(allowed, int) and 0 <= allowed < size:
        return allowed, size - allowed
    return size, 0


def capacity_cell(n):
    """A node's capacity column: what it can run now, with "(auto -N)" when the memory guard holds slots back, and below it how many run."""
    cap, reduced = capacity_numbers(n)
    count = running_text(n)
    return (f'{html.escape(str(cap if cap is not None else "-"))}'
            + (f' <span class="card-subtitle" title="Auto-tuned: the memory guard holds {reduced} back">(auto -{reduced})</span>' if reduced else "")
            + (f'<br><span class="card-subtitle">{html.escape(count)}</span>' if count else ""))


def build_ui_state():
    with _cv:
        busy = _state["run"] is not None
        queued = len(_queue)
        active_id = _state["run"]
        req = _state.get("req") or {}
    mem = GUARD.snapshot()
    mode = "coordinator" if CONFIG["dispatch_hosts"] else "worker"

    active_run = None
    if active_id:
        active_run = {
            "id": active_id,
            "commit": req.get("commit") or "",
            "source": "upload" if req.get("upload_root") else ("tree" if req.get("tree") else "commit"),
            "role": req.get("role") or "",
            "started": req.get("started") or time.time(),
            "elapsed_s": max(0, round(time.time() - (req.get("started") or time.time()), 1))
        }
        try:
            with open(os.path.join(run_dir(active_id), "status.json"), encoding="utf-8") as f:
                s = json.load(f)
                if s.get("started"):
                    active_run["started"] = s["started"]
                    active_run["elapsed_s"] = max(0, round(time.time() - s["started"], 1))
                if s.get("commit"):
                    active_run["commit"] = s["commit"]
                if s.get("role"):
                    active_run["role"] = s["role"]
                if s.get("source"):
                    active_run["source"] = s["source"]
        except (OSError, ValueError):
            pass

    nodes = []
    if CONFIG["dispatch_hosts"]:
        node_pauses = load_node_pauses()
        workers = []
        for w in probe_ios_workers():
            w = dict(w, key=w.get("url"), pausable=True)  # a copy: the probe's cache is shared
            p = node_pauses.get(w["key"])
            if p:
                w.update(paused=p, phase="PAUSED", allowed=0, note=pause_text(p))
            elif w.get("ok") and memory_guard.load_cooldown(w.get("memory")):
                w.update(overloaded=True, phase="COOLDOWN", allowed=0)
            workers.append(w)
        live = [w for w in workers if w.get("ok") and not w.get("paused")]
        total_size = sum(w.get("size") or 0 for w in workers)
        total_allowed = sum(w.get("allowed") or 0 for w in live)
        nodes = list(workers)
        for phone, dev in device_statuses():
            nodes.append({"label": f"iPhone ({dev.get('name') or 'device lane'}{', ' + dev['model'] if dev.get('model') else ''}{', iOS ' + dev['os'] if dev.get('os') else ''})",
                          "url": dev.get("url", ""), "key": phone["name"], "pausable": True, "role": "device", "ok": bool(dev.get("available") or dev.get("overloaded")), "overloaded": bool(dev.get("overloaded")), "busy": bool(dev.get("busy")), "size": 1,
                          "running": 1 if dev.get("busy") else 0, "cooling": bool(dev.get("cooling")), "charging": bool(dev.get("charging")),
                          "phase": node_phase(dev), "paused": dev.get("paused"), "note": dev.get("reason", "") if dev.get("paused") else "", "battery": (dev.get("power") or {}).get("level"),
                          "allowed": 1 if dev.get("available") else 0, "error": "" if dev.get("available") else dev.get("reason", "away")})
    else:
        local_size = GUARD.size or 1
        total_size = local_size
        total_allowed = mem.get("allowed", local_size)
        nodes.append({
            "label": f"{HOST_LABEL} (local)",
            "url": "local",
            "role": "worker",
            "ok": True,
            "size": local_size,
            "allowed": mem.get("allowed", local_size),
            "busy": busy,
            "running": running_count(),
            "queued": queued,
            "memory": mem
        })
        if memory_guard.load_cooldown(mem):
            total_allowed = 0
            nodes[-1].update(overloaded=True, phase="COOLDOWN", allowed=0)

    recent_runs = get_recent_runs(limit=10)

    if recent_runs:
        passed = sum(1 for r in recent_runs if r.get("status") in ("passed", "done"))
        rate_str = f"{round((passed / len(recent_runs)) * 100)}% ({passed}/{len(recent_runs)})"
        durs = [r["duration"] for r in recent_runs if "duration" in r and r["duration"] > 0]
        avg_dur = round(sum(durs) / len(durs), 1) if durs else 0
    else:
        rate_str, avg_dur = "-", 0

    with _errors_lock:
        errors = list(reversed(_errors))[:50]

    if not errors:
        for r in recent_runs:
            st = r.get("status")
            if st in ("failed", "error", "timeout") or (r.get("exit") and r.get("exit") != 0):
                errors.append({
                    "time": r.get("finished", r.get("queued", 0)),
                    "iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.get("finished", r.get("queued", 0)))),
                    "level": "error" if st == "error" else "fail",
                    "message": f"Run {r.get('id', '')} finished with status '{st}' (exit {r.get('exit')})",
                    "run_id": r.get("id"),
                    "details": r.get("error")
                })

    return {
        "service": "ios-pool",
        "title": CONFIG["dashboard_title"],
        "mode": mode,
        "label": HOST_LABEL,
        "status": "working" if busy else ("queued" if queued else "idle"),
        "busy": busy,
        "queued": queued,
        "uptime_s": max(0, round(time.time() - _boot_time)),
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "pid": os.getpid(),
        "python": f"Python {sys.version.split()[0]}",
        "memo_count": memo_count(),
        "success_rate": rate_str,
        "avg_duration_s": avg_dur,
        "memory": mem,
        "pool": {
            "type": "simulators",
            "total_size": total_size,
            "total_allowed": total_allowed,
            "local_size": GUARD.size or 0,
            "local_allowed": mem.get("allowed", GUARD.size or 0),
            "local_up": True
        },
        "nodes": nodes,
        "active_run": active_run,
        "recent_runs": recent_runs,
        "errors": errors
    }


UI_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__TITLE__</title>
  __FAVICON__
  <style>
    :root {
      --bg: #0b1120;
      --card-bg: #1e293b;
      --card-border: #334155;
      --text: #f8fafc;
      --text-muted: #94a3b8;
      --accent: #38bdf8;
      --green: #22c55e;
      --green-bg: rgba(34, 197, 94, 0.15);
      --red: #ef4444;
      --red-bg: rgba(239, 68, 68, 0.15);
      --amber: #f59e0b;
      --amber-bg: rgba(245, 158, 11, 0.15);
      --blue: #3b82f6;
      --blue-bg: rgba(59, 130, 246, 0.15);
      --purple: #a855f7;
      --purple-bg: rgba(168, 85, 247, 0.15);
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background-color: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      padding: 1.5rem;
      min-height: 100vh;
      line-height: 1.5;
    }
    .container { max-width: 1200px; margin: 0 auto; }
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 1.5rem;
      padding-bottom: 1rem;
      border-bottom: 1px solid var(--card-border);
      gap: 1rem;
    }
    .header-left { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
    h1 { font-size: 1.4rem; font-weight: 700; letter-spacing: -0.02em; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 0.35rem;
      padding: 0.2rem 0.6rem;
      border-radius: 9999px;
      font-size: 0.75rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }
    .badge-coordinator { background: var(--blue-bg); color: var(--accent); border: 1px solid rgba(56, 189, 248, 0.3); }
    .badge-worker { background: var(--purple-bg); color: var(--purple); border: 1px solid rgba(168, 85, 247, 0.3); }
    .badge-idle { background: var(--green-bg); color: var(--green); border: 1px solid rgba(34, 197, 94, 0.3); }
    .badge-charging { background: var(--blue-bg); color: var(--accent); border: 1px solid rgba(56, 189, 248, 0.3); }
    .badge-paused { background: var(--purple-bg); color: var(--purple); border: 1px solid rgba(168, 85, 247, 0.3); }
    .badge-discharging { background: var(--red-bg); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.3); }
    .badge-working { background: var(--amber-bg); color: var(--amber); border: 1px solid rgba(245, 158, 11, 0.3); animation: pulse 2s infinite; }
    .badge-passed, .badge-done { background: var(--green-bg); color: var(--green); }
    .badge-failed, .badge-fail { background: var(--red-bg); color: var(--red); }
    .badge-error { background: rgba(220, 38, 38, 0.25); color: #fca5a5; }
    .badge-warn { background: var(--amber-bg); color: var(--amber); }
    .badge-timeout { background: var(--amber-bg); color: var(--amber); }
    .badge-cancelled { background: rgba(148, 163, 184, 0.2); color: var(--text-muted); }
    .badge-online { background: var(--green-bg); color: var(--green); }
    .badge-offline { background: var(--red-bg); color: var(--red); }

    @keyframes pulse {
      0%, 100% { opacity: 1; }
      50% { opacity: 0.55; }
    }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: currentColor;
      display: inline-block;
    }
    .header-right {
      display: flex;
      align-items: center;
      gap: 1rem;
      font-size: 0.85rem;
      color: var(--text-muted);
    }
    .btn {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      color: var(--text);
      padding: 0.35rem 0.75rem;
      border-radius: 6px;
      cursor: pointer;
      font-size: 0.8rem;
      font-weight: 500;
      transition: all 0.2s;
    }
    .btn:hover { background: #334155; border-color: var(--accent); }

    .metrics-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 1rem;
      margin-bottom: 1rem;
    }
    .card {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 1.15rem;
    }
    .card-title {
      font-size: 0.75rem;
      font-weight: 600;
      color: var(--text-muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
      margin-bottom: 0.4rem;
    }
    .card-value {
      font-size: 1.6rem;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 0.5rem;
      margin-bottom: 0.2rem;
    }
    .card-subtitle {
      font-size: 0.8rem;
      color: var(--text-muted);
    }

    .secondary-stats {
      display: flex;
      flex-wrap: wrap;
      gap: 1.5rem;
      background: rgba(30, 41, 59, 0.5);
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 0.75rem 1.25rem;
      margin-bottom: 1.5rem;
      font-size: 0.8rem;
      color: var(--text-muted);
    }
    .secondary-stats strong { color: var(--text); font-weight: 600; }

    .active-banner {
      background: linear-gradient(135deg, rgba(30, 41, 59, 0.95), rgba(30, 58, 138, 0.35));
      border: 1px solid rgba(56, 189, 248, 0.4);
      border-radius: 8px;
      padding: 1.25rem;
      margin-bottom: 1.5rem;
      display: none;
    }
    .active-banner.visible { display: block; }
    .active-banner-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 0.75rem;
      flex-wrap: wrap;
      gap: 0.5rem;
    }
    .active-details {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 0.75rem;
      font-size: 0.85rem;
    }
    .active-field-label { color: var(--text-muted); font-size: 0.75rem; }
    .active-field-val { font-weight: 600; }

    .section-header {
      font-size: 1.05rem;
      font-weight: 600;
      margin: 1.5rem 0 0.6rem 0;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .section-sub { font-size: 0.8rem; color: var(--text-muted); font-weight: 400; }

    .table-box {
      overflow-x: auto;
      border: 1px solid var(--card-border);
      border-radius: 8px;
      background: var(--card-bg);
      margin-bottom: 1.5rem;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.85rem;
      text-align: left;
    }
    th {
      background: #141f32;
      color: var(--text-muted);
      font-weight: 600;
      text-transform: uppercase;
      font-size: 0.7rem;
      letter-spacing: 0.05em;
      padding: 0.65rem 0.9rem;
      border-bottom: 1px solid var(--card-border);
    }
    td {
      padding: 0.65rem 0.9rem;
      border-bottom: 1px solid var(--card-border);
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: rgba(255, 255, 255, 0.02); }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 0.8rem; }

    .error-box {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 1rem;
      margin-bottom: 1.5rem;
    }
    .error-list {
      max-height: 280px;
      overflow-y: auto;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 0.8rem;
      display: flex;
      flex-direction: column;
      gap: 0.5rem;
    }
    .error-item {
      padding: 0.6rem 0.8rem;
      border-radius: 6px;
      background: rgba(11, 17, 32, 0.7);
      border-left: 3px solid var(--red);
    }
    .error-item.warn { border-left-color: var(--amber); }
    .error-item-meta {
      display: flex;
      align-items: center;
      gap: 0.5rem;
      font-size: 0.75rem;
      color: var(--text-muted);
      margin-bottom: 0.25rem;
    }
    .error-item-msg { color: var(--text); word-break: break-all; }
    .empty-state {
      padding: 1.5rem;
      text-align: center;
      color: var(--text-muted);
      font-style: italic;
      font-size: 0.85rem;
    }
    .live-pulse {
      display: inline-block;
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--green);
      margin-right: 0.35rem;
      box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.7);
      animation: green-pulse 2s infinite;
    }
    @keyframes green-pulse {
      0% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.7); }
      70% { transform: scale(1); box-shadow: 0 0 0 5px rgba(34, 197, 94, 0); }
      100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(34, 197, 94, 0); }
    }
  </style>
</head>
<body>
<div class="container">
  <header>
    <div class="header-left">
      <h1>__TITLE__</h1>
      <span class="badge __MODE_BADGE__">__MODE__</span>
      <span class="badge" style="background:#334155;color:#e2e8f0;"><span class="dot"></span>__LABEL__</span>
    </div>
    <div class="header-right">
      <span><span class="live-pulse" id="refresh-pulse"></span><span id="refresh-label">Auto-refresh (2s)</span></span>
      <button class="btn" id="refresh-toggle-btn" onclick="toggleRefresh()">Pause</button>
      <button class="btn" onclick="fetchState()">Refresh now</button>
      <span id="server-time" class="mono">__SERVER_TIME__</span>
      <span id="auth-bar" class="card-subtitle">__AUTH_BAR__</span>
    </div>
  </header>

  <div class="metrics-grid">
    <div class="card">
      <div class="card-title">Pool State</div>
      <div class="card-value" id="metric-status-val">__METRIC_STATUS_VAL__</div>
      <div class="card-subtitle" id="metric-status-sub">__METRIC_STATUS_SUB__</div>
    </div>
    <div class="card">
      <div class="card-title">Total Capacity</div>
      <div class="card-value" id="metric-cap-val">__METRIC_CAP_VAL__</div>
      <div class="card-subtitle" id="metric-cap-sub">__METRIC_CAP_SUB__</div>
    </div>
    <div class="card">
      <div class="card-title">Job Queue</div>
      <div class="card-value" id="metric-queue-val">__METRIC_QUEUE_VAL__</div>
      <div class="card-subtitle" id="metric-queue-sub">__METRIC_QUEUE_SUB__</div>
    </div>
    <div class="card">
      <div class="card-title">Host Memory</div>
      <div class="card-value" id="metric-mem-val">__METRIC_MEM_VAL__</div>
      <div class="card-subtitle" id="metric-mem-sub">__METRIC_MEM_SUB__</div>
    </div>
  </div>

  <div class="secondary-stats">
    <div>Node Uptime: <strong id="stat-uptime">__STAT_UPTIME__</strong></div>
    <div>Recent Success Rate: <strong id="stat-rate">__STAT_RATE__</strong></div>
    <div>Avg Runtime: <strong id="stat-dur">__STAT_DUR__</strong></div>
    <div>Memo Cache: <strong id="stat-memo">__STAT_MEMO__</strong></div>
    <div>Process: <strong id="stat-proc">__STAT_PROC__</strong></div>
  </div>

  <div class="active-banner __ACTIVE_BANNER_VIS__" id="active-banner">
    <div class="active-banner-header">
      <div style="display:flex;align-items:center;gap:0.5rem;">
        <span class="badge badge-working"><span class="dot"></span>ACTIVE RUN</span>
        <strong id="active-id" class="mono">__ACTIVE_ID__</strong>
      </div>
      <div>Elapsed: <strong id="active-elapsed" class="mono" style="color:var(--accent);">__ACTIVE_ELAPSED__</strong></div>
    </div>
    <div class="active-details">
      <div>
        <div class="active-field-label">Target / Source</div>
        <div class="active-field-val mono" id="active-source">__ACTIVE_SOURCE__</div>
      </div>
      <div>
        <div class="active-field-label">Trigger / Role</div>
        <div class="active-field-val" id="active-role">__ACTIVE_ROLE__</div>
      </div>
      <div>
        <div class="active-field-label">Started</div>
        <div class="active-field-val" id="active-started">__ACTIVE_STARTED__</div>
      </div>
    </div>
  </div>

  <div class="section-header">
    <div>Connected Nodes & Workers</div>
    <div class="section-sub" id="nodes-summary-sub">__NODES_SUMMARY_SUB__</div>
  </div>
  <div class="table-box">
    <table>
      <thead>
        <tr>
          <th>Node</th>
          <th>Endpoint</th>
          <th>Status</th>
          <th>Capacity</th>
          <th>Activity</th>
          <th>Host Stats</th>
          <th>Pause</th>
        </tr>
      </thead>
      <tbody id="nodes-tbody">
__NODES_ROWS__
      </tbody>
    </table>
  </div>

  <div class="section-header">
    <div>Recent Runs History</div>
    <div class="section-sub">Last 10 executions</div>
  </div>
  <div class="table-box">
    <table>
      <thead>
        <tr>
          <th>Run ID</th>
          <th>Verdict</th>
          <th>Target / Commit</th>
          <th>Role</th>
          <th>Duration</th>
          <th>Completed</th>
        </tr>
      </thead>
      <tbody id="runs-tbody">
__RUNS_ROWS__
      </tbody>
    </table>
  </div>

  <div class="section-header">
    <div>Recent Errors & Warnings</div>
    <div class="section-sub">System events and job failures</div>
  </div>
  <div class="error-box">
    <div class="error-list" id="error-list">
__ERRS_ROWS__
    </div>
  </div>
</div>

<script>
let refreshing = true;
__OIDC_JS__
let state = __INITIAL_STATE__;

function timeAgo(epoch) {
  if (!epoch) return '-';
  const sec = Math.max(0, Math.round((Date.now() / 1000) - epoch));
  if (sec < 60) return sec + 's ago';
  if (sec < 3600) return Math.floor(sec / 60) + 'm ' + (sec % 60) + 's ago';
  return Math.floor(sec / 3600) + 'h ' + Math.floor((sec % 3600) / 60) + 'm ago';
}

function formatDur(sec) {
  if (sec == null || isNaN(sec)) return '-';
  if (sec < 60) return Number(sec).toFixed(1) + 's';
  const m = Math.floor(sec / 60);
  const s = (sec % 60).toFixed(0);
  return m + 'm ' + s + 's';
}

function formatUptime(sec) {
  if (!sec || isNaN(sec)) return '-';
  sec = Math.round(sec);
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (d > 0) return d + 'd ' + h + 'h ' + m + 'm';
  if (h > 0) return h + 'h ' + m + 'm ' + s + 's';
  if (m > 0) return m + 'm ' + s + 's';
  return s + 's';
}

function loadInfo(memory) {
  const l = memory && memory.load;
  if (!l) return '';
  return (l.release ? (memory.free_pct != null ? '; ' : '') + 'a release runs here' : '') + (l.cpu_pct != null ? (memory.free_pct != null || l.release ? '; ' : '') + 'CPU ' + l.cpu_pct + ' %' : '') + (l.load1 != null ? '; load ' + Math.round(l.load1) + ' on ' + (l.cores || '?') + ' cores' : '') + (l.swapping ? '; ' + Math.round(l.swap_in_mb_s || 0) + ' MB/s read back from swap' : '');
}

function escapeHtml(s) {
  if (s == null) return '';
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function render(s) {
  state = s;
  document.getElementById('server-time').textContent = s.server_time || '';
  document.getElementById('auth-bar').innerHTML = dfAuthBar(s.auth);
  
  const statusVal = document.getElementById('metric-status-val');
  const statusSub = document.getElementById('metric-status-sub');
  
  const isWorking = s.status === 'working';
  statusVal.textContent = isWorking ? 'WORKING' : (s.queued > 0 ? 'QUEUED' : 'IDLE');
  statusVal.style.color = isWorking ? 'var(--amber)' : (s.queued > 0 ? 'var(--amber)' : 'var(--green)');
  
  if (isWorking && s.active_run) {
    statusSub.textContent = 'Run ' + (s.active_run.id || '').substring(0, 8) + ' (' + formatDur(s.active_run.elapsed_s) + ')';
  } else {
    statusSub.textContent = s.queued > 0 ? s.queued + ' run(s) waiting in queue' : 'All systems idle';
  }
  
  document.getElementById('stat-uptime').textContent = formatUptime(s.uptime_s);
  document.getElementById('stat-rate').textContent = s.success_rate || '-';
  document.getElementById('stat-dur').textContent = formatDur(s.avg_duration_s);
  document.getElementById('stat-memo').textContent = (s.memo_count != null ? s.memo_count : 0) + ' keys';
  document.getElementById('stat-proc').textContent = 'PID ' + (s.pid || '-') + ' • ' + (s.python || '');

  const activeBanner = document.getElementById('active-banner');
  if (isWorking && s.active_run) {
    activeBanner.classList.add('visible');
    document.getElementById('active-id').textContent = s.active_run.id || '-';
    document.getElementById('active-source').textContent = s.active_run.commit ? (s.active_run.commit.substring(0, 10) + ' (' + s.active_run.source + ')') : (s.active_run.source || '-');
    document.getElementById('active-role').textContent = s.active_run.role || '-';
    document.getElementById('active-elapsed').textContent = formatDur(s.active_run.elapsed_s);
    document.getElementById('active-started').textContent = s.active_run.started ? timeAgo(s.active_run.started) : '-';
  } else {
    activeBanner.classList.remove('visible');
  }

  const cap = s.pool || {};
  const totalAllowed = cap.total_allowed != null ? cap.total_allowed : '-';
  const totalSize = cap.total_size != null ? cap.total_size : '-';
  const typeName = cap.type || 'workers';
  document.getElementById('metric-cap-val').textContent = totalAllowed + ' / ' + totalSize;
  document.getElementById('metric-cap-sub').textContent = 'Active ' + typeName + ' allowed across ' + (s.nodes ? s.nodes.length : 0) + ' node(s)';
  document.getElementById('nodes-summary-sub').textContent = totalAllowed + ' of ' + totalSize + ' ' + typeName + ' currently allowed by memory guards';

  document.getElementById('metric-queue-val').textContent = s.queued;
  document.getElementById('metric-queue-sub').textContent = s.queued === 0 ? 'No jobs waiting' : s.queued + ' waiting in FIFO queue';
  
  const mem = s.memory || {};
  document.getElementById('metric-mem-val').textContent = (mem.free_pct != null ? mem.free_pct + '%' : '-') + ' Free';
  document.getElementById('metric-mem-sub').textContent = 'Pressure: ' + (mem.pressure || 'normal') + (mem.withheld ? ' (' + mem.withheld + ' withheld)' : '');

  const nodesTbody = document.getElementById('nodes-tbody');
  if (s.nodes && s.nodes.length) {
    nodesTbody.innerHTML = s.nodes.map(n => {
      const isOk = n.ok !== false || !!n.paused;  // a paused node is reachable, it only takes no tests: PAUSED shows in the status column
      let memInfo = n.memory ? (n.memory.free_pct != null ? n.memory.free_pct + '% free (' + (n.memory.pressure || 'normal') + ')' + loadInfo(n.memory) : loadInfo(n.memory)) : (n.note ? n.note : n.battery != null ? 'battery ' + n.battery + ' %' : '');
      if (n.paused && n.note && memInfo !== n.note) memInfo = n.note + ' | ' + memInfo;
      const attrs = ' data-node="' + escapeHtml(n.key) + '" data-role="' + escapeHtml(n.role) + '" data-label="' + escapeHtml(n.label) + '"';
      const pauseBtn = !(n.pausable && dfCanPause(s.auth)) ? '' : n.paused ? '<button class="btn"' + attrs + ' onclick="resumeNode(this)">Resume</button>' : '<button class="btn"' + attrs + ' onclick="pauseNode(this)">Pause</button>';
      return '<tr>' +
        '<td><strong>' + escapeHtml(n.label) + '</strong></td>' +
        '<td class="mono">' + escapeHtml(n.url) + '</td>' +
        '<td><span class="badge ' + (isOk ? 'badge-online' : 'badge-offline') + '"><span class="dot"></span>' + (isOk ? 'ONLINE' : 'OFFLINE') + '</span></td>' +
        '<td>' + (function () { const red = Number.isInteger(n.size) && Number.isInteger(n.allowed) && n.allowed >= 0 && n.allowed < n.size; return (red ? n.allowed : (n.size != null ? n.size : '-')) + (red ? ' <span class="card-subtitle" title="Auto-tuned: the memory guard holds ' + (n.size - n.allowed) + ' back">(auto -' + (n.size - n.allowed) + ')</span>' : ''); })() +
          (n.running != null ? '<br><span class="card-subtitle">' + (function () { const cap = (Number.isInteger(n.size) && Number.isInteger(n.allowed) && n.allowed >= 0 && n.allowed < n.size) ? n.allowed : n.size; return Number.isInteger(cap) && cap > 0 && n.running <= cap ? n.running + ' of ' + cap : n.running; })() + ' running</span>' : '') + '</td>' +
        '<td>' + (n.phase === 'PAUSED' ? '<span class="badge badge-paused"><span class="dot"></span>PAUSED</span>'
          : n.phase === 'COOLDOWN' ? '<span class="badge badge-discharging"><span class="dot"></span>COOLDOWN (' + (((n.memory || {}).load || {}).release ? 'release' : 'load') + ')</span>'
          : n.phase === 'CHARGING' ? '<span class="badge badge-charging"><span class="dot"></span>CHARGING</span>'
          : n.phase === 'DISCHARGING' ? '<span class="badge badge-discharging"><span class="dot"></span>DISCHARGING</span>'
          : n.busy ? '<span class="badge badge-working"><span class="dot"></span>BUSY</span>' : '<span class="badge badge-idle">IDLE</span>') + '</td>' +
        '<td class="card-subtitle">' + escapeHtml(memInfo) + '</td>' +
        '<td>' + pauseBtn + '</td>' +
      '</tr>';
    }).join('');
  } else {
    nodesTbody.innerHTML = '<tr><td colspan="7" class="empty-state">No worker nodes registered</td></tr>';
  }

  const runsTbody = document.getElementById('runs-tbody');
  if (s.recent_runs && s.recent_runs.length) {
    runsTbody.innerHTML = s.recent_runs.map(r => {
      const st = r.status || 'unknown';
      let badgeClass = 'badge-cancelled';
      if (st === 'passed' || st === 'done') badgeClass = 'badge-passed';
      else if (st === 'failed') badgeClass = 'badge-failed';
      else if (st === 'error') badgeClass = 'badge-error';
      else if (st === 'timeout') badgeClass = 'badge-timeout';
      
      const commitTxt = r.commit ? r.commit.substring(0, 10) : (r.content ? r.content.substring(0, 10) + ' (upload)' : '-');
      const timeStr = r.finished ? timeAgo(r.finished) : (r.queued ? timeAgo(r.queued) : '-');
      
      return '<tr>' +
        '<td class="mono"><strong>' + escapeHtml(r.id) + '</strong></td>' +
        '<td><span class="badge ' + badgeClass + '">' + escapeHtml(st) + '</span></td>' +
        '<td class="mono">' + escapeHtml(commitTxt) + '</td>' +
        '<td>' + escapeHtml(r.role || '-') + '</td>' +
        '<td>' + formatDur(r.duration) + '</td>' +
        '<td class="card-subtitle">' + escapeHtml(timeStr) + '</td>' +
      '</tr>';
    }).join('');
  } else {
    runsTbody.innerHTML = '<tr><td colspan="6" class="empty-state">No recent runs recorded</td></tr>';
  }

  const errorList = document.getElementById('error-list');
  if (s.errors && s.errors.length) {
    errorList.innerHTML = s.errors.map(e => {
      const isWarn = e.level === 'warn';
      return '<div class="error-item ' + (isWarn ? 'warn' : '') + '">' +
        '<div class="error-item-meta">' +
          '<span class="badge ' + (isWarn ? 'badge-warn' : 'badge-error') + '">' + escapeHtml(e.level || 'ERROR') + '</span>' +
          '<span>' + escapeHtml(e.iso || '') + '</span>' +
          (e.run_id ? '<span class="mono">Run: ' + escapeHtml(e.run_id) + '</span>' : '') +
        '</div>' +
        '<div class="error-item-msg">' + escapeHtml(e.message) + '</div>' +
        (e.details ? '<div class="card-subtitle mono" style="margin-top:0.25rem;">' + escapeHtml(e.details) + '</div>' : '') +
      '</div>';
    }).join('');
  } else {
    errorList.innerHTML = '<div class="empty-state">&#10003; No recent errors recorded. All systems healthy.</div>';
  }
}

async function fetchState() {
  try {
    const res = await fetch('/v1/ui-state');
    if (res.ok) {
      const data = await res.json();
      render(data);
    }
  } catch (err) {
    console.warn('UI update failed:', err);
  }
}

// Per-node pause (README "Pausing a node"): the buttons exist only for a signed-in administrator (state.auth, README "Signing in");
// the call carries the session cookie and the X-Requested-With header (dfPauseCall), never a key.
function nodeCall(method, node, role, body) {
  const device = role === 'device';
  const url = device ? '/v1/device/pause' + (method === 'DELETE' ? '?device=' + encodeURIComponent(node) : '') : '/v1/nodes/pause' + (method === 'DELETE' ? '?node=' + encodeURIComponent(node) : '');
  const payload = body ? (device ? { device: node, minutes: body.minutes, reason: body.reason } : { node: node, minutes: body.minutes, reason: body.reason }) : null;
  return dfPauseCall(method, url, payload);
}

function pauseNode(el) {
  const minutes = prompt('Pause ' + el.dataset.label + ' for how many minutes? (1 to 1440)', '60');
  if (minutes === null) return;
  const reason = prompt('Reason:', 'manual use');
  if (reason === null) return;
  nodeCall('POST', el.dataset.node, el.dataset.role, { minutes: Number(minutes), reason: reason });
}

function resumeNode(el) {
  if (confirm('Resume ' + el.dataset.label + '?')) nodeCall('DELETE', el.dataset.node, el.dataset.role, null);
}

function toggleRefresh() {
  refreshing = !refreshing;
  const btn = document.getElementById('refresh-toggle-btn');
  const label = document.getElementById('refresh-label');
  const pulse = document.getElementById('refresh-pulse');
  btn.textContent = refreshing ? 'Pause' : 'Resume';
  label.textContent = refreshing ? 'Auto-refresh (2s)' : 'Auto-refresh paused';
  pulse.style.background = refreshing ? 'var(--green)' : 'var(--amber)';
}

setInterval(() => {
  if (state && state.active_run && state.status === 'working') {
    state.active_run.elapsed_s = (state.active_run.elapsed_s || 0) + 1;
    const el = document.getElementById('active-elapsed');
    if (el) el.textContent = formatDur(state.active_run.elapsed_s);
    const sub = document.getElementById('metric-status-sub');
    if (sub) sub.textContent = 'Run ' + (state.active_run.id || '').substring(0, 8) + ' (' + formatDur(state.active_run.elapsed_s) + ')';
  }
}, 1000);

setInterval(() => {
  if (refreshing) fetchState();
}, 2500);

document.addEventListener('DOMContentLoaded', () => {
  render(state);
});
</script>
</body>
</html>
"""


def pause_button(n, auth=None):
    """The node row's Pause / Resume button ("" for a node that cannot be paused, and for anybody but a signed-in administrator, state["auth"]);
    the page's script asks for minutes and reason and calls with the session cookie."""
    if not n.get("pausable") or not (auth or {}).get("admin"):
        return ""
    attrs = f'data-node="{html.escape(str(n.get("key", "")))}" data-role="{html.escape(str(n.get("role", "")))}" data-label="{html.escape(str(n.get("label", "")))}"'
    if n.get("paused"):
        return f'<button class="btn" {attrs} onclick="resumeNode(this)">Resume</button>'
    return f'<button class="btn" {attrs} onclick="pauseNode(this)">Pause</button>'


def render_nodes_rows(nodes, auth=None):
    """The dashboard's node table rows (HTML); `auth` is state["auth"] (the Pause / Resume buttons only for an administrator)."""
    nodes_html = []
    for n in nodes:
        is_ok = n.get("ok") is not False or bool(n.get("paused"))  # a paused node is reachable; PAUSED shows in the status column
        mem_info = ""
        load_info = memory_guard.load_text(n.get("memory"))  # shown also when the memory cannot be read or its guard is off
        if n.get("memory") and (n["memory"].get("free_pct") is not None or load_info):
            free = n["memory"].get("free_pct")
            mem_info = "; ".join(t for t in (f"{free}% free ({n['memory'].get('pressure', 'normal')})" if free is not None else "", load_info) if t)
        elif n.get("note"):
            mem_info = n["note"]
        elif n.get("battery") is not None:
            mem_info = f"battery {n['battery']} %"
        if n.get("paused") and n.get("note") and mem_info != n["note"]:
            mem_info = f"{n['note']} | {mem_info}"
        nodes_html.append(
            f'<tr><td><strong>{html.escape(n.get("label", ""))}</strong></td>'
            f'<td class="mono">{html.escape(n.get("url", ""))}</td>'
            f'<td><span class="badge {"badge-online" if is_ok else "badge-offline"}"><span class="dot"></span>{"ONLINE" if is_ok else "OFFLINE"}</span></td>'
            f'<td>{capacity_cell(n)}</td>'
            f'<td>{status_badge(n)}</td>'
            f'<td class="card-subtitle">{html.escape(mem_info)}</td>'
            f'<td>{pause_button(n, auth)}</td></tr>'
        )
    return "".join(nodes_html) if nodes_html else '<tr><td colspan="7" class="empty-state">No nodes registered</td></tr>'


def render_ui_html(state):
    nodes_rows = render_nodes_rows(state.get("nodes", []), state.get("auth"))

    runs_html = []
    for r in state.get("recent_runs", []):
        st = r.get("status", "unknown")
        cls = "badge-passed" if st in ("passed", "done") else ("badge-failed" if st == "failed" else ("badge-error" if st == "error" else ("badge-timeout" if st == "timeout" else "badge-cancelled")))
        commit_txt = r.get("commit", "")[:10] if r.get("commit") else (r.get("content", "")[:10] + " (upload)" if r.get("content") else "-")
        dur_txt = f"{r['duration']}s" if "duration" in r else "-"
        finished_str = time.strftime("%H:%M:%S", time.localtime(r["finished"])) if r.get("finished") else "-"
        runs_html.append(
            f'<tr><td class="mono"><strong>{html.escape(r.get("id", ""))}</strong></td>'
            f'<td><span class="badge {cls}">{html.escape(st)}</span></td>'
            f'<td class="mono">{html.escape(commit_txt)}</td>'
            f'<td>{html.escape(r.get("role", "-"))}</td>'
            f'<td>{dur_txt}</td>'
            f'<td class="card-subtitle">{finished_str}</td></tr>'
        )
    runs_rows = "".join(runs_html) if runs_html else '<tr><td colspan="6" class="empty-state">No recent runs</td></tr>'

    errs_html = []
    for e in state.get("errors", []):
        is_warn = e.get("level") == "warn"
        cls = "warn" if is_warn else ""
        badge_cls = "badge-warn" if is_warn else "badge-error"
        errs_html.append(
            f'<div class="error-item {cls}">'
            f'<div class="error-item-meta"><span class="badge {badge_cls}">{html.escape(e.get("level", "ERROR"))}</span>'
            f'<span>{html.escape(e.get("iso", ""))}</span>'
            f'{"<span class=\"mono\">Run: " + html.escape(e["run_id"]) + "</span>" if e.get("run_id") else ""}'
            f'</div>'
            f'<div class="error-item-msg">{html.escape(e.get("message", ""))}</div>'
            f'{"<div class=\"card-subtitle mono\" style=\"margin-top:0.25rem;\">" + html.escape(e["details"]) + "</div>" if e.get("details") else ""}'
            f'</div>'
        )
    errs_rows = "".join(errs_html) if errs_html else '<div class="empty-state">&#10003; No recent errors recorded. All systems healthy.</div>'

    is_working = state.get("status") == "working"
    status_text = "WORKING" if is_working else ("QUEUED" if state.get("queued", 0) > 0 else "IDLE")
    status_sub = f"Run {state['active_run']['id'][:8]}" if (is_working and state.get("active_run")) else ("All systems idle" if state.get("queued", 0) == 0 else f"{state['queued']} in queue")
    cap = state.get("pool", {})
    cap_text = f"{cap.get('total_allowed', '-') } / {cap.get('total_size', '-')}"
    cap_sub = f"Active {cap.get('type', 'workers')} allowed across {len(state.get('nodes', []))} node(s)"
    nodes_sub = f"{cap.get('total_allowed', '-')} of {cap.get('total_size', '-')} {cap.get('type', 'workers')} allowed"
    mem = state.get("memory", {})
    mem_text = f"{mem.get('free_pct', '-')}% Free"
    mem_sub = f"Pressure: {mem.get('pressure', 'normal')}"
    active_run = state.get("active_run") or {}

    state_json = json.dumps(state).replace("</", "<\\/")

    out = UI_HTML_TEMPLATE
    replacements = {
        "__TITLE__": html.escape(state.get("title", "Pool Service")),
        "__FAVICON__": df_favicon.link(),
        "__LABEL__": html.escape(state.get("label", "")),
        "__MODE__": html.escape(state.get("mode", "").upper()),
        "__MODE_BADGE__": "badge-coordinator" if state.get("mode") == "coordinator" else "badge-worker",
        "__SERVER_TIME__": html.escape(state.get("server_time", "")),
        "__AUTH_BAR__": df_oidc.auth_bar_html(state.get("auth")),
        "__METRIC_STATUS_VAL__": status_text,
        "__METRIC_STATUS_SUB__": status_sub,
        "__METRIC_CAP_VAL__": cap_text,
        "__METRIC_CAP_SUB__": cap_sub,
        "__METRIC_QUEUE_VAL__": str(state.get("queued", 0)),
        "__METRIC_QUEUE_SUB__": "No jobs waiting" if state.get("queued", 0) == 0 else f"{state.get('queued')} waiting in FIFO queue",
        "__METRIC_MEM_VAL__": mem_text,
        "__METRIC_MEM_SUB__": mem_sub,
        "__STAT_UPTIME__": f"{state.get('uptime_s', 0)}s",
        "__STAT_RATE__": html.escape(state.get("success_rate", "-")),
        "__STAT_DUR__": f"{state.get('avg_duration_s', 0)}s" if state.get("avg_duration_s") else "-",
        "__STAT_MEMO__": f"{state.get('memo_count', 0)} keys",
        "__STAT_PROC__": f"PID {state.get('pid', '-')} • {state.get('python', '')}",
        "__ACTIVE_BANNER_VIS__": "visible" if is_working else "",
        "__ACTIVE_ID__": html.escape(active_run.get("id", "-")),
        "__ACTIVE_ELAPSED__": f"{active_run.get('elapsed_s', 0)}s",
        "__ACTIVE_SOURCE__": html.escape(active_run.get("commit", "")[:10] or active_run.get("source", "-")),
        "__ACTIVE_ROLE__": html.escape(active_run.get("role", "-")),
        "__ACTIVE_STARTED__": html.escape(str(active_run.get("started", "-"))),
        "__NODES_SUMMARY_SUB__": nodes_sub,
        "__NODES_ROWS__": nodes_rows,
        "__RUNS_ROWS__": runs_rows,
        "__ERRS_ROWS__": errs_rows,
        "__OIDC_JS__": df_oidc.DASHBOARD_JS,
        "__INITIAL_STATE__": state_json
    }
    for k, v in replacements.items():
        out = out.replace(k, v)
    return out


# --- HTTP ---------------------------------------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "df-ios-pool"
    protocol_version = "HTTP/1.1"
    # Seconds a socket read may wait (StreamRequestHandler applies it): an idle or stalled client no longer holds a thread for good
    timeout = 60

    def log_message(self, fmt, *args):  # never log headers or bodies (the key is in a header)
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def send_json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_raw(self, status, headers, body):
        self.send_response(status)
        names = {name.lower() for name, _value in headers}
        for name, value in headers:
            self.send_header(name, value)
        if "content-length" not in names:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self, allow_session=False):
        """The key entry of the request's bearer key. With allow_session (the pause endpoints) and no Authorization header, a signed-in
        administrator's session cookie counts instead (df_oidc.Oidc.pause_entry: admin, Origin and X-Requested-With checked)."""
        if allow_session and OIDC.active and not self.headers.get("Authorization"):
            entry, refused = OIDC.pause_entry(self.headers)
            if entry:
                return entry
            self.send_json(refused[0], {"error": refused[1], "detail": refused[2]})
            return None
        entry = authenticate(self.headers.get("Authorization"), load_keys(CONFIG["keys"]))
        if entry is None:
            time.sleep(1)  # slows guessing
            self.send_json(401, {"error": "unauthorized"})
        return entry

    def do_GET(self):
        try:
            path = self.path.split("?")[0]
            oidc_answer = df_oidc.route(OIDC, self.path, self.headers)
            if oidc_answer:
                return self.send_raw(*oidc_answer)
            local_answer = df_localauth.route(LOCAL, OIDC, "GET", self.path, self.headers, None, self.client_address[0])
            if local_answer:
                return self.send_raw(*local_answer)
            icon = df_favicon.route(path)  # the project's own icon, when the favicon setting names a file: no key, like the dashboard
            if icon:
                return self.send_raw(*icon)
            if path in ("/", "/ui", "/ui/", "/index.html"):
                state = dict(build_ui_state(), auth=OIDC.me(self.headers.get("Cookie")))
                html_body = render_ui_html(state).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_body)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(html_body)
                return
            if path in ("/v1/ui-state", "/ui/state"):
                return self.send_json(200, dict(build_ui_state(), auth=OIDC.me(self.headers.get("Cookie"))))
            if path == "/v1/health":
                health = {"ok": True, "busy": _state["run"] is not None, "running": running_count(), "queued": len(_queue),
                          "mode": "device" if CONFIG["device"] else "coordinator" if CONFIG["dispatch_hosts"] else "worker", "memory": GUARD.snapshot()}
                if CONFIG["dispatch_hosts"]:
                    health["paused_nodes"] = load_node_pauses()
                if CONFIG["device"]:
                    health["device"] = probe_device(watch=_state["run"] is None)  # the charge watch only between runs
                return self.send_json(200, health)
            if not self.authorized():
                return
            lookup = re.fullmatch(r"/v1/results/([0-9a-f]{64})", path)
            if lookup:
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                coverage = (query.get("coverage") or ["NO"])[0]
                skip = [x for x in (query.get("skip") or [""])[0].split(",") if x]
                if coverage not in ("YES", "NO"):
                    return self.send_json(400, {"error": "invalid-environment"})
                return self.send_json(200, lookup_state(lookup.group(1), coverage, skip))
            m = re.fullmatch(r"/v1/runs/([0-9a-f]{12})(/log|/results)?", path)
            if not m or not os.path.isdir(run_dir(m.group(1))):
                return self.send_json(404, {"error": "not-found"})
            rd = run_dir(m.group(1))
            if m.group(2) == "/log":
                offset = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("offset")
                if offset is None:
                    return self.send_file(os.path.join(rd, "log"), "text/plain")
                # a scrolling read: only the bytes after offset, and the log's current size (the next offset), so a poll shows a live log
                try:
                    start = max(0, int(offset[0]))
                except ValueError:
                    return self.send_json(400, {"error": "invalid-offset"})
                try:
                    with open(os.path.join(rd, "log"), "rb") as f:
                        f.seek(0, os.SEEK_END)
                        size = f.tell()
                        f.seek(min(start, size))
                        data = f.read(1 << 20)
                except OSError:
                    data, size = b"", 0
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Log-Offset", str(min(start, size) + len(data)))
                self.send_header("X-Log-Size", str(size))
                self.end_headers()
                self.wfile.write(data)
                return
            if m.group(2) == "/results":
                tmp = tempfile.NamedTemporaryFile(suffix=".tgz", delete=False)
                tmp.close()
                with tarfile.open(tmp.name, "w:gz") as tar:
                    tar.add(os.path.join(rd, "results"), arcname="results")
                try:
                    return self.send_file(tmp.name, "application/gzip")
                finally:
                    os.unlink(tmp.name)
            with open(os.path.join(rd, "status.json"), encoding="utf-8") as f:
                status = json.load(f)
            if status.get("status") == "queued":
                status["position"] = queue_position(m.group(1))
            tail = tail_state(m.group(1))
            if tail is not None:
                status["tail"] = tail
            try:
                with open(os.path.join(rd, "log"), "rb") as f:
                    status["log_tail"] = f.read()[-3000:].decode("utf-8", "replace")
            except OSError:
                status["log_tail"] = ""
            return self.send_json(200, status)
        except Exception as error:
            self.send_json(500, {"error": "server-error", "detail": str(error)[:200]})

    def send_file(self, path, content_type):
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_pause(self, method):
        """POST /v1/device/pause {minutes, reason} and DELETE /v1/device/pause (README "Pausing the phone"). On the device worker: key role
        "coordinator" only (its one key, the coordinator's). On the coordinator: key role "upload" (PAUSE_ROLES), forwarded to the worker with the
        coordinator's own key; the caller's key id is recorded as "by"."""
        entry = self.authorized(allow_session=True)
        if not entry:
            return
        try:
            if CONFIG["device"]:
                if entry.get("role") != "coordinator":
                    raise Refused(403, "forbidden", "only the coordinator's key may pause the phone")
            elif CONFIG["dispatch_hosts"] and device_configured():
                if entry.get("role") not in PAUSE_ROLES:
                    raise Refused(403, "forbidden", "this key may not pause the phone")
            else:
                raise Refused(404, "no-device-lane", "this service has no device lane")
            body = None
            if method == "POST":
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > MAX_BODY:
                    raise Refused(413, "invalid-body")
                try:
                    body = json.loads(self.rfile.read(length)) if length > 0 else {}
                except ValueError:
                    raise Refused(400, "invalid-json")
                minutes, reason = parse_pause_request(body)
            phone = None
            if not CONFIG["device"]:
                # coordinator: which phone, named in the body (POST) or the query (DELETE); no name is fine with exactly one phone
                asked = (body or {}).get("device") if method == "POST" else (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("device") or [""])[0]
                phone = find_phone(asked if isinstance(asked, str) else "")
                if phone is None:
                    names = ", ".join(p["name"] for p in phones())
                    raise Refused(400, "unknown-device" if asked else "device-required", f"name the phone ({names})")
            if CONFIG["device"]:
                if method == "POST":
                    pause = set_pause(minutes, reason, body.get("by") or entry.get("id"))
                    return self.send_json(200, {"paused": pause, "text": pause_text(pause)})
                return self.send_json(200, {"paused": None, "was_paused": clear_pause()})
            # coordinator: forward, and forget the cached answer so the dashboard and the next run see the change at once
            try:
                status, answer = device_call(phone, method, "/v1/device/pause", body=None if body is None else {"minutes": minutes, "reason": reason, "by": entry.get("id")})
            except (OSError, urllib.error.URLError, ValueError):
                raise Refused(502, "device-worker-unreachable", "the device worker did not answer")
            reset_device_cache()
            return self.send_json(status, answer)
        except Refused as refused:
            return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})

    def handle_node_pause(self, method):
        """POST /v1/nodes/pause {node, minutes, reason} and DELETE /v1/nodes/pause?node=<node> (README "Pausing a node"): a dispatch host of the
        coordinator gets no new tests from the next dispatch on. Authorized exactly like the phone's pause: coordinator only, key role "upload"
        (PAUSE_ROLES). The phone is paused with /v1/device/pause."""
        entry = self.authorized(allow_session=True)
        if not entry:
            return
        try:
            if not CONFIG["dispatch_hosts"] or CONFIG["device"]:
                raise Refused(404, "not-a-coordinator", "only the coordinator pauses nodes")
            if entry.get("role") not in PAUSE_ROLES:
                raise Refused(403, "forbidden", "this key may not pause a node")
            body = {}
            if method == "POST":
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > MAX_BODY:
                    raise Refused(413, "invalid-body")
                try:
                    body = json.loads(self.rfile.read(length)) if length > 0 else {}
                except ValueError:
                    raise Refused(400, "invalid-json")
                if not isinstance(body, dict):
                    raise Refused(400, "invalid", "body must be an object")
                node = body.get("node")
            else:
                node = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("node") or [""])[0]
            if node == "device" or find_phone(node):
                raise Refused(400, "use-device-pause", "the phone is paused with /v1/device/pause")
            if not isinstance(node, str) or node not in dispatch_targets():
                raise Refused(404, "unknown-node", "no such dispatch host")
            if method == "POST":
                minutes, reason = parse_pause_request(body)
                pause = set_node_pause(node, minutes, reason, entry.get("id"))
                return self.send_json(200, {"node": node, "paused": pause, "text": pause_text(pause)})
            return self.send_json(200, {"node": node, "paused": None, "was_paused": clear_node_pause(node, entry.get("id"))})
        except Refused as refused:
            return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})

    def do_DELETE(self):
        try:
            if self.path.split("?")[0] == "/v1/nodes/pause":
                return self.handle_node_pause("DELETE")
            if self.path.split("?")[0] == "/v1/device/pause":
                return self.handle_pause("DELETE")
            entry = self.authorized()
            if not entry:
                return
            m = re.fullmatch(r"/v1/runs/([0-9a-f]{12})", self.path.split("?")[0])
            if not m:
                return self.send_json(404, {"error": "not-found"})
            return self.send_json(200, {"status": cancel_run(m.group(1), entry.get("id"))})
        except Refused as refused:
            return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})
        except Exception as error:
            self.send_json(500, {"error": "server-error", "detail": str(error)[:200]})

    def handle_upload(self):
        """POST /v1/uploads: the tree of a commit from a hook (key role "upload") or a CI branch build (role "branch"); its UI tests
        (unit=1: and its unit tests) run across the pool."""
        entry = self.authorized()
        if not entry:
            return
        if entry.get("role") not in ("upload", "branch") or not CONFIG["dispatch_hosts"]:
            return self.send_json(403, {"error": "forbidden", "detail": "this key may not upload, or this is not the coordinator"})
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        coverage = (query.get("coverage") or ["NO"])[0]
        skip = [x for x in (query.get("skip") or [""])[0].split(",") if x]
        unit = (query.get("unit") or ["0"])[0] == "1"
        use_paused = (query.get("use_paused_device") or ["0"])[0] == "1"
        if use_paused and entry.get("role") not in PAUSED_RUN_ROLES:
            return self.send_json(403, {"error": "paused-device-forbidden", "detail": "this key may not ask for the paused phone"})
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_UPLOAD:
            return self.send_json(413 if length > MAX_UPLOAD else 400, {"error": "invalid-body"})
        with _cv:
            if len(_queue) >= CONFIG["max_queue"]:
                return self.send_json(429, {"error": "queue-full", "detail": "too many runs are waiting"})
        os.makedirs(os.path.join(HOME, "runs"), exist_ok=True)  # a fresh state has none yet (install.sh makes it)
        up = tempfile.mkdtemp(prefix="upload-", dir=os.path.join(HOME, "runs"))
        keep = False
        try:
            archive = os.path.join(up, "tree.tgz")
            with open(archive, "wb") as f:
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise Refused(400, "invalid-body", "the upload ended early")
                    f.write(chunk)
                    left -= len(chunk)
            tree = os.path.join(up, "tree")
            os.makedirs(tree)
            try:
                unpack_upload(archive, tree)
            except (tarfile.TarError, OSError, EOFError) as error:
                raise Refused(400, "invalid-upload", str(error)[:200])
            os.unlink(archive)
            if coverage not in ("YES", "NO"):
                raise Refused(400, "invalid-environment", "coverage is not allowed")
            tests = available_tests(os.path.join(tree, TESTS_DIR))
            request = validate_dispatch_request({"commit": "0" * 40, "skip": skip, "coverage": coverage, "unit": unit, "use_paused_device": use_paused}, tests)
            if unit:
                tests = with_unit(tests)  # the unit tests: one more class of the run, as for a commit (POST /v1/runs "unit")
            content = ui_key_dir(tree)
            try:
                with open(os.path.join(tree, DEVICE_LABELS), encoding="utf-8") as f:
                    label_text = f.read()
            except OSError:
                label_text = ""
            kind, run_id = answer_or_plan(request, content, tests, entry.get("id"), labelled_classes(label_text, tests))
            if kind == "cached":
                return self.send_json(202, {"id": run_id, "content": content, "status": "passed", "cached": True})
            request.update(source="upload", upload_dir=tree, upload_root=up, commit=None)
            write_status(run_id, status="queued", content=content, role=entry.get("id"), queued=time.time(), source="upload")
            with _cv:
                _state["jobs"][run_id] = request
                _queue.append(run_id)
                position = len(_queue)
                _cv.notify()
            keep = True
            return self.send_json(202, {"id": run_id, "content": content, "status": "queued", "position": position})
        except Refused as refused:
            return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})
        finally:
            if not keep:
                shutil.rmtree(up, ignore_errors=True)

    def handle_tree(self):
        """POST /v1/trees: the coordinator's uploaded tree for a run on this worker (key role "coordinator"); returns {"tree": id}, which
        POST /v1/runs takes instead of a commit. The tree is unpacked as an upload is (files only, three paths, bounded) and runs like one."""
        entry = self.authorized()
        if not entry:
            return
        if entry.get("role") != "coordinator" or CONFIG["dispatch_hosts"]:
            return self.send_json(403, {"error": "forbidden", "detail": "this key may not upload trees, or this is the coordinator"})
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_UPLOAD:
            return self.send_json(413 if length > MAX_UPLOAD else 400, {"error": "invalid-body"})
        prune_trees()
        tree_id = uuid.uuid4().hex[:12]
        root = os.path.join(trees_dir(), tree_id)
        os.makedirs(root)
        try:
            archive = os.path.join(root, "tree.tgz")
            with open(archive, "wb") as f:
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise Refused(400, "invalid-body", "the upload ended early")
                    f.write(chunk)
                    left -= len(chunk)
            os.makedirs(os.path.join(root, "tree"))
            try:
                unpack_upload(archive, os.path.join(root, "tree"))
            except (tarfile.TarError, OSError, EOFError) as error:
                raise Refused(400, "invalid-upload", str(error)[:200])
            os.unlink(archive)
            return self.send_json(201, {"tree": tree_id})
        except Refused as refused:
            shutil.rmtree(root, ignore_errors=True)
            return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})
        except Exception:
            shutil.rmtree(root, ignore_errors=True)
            raise

    def tree_request(self, body, entry):
        """The run request of an uploaded tree (worker, key role "coordinator"): validated against the tests of that tree."""
        if entry.get("role") != "coordinator" or CONFIG["dispatch_hosts"]:
            raise Refused(403, "forbidden", "this key may not run a tree, or this is the coordinator")
        tree_id = body.get("tree")
        if not isinstance(tree_id, str) or not RUN_ID.fullmatch(tree_id) or not os.path.isdir(os.path.join(trees_dir(), tree_id, "tree")):
            raise Refused(400, "unknown-tree", "upload the tree first (POST /v1/trees)")
        root = os.path.join(trees_dir(), tree_id)
        tests = available_tests(os.path.join(root, "tree", TESTS_DIR))
        request = validate_device_request(body, tests) if CONFIG["device"] else validate_request(dict(body, commit="0" * 40), with_unit(tests))
        request.update(source="upload", upload_dir=os.path.join(root, "tree"), upload_root=root, commit=None)
        return request

    def do_POST(self):
        try:
            if self.path.split("?")[0] == "/local/login":  # the break-glass sign-in's form (README "Break-glass local sign-in")
                answer = df_localauth.route(LOCAL, OIDC, "POST", self.path, self.headers, df_localauth.read_limited(self.headers, self.rfile) if LOCAL.enabled else None,
                                            self.client_address[0])
                return self.send_raw(*answer)
            if self.path.split("?")[0] == "/v1/uploads":
                return self.handle_upload()
            if self.path.split("?")[0] == "/v1/trees":
                return self.handle_tree()
            if self.path.split("?")[0] == "/v1/device/pause":
                return self.handle_pause("POST")
            if self.path.split("?")[0] == "/v1/nodes/pause":
                return self.handle_node_pause("POST")
            tail_path = re.fullmatch(r"/v1/runs/([0-9a-f]{12})/tail", self.path.split("?")[0])
            if tail_path:
                entry = self.authorized()
                if not entry:
                    return
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length <= 0 or length > MAX_BODY:
                    return self.send_json(413 if length > MAX_BODY else 400, {"error": "invalid-body"})
                try:
                    body = json.loads(self.rfile.read(length))
                except ValueError:
                    return self.send_json(400, {"error": "invalid-json"})
                try:
                    return self.send_json(200, add_tail(tail_path.group(1), entry.get("id"), body))
                except Refused as refused:
                    return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})
            if self.path.split("?")[0] != "/v1/runs":
                return self.send_json(404, {"error": "not-found"})
            entry = self.authorized()
            if not entry:
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_BODY:
                return self.send_json(413 if length > MAX_BODY else 400, {"error": "invalid-body"})
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                return self.send_json(400, {"error": "invalid-json"})
            if entry.get("role") not in ("commit", "coordinator", "branch"):
                return self.send_json(403, {"error": "forbidden", "detail": "this key may not start runs"})
            try:
                if isinstance(body, dict) and "tree" in body:
                    request = self.tree_request(body, entry)
                    run_id = uuid.uuid4().hex[:12]
                    os.makedirs(run_dir(run_id), exist_ok=True)
                    write_status(run_id, status="queued", role=entry.get("id"), queued=time.time(), source="tree")
                    save_request(run_id, request)
                    with _cv:
                        if len(_queue) >= CONFIG["max_queue"]:
                            raise Refused(429, "queue-full", "too many runs are waiting")
                        _state["jobs"][run_id] = request
                        _queue.append(run_id)
                        position = len(_queue)
                        _cv.notify()
                    return self.send_json(202, {"id": run_id, "status": "queued", "position": position})
                if CONFIG["device"]:
                    raise Refused(400, "tree-required", "the device worker runs trees its coordinator sends, never a commit")
                commit = body.get("commit") if isinstance(body, dict) else None
                if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
                    raise Refused(400, "invalid-commit", "a full 40-character lowercase commit id is required")
                with _cv:
                    if len(_queue) >= CONFIG["max_queue"]:
                        raise Refused(429, "queue-full", "too many runs are waiting")
                bare = os.path.join(HOME, "repo.git")
                ensure_commit_on_main(commit, bare)
                # the tests of THIS commit, read from the repository, not from anything the caller sent
                tree = tempfile.mkdtemp(prefix="df-ios-tests-")
                try:
                    listing = git(["-C", bare, "ls-tree", "-r", "--name-only", commit, TESTS_DIR + "/"]).stdout.split("\n")
                    for file in listing:
                        if fnmatch.fnmatch(os.path.basename(file), TESTS_PATTERN):
                            content = git(["-C", bare, "show", f"{commit}:{file}"]).stdout
                            with open(os.path.join(tree, os.path.basename(file)), "w", encoding="utf-8") as f:
                                f.write(content)
                    tests = available_tests(tree)
                finally:
                    shutil.rmtree(tree, ignore_errors=True)
                request = validate_dispatch_request(body, tests) if CONFIG["dispatch_hosts"] else validate_request(body, with_unit(tests))
                if request.get("use_paused_device") and entry.get("role") not in PAUSED_RUN_ROLES:
                    raise Refused(403, "paused-device-forbidden", "this key may not ask for the paused phone")
                if request.get("mode") == "dispatch":
                    if request["unit"]:
                        # the unit tests are one more class of the run: needed, memoized and reused like the UI classes
                        tests = with_unit(tests)
                        if request["classes"]:
                            request["classes"] = request["classes"] + [UNIT_CLASS]
                    # the stored passes of the same content answer, per class: only the classes without one run
                    labelled = labelled_classes(git(["-C", bare, "show", f"{commit}:{DEVICE_LABELS}"]).stdout if DEVICE_LABELS else "", tests)
                    kind, run_id = answer_or_plan(request, ui_key_commit(bare, commit), tests, entry.get("id"), labelled)
                    if kind == "cached":
                        return self.send_json(202, {"id": run_id, "status": "passed", "cached": True})
                else:
                    run_id = uuid.uuid4().hex[:12]
                    os.makedirs(run_dir(run_id), exist_ok=True)
                write_status(run_id, status="queued", commit=request["commit"], role=entry.get("id"), queued=time.time())
                if request.get("mode") != "dispatch":
                    save_request(run_id, request)
                with _cv:
                    if len(_queue) >= CONFIG["max_queue"]:
                        raise Refused(429, "queue-full", "too many runs are waiting")
                    _state["jobs"][run_id] = request
                    _queue.append(run_id)
                    position = len(_queue)  # its place in the queue (the running job is not counted)
                    _cv.notify()
                return self.send_json(202, {"id": run_id, "status": "queued", "position": position})
            except Refused as refused:
                return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})
        except Exception as error:
            self.send_json(500, {"error": "server-error", "detail": str(error)[:200]})


def make_server():
    host, _, port = CONFIG["listen"].rpartition(":")
    server = ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    if CONFIG["tls"]:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.maximum_version = ssl.TLSVersion.TLSv1_2  # macOS's own curl (LibreSSL 3.3) fails a TLS 1.3 handshake with an ECDSA certificate
        context.load_cert_chain(CONFIG["cert"], CONFIG["tls_key"])
        context.set_ecdh_curve("prime256v1")  # the system Python's LibreSSL 2.8 has no automatic curve choice: without it no ECDHE cipher is shared
        server.socket = context.wrap_socket(server.socket, server_side=True)
    elif host not in ("127.0.0.1", "localhost"):
        raise SystemExit("DF_IOS_TLS=0 is for loopback only")
    start_worker()
    if CONFIG["device"]:
        threading.Thread(target=phone_loop, daemon=True).start()
    memory_guard.start(GUARD, guard_file(), memory_sample)
    return server


def cli(argv):
    """Host commands for the device account (`sudo -u <device account> python3 <code dir>/ios_pool_service.py pause|resume|status`): they work on the
    worker's own state file, which the running worker reads within seconds, so the service need not be touched. Returns the exit code."""
    global HOME
    import argparse
    if "DF_IOS_HOME" not in os.environ and LEGACY_HOME_VAR not in os.environ:  # the device worker's state of the account running this
        support = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
        HOME = os.path.join(support, WORKER_DIR)
        if not os.path.isdir(HOME) and os.path.isdir(os.path.join(support, LEGACY_WORKER_DIR)):
            HOME = os.path.join(support, LEGACY_WORKER_DIR)
        CONFIG.clear()
        CONFIG.update(load_config())
    parser = argparse.ArgumentParser(prog="ios_pool_service.py", description="the iOS pool's phone: timed pause (README 'Pausing the phone')")
    sub = parser.add_subparsers(dest="command", required=True)
    pause = sub.add_parser("pause", help="take the phone out of CI for a while")
    pause.add_argument("--minutes", type=float, default=PAUSE_DEFAULT_MINUTES, help=f"default {PAUSE_DEFAULT_MINUTES}, at most {PAUSE_MAX_MINUTES}")
    pause.add_argument("--reason", default="manual use")
    sub.add_parser("resume", help="end the pause now")
    sub.add_parser("status", help="show the pause")
    args = parser.parse_args(argv)
    if args.command == "pause":
        try:
            minutes, reason = parse_pause_request({"minutes": args.minutes, "reason": args.reason})
        except Refused as refused:
            print(f"refused: {refused.detail or refused.error}", file=sys.stderr)
            return 2
        who = os.environ.get("SUDO_USER") or os.environ.get("USER") or "cli"
        print(pause_text(set_pause(minutes, reason, f"cli:{who}")))
        return 0
    if args.command == "resume":
        print("resumed" if clear_pause() else "was not paused")
        return 0
    active = load_pause()
    print(pause_text(active) + f" (by {active['by'] or '?'})" if active else "not paused")
    return 0


def load_favicon():
    """Validates and loads the dashboard's icon (the `favicon` setting, none by default); a bad file stops the service."""
    try:
        df_favicon.configure(CONFIG["favicon"])
    except df_favicon.ConfigError as error:
        raise SystemExit(f"df-ios-pool: configuration: {error}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "local-admin":  # sudo -u <account> python3 ios_pool_service.py local-admin add <name> (README "Break-glass local sign-in")
        sys.exit(df_localauth.cli(sys.argv[2:], os.path.join(HOME, df_localauth.DB_NAME), issuer=CONFIG["dashboard_title"]))
    if len(sys.argv) > 1:
        sys.exit(cli(sys.argv[1:]))
    missing = missing_project_settings()
    if missing:
        raise SystemExit(f"df-ios-pool: configuration: these keys name the project and have no default: {', '.join(missing)} (CONFIG.md)")
    load_favicon()
    os.makedirs(os.path.join(HOME, "runs"), exist_ok=True)
    srv = make_server()
    print(f"df-ios-pool listening on {CONFIG['listen']} (tls={CONFIG['tls']}, repo={CONFIG['repo']}, branch={CONFIG['branch']})", flush=True)

    def on_term(signum, frame):
        stop_for_shutdown()
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    srv.serve_forever()
