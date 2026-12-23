#!/usr/bin/env python3
"""HTTPS service that runs an Android app's emulator e2e tests (the `test_sources` of the configuration, by default
<project_dir>/app/src/androidTest) of a commit on a warm pool of headless emulators on a build Mac (emulator_pool.py), for callers
that must not be trusted with a shell: CI builds and git hooks. The sibling of the iOS pool service, with the same security model:

What a caller can ask: "run THESE e2e tests of THIS commit" (or, role "upload", of this uploaded tree). Nothing else:
  - the commit is fetched by the service itself with a read-only deploy key and must be an ancestor of origin/main (a leaked
    API key can only start runs of code that is already on main);
  - test names must exist in THAT commit's androidTest sources (read from the repository, not from the caller); sizes, names
    and runtimes are bounded; one run at a time, the others wait in a bounded queue; a time limit per run; the run's process
    group is killed on timeout or cancel; no shell.
  - keys: Authorization: Bearer <key>; the service keeps only SHA-256 hashes (the `keys` setting, JSON {"keys": [{"id", "role", "sha256"}]}),
    roles "commit" (start runs of commits on the configured branch), "upload" (the hooks: runs a developer's tree, which executes
    that developer's Gradle code as the unprivileged role account; give it only to someone with a shell on the build Mac) and
    "branch" (CI: both, runs of commits on the branch and uploads of another branch's tree). With the "branch" role any branch's
    Gradle code runs as the role account on the coordinator; the workers only ever get the built APKs.
Unit mode (README "Unit tests in the pool"): "unit": true (uploads: unit=1) adds the JVM unit and Robolectric tests as one more item,
the class AndroidUnitTests with the one test "all", run on the coordinator by a second Gradle build while the emulators run the e2e
tests (emulator_pool.py); memoized by content like a class, its JUnit and Kover XML (results/unit/, paths below the project directory) stored with it.
Results are memoized per test class under the content key of what the tests read (`key_scheme` plus the git object ids of the
`e2e_paths`) and the pool's environment (emulator, system image, AVD hardware): a later
request for the same content runs only the classes without a stored pass; when every class has one, nothing runs ("cached").

  POST /v1/runs            {"commit": "<40 hex>", "classes": ["JourneysE2eTest"], "skip": ["SignInE2eTest/closingTheSignInPageShowsTheButtons"], "unit": true}
                           -> 202 {"id", "status": "queued", "position"} | {"id", "status": "passed", "cached": true} | 429 queue-full
  POST /v1/uploads?skip=A/b,C&classes=D,E&unit=1   (role "upload" or "branch") body: tar.gz of the `e2e_paths` (the ones that exist)
                           -> 202 {"id", "content", "status"}; classes (optional) limits the run to those classes, as in /v1/runs
  GET  /v1/runs/<id>       status (queued + position, running, passed, failed, timeout, cancelled, error), exit code, end of the log
  GET  /v1/runs/<id>/log   the whole log; ?offset=N only the bytes after N (X-Log-Offset: the next offset)
  GET  /v1/runs/<id>/results   tar.gz: junit/TEST-<class>.xml, summary.json, logcat/ of failed tests (stored classes' reports included);
                           in unit mode also unit/ (the unit tests' JUnit and Kover XML under their paths below the project directory) and unit-gradle.log
  DELETE /v1/runs/<id>     cancel (only the key that started it)
  GET  /v1/results/<content>?skip=A/b   {"state": "passed|running|queued|failed|none", "id", "classes": [stored passes], "needed":
                           [the classes of the content, once seen]} (a client script asking whether a revision is already tested)
  GET  / or /ui            Web dashboard (unprotected): pool state, active run, connected emulators, memory, statistics, recent runs and error log
  GET  /v1/ui-state        JSON state of the UI dashboard (unprotected)
  GET  /v1/health          {"ok", "busy", "queued", "mode": "coordinator|worker", "label", "pool": {"size", "devices", "up", "allowed"}, "memory":
                           {"pressure", "level", "withheld", "allowed", ...}}  (no key; "allowed": the emulators that receive new tests,
                           memory_guard.py); a coordinator adds "workers": [{"label", "url", "ok", "busy", "size", "allowed"}] and
                           "emulators": {"size", "allowed"} over itself and the workers that answer
Pausing a phone (README "Pausing a phone"): a key of role "coordinator", and on the coordinator (the one entry point, which forwards to the
worker holding the phone with its own worker key) also "upload"; no other role may pause a phone:
  POST   /v1/phones/<adb serial>/pause  {"minutes": 1..1440 (default 60), "reason": "..."} -> 200 {"serial", "paused": {"until", "reason", "by"}}
  DELETE /v1/phones/<adb serial>/pause  -> 200 {"serial", "paused": null, "was_paused": bool}
                           404 for a serial that is no phone of this host (a coordinator forwards it to the worker whose /v1/health lists the
                           phone), 400 for an emulator or a bad duration; /v1/health pool.phones[*].paused is {"until", "reason", "by"} or null
Pausing a node (README "Pausing a node"), coordinator only, the same roles and key checks as a phone: a worker, or "local" (the coordinator's own
emulators), takes no new tests for a while (its running tests finish, its phones have their own pause):
  POST   /v1/nodes/<worker label | local>/pause  {"minutes": 1..1440 (default 60), "reason": "..."} -> 200 {"node", "paused": {"until", "reason", "by"}}
  DELETE /v1/nodes/<worker label | local>/pause  -> 200 {"node", "paused": null, "was_paused": bool}   (404 an unknown node, 400 on a worker-mode service)
Plugins (CONFIG.md "Plugins"): project-specific behaviour that is not a value (a project's release smoke role, for one) is a module in the
root-owned plugin_dir, named in the `plugins` setting, that registers extra key roles, routes, run executors and visibility rules
through PluginApi below; without configured plugins the service has none of it.
Coordinator and workers (README "Coordinator and workers"): with dispatch_hosts this service is the one entry point and every run
of it also feeds the emulators of those worker services (pool_workers.py, emulator_pool.py run). A worker takes, from a key of role
"coordinator" only (the coordinator's own key, in the coordinator's state dir), a session instead of a commit:
  POST /v1/runs            {"session": true, "classes": {"Class": "app.pkg.Class", ...}} -> 202 {"id", "status": "queued", "position"}
  POST /v1/runs/<id>/apks  a tar of exactly app.apk and test.apk (what the coordinator built; the test APK must instrument the app)
  POST /v1/runs/<id>/commands  {"slot": i, "test": "Class/test", "timeout": s} | {"slot": i, "action": "park" | "ready"} | {"done": true}
                           -> 202 {"seq"} (done: 200); GET /v1/runs/<id>/commands/<seq> -> {"done": false} | {"done": true, "status",
                           "seconds", "detail", "ok"}
  GET  /v1/runs/<id>       adds "session": {"slots": {"<i>": "up" | "parked" | ...}} and "allowed" (this Mac's memory guard); the
                           coordinator's poll is the session's keepalive
Only the key that started a session may send it APKs or commands; a coordinator refuses sessions, a worker never runs Gradle for one.
Run as an unprivileged role account (the installer); the code (and the SDK the emulators run) is root-owned.
"""
import collections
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
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
def _add_code_paths(here):
    """The pool's own modules sit next to this file; the shared modules in ../../shared (a checkout) or next to it (an installed copy)."""
    for d in (here, os.path.join(here, "..", "..", "shared")):
        d = os.path.abspath(d)
        if os.path.isdir(d) and d not in sys.path:
            sys.path.insert(0, d)


_add_code_paths(HERE)
import pool_config  # noqa: E402  (every setting with its default; the legacy names are in pool_config.legacy_compat())
import df_oidc  # noqa: E402  (the dashboard's OIDC sign-in, README "Signing in")
import df_localauth  # noqa: E402  (the break-glass local sign-in, README "Break-glass local sign-in")
import df_favicon  # noqa: E402  (the dashboard's optional icon, README "The dashboard's icon"; shared/df_favicon.py)

_C = pool_config.load_or_exit()
HOME = _C["state_dir"]
CONFIG = {
    "listen": _C["listen"],
    "cert": _C["cert"],
    "key": _C["tls_key"],
    "keys": _C["keys"],
    "repo": _C["repo"],
    "branch": _C["branch"],
    "ssh_key": _C["ssh_key"],  # "" = the service account's default ssh identity
    "timeout": _C["run_timeout"],
    "keep": _C["keep_runs"],
    "tls": _C["tls"],
    "fetch_timeout": _C["fetch_timeout"],
    "max_queue": _C["max_queue"],
    "memo_keep": _C["memo_keep"],
    "size": _C["pool_size"],
    # phones on USB (README "Phones on USB"): slots after the emulators, never held back by the memory guard
    "devices": [d for d in re.split(r"[\s,]+", " ".join(_C["usb_devices"]).strip()) if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", d)],
    "idle": _C["idle_stop"],
    # the runner: emulator_pool.py next to this file (root-owned); a test replaces it with a fake
    "runner": _C["runner"].split(),
    # the coordinator: the worker services ("label=https://host:8444 ..."), the coordinator's key for them and their pinned certificates
    "dispatch_hosts": _C["dispatch_hosts"].strip(),
    "worker_key_file": _C["worker_key_file"],
    "worker_cacert": _C["worker_cacert"],
    "label": _C["host_label"] or socket.gethostname().split(".")[0],
    # node_exporter's textfile for the phones' metrics (README "Phones on USB"; set by install.sh --metrics-file), "" = none
    "metrics_file": _C["metrics_file"].strip(),
    "metrics_prefix": _C["metrics_prefix"],
    # worker label -> serial of the phone sharing its battery (README "Power link"; the runner's Scheduler withholds the worker)
    "power_links": {str(k): str(v) for k, v in (_C["power_links"] or {}).items()},
    "title": _C["dashboard_title"],
    "favicon": _C["favicon"],
}
OIDC = df_oidc.Oidc.from_config(_C)
LOCAL = df_localauth.LocalAuth.from_config(_C, HOME)
MAX_BODY = 64 * 1024
MAX_APKS = 400 * 1024 * 1024
FQCN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,30}")
MAX_SIZE = 8
NAME = re.compile(r"[A-Za-z0-9_]+(/[A-Za-z0-9_]+)?")
COMMIT = re.compile(r"[0-9a-f]{40}")
RUN_ID = re.compile(r"[0-9a-f]{12}")
# what the tests read: the key of their content, and all an upload may hold (the alert rules: the unit tests' PinExpiryAlertTest)
E2E_PATHS = list(_C["e2e_paths"])
KEY_SCHEME = _C["key_scheme"]
TEST_SOURCES = _C["test_sources"]
MAX_UPLOAD = 100 * 1024 * 1024
UNIT_CLASS, UNIT_TEST = _C["unit_class"], "all"  # the unit mode's one item (emulator_pool.py UNIT_TEST)


def with_unit(tests):
    """The commit's e2e tests plus the unit mode's item."""
    return {**tests, UNIT_CLASS: [UNIT_TEST]}
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_UNPACKED = 400 * 1024 * 1024

_queue = collections.deque()
_cv = threading.Condition()
# pool_up starts True: emulators of an earlier instance of the service (a reinstall restarts it; the emulators run in sessions of their
# own) are stopped by the idle loop like any others
_state = {"run": None, "req": None, "jobs": {}, "proc": None, "cancelled": set(), "last_end": time.time(), "pool_up": True}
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

import emulator_pool  # noqa: E402  (discover_tests: the same parser the runner uses)
import memory_guard  # noqa: E402  (README "Memory guard": the runner reads its state file before each test)
import pool_workers  # noqa: E402  (the coordinator's health probe of its workers)

GUARD = memory_guard.MemoryGuard(size=CONFIG["size"], load=memory_guard.LoadGuard())  # with the host's load cooldown (README "Load cooldown")


def guard_file():
    return os.path.join(state_path(), "memory-guard.json")


def memory_sample(guard, step):
    """After each sample of the memory guard: while no run goes, the emulators it withholds are shut down (once per decision and run)."""
    allowed = guard.allowed()
    with _cv:
        idle = _state["run"] is None and not _queue
        mark = (allowed, _state["last_end"])
        due = idle and guard.withheld > 0 and _state.get("retired") != mark
        if due:
            _state["retired"] = mark
    if due:
        subprocess.run(CONFIG["runner"] + ["retire", str(allowed)], env=base_env(), capture_output=True, timeout=300)


class Refused(Exception):
    def __init__(self, status, error, detail=""):
        super().__init__(error)
        self.status, self.error, self.detail = status, error, detail


class PluginApi:
    """What a plugin's `register(api)` gets (CONFIG.md "Plugins"). The service's own functions are reached through it, so a plugin
    never imports this file. Everything a plugin registers is checked by the service's own request handling first: the key must
    exist, and a route is open to the roles it names only."""
    Refused = Refused

    def __init__(self):
        self.routes = {}       # "/v1/x" -> (roles, handler(request_handler, key_entry))
        self.executors = {}    # plugin name -> fn(run_id, request, run_dir) run on the worker thread for requests {"plugin": name, ...}
        self.visibility = []   # fn(run_id, key_entry, status_or_None) -> True | False | None (no opinion)
        self.read_limits = {}  # role -> detail: a key of this role may only read /v1/runs/<id>[/log|/results]

    def route(self, path, roles, handler):
        """POST `path` (exact) for keys of `roles`, answered by handler(request_handler, entry)."""
        if not re.fullmatch(r"/v1/[a-z0-9/_-]{1,60}", path) or path in ("/v1/runs", "/v1/uploads") or path in self.routes:
            raise ValueError(f"plugin route {path!r} is not allowed")
        self.routes[path] = (tuple(roles), handler)

    def executor(self, name, fn):
        self.executors[name] = fn

    def visible(self, rule):
        self.visibility.append(rule)

    def limit_reads(self, role, detail):
        self.read_limits[role] = detail

    # the service's pieces a plugin may use
    cfg = property(lambda self: _C)
    home = property(lambda self: HOME)
    max_queue = property(lambda self: CONFIG["max_queue"])
    runner = property(lambda self: list(CONFIG["runner"]))
    run_dir = staticmethod(lambda run_id: run_dir(run_id))
    write_status = staticmethod(lambda run_id, **fields: write_status(run_id, **fields))
    enqueue = staticmethod(lambda run_id, request: enqueue(run_id, request))
    base_env = staticmethod(lambda run_id=None: base_env(run_id))
    run_process = staticmethod(lambda run_id, cmd, cwd, env, limit=None: run_process(run_id, cmd, cwd, env, limit))

    def queue_full(self):
        with _cv:
            return len(_queue) >= CONFIG["max_queue"]

    def pool_up(self):
        with _cv:
            _state["pool_up"] = True

    def take_cancelled(self, run_id):
        """True once when the run was cancelled (and forgets it)."""
        with _cv:
            was = run_id in _state["cancelled"]
            _state["cancelled"].discard(run_id)
        return was

    def sha256_file(self, path):
        return file_sha256(path)


API = PluginApi()


# --- keys ---------------------------------------------------------------------------------------------------------------------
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


# --- validation ---------------------------------------------------------------------------------------------------------------
def tests_map(catalogue):
    """{'Class': ['testA', ...]} from discover_tests' catalogue."""
    return {c: list(info["tests"]) for c, info in sorted(catalogue.items())}


def validate_request(body, tests):
    """{"commit", "classes", "skip"} checked against the commit's tests ({'Class': [tests]}); raises Refused(400)."""
    if not isinstance(body, dict):
        raise Refused(400, "invalid", "body must be an object")
    commit = body.get("commit")
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise Refused(400, "invalid-commit", "a full 40-character lowercase commit id is required")
    classes, skip, unit = body.get("classes", []), body.get("skip", []), body.get("unit", False)
    if not isinstance(unit, bool):
        raise Refused(400, "invalid", "unit must be true or false")
    for field, names in (("classes", classes), ("skip", skip)):
        if not isinstance(names, list) or len(names) > 200:
            raise Refused(400, "invalid-plan", f"{field} must be a list")
        for name in names:
            if not isinstance(name, str) or not NAME.fullmatch(name) or (field == "classes" and "/" in name):
                raise Refused(400, "invalid-plan", "a test name has characters that are not allowed")
            cls, _, test = name.partition("/")
            if cls not in tests or (test and test not in tests[cls]):
                raise Refused(400, "unknown-test", f"{name} is not an e2e test of this commit")
    unknown = set(body) - {"commit", "classes", "skip", "unit"}
    if unknown:
        raise Refused(400, "invalid", f"unknown fields: {', '.join(sorted(unknown))}")
    if unit and classes:
        classes = list(classes) + [UNIT_CLASS]
    return {"commit": commit, "classes": list(classes), "skip": list(skip), "unit": unit}


def validate_session(body):
    """A coordinator's session request {"session": true, "classes": {"Class": "fqcn"}}; raises Refused(400)."""
    if not isinstance(body, dict) or body.get("session") is not True or set(body) - {"session", "classes"}:
        raise Refused(400, "invalid", "a session is {\"session\": true, \"classes\": {...}}")
    classes = body.get("classes")
    if not isinstance(classes, dict) or not classes or len(classes) > 200:
        raise Refused(400, "invalid-plan", "classes must map 1-200 class names to their qualified names")
    for name, fqcn in classes.items():
        if not (isinstance(name, str) and NAME.fullmatch(name) and "/" not in name and isinstance(fqcn, str) and len(fqcn) <= 300
                and FQCN.fullmatch(fqcn) and fqcn.rpartition(".")[2] == name):
            raise Refused(400, "invalid-plan", "a class name has characters that are not allowed")
    return {"session": True, "classes": dict(classes)}


def validate_command(body, classes, size):
    """One command of a session (see the header); raises Refused(400)."""
    if not isinstance(body, dict) or set(body) - {"slot", "test", "timeout", "action", "done"}:
        raise Refused(400, "invalid", "unknown fields")
    if body.get("done") is True and len(body) == 1:
        return {"done": True}
    slot = body.get("slot")
    if isinstance(slot, bool) or not isinstance(slot, int) or not 0 <= slot < size:
        raise Refused(400, "invalid-slot", f"slot must be 0..{size - 1}")
    if "action" in body:
        if body["action"] not in ("park", "ready") or "test" in body:
            raise Refused(400, "invalid", "action must be park or ready")
        return {"slot": slot, "action": body["action"]}
    test, timeout = body.get("test"), body.get("timeout", 300)
    if not isinstance(test, str) or not NAME.fullmatch(test) or "/" not in test or test.partition("/")[0] not in classes:
        raise Refused(400, "unknown-test", "test must be Class/test of a class of this session")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 1200:
        raise Refused(400, "invalid", "timeout must be 1-1200 s")
    return {"slot": slot, "test": test, "timeout": timeout}


def unpack_apks(archive, dest):
    """The coordinator's APKs: a tar of exactly app.apk and test.apk, regular files, bounded. Raises Refused(400)."""
    try:
        with tarfile.open(archive, "r:*") as tar:
            members = tar.getmembers()
            if sorted(m.name for m in members) != ["app.apk", "test.apk"] or not all(m.isreg() for m in members):
                raise Refused(400, "invalid-apks", "the archive must hold exactly app.apk and test.apk")
            if sum(m.size for m in members) > MAX_APKS:
                raise Refused(400, "invalid-apks", "the APKs are too large")
            os.makedirs(dest, exist_ok=True)
            for m in members:
                with tar.extractfile(m) as src, open(os.path.join(dest, m.name), "wb") as dst:
                    shutil.copyfileobj(src, dst)
    except (tarfile.TarError, OSError, EOFError) as error:
        raise Refused(400, "invalid-apks", str(error)[:200])


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def needed_tests(tests, classes, skip):
    """{'Class': [tests]} a request runs: the named classes (all when none) minus the skipped tests; empty classes left out."""
    skip = set(skip)
    needed = {}
    for c in classes or sorted(tests):
        want = [t for t in tests.get(c, ()) if f"{c}/{t}" not in skip and c not in skip]
        if want:
            needed[c] = want
    return needed


# --- git ----------------------------------------------------------------------------------------------------------------------
def git_env(**extra):
    """The environment without git's own GIT_* variables (a git hook or another git command running this would point every git
    command here at its repository instead of the one named), plus [extra]"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(extra)
    return env


def git(args, cwd=None, timeout=60, env=None):
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env or git_env())


def ensure_commit_on_main(commit, bare):
    """Fetches main and checks that the commit is one of its ancestors (or main itself). Raises Refused(403/502)."""
    if not CONFIG["repo"]:
        raise Refused(503, "no-repository", "this pool has no repository configured (the `repo` setting): it runs uploads only")
    identity = f"-i {CONFIG['ssh_key']} -o IdentitiesOnly=yes " if CONFIG["ssh_key"] else ""
    env = git_env(GIT_SSH_COMMAND=f"ssh {identity}-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15", GIT_TERMINAL_PROMPT="0")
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


def tests_of_commit(bare, commit):
    """The e2e tests of a commit, from its androidTest sources in the repository (never from the caller)."""
    tree = tempfile.mkdtemp(prefix="df-ap-tests-")
    try:
        listing = git(["-C", bare, "ls-tree", "-r", "--name-only", commit, TEST_SOURCES]).stdout.split("\n")
        for i, file in enumerate(f for f in listing if f.endswith((".kt", ".java"))):
            content = git(["-C", bare, "show", f"{commit}:{file}"]).stdout
            with open(os.path.join(tree, f"{i:04d}-{os.path.basename(file)}"), "w", encoding="utf-8") as f:
                f.write(content)
        return tests_map(emulator_pool.discover_tests(tree))
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def content_key(oids):
    """android-e2e-content-v2: sha256 over the git object ids of the tests' inputs ("-" when a path is absent)."""
    text = KEY_SCHEME + "\n" + "".join(f"{p} {oids.get(p, '-')}\n" for p in E2E_PATHS)
    return hashlib.sha256(text.encode()).hexdigest()


def key_of_commit(bare, commit):
    oids = {}
    for p in E2E_PATHS:
        r = git(["-C", bare, "rev-parse", "--verify", "-q", f"{commit}:{p}"])
        oids[p] = r.stdout.strip() if r.returncode == 0 else "-"
    return content_key(oids)


def key_of_dir(path):
    """The key of an unpacked tree: its git object ids, with a throwaway repository (same ids as the commit it came from)."""
    gitdir = tempfile.mkdtemp(prefix="df-ap-key-")
    try:
        env = git_env(GIT_DIR=gitdir, GIT_WORK_TREE=path, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
        for args in (["init", "-q"], ["config", "core.autocrlf", "false"], ["config", "core.filemode", "true"], ["add", "-A", "-f", "--", "."]):
            subprocess.run(["git"] + args, env=env, capture_output=True, timeout=300, check=True)
        tree = subprocess.run(["git", "write-tree"], env=env, capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        oids = {}
        for p in E2E_PATHS:
            r = subprocess.run(["git", "rev-parse", "--verify", "-q", f"{tree}:{p}"], env=env, capture_output=True, text=True, timeout=60)
            oids[p] = r.stdout.strip() if r.returncode == 0 else "-"
        return content_key(oids)
    finally:
        shutil.rmtree(gitdir, ignore_errors=True)


def env_fingerprint():
    """What else decides whether a stored pass holds: the emulator, the system image and the AVD hardware."""
    return hashlib.sha256(emulator_pool.fingerprint().encode()).hexdigest()[:16]


# --- the memo, per class --------------------------------------------------------------------------------------------------------
# memo/<content>.json: {"env", "tests": {"Class": [...]}, "classes": {"Class": {"run", "skip": [tests that run skipped], "finished"}},
# "last": {"run", "status"}}; a run's reports in memo/runs/<run>/ while a class points at it. A class passes in a run when every test
# of it the run was asked for passed or was skipped by an assumption (summary.json); a pass is never replaced by a narrower one
# (more skips), a failure never removes a pass, failed tests are never replayed.
_memo_lock = threading.RLock()


def memo_dir():
    return os.path.join(HOME, "memo")


def memo_path(content):
    return os.path.join(memo_dir(), f"{content}.json")


def memo_run_dir(run_id):
    return os.path.join(memo_dir(), "runs", run_id)


def memo_read(content):
    try:
        with open(memo_path(content), encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("env") == env_fingerprint() else None


def memo_plan(rec, needed):
    """(cached, missing): the stored class passes that answer the needed classes, and the classes that must run."""
    cached, missing = {}, []
    stored = (rec or {}).get("classes", {})
    for c, want in needed.items():
        entry = stored.get(c)
        if entry and not set(entry.get("skip", [])) & set(want) and os.path.isdir(memo_run_dir(entry.get("run", "-"))):
            cached[c] = entry
        else:
            missing.append(c)
    return cached, missing


def sources_of(cached):
    order = sorted(cached.values(), key=lambda e: -float(e.get("finished", 0)))
    return list(dict.fromkeys(e["run"] for e in order))


def passed_classes(summary, ran):
    """The classes of `ran` ({'Class': [tests asked for]}) whose every test passed (or was skipped by an assumption)."""
    ok = {t for t, r in summary.items() if r.get("status") in ("passed", "skipped")}
    return {c for c, want in ran.items() if all(f"{c}/{t}" in ok for t in want)}


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def link_stored_results(sources, classes, results):
    """The stored JUnit reports of the given classes (from the runs that passed them) into a run's results."""
    os.makedirs(os.path.join(results, "junit"), exist_ok=True)
    for source in sources:
        d = os.path.join(memo_run_dir(source), "junit")
        for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            cls = name[len("TEST-"):-len(".xml")].rpartition(".")[2]
            target = os.path.join(results, "junit", name)
            if cls in classes and not os.path.exists(target):
                _link_or_copy(os.path.join(d, name), target)
        unit = os.path.join(memo_run_dir(source), "unit")
        if UNIT_CLASS in classes and os.path.isdir(unit) and not os.path.exists(os.path.join(results, "unit")):
            shutil.copytree(unit, os.path.join(results, "unit"), copy_function=_link_or_copy)


def memo_record(run_id, request, status):
    """Stores the classes a finished run passed (with its reports); returns them."""
    content, tests, ran = request["content"], request["tests"], request["ran"]
    try:
        with open(os.path.join(run_dir(run_id), "results", "summary.json"), encoding="utf-8") as f:
            summary = json.load(f)
    except (OSError, ValueError):
        summary = {}
    now = time.time()
    with _memo_lock:
        rec = memo_read(content) or {"env": env_fingerprint(), "classes": {}}
        rec["tests"] = tests
        stored = rec.setdefault("classes", {})
        kept = {}
        for c in passed_classes(summary, ran):
            entry = {"run": run_id, "skip": sorted(set(tests.get(c, [])) - set(ran[c])), "finished": now}
            old = stored.get(c)
            if old and not set(entry["skip"]) <= set(old.get("skip", [])):
                continue  # never narrower
            kept[c] = entry
        if kept:
            target = memo_run_dir(run_id)
            shutil.rmtree(target, ignore_errors=True)
            os.makedirs(os.path.join(target, "junit"), exist_ok=True)
            src = os.path.join(run_dir(run_id), "results", "junit")
            for name in os.listdir(src) if os.path.isdir(src) else []:
                _link_or_copy(os.path.join(src, name), os.path.join(target, "junit", name))
            unit = os.path.join(run_dir(run_id), "results", "unit")
            if UNIT_CLASS in kept and os.path.isdir(unit):
                shutil.copytree(unit, os.path.join(target, "unit"), copy_function=_link_or_copy)
            shutil.copy2(os.path.join(run_dir(run_id), "log"), os.path.join(target, "run.log"))
            stored.update(kept)
        rec["last"] = {"run": run_id, "status": status, "finished": now}
        os.makedirs(memo_dir(), exist_ok=True)
        tmp = memo_path(content) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        os.replace(tmp, memo_path(content))
        memo_prune()
    return sorted(kept)


def memo_prune():
    d = memo_dir()
    try:
        records = sorted((e for e in os.listdir(d) if e.endswith(".json")), key=lambda e: os.path.getmtime(os.path.join(d, e)))
    except OSError:
        return
    for old in records[: max(0, len(records) - CONFIG["memo_keep"])]:
        os.unlink(os.path.join(d, old))
    referenced = set()
    for name in records[max(0, len(records) - CONFIG["memo_keep"]):]:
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


def answer_or_plan(request, content, tests, role):
    """("cached", run id) when stored passes answer the whole request, else ("new", run id) with the request narrowed to the classes
    without one (request["ran"]) and the stored reports of the others linked into the new run's results."""
    needed = needed_tests(tests, request["classes"], request["skip"])
    if not needed:
        raise Refused(400, "nothing-to-run", "the request skips every test")
    run_id = uuid.uuid4().hex[:12]
    with _memo_lock:
        cached, missing = memo_plan(memo_read(content), needed)
        os.makedirs(os.path.join(run_dir(run_id), "results"), exist_ok=True)
        if cached:
            link_stored_results(sources_of(cached), set(cached), os.path.join(run_dir(run_id), "results"))
        if not missing:
            sources = sources_of(cached)
            with open(os.path.join(run_dir(run_id), "log"), "wb") as log:
                for source in sources:
                    with open(os.path.join(memo_run_dir(source), "run.log"), "rb") as f:
                        shutil.copyfileobj(f, log)
                log.write(f"\ndf-android-pool: answered from the stored passes of run {', '.join(sources)} (same content and environment; "
                          f"{len(cached)} classes): nothing ran\n".encode())
            write_status(run_id, status="passed", exit=0, cached=True, content=content, sources=sources, role=role, finished=time.time())
            return "cached", run_id
        request.update(content=content, tests=tests, ran={c: needed[c] for c in missing}, reused=cached)
    return "new", run_id


def run_finished(run_id):
    """True once the run's status says it is over: the worker thread clears _state["run"] only after execute() wrote that status, so
    in between a run that has ended (and stored its result) must no longer be reported as running."""
    try:
        with open(os.path.join(run_dir(run_id), "status.json"), encoding="utf-8") as f:
            return json.load(f).get("status") not in ("queued", "running")
    except (OSError, ValueError):
        return False


def lookup_state(content, skip):
    """The state of a content key, plus "classes" (the classes with a stored pass that answers the skip list) and "needed" (the
    classes a request with that skip list runs, when this service has seen the content): a client that shards the classes over
    several services (a client script) merges these per class."""
    rec = memo_read(content)
    stored, needed = [], {}
    if rec and rec.get("tests"):  # the e2e classes only: the hooks ask about those (a unit run's item is not one)
        needed = needed_tests({c: t for c, t in rec["tests"].items() if c != UNIT_CLASS}, [], skip)
        cached, missing = memo_plan(rec, needed)
        stored = sorted(cached)
        if needed and not missing:
            return {"state": "passed", "id": sources_of(cached)[0], "cached": True, "classes": stored, "needed": sorted(needed)}
    extra = {"classes": stored, "needed": sorted(needed)}
    with _cv:
        current = _state["req"]
        if current and current.get("content") == content and _state["run"] and not run_finished(_state["run"]):
            return {"state": "running", "id": _state["run"], **extra}
        for run_id in _queue:
            if (_state["jobs"].get(run_id) or {}).get("content") == content:
                return {"state": "queued", "id": run_id, **extra}
    last = (rec or {}).get("last") or {}
    if last.get("status") not in (None, "passed"):
        return {"state": "failed", "id": last.get("run"), "status": last.get("status"), **extra}
    return {"state": "none", **extra}


def unpack_upload(archive, dest):
    """Safe extraction of a tar.gz of the E2E_PATHS (the configured e2e_paths): regular files and directories only, nothing
    outside those paths, bounded size. Raises Refused(400)."""
    total = 0
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            name = os.path.normpath(m.name)
            if name.startswith(("/", "..")) or ".." in name.split(os.sep):
                raise Refused(400, "invalid-upload", "a path leaves the upload")
            if not (m.isreg() or m.isdir()):
                raise Refused(400, "invalid-upload", "only files and directories are allowed")
            if not any(name == p or name.startswith(p + os.sep) or p.startswith(name + os.sep) for p in E2E_PATHS):
                raise Refused(400, "invalid-upload", f"{name} is not one of {', '.join(E2E_PATHS)}")
            total += m.size
            if total > MAX_UNPACKED:
                raise Refused(400, "invalid-upload", "the upload is too large when unpacked")
        for m in members:
            # the wrapper (gradlew) must stay executable; nothing else needs more than the owner's bits
            m.mode = ((m.mode & 0o700) | 0o600) if m.isreg() else 0o755
            m.uid = m.gid = 0
            m.uname = m.gname = ""
        tar.extractall(dest, members=members)


# --- a run ----------------------------------------------------------------------------------------------------------------------
def run_dir(run_id):
    return os.path.join(HOME, "runs", run_id)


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


def checkout(commit):
    """The one fixed work tree at the commit (so Gradle's build directories and configuration cache stay between runs)."""
    bare = os.path.join(HOME, "repo.git")
    work = os.path.join(HOME, "src")
    if not os.path.isdir(work):
        git(["-C", bare, "worktree", "prune"])
        added = git(["-C", bare, "worktree", "add", "--detach", "-f", work, commit])
        if added.returncode != 0:
            raise RuntimeError(added.stderr.strip()[-300:])
    else:
        checked = git(["checkout", "--force", "--detach", commit], cwd=work)
        if checked.returncode != 0:
            raise RuntimeError(checked.stderr.strip()[-300:])
        git(["clean", "-fdxq", "-e", "build/", "-e", ".gradle/", "-e", ".kotlin/"], cwd=work)
    return work


def sync_upload(upload_dir):
    """The uploaded tree in the main work tree (src), synced by content (rsync --checksum keeps Gradle's up-to-date checks), build
    directories kept; the next commit's checkout --force and clean put the tracked files back."""
    work = os.path.join(HOME, "src")
    os.makedirs(work, exist_ok=True)
    for path in E2E_PATHS:
        source, target = os.path.join(upload_dir, path), os.path.join(work, path)
        if os.path.isdir(source):
            os.makedirs(target, exist_ok=True)
            cmd = ["rsync", "-a", "--delete", "--checksum", "--exclude", "build/", "--exclude", ".gradle/", "--exclude", ".kotlin/",
                   "--exclude", "local.properties", source.rstrip("/") + "/", target + "/"]
        elif os.path.isfile(source):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            cmd = ["rsync", "-a", "--checksum", source, target]
        else:
            continue
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            raise RuntimeError("rsync: " + done.stderr.strip()[-200:])
    return work


def state_path():
    """The runner's state directory (AVDs, durations, the memory guard's file)."""
    return _C["state"] or os.path.join(HOME, "pool")


def base_env(run_id=None):
    keep = ("HOME", "PATH", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GRADLE_USER_HOME", "ANDROID_ADB_SERVER_PORT", "TMPDIR")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    legacy = pool_config.legacy_compat()
    env.update({k: v for k, v in os.environ.items() if k.startswith(legacy["forward"]) and k not in legacy["secret"]})
    # the runner reads the same configuration: the same state directory, the same file (the new names win over the legacy ones)
    env["DF_ANDROID_STATE"] = state_path()
    for name in legacy["drop"]:
        env.pop(name, None)
    env["DF_ANDROID_STATE_DIR"] = HOME
    path = pool_config.config_file()
    if path:
        env["DF_ANDROID_CONFIG"] = path
    if run_id:
        env["DF_RUN_ID"] = run_id
    return env


STOP_GRACE = 20  # seconds a stopped run's process group has to clean up before SIGKILL


def run_process(run_id, cmd, cwd, env, limit=None):
    """cmd with its output in the run's log; SIGTERM, then SIGKILL, to its process group at the time limit. Returns its exit code.
    Whatever is left of the group when cmd ends (a stopped run whose leader exited at once, a child that ignores or defers SIGTERM)
    gets STOP_GRACE seconds and is then killed, so no straggler holds the next run's emulators. The emulators, adb's server and the
    Gradle daemon run in sessions of their own and are not touched."""
    with open(os.path.join(run_dir(run_id), "log"), "ab") as log:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        with _cv:
            _state["proc"] = proc
        try:
            return proc.wait(timeout=limit or CONFIG["timeout"])
        except subprocess.TimeoutExpired:
            _stop_group(proc, STOP_GRACE)
            log.write(b"\ndf-android-pool: time limit reached, the run was stopped\n")
            return 75
        finally:
            _drain_group(proc, STOP_GRACE)
            with _cv:
                _state["proc"] = None


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _group_alive(proc):
    proc.poll()  # reaps the leader, which otherwise stays in the group as a zombie
    return _signal_group(proc, 0)


def _drain_group(proc, grace):
    """Waits up to `grace` seconds for what is left of the process group to finish, then SIGKILLs it (also when the leader is gone)."""
    deadline = time.time() + grace
    while _group_alive(proc) and time.time() < deadline:
        time.sleep(0.2)
    if _group_alive(proc):
        _signal_group(proc, signal.SIGKILL)
        proc.poll()


def _stop_group(proc, grace):
    """SIGTERM to the process group, then SIGKILL to whatever of it is left after `grace` seconds, the leader's children included."""
    if not _signal_group(proc, signal.SIGTERM):
        return
    _drain_group(proc, grace)


def execute(run_id, request):
    """One job on the worker thread: the source (checkout or upload), then `emulator_pool.py run` with the tests to run."""
    try:
        rd = run_dir(run_id)
        if request.get("session"):
            return execute_session(run_id, rd)
        if request.get("plugin"):  # a run a plugin accepted (PluginApi.executor)
            return API.executors[request["plugin"]](run_id, request, rd)
        work = sync_upload(request["upload_dir"]) if request.get("source") == "upload" else checkout(request["commit"])
        results = os.path.join(rd, "results")
        os.makedirs(results, exist_ok=True)
        tests_file = os.path.join(rd, "tests.txt")
        with open(tests_file, "w", encoding="utf-8") as f:
            f.write("".join(f"{c}/{t}\n" for c, ts in sorted(request["ran"].items()) for t in ts))
        write_status(run_id, status="running", started=time.time())
        with _cv:
            _state["pool_up"] = True
        env = base_env(run_id)
        if CONFIG["dispatch_hosts"]:  # the coordinator: the run also feeds the workers' emulators (pool_workers.py)
            env.update(DF_ANDROID_DISPATCH_HOSTS=CONFIG["dispatch_hosts"], DF_ANDROID_WORKER_KEY_FILE=CONFIG["worker_key_file"],
                       DF_ANDROID_WORKER_CACERT=CONFIG["worker_cacert"], DF_ANDROID_HOST_LABEL=CONFIG["label"])
        if not wait_for_load(run_id):
            write_status(run_id, status="cancelled", exit=75, finished=time.time())
            return
        code = run_process(run_id, CONFIG["runner"] + ["run", "--work", work, "--results", results, "--size", str(CONFIG["size"]), "--tests-file", tests_file],
                           work, env)
        with _cv:
            was_cancelled = run_id in _state["cancelled"]
            _state["cancelled"].discard(run_id)
        # the runner: 0 every test passed, 1 a test failed (a verdict), 2 the build or the pool failed and 75 the time limit (no verdict:
        # the client's caller falls back, and nothing is stored)
        status = "cancelled" if was_cancelled else {0: "passed", 1: "failed", 75: "timeout"}.get(code, "error")
        if request.get("reused"):
            with open(os.path.join(rd, "log"), "ab") as log:
                log.write((f"\ndf-android-pool: {len(request['reused'])} classes came from stored passes of the same content "
                           f"({', '.join(sorted(request['reused']))}); this run tested {', '.join(sorted(request['ran']))}\n").encode())
        if not was_cancelled and status in ("passed", "failed"):
            kept = memo_record(run_id, request, status)  # before the status says so: an immediate re-ask is answered from the store
            if status == "failed" and kept:
                with open(os.path.join(rd, "log"), "ab") as log:
                    log.write(f"df-android-pool: stored as passed for the next run: {', '.join(kept)}\n".encode())
        write_status(run_id, status=status, exit=75 if was_cancelled else code, finished=time.time())
    except Exception as error:  # the run failed to start
        write_status(run_id, status="error", exit=75, error=str(error)[:300], finished=time.time())
    finally:
        if request.get("upload_root"):
            shutil.rmtree(request["upload_root"], ignore_errors=True)
        with _cv:
            _state["last_end"] = time.time()
        prune_runs()


def wait_for_load(run_id, tick=2.0):
    """A run's build is new work for this host: it waits while the host is in its load cooldown (README "Load cooldown"), at most max_wait
    s; the run's time limit starts afterwards. False when the run was cancelled meanwhile."""
    limit, t0, said = GUARD.load.cfg["max_wait"], time.time(), False
    while True:
        with _cv:
            if run_id in _state["cancelled"]:
                _state["cancelled"].discard(run_id)
                return False
        memory = GUARD.snapshot()
        if not memory_guard.load_cooldown(memory) or time.time() - t0 >= limit:
            break
        if not said:
            said = True
            with open(os.path.join(run_dir(run_id), "log"), "ab") as log:
                log.write(f"df-android-pool: {CONFIG['label']} is overloaded ({memory_guard.load_text(memory)}): the run waits for its cooldown, "
                          f"at most {limit:.0f} s\n".encode())
        time.sleep(tick)
    if said:
        with open(os.path.join(run_dir(run_id), "log"), "ab") as log:
            log.write(f"df-android-pool: the run starts after {time.time() - t0:.0f} s\n".encode())
    return True


def session_dir(run_id):
    return os.path.join(run_dir(run_id), "session")


def execute_session(run_id, rd):
    """A coordinator's session on this worker: `emulator_pool.py session`, driven by the commands the coordinator sends. Its status:
    done (the coordinator ended it), ended (the coordinator stopped asking, or the APKs never came), cancelled, timeout or error.
    Nothing is memoized here: the coordinator records the outcome."""
    results = os.path.join(rd, "results")
    os.makedirs(results, exist_ok=True)
    write_status(run_id, status="running", started=time.time())
    with _cv:
        _state["pool_up"] = True
    with open(os.path.join(session_dir(run_id), "alive"), "w"):
        pass  # the coordinator's idle clock starts now, not when it asked for the session
    code = run_process(run_id, CONFIG["runner"] + ["session", "--dir", session_dir(run_id), "--results", results, "--size", str(CONFIG["size"])],
                       HOME, base_env(run_id))
    with _cv:
        was_cancelled = run_id in _state["cancelled"]
        _state["cancelled"].discard(run_id)
    status = "cancelled" if was_cancelled else {0: "done", 3: "ended", 75: "timeout"}.get(code, "error")
    write_status(run_id, status=status, exit=75 if was_cancelled else code, finished=time.time())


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


def idle_loop(interval=60):
    """Stops the pool's emulators after idle_stop seconds without a run: their RAM goes back to the other pool's Simulators."""
    while True:
        time.sleep(interval)
        with _cv:
            idle = _state["run"] is None and not _queue and _state["pool_up"] and time.time() - _state["last_end"] > CONFIG["idle"]
            if idle:
                _state["pool_up"] = False
        if idle:
            subprocess.run(CONFIG["runner"] + ["stop-all"], env=base_env(), capture_output=True, timeout=300)


def cancel_run(run_id, owner):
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
                threading.Thread(target=_stop_group, args=(proc, STOP_GRACE), daemon=True).start()
            return "cancelling"
    raise Refused(409, "finished", "the run has already finished")


def running_slots():
    """This host's slots that run a test now ({"<slot index>": test}, emulator_pool.running), {} while no run is going (a file
    left by a run that ended badly says nothing)."""
    with _cv:
        if _state["run"] is None:
            return {}
    try:
        with open(emulator_pool.running_file(), encoding="utf-8") as f:
            slots = json.load(f).get("slots")
        return {str(k): str(v) for k, v in slots.items()} if isinstance(slots, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def shown_running(running, busy, size):
    """A host's "N of M running" while a run holds it: at least 1 of its emulators (iOS's running_count does the same), also while the run
    builds the APKs, boots the emulators or waits between tests, when no test runs this second (an older worker that does not say: 1)."""
    if busy and isinstance(size, int) and size > 0:
        return max(1, running or 0)
    return running


def running_counts():
    """(emulators running a test, {phone serial: running}) of this host now."""
    slots = running_slots()
    emulators = sum(1 for k in slots if k.isdigit() and int(k) < CONFIG["size"])
    return emulators, {serial: str(CONFIG["size"] + j) in slots for j, serial in enumerate(CONFIG["devices"])}


_phones_cache = {"at": 0.0, "value": []}
_phones_lock = threading.Lock()


def read_phones(watch):
    """This Mac's phones on USB: [{"serial", "model", "state" (adb: device, unauthorized, offline, missing), "level" %, "temp" °C,
    "cooling": why or null, "charging": charging or full, "charge": "ok" | "discharging" (does not charge; the pool re-attaches
    its USB) | "failed" (still not after the re-attaches: the alert)}]. With watch (no run going) each phone's cool-down and charge
    watch run here (DeviceSlot.cooling, which may re-attach a phone's USB); during a run the runner keeps them and this only reads
    what it kept (README "Phones on USB")."""
    out = []
    for serial in CONFIG["devices"]:
        entry = {"serial": serial, "model": "", "state": "missing", "level": None, "temp": None, "cooling": None, "charging": None,
                 "charge": "ok", "paused": emulator_pool.pause_view(emulator_pool.pause_of(serial))}
        try:
            slot = emulator_pool.DeviceSlot(0, serial)
            entry["state"] = slot.state()  # adb's device list: nothing is sent to the phone
            if entry["state"] == "device":
                if watch:
                    slot.cooling()
                    power = slot.power_state or slot.power()
                else:
                    power = slot.power()
                entry["level"], entry["temp"] = power.get("level"), power.get("temp")
                entry["charging"] = emulator_pool.charging(power) if power.get("status") is not None else None
                _, model = emulator_pool.adb(serial, ["shell", "getprop", "ro.product.model"], timeout=10)
                entry["model"] = re.sub(r"[^A-Za-z0-9 ._-]", "", model.strip())[:40]
            kept = slot._load_state()
            if kept.get("cooling"):
                entry["cooling"] = str(kept.get("why") or "cooling down")[:160]
            if kept.get("charge") in ("discharging", "failed"):
                entry["charge"] = kept["charge"]
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            pass
        out.append(entry)
    return out


def phones_status(ttl=30.0):
    """This Mac's phones for /v1/health and the dashboard (read_phones), as phone_loop last read them; read here only before its
    first round or when it is late."""
    with _phones_lock:
        if CONFIG["devices"] and time.time() - _phones_cache["at"] > max(ttl, 3 * PHONE_EVERY):
            _phones_cache["value"], _phones_cache["at"] = read_phones(watch=False), time.time()
        value = [dict(p) for p in _phones_cache["value"]] if CONFIG["devices"] else []
    _, phones_running = running_counts()
    for p in value:
        p["running"] = phones_running.get(p.get("serial"), False)
        p["paused"] = emulator_pool.pause_view(emulator_pool.pause_of(p.get("serial")))  # at once, not at the next round
    return value


def pause_by(entry, what):
    """The roles that may pause a phone or a node: the one entry point takes the owner's `upload` key as well (as the iOS pool); raises Refused."""
    roles = ("coordinator", "upload", "oidc") if CONFIG["dispatch_hosts"] else ("coordinator",)  # "oidc": a signed-in administrator (df_oidc)
    if entry.get("role") not in roles:
        raise Refused(403, "forbidden", f"only a key of role {' or '.join(roles)} may pause {what} here")


def pause_actor(body, entry):
    """Who a pause is recorded for: the caller's key id (a coordinator's worker key may name the original caller)."""
    return body.get("by") if (entry.get("role") == "coordinator" and isinstance(body.get("by"), str)
                              and re.fullmatch(r"[A-Za-z0-9._:@ -]{1,64}", body["by"])) else entry.get("id")


def node_pause(label, method, body, entry):
    """POST/DELETE /v1/nodes/<worker label | local>/pause: the same roles and key as a phone's pause (pause_by), on a coordinator only.
    The pause is a node: key of the same pause file as the phones' (emulator_pool.set_pause: end time, reason, by; survives a restart,
    expires by itself); the runner's Scheduler reads it before every test (_node_rest) and withholds that node's emulators."""
    pause_by(entry, "a node")
    if not CONFIG["dispatch_hosts"]:
        raise Refused(400, "not-a-coordinator", "only a coordinator pauses nodes; pause a phone by its serial")
    if not isinstance(body, dict):
        raise Refused(400, "invalid-body")
    try:
        workers = {name for name, _url in pool_workers.parse_hosts(CONFIG["dispatch_hosts"])}
    except ValueError:
        workers = set()
    if label != "local" and label not in workers:
        raise Refused(404, "unknown-node", "a worker's label (dispatch_hosts) or local")
    key = emulator_pool.node_key(label)
    if method == "DELETE":
        was = emulator_pool.clear_pause(key)
        print(f"{label}: " + (f"resumed from the dashboard (by {entry.get('id')})" if was else "resume: was not paused"), flush=True)
        return 200, {"node": label, "paused": None, "was_paused": was}
    minutes, reason = body.get("minutes"), body.get("reason", "")
    if reason is not None and not isinstance(reason, str):
        raise Refused(400, "invalid-reason")
    try:
        got = emulator_pool.set_pause(key, minutes, reason or "", pause_actor(body, entry))
    except ValueError as error:
        raise Refused(400, str(error), f"minutes 1 to {emulator_pool.PAUSE_MAX_MINUTES}, a reason of at most {emulator_pool.PAUSE_REASON_MAX} characters")
    print(f"{label}: paused by the dashboard (by {got['by']}) {emulator_pool.pause_text(got)}", flush=True)  # the service's log; the run's log gets the Scheduler's line
    return 200, {"node": label, "paused": emulator_pool.pause_view(got)}


def node_pause_view(label):
    """A node's running pause as /v1/health and the dashboard show it ({"until", "reason", "by"} or None)."""
    return emulator_pool.pause_view(emulator_pool.pause_of(emulator_pool.node_key(label)))


def phone_pause(serial, method, body, entry):
    """POST/DELETE /v1/phones/<serial>/pause (role "coordinator" only): (status, payload). A phone of this host is paused here
    (emulator_pool.set_pause / clear_pause, which only write the pause file); on a coordinator a phone of a worker's is forwarded to
    that worker, whose /v1/health lists it. 404 an unknown serial, 400 a pool emulator, a bad duration or reason."""
    pause_by(entry, "a phone")
    if not emulator_pool.SERIAL_RE.fullmatch(serial):
        raise Refused(400, "invalid-serial", "an adb serial: letters, digits, . _ : -, at most 64 characters")
    if not isinstance(body, dict):
        raise Refused(400, "invalid-body")
    by = pause_actor(body, entry)
    if serial in CONFIG["devices"]:
        if method == "DELETE":
            return 200, {"serial": serial, "paused": None, "was_paused": emulator_pool.clear_pause(serial)}
        minutes, reason = body.get("minutes"), body.get("reason", "")
        if reason is not None and not isinstance(reason, str):
            raise Refused(400, "invalid-reason")
        try:
            got = emulator_pool.set_pause(serial, minutes, reason or "", by)
        except ValueError as error:
            raise Refused(400, str(error), f"minutes 1 to {emulator_pool.PAUSE_MAX_MINUTES}, a reason of at most {emulator_pool.PAUSE_REASON_MAX} characters")
        return 200, {"serial": serial, "paused": emulator_pool.pause_view(got)}
    if CONFIG["dispatch_hosts"]:
        worker = next((w for w in worker_health() if w.get("ok") and any(p.get("serial") == serial for p in w.get("phones") or [])), None)
        if worker:
            cacert = CONFIG["worker_cacert"] if os.path.exists(CONFIG["worker_cacert"]) else None
            client = pool_workers.Client(worker["url"], key_file=CONFIG["worker_key_file"], cacert=cacert)
            try:
                status, payload = client.call(method, f"/v1/phones/{urllib.parse.quote(serial, safe='')}/pause", body={**body, "by": by}, timeout=20)
            except pool_workers.Unreachable as error:
                raise Refused(502, "worker-unreachable", f"{worker.get('label')}: {str(error)[:120]}")
            return status, payload if isinstance(payload, dict) else {"error": "worker-answer"}
    if emulator_pool.EMULATOR_SERIAL_RE.fullmatch(serial):
        raise Refused(400, "not-a-phone", "that is an emulator of the pool, not a phone")
    raise Refused(404, "unknown-phone", "no phone with that adb serial on this host or its workers")


PHONE_PAUSE = re.compile(r"/v1/phones/([^/]{1,200})/pause")
NODE_PAUSE = re.compile(r"/v1/nodes/([^/]{1,200})/pause")
PHONE_EVERY = _C["phone_every"]
METRIC_LABEL = re.compile(r'[\\"\n]')


def phone_metrics(rows, now=None, links=None):
    """The phones' textfile metrics for node_exporter (metrics_file; the coordinator lists its workers' phones too):
    rows = [(host, phone entry)]. df_android_pool_phone_charge_failed is what the alert "Pool phone not charging" reads."""
    def label(v):
        return METRIC_LABEL.sub("_", str(v or ""))[:64]
    lines = ["# HELP df_android_pool_phone_up 1 when adb lists the phone as device",
             "# TYPE df_android_pool_phone_up gauge",
             "# HELP df_android_pool_phone_battery_percent battery level",
             "# TYPE df_android_pool_phone_battery_percent gauge",
             "# HELP df_android_pool_phone_cooling 1 while the phone rests (takes no tests)",
             "# TYPE df_android_pool_phone_cooling gauge",
             "# HELP df_android_pool_phone_paused 1 while the phone is paused by a person (README \"Pausing a phone\")",
             "# TYPE df_android_pool_phone_paused gauge",
             "# HELP df_android_pool_phone_not_charging 1 while the phone should charge and does not",
             "# TYPE df_android_pool_phone_not_charging gauge",
             "# HELP df_android_pool_phone_charge_failed 1 when the phone still does not charge after the USB re-attaches",
             "# TYPE df_android_pool_phone_charge_failed gauge"]
    for host, p in rows:
        labels = f'host="{label(host)}",serial="{label(p.get("serial"))}",model="{label(p.get("model"))}"'
        lines.append(f"df_android_pool_phone_up{{{labels}}} {1 if p.get('state') == 'device' else 0}")
        if isinstance(p.get("level"), (int, float)):
            lines.append(f"df_android_pool_phone_battery_percent{{{labels}}} {p['level']}")
        lines.append(f"df_android_pool_phone_cooling{{{labels}}} {1 if p.get('cooling') else 0}")
        lines.append(f"df_android_pool_phone_paused{{{labels}}} {1 if p.get('paused') else 0}")
        lines.append(f"df_android_pool_phone_not_charging{{{labels}}} {1 if p.get('charge') in ('discharging', 'failed') else 0}")
        lines.append(f"df_android_pool_phone_charge_failed{{{labels}}} {1 if p.get('charge') == 'failed' else 0}")
    if links:
        lines += ["# HELP df_android_pool_worker_power_withheld 1 while the worker takes no new tests because its linked phone rests (power link)",
                  "# TYPE df_android_pool_worker_power_withheld gauge"]
        for worker, v in sorted(power_links_view(links, [p for _host, p in rows]).items()):
            lines.append(f'df_android_pool_worker_power_withheld{{worker="{label(worker)}",phone="{label(v["phone"])}"}} {1 if v["withheld"] else 0}')
    lines += ["# HELP df_android_pool_phones_updated_seconds when the pool last read its phones",
              "# TYPE df_android_pool_phones_updated_seconds gauge",
              f"df_android_pool_phones_updated_seconds {int(time.time() if now is None else now)}"]
    text = "\n".join(lines) + "\n"
    if CONFIG["metrics_prefix"] != "df_android_pool":  # the metric names' prefix is configuration (default as always)
        text = re.sub(r"(?m)^((?:# (?:HELP|TYPE) )?)df_android_pool_", lambda m: m.group(1) + CONFIG["metrics_prefix"] + "_", text)
    return text


def write_metrics(path, text):
    """Atomically (a temporary file beside it) where the directory is writable; else the file the service owns, pre-created in the
    root-owned textfile directory (infra/monitoring/node-exporter/install-macos.sh TEXTFILE_WRITERS), is rewritten in place."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except OSError:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def phone_loop():
    """Every phone_every s: this Mac's phones (read_phones; their charge watch only while no run is going, the runner's
    otherwise), and the textfile metrics of all the pool's phones when metrics_file is set."""
    while True:
        try:
            if CONFIG["devices"]:
                with _cv:
                    idle = _state["run"] is None
                value = read_phones(watch=idle)
                with _phones_lock:
                    _phones_cache["value"], _phones_cache["at"] = value, time.time()
            if CONFIG["metrics_file"]:
                rows = [(CONFIG["label"], p) for p in phones_status()]
                if CONFIG["dispatch_hosts"]:
                    rows += [(w.get("label", ""), p) for w in worker_health() if w.get("ok") for p in w.get("phones") or []]
                write_metrics(CONFIG["metrics_file"], phone_metrics(rows, links=CONFIG["power_links"]))
        except Exception as error:  # the loop never dies: the next round tries again
            print(f"phones: {str(error)[:200]}", flush=True)
        time.sleep(PHONE_EVERY)


_workers_cache = {"at": 0.0, "value": []}
_workers_lock = threading.Lock()


def worker_health(ttl=10.0):
    """The coordinator's workers as their /v1/health says (probed side by side, cached for ttl s)."""
    with _workers_lock:
        if time.time() - _workers_cache["at"] > ttl:
            cacert = CONFIG["worker_cacert"] if os.path.exists(CONFIG["worker_cacert"]) else None
            workers = pool_workers.probe(CONFIG["dispatch_hosts"], cacert=cacert)
            for w in workers:
                if not w.get("ok"):
                    record_error(f"Worker {w.get('label')} ({w.get('url')}) health probe failed", level="warn")
            _workers_cache["value"] = workers
            _workers_cache["at"] = time.time()
        return _workers_cache["value"]


def session_of(run_id, entry, running=True):
    """The status of a session run that `entry` (role coordinator) started; raises Refused."""
    try:
        with open(os.path.join(run_dir(run_id), "status.json"), encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        raise Refused(404, "not-found")
    if not status.get("session") or entry.get("role") != "coordinator" or status.get("role") != entry.get("id"):
        raise Refused(403, "forbidden", "only the coordinator that started this session may drive it")
    if running and status.get("status") not in ("queued", "running"):
        raise Refused(409, "not-running", f"the session is {status.get('status')}")
    return status


_cmd_lock = threading.Lock()


def post_command(run_id, body, entry):
    """A command of the coordinator for its session: (http status, answer)."""
    status = session_of(run_id, entry)
    sd = session_dir(run_id)
    with open(os.path.join(sd, "classes.json"), encoding="utf-8") as f:
        classes = json.load(f)
    cmd = validate_command(body, classes, CONFIG["size"] + len(CONFIG["devices"]))
    if cmd.get("done"):
        with open(os.path.join(sd, "done"), "w"):
            pass
        return 200, {"status": "ending"}
    if status.get("status") != "running":
        raise Refused(409, "not-running", "the session has not started yet")
    with _cmd_lock:
        d = os.path.join(sd, "cmd")
        os.makedirs(d, exist_ok=True)
        seq = 1 + sum(1 for n in os.listdir(d) if re.fullmatch(r"\d{6}\.json", n))
        if seq > 999999:
            raise Refused(429, "too-many-commands")
        name = f"{seq:06d}"
        with open(os.path.join(d, f".{name}.tmp"), "w", encoding="utf-8") as f:
            json.dump(cmd, f)
        os.replace(os.path.join(d, f".{name}.tmp"), os.path.join(d, f"{name}.json"))
    return 202, {"seq": name}


def command_result(run_id, seq, entry):
    status = session_of(run_id, entry, running=False)
    try:
        with open(os.path.join(session_dir(run_id), "cmd", f"{seq}.result.json"), encoding="utf-8") as f:
            return 200, json.load(f)
    except (OSError, ValueError):
        pass
    if not os.path.exists(os.path.join(session_dir(run_id), "cmd", f"{seq}.json")):
        return 404, {"error": "not-found"}
    if status.get("status") not in ("queued", "running"):
        return 200, {"done": True, "status": "infra", "ok": False, "seconds": 0.0, "detail": f"the session ended ({status.get('status')})"}
    return 200, {"done": False}


def stop_for_shutdown(grace=15):
    """launchd's SIGTERM: the running job's process group is stopped (the emulators, in sessions of their own, stay for the idle
    stop or the next service), the run recorded as cancelled. Returns the run id or None."""
    with _cv:
        run_id, proc = _state["run"], _state["proc"]
    if proc is not None:
        _stop_group(proc, grace)
    if run_id:
        write_status(run_id, status="cancelled", exit=75, finished=time.time())
    return run_id


def enqueue(run_id, request):
    with _cv:
        if len(_queue) >= CONFIG["max_queue"]:
            raise Refused(429, "queue-full", "too many runs are waiting")
        _state["jobs"][run_id] = request
        _queue.append(run_id)
        _cv.notify()
        return len(_queue)


def run_visible(run_id, entry):
    """Whether `entry`'s key may read the run: unless a plugin has an opinion (PluginApi.visibility), every key may."""
    try:
        with open(os.path.join(run_dir(run_id), "status.json"), encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        status = None
    for rule in API.visibility:
        verdict = rule(run_id, entry, status)
        if verdict is not None:
            return bool(verdict)
    return True


def queue_position(run_id):
    with _cv:
        return list(_queue).index(run_id) + 1 if run_id in _queue else 0


def memo_count():
    memo_dir = os.path.join(HOME, "memo")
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


def paused_node_row(row, label, lost):
    """A coordinator's node row with its pause (README "Pausing a node"): "paused" {"until", "reason", "by"} or None, "pause_path" the endpoint
    the dashboard's button calls; a paused node is PAUSED with 0 allowed (its running tests finish)."""
    view = node_pause_view(label)
    row["pause_path"] = f"/v1/nodes/{urllib.parse.quote(label, safe='')}/pause"
    row["paused"] = view
    if view:
        lost.append(row.get("allowed") or 0)  # taken off the pool's allowed total
        row["allowed"] = 0
        row["phase"] = "PAUSED"
        row["note"] = pause_note(view)
    return row


def cooldown_row(row, lost):
    """A node row of a host in its load cooldown (README "Load cooldown"): COOLDOWN with 0 allowed (its running tests finish). A pause shows first."""
    if row.get("ok") and memory_guard.load_cooldown(row.get("memory")) and not row.get("paused"):
        lost.append(row.get("allowed") or 0)
        row.update(allowed=0, phase="COOLDOWN")
    return row


def cooldown_phones(rows, memory, lost):
    """The phones of a host in its load cooldown: the host drives them, so they take no new tests either."""
    if memory_guard.load_cooldown(memory):
        for row in rows:
            lost.append(row.get("allowed") or 0)
            row.update(allowed=0, note="; ".join(t for t in (row.get("note"), "its host is overloaded") if t))
    return rows


def pause_note(view):
    return f"PAUSED until {view['until'][:16].replace('T', ' ')} UTC" + (f" ({view['reason']})" if view.get("reason") else "")


def build_ui_state():
    with _cv:
        busy = _state["run"] is not None
        queued = len(_queue)
        active_id = _state["run"]
        req = _state.get("req") or {}
        pool_up = _state["pool_up"]
    mem = GUARD.snapshot()
    mode = "coordinator" if CONFIG["dispatch_hosts"] else "worker"

    active_run = None
    if active_id:
        active_run = {
            "id": active_id,
            "commit": req.get("commit") or "",
            "source": req.get("source") or ("upload" if req.get("upload_root") else "commit"),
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
        except (OSError, ValueError):
            pass

    nodes = []
    phones = phones_status()  # this Mac's phones: slots like its emulators (never held back by the memory guard)
    own_running = running_counts()[0]
    own = len(CONFIG["devices"])
    if CONFIG["dispatch_hosts"]:
        workers = worker_health()
        live = [w for w in workers if w.get("ok")]
        total_size = CONFIG["size"] + own + sum(w.get("size") or 0 for w in live)
        total_allowed = (mem.get("allowed") or CONFIG["size"]) + own + sum(w.get("allowed") or 0 for w in live)
        lost = []  # what the paused nodes take off total_allowed
        nodes.append(cooldown_row(paused_node_row({
            "label": f"{CONFIG['label']} (local)",
            "url": "local",
            "role": "coordinator",
            "ok": True,
            "size": CONFIG["size"],
            "allowed": mem.get("allowed", CONFIG["size"]),
            "running": shown_running(own_running, busy, CONFIG["size"]),
            "busy": busy,
            "queued": queued,
            "memory": mem
        }, "local", lost), lost))
        nodes.extend(cooldown_phones(phone_nodes(CONFIG["label"], phones, busy, queued), mem, lost))
        links = power_links_view(CONFIG["power_links"], phones)
        for w in workers:
            link = links.get(w.get("label"), {})
            nodes.append(cooldown_row(paused_node_row({
                "label": w.get("label", ""),
                "url": w.get("url", ""),
                "role": "worker",
                "ok": bool(w.get("ok")),
                # its emulators here, its phones as rows of their own (both counted in the totals)
                "size": max(0, (w.get("size") or 0) - (w.get("devices") or 0)),
                "allowed": max(0, (w.get("allowed") or 0) - (w.get("devices") or 0)),
                "running": shown_running(w.get("running"), bool(w.get("busy")), max(0, (w.get("size") or 0) - (w.get("devices") or 0))),
                "busy": bool(w.get("busy")),
                "queued": w.get("queued", 0),
                "memory": w.get("memory"),
                "phase": "RESTING" if link.get("withheld") else None,
                "note": link.get("reason", ""),
                "power": link or None
            }, w.get("label", ""), lost if w.get("ok") else []), lost))
            phones_of = w.get("phones") or [{"serial": "?", "state": "device"}] * int(w.get("devices") or 0)  # an older worker
            nodes.extend(cooldown_phones(phone_nodes(w.get("label", ""), phones_of if w.get("ok") else [], bool(w.get("busy")), w.get("queued", 0)),
                                         w.get("memory"), lost))
        total_allowed -= sum(lost)
    else:
        total_size = CONFIG["size"] + own
        total_allowed = mem.get("allowed", CONFIG["size"]) + own
        lost = []
        nodes.append(cooldown_row({
            "label": f"{CONFIG['label']} (local)",
            "url": "local",
            "role": "worker",
            "ok": True,
            "size": CONFIG["size"],
            "allowed": mem.get("allowed", CONFIG["size"]),
            "running": shown_running(own_running, busy, CONFIG["size"]),
            "busy": busy,
            "queued": queued,
            "memory": mem
        }, lost))
        nodes.extend(cooldown_phones(phone_nodes(CONFIG["label"], phones, busy, queued), mem, lost))
        total_allowed -= sum(lost)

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
        "service": "android-pool",
        "title": CONFIG["title"],
        "mode": mode,
        "label": CONFIG["label"],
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
            "type": "emulators",
            "total_size": total_size,
            "total_allowed": total_allowed,
            "local_size": CONFIG["size"] + own,
            "local_allowed": mem.get("allowed", CONFIG["size"]) + own,
            "local_up": pool_up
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
    .badge-discharging { background: var(--red-bg); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.3); }
    .badge-paused { background: var(--purple-bg); color: var(--purple); border: 1px solid rgba(168, 85, 247, 0.3); }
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
      const isOk = n.ok !== false;
      const memInfo = (n.memory ? (n.memory.free_pct != null ? n.memory.free_pct + '% free (' + (n.memory.pressure || 'normal') + ')' : '') : (n.note || ''))
        + loadInfo(n.memory)
        + (n.memory && (n.phase === 'RESTING' || n.phase === 'PAUSED') && n.note ? '; ' + n.note : '');
      return '<tr>' +
        '<td><strong>' + escapeHtml(n.label) + '</strong></td>' +
        '<td class="mono">' + escapeHtml(n.url) + '</td>' +
        '<td><span class="badge ' + (isOk ? 'badge-online' : 'badge-offline') + '"><span class="dot"></span>' + (isOk ? 'ONLINE' : 'OFFLINE') + '</span></td>' +
        '<td>' + (function () { const red = Number.isInteger(n.size) && Number.isInteger(n.allowed) && n.allowed >= 0 && n.allowed < n.size; return (red ? n.allowed : (n.size != null ? n.size : '-')) + (red ? ' <span class="card-subtitle" title="Auto-tuned: the memory guard holds ' + (n.size - n.allowed) + ' back">(auto -' + (n.size - n.allowed) + ')</span>' : ''); })()
          + (Number.isInteger(n.running) && Number.isInteger(n.size) && n.size > 0 && n.ok !== false ? '<br><span class="card-subtitle">' + (function () { const cap = (Number.isInteger(n.allowed) && n.allowed >= 0 && n.allowed < n.size) ? n.allowed : n.size; return cap > 0 && n.running <= cap ? n.running + ' of ' + cap : n.running; })() + ' running</span>' : '') + '</td>' +
        '<td>' + (n.phase === 'PAUSED' ? '<span class="badge badge-paused"><span class="dot"></span>PAUSED</span>'
          : n.phase === 'COOLDOWN' ? '<span class="badge badge-discharging"><span class="dot"></span>COOLDOWN (' + (((n.memory || {}).load || {}).release ? 'release' : 'load') + ')</span>'
          : n.phase === 'RESTING' ? '<span class="badge badge-paused"><span class="dot"></span>RESTING (phone)</span>'
          : n.phase === 'CHARGING' ? '<span class="badge badge-charging"><span class="dot"></span>CHARGING</span>'
          : n.phase === 'DISCHARGING' ? '<span class="badge badge-discharging"><span class="dot"></span>DISCHARGING</span>'
          : n.busy ? '<span class="badge badge-working"><span class="dot"></span>BUSY</span>' : '<span class="badge badge-idle">IDLE</span>') + '</td>' +
        '<td class="card-subtitle">' + escapeHtml(memInfo) + '</td>' +
        '<td>' + pauseButton(n, s.auth) + '</td>' +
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
function pauseButton(n, auth) {
  if (!n.pause_path || !dfCanPause(auth)) return '';
  const paused = !!n.paused;
  return '<button class="btn" data-path="' + escapeHtml(n.pause_path) + '" data-label="' + escapeHtml(n.label) + '" data-paused="' + (paused ? '1' : '0') +
    '" onclick="nodePause(this)">' + (paused ? 'Resume' : 'Pause') + '</button>';
}

async function nodePause(btn) {
  const path = btn.dataset.path, label = btn.dataset.label, paused = btn.dataset.paused === '1';
  if (paused) {
    if (!confirm('Resume ' + label + '?')) return;
    return dfPauseCall('DELETE', path, null);
  }
  const minutes = prompt('Pause ' + label + ' for how many minutes (1 to 1440)? It takes no new tests; running tests finish.', '60');
  if (minutes === null) return;
  const reason = prompt('Reason (optional, shown on the dashboard):', '');
  if (reason === null) return;
  return dfPauseCall('POST', path, { minutes: Number(minutes), reason: reason });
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


def phone_text(p):
    """A phone's note on the dashboard: "battery 97 %, 30.5 °C", its adb state when it is not connected, its cool-down."""
    if p.get("state") != "device":
        text = {"unauthorized": "USB debugging not authorized for the pool", "missing": "not on USB"}.get(p.get("state"), str(p.get("state")))
    elif p.get("level") is not None:
        text = f"battery {p['level']} %" + (f", {p['temp']:.1f} °C" if isinstance(p.get("temp"), (int, float)) else "")
    else:
        text = "available"
    if p.get("paused"):
        text += f"; PAUSED until {str(p['paused'].get('until', ''))[:16].replace('T', ' ')} UTC" + (f" ({p['paused']['reason']})" if p["paused"].get("reason") else "")
    elif p.get("cooling"):
        text += f"; cooling down ({p['cooling']})"
    if p.get("charge") == "failed":
        text += ("; still not charging: check its charger and cable" if re.fullmatch(r"[^\s:]+:\d+", p.get("serial") or "")
                 else "; still not charging after the USB re-attaches: unplug it and plug it in again")
    return text


def phone_phase(p):
    """A phone's rest phase on the dashboard: PAUSED, CHARGING or DISCHARGING, None while it is on duty (or not connected)."""
    if p.get("paused"):
        return "PAUSED"
    if p.get("state") == "device" and p.get("cooling"):
        return "CHARGING" if p.get("charging") and p.get("charge") not in ("discharging", "failed") else "DISCHARGING"
    return None


def power_links_view(links, phones):
    """The power links (README "Power link"): {worker label: {"phone", "withheld", "phase", "reason"}} from this host's phones as read_phones
    lists them. A worker is withheld while its linked phone rests for power or heat (cool-down: CHARGING or DISCHARGING); a phone that is
    unknown, not connected or without a readable battery withholds nothing (fail open). A person's pause is not a rest (the worker is on
    its own battery decision)."""
    out = {}
    by_serial = {p.get("serial"): p for p in phones}
    for label, serial in (links or {}).items():
        p = by_serial.get(serial)
        phase = phone_phase(p) if p else None
        withheld = phase in ("CHARGING", "DISCHARGING") and p.get("level") is not None
        reason = ""
        if withheld:
            reason = f"no new tests while phone {serial} rests ({phase}, battery {p['level']} %" + (f", {p['temp']:.1f} °C" if isinstance(p.get("temp"), (int, float)) else "") + ")"
        out[label] = {"phone": serial, "withheld": withheld, "phase": phase if withheld else None, "reason": reason}
    return out


def annotate_workers(workers, links, phones):
    """Copies of the workers' health entries with "power": the power link's view (only for linked workers)."""
    view = power_links_view(links, phones)
    return [dict(w, power=view[w.get("label")]) if w.get("label") in view else w for w in workers]


def phone_nodes(host, phones, busy, queued):
    """The dashboard's rows for a host's phones: one slot each, online while adb lists it as `device`, allowed unless it is cooling.
    A phone in its cool-down has the status CHARGING or DISCHARGING (its "phase") instead of BUSY or IDLE."""
    rows = []
    for p in phones:
        online = p.get("state") == "device"
        phase = phone_phase(p)
        rows.append({"serial": p.get("serial"), "paused": p.get("paused"),
                     "pause_path": f"/v1/phones/{urllib.parse.quote(p.get('serial') or '', safe='')}/pause" if p.get("serial") not in (None, "?") else None,
                     "label": f"{host} {p.get('model') or 'phone'} ({p.get('serial', '?')})", "url": "network" if re.fullmatch(r"[^\s:]+:\d+", p.get("serial") or "") else "usb", "role": "device", "ok": online,
                     "size": 1, "allowed": 1 if online and not p.get("cooling") and not p.get("paused") else 0, "queued": queued, "memory": None,
                     # its own test, when its host says (an older worker: its host's run)
                     "busy": bool(p["running"]) if "running" in p else busy,
                     "running": (1 if p["running"] else 0) if "running" in p else None,
                     "phase": phase, "note": phone_text(p)})
    return rows


def running_text(n):
    """"3 of 6 running": what a node runs now out of its slots ("" when its host does not say, e.g. an older worker)."""
    if not isinstance(n.get("running"), int) or not isinstance(n.get("size"), int) or n["size"] < 1 or n.get("ok") is False:
        return ""  # a host without emulators of its own (the coordinator building the APKs, running the unit tests) has no slots to count
    cap, _ = capacity_numbers(n)
    if cap > 0 and n["running"] <= cap:
        return f"{n['running']} of {cap} running"
    return f"{n['running']} running"


def status_badge(n):
    """A node's status: a resting phone's CHARGING or DISCHARGING, else BUSY or IDLE."""
    return _badge(n)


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


def _badge(n):
    if n.get("phase") == "PAUSED":
        return '<span class="badge badge-paused"><span class="dot"></span>PAUSED</span>'
    if n.get("phase") == "COOLDOWN":  # its host is overloaded (README "Load cooldown")
        why = "release" if ((n.get("memory") or {}).get("load") or {}).get("release") else "load"
        return f'<span class="badge badge-discharging"><span class="dot"></span>COOLDOWN ({why})</span>'
    if n.get("phase") == "RESTING":  # a worker that shares a resting phone's battery (power link)
        return '<span class="badge badge-paused"><span class="dot"></span>RESTING (phone)</span>'
    if n.get("phase") == "CHARGING":
        return '<span class="badge badge-charging"><span class="dot"></span>CHARGING</span>'
    if n.get("phase") == "DISCHARGING":
        return '<span class="badge badge-discharging"><span class="dot"></span>DISCHARGING</span>'
    return '<span class="badge badge-working"><span class="dot"></span>BUSY</span>' if n.get("busy") else '<span class="badge badge-idle">IDLE</span>'


def pause_button(n, auth=None):
    """The Pause / Resume button of a node row (README "Pausing a node"), only for a signed-in administrator (state["auth"]); the page's
    script (nodePause) calls n's pause_path with the session cookie."""
    if not n.get("pause_path") or not (auth or {}).get("admin"):
        return ""
    paused = bool(n.get("paused"))
    return (f'<button class="btn" data-path="{html.escape(n["pause_path"], quote=True)}" data-label="{html.escape(n.get("label", ""), quote=True)}" '
            f'data-paused="{1 if paused else 0}" onclick="nodePause(this)">{"Resume" if paused else "Pause"}</button>')


def render_ui_html(state):
    nodes_html = []
    for n in state.get("nodes", []):
        is_ok = n.get("ok") is not False
        mem_info = ""
        load_info = memory_guard.load_text(n.get("memory"))  # shown also when the memory cannot be read or its guard is off
        if n.get("memory") and (n["memory"].get("free_pct") is not None or load_info):
            free = n["memory"].get("free_pct")
            mem_info = "; ".join(t for t in (f"{free}% free ({n['memory'].get('pressure', 'normal')})" if free is not None else "", load_info) if t)
        elif n.get("note"):
            mem_info = n["note"]
        if n.get("memory") and n.get("phase") in ("RESTING", "PAUSED") and n.get("note"):
            mem_info = (mem_info + "; " if mem_info else "") + n["note"]
        nodes_html.append(
            f'<tr><td><strong>{html.escape(n.get("label", ""))}</strong></td>'
            f'<td class="mono">{html.escape(n.get("url", ""))}</td>'
            f'<td><span class="badge {"badge-online" if is_ok else "badge-offline"}"><span class="dot"></span>{"ONLINE" if is_ok else "OFFLINE"}</span></td>'
            f'<td>{capacity_cell(n)}</td>'
            f'<td>{status_badge(n)}</td>'
            f'<td class="card-subtitle">{html.escape(mem_info)}</td>'
            f'<td>{pause_button(n, state.get("auth"))}</td></tr>'
        )
    nodes_rows = "".join(nodes_html) if nodes_html else '<tr><td colspan="7" class="empty-state">No nodes registered</td></tr>'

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


# --- HTTP -----------------------------------------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "df-android-pool"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # never log headers or bodies (the key is in a header)
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def send_json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path, content_type):
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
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

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_BODY:
            raise Refused(413 if length > MAX_BODY else 400, "invalid-body")
        try:
            return json.loads(self.rfile.read(length))
        except ValueError:
            raise Refused(400, "invalid-json")

    def do_GET(self):
        try:
            path = self.path.split("?")[0]
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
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
                with _cv:
                    busy, queued, up = _state["run"] is not None, len(_queue), _state["pool_up"]
                memory = GUARD.snapshot()
                payload = {"ok": True, "busy": busy, "queued": queued, "mode": "coordinator" if CONFIG["dispatch_hosts"] else "worker",
                           "label": CONFIG["label"], "memory": memory,
                           # size: emulators + phones; allowed: the emulators the memory guard allows (the coordinator's gate)
                           "pool": {"size": CONFIG["size"] + len(CONFIG["devices"]), "devices": len(CONFIG["devices"]), "up": up,
                                    "allowed": memory["allowed"], "phones": phones_status(),
                                    # its emulators running a test now (its phones: each phone's "running")
                                    "running": running_counts()[0]}}
                if CONFIG["dispatch_hosts"]:
                    workers = [dict(w, paused=node_pause_view(w.get("label", "")))  # a person's pause of the node (README "Pausing a node")
                               for w in annotate_workers(worker_health(), CONFIG["power_links"], phones_status())]
                    live = [w for w in workers if w["ok"]]
                    payload["workers"] = workers
                    payload["pool"]["paused"] = node_pause_view("local")
                    own = len(CONFIG["devices"])
                    # a paused node's emulators receive no new tests: not counted as allowed (its phones keep their own pause)
                    own_allowed = 0 if payload["pool"]["paused"] else (memory["allowed"] or CONFIG["size"])
                    payload["emulators"] = {"size": CONFIG["size"] + own + sum(w.get("size") or 0 for w in live),
                                            "allowed": own_allowed + own + sum((w.get("devices") or 0) if w["paused"] else (w.get("allowed") or 0) for w in live)}
                return self.send_json(200, payload)
            entry = self.authorized()
            if not entry:
                return
            limited = API.read_limits.get(entry.get("role"))
            if limited and not re.fullmatch(r"/v1/runs/[0-9a-f]{12}(/log|/results)?", path):
                return self.send_json(403, {"error": "forbidden", "detail": limited})
            cmd = re.fullmatch(r"/v1/runs/([0-9a-f]{12})/commands/([0-9]{6})", path)
            if cmd:
                return self.send_json(*command_result(cmd.group(1), cmd.group(2), entry))
            lookup = re.fullmatch(r"/v1/results/([0-9a-f]{64})", path)
            if lookup:
                skip = [x for x in (query.get("skip") or [""])[0].split(",") if x]
                if any(not NAME.fullmatch(x) for x in skip):
                    return self.send_json(400, {"error": "invalid-plan"})
                return self.send_json(200, lookup_state(lookup.group(1), skip))
            m = re.fullmatch(r"/v1/runs/([0-9a-f]{12})(/log|/results)?", path)
            if not m or not os.path.isdir(run_dir(m.group(1))):
                return self.send_json(404, {"error": "not-found"})
            rd = run_dir(m.group(1))
            if not run_visible(m.group(1), entry):
                return self.send_json(404, {"error": "not-found"})
            if m.group(2) == "/log":
                if "offset" not in query:
                    return self.send_file(os.path.join(rd, "log"), "text/plain")
                try:
                    start = max(0, int(query["offset"][0]))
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
                try:
                    with tarfile.open(tmp.name, "w:gz") as tar:
                        tar.add(os.path.join(rd, "results"), arcname="results")
                    return self.send_file(tmp.name, "application/gzip")
                finally:
                    os.unlink(tmp.name)
            with open(os.path.join(rd, "status.json"), encoding="utf-8") as f:
                status = json.load(f)
            if status.get("status") == "queued":
                status["position"] = queue_position(m.group(1))
            if status.get("session"):
                sd = session_dir(m.group(1))
                if status.get("role") == entry.get("id") and status.get("status") in ("queued", "running"):
                    try:  # the coordinator's poll keeps the session alive (emulator_pool.Session.idle_for)
                        with open(os.path.join(sd, "alive"), "w"):
                            pass
                    except OSError:
                        pass
                try:
                    with open(os.path.join(sd, "state.json"), encoding="utf-8") as f:
                        status["session"] = json.load(f)
                except (OSError, ValueError):
                    status["session"] = {"slots": {}}
                status["allowed"] = GUARD.allowed()
                status["load"] = GUARD.load.snapshot()  # the coordinator's Scheduler._load_rest
            try:
                with open(os.path.join(rd, "log"), "rb") as f:
                    status["log_tail"] = f.read()[-3000:].decode("utf-8", "replace")
            except OSError:
                status["log_tail"] = ""
            return self.send_json(200, status)
        except Exception as error:
            self.send_json(500, {"error": "server-error", "detail": str(error)[:200]})

    def read_json_optional(self):
        """The request's JSON object, {} for no body (a DELETE, or a POST with the defaults)."""
        if int(self.headers.get("Content-Length", "0") or 0) <= 0:
            return {}
        return self.read_json()

    def do_DELETE(self):
        try:
            pause = PHONE_PAUSE.fullmatch(self.path.split("?")[0])
            node = NODE_PAUSE.fullmatch(self.path.split("?")[0])
            entry = self.authorized(allow_session=bool(pause or node))
            if not entry:
                return
            pause = PHONE_PAUSE.fullmatch(self.path.split("?")[0])
            if pause:
                return self.send_json(*phone_pause(urllib.parse.unquote(pause.group(1)), "DELETE", self.read_json_optional(), entry))
            node = NODE_PAUSE.fullmatch(self.path.split("?")[0])
            if node:
                return self.send_json(*node_pause(urllib.parse.unquote(node.group(1)), "DELETE", self.read_json_optional(), entry))
            m = re.fullmatch(r"/v1/runs/([0-9a-f]{12})", self.path.split("?")[0])
            if not m:
                return self.send_json(404, {"error": "not-found"})
            return self.send_json(200, {"status": cancel_run(m.group(1), entry.get("id"))})
        except Refused as refused:
            return self.send_json(refused.status, {"error": refused.error, "detail": refused.detail})
        except Exception as error:
            self.send_json(500, {"error": "server-error", "detail": str(error)[:200]})

    def handle_upload(self, entry):
        if entry.get("role") not in ("upload", "branch"):
            raise Refused(403, "forbidden", "this key may not upload")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        unit = (query.get("unit") or [""])[0] in ("1", "true")
        skip = [x for x in (query.get("skip") or [""])[0].split(",") if x]
        classes = [x for x in (query.get("classes") or [""])[0].split(",") if x]
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_UPLOAD:
            raise Refused(413 if length > MAX_UPLOAD else 400, "invalid-body")
        with _cv:
            if len(_queue) >= CONFIG["max_queue"]:
                raise Refused(429, "queue-full", "too many runs are waiting")
        os.makedirs(os.path.join(HOME, "uploads"), exist_ok=True)
        up = tempfile.mkdtemp(prefix="upload-", dir=os.path.join(HOME, "uploads"))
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
            tests = tests_map(emulator_pool.discover_tests(os.path.join(tree, TEST_SOURCES)))
            request = validate_request({"commit": "0" * 40, "classes": classes, "skip": skip, "unit": unit}, with_unit(tests) if unit else tests)
            tests = with_unit(tests) if unit else tests
            content = key_of_dir(tree)
            kind, run_id = answer_or_plan(request, content, tests, entry.get("id"))
            if kind == "cached":
                return self.send_json(202, {"id": run_id, "content": content, "status": "passed", "cached": True})
            request.update(source="upload", upload_dir=tree, upload_root=up, commit=None)
            write_status(run_id, status="queued", content=content, role=entry.get("id"), queued=time.time(), source="upload")
            position = enqueue(run_id, request)
            keep = True
            return self.send_json(202, {"id": run_id, "content": content, "status": "queued", "position": position})
        finally:
            if not keep:
                shutil.rmtree(up, ignore_errors=True)

    def handle_session(self, body, entry):
        """POST /v1/runs {"session": true, ...}: a worker's share of its coordinator's run (key role "coordinator" only)."""
        if entry.get("role") != "coordinator":
            raise Refused(403, "forbidden", "only the coordinator's key may start a session")
        if CONFIG["dispatch_hosts"]:
            raise Refused(409, "coordinator", "this service is the coordinator: it takes no sessions")
        request = validate_session(body)
        with _cv:
            if len(_queue) >= CONFIG["max_queue"]:
                raise Refused(429, "queue-full", "too many runs are waiting")
        run_id = uuid.uuid4().hex[:12]
        sd = session_dir(run_id)
        for d in (os.path.join(sd, "cmd"), os.path.join(sd, "apks"), os.path.join(run_dir(run_id), "results")):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(sd, "classes.json"), "w", encoding="utf-8") as f:
            json.dump(request["classes"], f)
        open(os.path.join(run_dir(run_id), "log"), "ab").close()
        write_status(run_id, status="queued", session=True, role=entry.get("id"), queued=time.time())
        position = enqueue(run_id, request)
        return self.send_json(202, {"id": run_id, "status": "queued", "position": position})

    def handle_apks(self, run_id, entry):
        """POST /v1/runs/<id>/apks: the APKs the coordinator built, for its session (before or after the session started)."""
        session_of(run_id, entry)
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_APKS:
            raise Refused(413 if length > MAX_APKS else 400, "invalid-body")
        apks = os.path.join(session_dir(run_id), "apks")
        if os.path.exists(os.path.join(apks, "ready")):
            raise Refused(409, "apks-sent", "this session has its APKs")
        archive = os.path.join(session_dir(run_id), "apks.tar")
        try:
            with open(archive, "wb") as f:
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise Refused(400, "invalid-body", "the upload ended early")
                    f.write(chunk)
                    left -= len(chunk)
            unpack_apks(archive, apks)
        finally:
            if os.path.exists(archive):
                os.unlink(archive)
        with open(os.path.join(apks, "ready"), "w"):
            pass
        return self.send_json(200, {"status": "received"})

    def do_POST(self):
        try:
            if self.path.split("?")[0] == "/local/login":  # the break-glass sign-in's form (README "Break-glass local sign-in")
                answer = df_localauth.route(LOCAL, OIDC, "POST", self.path, self.headers, df_localauth.read_limited(self.headers, self.rfile) if LOCAL.enabled else None,
                                            self.client_address[0])
                return self.send_raw(*answer)
            path = self.path.split("?")[0]
            sub = re.fullmatch(r"/v1/runs/([0-9a-f]{12})/(apks|commands)", path)
            pause = PHONE_PAUSE.fullmatch(path)
            node = NODE_PAUSE.fullmatch(path)
            if path not in ("/v1/runs", "/v1/uploads") and path not in API.routes and not sub and not pause and not node:
                return self.send_json(404, {"error": "not-found"})
            entry = self.authorized(allow_session=bool(pause or node))
            if not entry:
                return
            if pause:
                return self.send_json(*phone_pause(urllib.parse.unquote(pause.group(1)), "POST", self.read_json_optional(), entry))
            if node:
                return self.send_json(*node_pause(urllib.parse.unquote(node.group(1)), "POST", self.read_json_optional(), entry))
            if path == "/v1/uploads":
                return self.handle_upload(entry)
            if path in API.routes:  # a route a plugin registered (PluginApi.route): its roles only
                roles, handler = API.routes[path]
                if entry.get("role") not in roles:
                    raise Refused(403, "forbidden", "this key may not use this route")
                return handler(self, entry)
            if sub and sub.group(2) == "commands":
                return self.send_json(*post_command(sub.group(1), self.read_json(), entry))
            if sub:
                return self.handle_apks(sub.group(1), entry)
            body = self.read_json()
            if isinstance(body, dict) and "session" in body:
                return self.handle_session(body, entry)
            if entry.get("role") not in ("commit", "coordinator", "branch"):
                raise Refused(403, "forbidden", "this key may not start runs of commits")
            commit = body.get("commit") if isinstance(body, dict) else None
            if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
                raise Refused(400, "invalid-commit", "a full 40-character lowercase commit id is required")
            with _cv:
                if len(_queue) >= CONFIG["max_queue"]:
                    raise Refused(429, "queue-full", "too many runs are waiting")
            bare = os.path.join(HOME, "repo.git")
            ensure_commit_on_main(commit, bare)
            tests = tests_of_commit(bare, commit)
            if isinstance(body, dict) and body.get("unit") is True:
                tests = with_unit(tests)
            request = validate_request(body, tests)
            kind, run_id = answer_or_plan(request, key_of_commit(bare, commit), tests, entry.get("id"))
            if kind == "cached":
                return self.send_json(202, {"id": run_id, "status": "passed", "cached": True})
            write_status(run_id, status="queued", commit=commit, content=request["content"], role=entry.get("id"), queued=time.time())
            position = enqueue(run_id, request)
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
        context.maximum_version = ssl.TLSVersion.TLSv1_2  # macOS's curl (LibreSSL) fails TLS 1.3 with an ECDSA certificate
        context.load_cert_chain(CONFIG["cert"], CONFIG["key"])
        context.set_ecdh_curve("prime256v1")
        server.socket = context.wrap_socket(server.socket, server_side=True)
    elif host not in ("127.0.0.1", "localhost"):
        raise SystemExit("tls=false is for loopback only")
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=idle_loop, daemon=True).start()
    threading.Thread(target=phone_loop, daemon=True).start()
    memory_guard.start(GUARD, guard_file(), memory_sample)
    return server


def load_plugins():
    """Imports the configured plugins and lets each register its routes, executors and rules (a failure stops the service)."""
    try:
        modules = pool_config.load_plugins(_C)
    except pool_config.ConfigError as error:
        raise SystemExit(f"android-pool: configuration: {error}")
    for module in modules:
        getattr(module, "register")(API)
    return modules


PLUGINS = load_plugins()


def load_favicon():
    """Validates and loads the dashboard's icon (the `favicon` setting, none by default); a bad file stops the service."""
    try:
        df_favicon.configure(CONFIG["favicon"])
    except df_favicon.ConfigError as error:
        raise SystemExit(f"android-pool: configuration: {error}")

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "local-admin":  # sudo -u <account> python3 android_pool_service.py local-admin add <name> (README "Break-glass local sign-in")
        sys.exit(df_localauth.cli(sys.argv[2:], os.path.join(HOME, df_localauth.DB_NAME), issuer=CONFIG["title"]))
    load_favicon()
    os.makedirs(os.path.join(HOME, "runs"), exist_ok=True)
    srv = make_server()
    print(f"df-android-pool listening on {CONFIG['listen']} (tls={CONFIG['tls']}, repo={CONFIG['repo']}, branch={CONFIG['branch']}, "
          f"pool {CONFIG['size']}, config {pool_config.config_file() or 'built-in defaults'})", flush=True)

    def on_term(signum, frame):
        stop_for_shutdown()
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    srv.serve_forever()
