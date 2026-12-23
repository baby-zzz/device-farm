#!/usr/bin/env python3
"""The coordinator's side of the worker services (README.md "Coordinator and workers").

The coordinator is the one entry point: one queue of tests for its own emulators AND the emulators of the worker services
named in DF_ANDROID_DISPATCH_HOSTS ("mac2=https://192.0.2.12:8444 mac3=https://192.0.2.13:8444"; a label before "=" names the host
in the log, else its address). For each run of the coordinator, emulator_pool.py's `run`:
  1. asks every worker that answers its /v1/health for a session (POST /v1/runs {"session": true, "classes": {"Class": "fqcn"}}, with
     the coordinator's own key, role "coordinator"): the worker readies its allowed emulators while the coordinator builds;
  2. sends each session the two APKs it built (POST /v1/runs/<id>/apks, a tar of app.apk and test.apk): a worker never builds;
  3. adds each worker emulator that is up to the run's one queue as a RemoteSlot: a test the queue hands it is one command
     (POST /v1/runs/<id>/commands {"slot", "test", "timeout"}, then GET .../commands/<seq> until it is done), so the queue's order
     (longest first), retries, infrastructure handling (a test whose worker stops answering goes back to the front of the queue, for
     any other emulator) and memory guard (the worker's own "allowed", read from its session state) work across hosts as on one Mac;
  4. ends the sessions ({"done": true}) and copies the worker's logcat of failed tests into the run's results, tagged with the host.
The coordinator polls each session's state every second; that poll is also the session's keepalive (a worker ends a session whose
coordinator stopped asking, DF_ANDROID_SESSION_IDLE). TLS: the workers' self-signed certificates, pinned (DF_ANDROID_WORKER_CACERT, one PEM
file with all of them); key: DF_ANDROID_WORKER_KEY_FILE (never logged).
"""
import io
import json
import os
import re
import ssl
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pool_config  # first: it puts ../../shared on the path
import memory_guard

LABEL = re.compile(r"[A-Za-z0-9_.-]{1,40}")
POLL_EVERY = pool_config.load_or_exit()["worker_poll"]  # seconds between two reads of a session's state


def parse_hosts(spec):
    """[(label, url)] from "label=https://host:port https://other:port"; a missing label is the URL's host."""
    hosts = []
    for token in (spec or "").split():
        label, sep, url = token.partition("=")
        if not sep:
            label, url = "", token
        url = url.rstrip("/")
        if not url.startswith(("https://", "http://")):
            raise ValueError(f"not a URL: {token}")
        label = label or urllib.parse.urlparse(url).hostname or url
        if not LABEL.fullmatch(label):
            raise ValueError(f"not a label: {label}")
        hosts.append((label, url))
    return hosts


class Unreachable(Exception):
    pass


class Client:
    """HTTPS calls to one worker service: its pinned certificate, the coordinator's key (read per call, never logged)."""

    def __init__(self, url, key_file=None, cacert=None, timeout=20.0):
        self.url, self.key_file, self.timeout = url, key_file, timeout
        self.context = None
        if url.startswith("https://"):
            self.context = ssl.create_default_context(cafile=cacert) if cacert else ssl.create_default_context()

    def key(self):
        try:
            with open(self.key_file, encoding="utf-8") as f:
                return f.read().strip()
        except (OSError, TypeError):
            raise Unreachable("no worker key")

    def call(self, method, path, body=None, raw=None, ctype=None, timeout=None, auth=True):
        """(status, payload): JSON as a dict, anything else as bytes. Raises Unreachable on a transport error."""
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.url + path, data=data, method=method)
        if auth:
            req.add_header("Authorization", f"Bearer {self.key()}")
        if data is not None:
            req.add_header("Content-Type", ctype or "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout, context=self.context) as r:
                payload = r.read()
                return r.status, (json.loads(payload) if (r.headers.get("Content-Type") or "").startswith("application/json") else payload)
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Unreachable(str(getattr(e, "reason", e))[:200])


def health(url, cacert=None, timeout=4.0):
    """A worker's /v1/health, or None when it does not answer."""
    try:
        status, body = Client(url, cacert=cacert, timeout=timeout).call("GET", "/v1/health", auth=False)
    except Unreachable:
        return None
    return body if status == 200 and isinstance(body, dict) and body.get("ok") else None


class RemoteSlot:
    """Emulator `index` of a worker, as the Scheduler sees a slot (run / park / recover)."""

    def __init__(self, worker, index, parked=False):
        self.worker, self.index, self.host = worker, index, worker.label
        # a phone on the worker's USB (its last `devices` slots): the Scheduler's memory guard leaves it alone
        self.device = index >= worker.size - worker.devices
        self.name = f"{worker.label} pool {index + 1}" + (" (phone)" if self.device else "")
        self.parked = parked

    def run(self, test, timeout):
        t0 = time.time()
        answer = self.worker.command({"slot": self.index, "test": test, "timeout": round(timeout)}, wait=timeout + 120)
        if answer is None:
            return "infra", time.time() - t0, f"{self.worker.label} stopped answering ({self.worker.why or 'no result'})"
        status = answer.get("status")
        if status not in ("passed", "failed", "skipped", "infra"):
            return "infra", time.time() - t0, f"{self.worker.label}: unexpected answer {str(answer)[:120]}"
        return status, float(answer.get("seconds") or 0.0), str(answer.get("detail") or "")

    def cooling(self):
        """Why the worker's phone rests (its session's state "cooling <why>", Session.check_phone), or None."""
        if not self.device:
            return None
        with self.worker.lock:
            state = str(self.worker.slots_state.get(str(self.index)) or "")
        return state[len("cooling "):] if state.startswith("cooling ") else None

    def gone(self):
        """Its worker has left the run (stopped answering, or its session ended): the Scheduler stops probing it."""
        return self.worker.gone()

    @property
    def why(self):
        return f"{self.worker.label}: {self.worker.why}" if self.worker.why else ""

    def park(self):
        self.worker.command({"slot": self.index, "action": "park"}, wait=90)

    def recover(self):
        if self.worker.gone():
            return False, f"{self.worker.label}: {self.worker.why or 'the session ended'}"
        answer = self.worker.command({"slot": self.index, "action": "ready"}, wait=600)
        if answer is None:
            return False, f"{self.worker.label} stopped answering"
        return bool(answer.get("ok")), str(answer.get("detail") or "")[:200]


class Worker:
    """One worker service during one coordinator run."""

    def __init__(self, label, url, client, log=print, poll_every=None, misses=3):
        self.label, self.url, self.client, self.log = label, url, client, log
        self.poll_every, self.max_misses = poll_every if poll_every is not None else POLL_EVERY, misses
        self.size = 0
        self.devices = 0  # of size, the phones on its USB (the last slots)
        self.run_id = None
        self.status = None
        self.slots_state = {}
        self.allowed_now = None
        self.load_now = None
        self.added = {}
        self.ready = self.held = 0
        self.note = ""
        self.why = ""
        self.lost = False
        self.closed = threading.Event()
        self.lock = threading.Lock()

    # --- the session
    def start(self, classes):
        """Asks for a session; False (and a note for the log) when the worker does not answer or refuses."""
        try:
            status, body = self.client.call("GET", "/v1/health", auth=False, timeout=6)
        except Unreachable as e:
            self.note = f"{self.label} left out (does not answer: {e})"
            return False
        if status != 200 or not isinstance(body, dict) or not body.get("ok"):
            self.note = f"{self.label} left out (its health check fails)"
            return False
        self.size = int((body.get("pool") or {}).get("size") or 0)
        self.devices = min(self.size, int((body.get("pool") or {}).get("devices") or 0))
        self.allowed_now = (body.get("pool") or {}).get("allowed")
        self.load_now = memory_guard.load_cooldown(body.get("memory"))
        try:
            status, body = self.client.call("POST", "/v1/runs", {"session": True, "classes": classes}, timeout=30)
        except Unreachable as e:
            self.note = f"{self.label} left out (does not answer: {e})"
            return False
        if status != 202 or not isinstance(body, dict) or not body.get("id"):
            self.note = f"{self.label} left out (refused the session: {str(body)[:160]})"
            return False
        self.run_id, self.status = body["id"], body.get("status")
        where = f", waiting in its queue at position {body.get('position')}" if (body.get("position") or 0) > 1 else ""
        phones = f" ({self.devices} of them phones)" if self.devices else ""
        self.log(f"android-pool: {self.label}: session {self.run_id} ({self.url}), {self.size} emulators{phones}{where}")
        threading.Thread(target=self._poll_loop, daemon=True).start()
        return True

    def gone(self):
        return self.lost or self.status not in (None, "queued", "running")

    def allowed(self):
        """The worker's memory guard: how many of its emulators may receive new tests (None: not known, no limit)."""
        return self.allowed_now

    def load(self):
        """The worker's "load" while it is in its load cooldown, else None (also for a worker too old to say)."""
        return self.load_now

    def poll(self):
        try:
            status, body = self.client.call("GET", f"/v1/runs/{self.run_id}", timeout=15)
        except Unreachable as e:
            return False, str(e)
        if status != 200 or not isinstance(body, dict):
            return False, f"HTTP {status}"
        with self.lock:
            self.status = body.get("status")
            session = body.get("session") or {}
            self.slots_state = dict(session.get("slots") or {})
            if body.get("allowed") is not None:
                self.allowed_now = body.get("allowed")
            self.load_now = memory_guard.load_cooldown(body)
        return True, ""

    def _poll_loop(self):
        misses = 0
        while not self.closed.is_set():
            ok, why = self.poll()
            if ok:
                misses = 0
                if self.status not in ("queued", "running"):
                    self.why = f"its session ended ({self.status})"
                    return
            else:
                misses += 1
                if misses >= self.max_misses:
                    self.lost, self.why = True, f"no answer for {misses} polls: {why}"
                    self.log(f"android-pool: {self.label} stopped answering: its tests go to the other emulators")
                    return
            self.closed.wait(self.poll_every)

    def send_apks(self, apks):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, path in zip(("app.apk", "test.apk"), apks):
                tar.add(path, arcname=name)
        t0 = time.time()
        try:
            status, body = self.client.call("POST", f"/v1/runs/{self.run_id}/apks", raw=buf.getvalue(), ctype="application/x-tar", timeout=300)
        except Unreachable as e:
            self.lost, self.why = True, f"the APKs did not arrive: {e}"
            return False
        if status != 200:
            self.why = f"the APKs were refused: {str(body)[:160]}"
            self.lost = True
            return False
        self.log(f"android-pool: {self.label}: APKs sent ({len(buf.getvalue()) // 1048576} MB in {time.time() - t0:.1f} s)")
        return True

    def feed(self, apks, add, scheduler):
        """The Scheduler's producer for this worker: sends the APKs, then adds each emulator as it is up (or parked by its memory
        guard), until all are in, the worker is gone, or the run has nothing left."""
        if self.run_id is None:
            return
        if not self.send_apks(apks):
            self.log(f"android-pool: {self.label}: {self.why}: left out")
            return
        while not scheduler.finished() and not self.gone():
            with self.lock:
                states = dict(self.slots_state)
            for key, state in sorted(states.items()):
                index = int(key)
                if index in self.added or (self.size and index >= self.size):
                    continue
                if state in ("up", "parked") or state.startswith("cooling "):  # a cooling phone joins and waits (Scheduler._cooling)
                    slot = RemoteSlot(self, index, parked=state == "parked")
                    self.added[index] = slot
                    if state != "parked":
                        self.ready += 1
                    else:
                        self.held += 1
                    add(slot)
                elif state.startswith("down"):
                    self.added[index] = None
                    self.log(f"android-pool: {self.label} pool {index + 1}: could not be readied ({state[5:]})")
            if self.size and len(self.added) >= self.size:
                return
            time.sleep(self.poll_every / 2)

    def command(self, payload, wait):
        """One command for the session; its result, or None when the worker stopped answering or the wait ran out."""
        if self.run_id is None or self.gone():
            return None
        try:
            status, body = self.client.call("POST", f"/v1/runs/{self.run_id}/commands", payload, timeout=30)
        except Unreachable as e:
            self.why = str(e)
            return None
        if status != 202 or not isinstance(body, dict) or "seq" not in body:
            self.why = f"command refused: {str(body)[:160]}"
            return None
        deadline, misses = time.time() + wait, 0
        while time.time() < deadline:
            try:
                status, answer = self.client.call("GET", f"/v1/runs/{self.run_id}/commands/{body['seq']}", timeout=15)
                misses = 0
            except Unreachable as e:
                misses += 1
                self.why = str(e)
                if misses >= self.max_misses or self.lost:
                    return None
                time.sleep(1)
                continue
            if status == 200 and isinstance(answer, dict) and answer.get("done"):
                return answer
            if status != 200:
                self.why = f"HTTP {status}: {str(answer)[:120]}"
                return None
            time.sleep(0.3)
        self.why = f"no result within {wait:.0f} s"
        return None

    def describe(self):
        if self.run_id is None:
            return self.note
        if self.lost or (self.gone() and not self.ready):
            return f"{self.label} {self.ready} ({self.why})"
        return f"{self.label} {self.ready}" + (f" (+{self.held} held back by its memory guard)" if self.held else "")

    def finish(self, results):
        """Ends the session and copies its logcat of failed tests into results/logcat (file names tagged with the host)."""
        if self.run_id is None:
            return
        try:
            if not self.gone():
                self.client.call("POST", f"/v1/runs/{self.run_id}/commands", {"done": True}, timeout=15)
                for _ in range(60):
                    if not self.poll()[0] or self.status not in ("queued", "running"):
                        break
                    time.sleep(0.5)
            self.closed.set()
            status, data = self.client.call("GET", f"/v1/runs/{self.run_id}/results", timeout=120)
            if status == 200 and isinstance(data, bytes):
                copy_logcat(data, os.path.join(results, "logcat"), self.label)
        except (Unreachable, tarfile.TarError, OSError) as e:
            self.log(f"android-pool: {self.label}: could not fetch its logcat ({str(e)[:120]})")
        finally:
            self.closed.set()

    def cancel(self):
        self.closed.set()
        if self.run_id is None or self.status not in ("queued", "running") or self.lost:
            return
        try:
            self.client.call("DELETE", f"/v1/runs/{self.run_id}", timeout=10)
        except Unreachable:
            pass


def copy_logcat(archive, target, label, limit=64 * 1024 * 1024):
    """The worker's results/logcat/*.txt into target, "-pool<n>-" becoming "-<label>-pool<n>-"; nothing else of the archive."""
    os.makedirs(target, exist_ok=True)
    total = 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        for m in tar.getmembers():
            name = os.path.basename(m.name)
            if not (m.isreg() and m.name.startswith("results/logcat/") and m.name.count("/") == 2 and re.fullmatch(r"[\w.\-]+\.txt", name)):
                continue
            total += m.size
            if total > limit:
                break
            tagged = re.sub(r"-pool(\d+)-", lambda x: f"-{label}-pool{x.group(1)}-", name, count=1)
            with tar.extractfile(m) as src, open(os.path.join(target, tagged), "wb") as dst:
                dst.write(src.read())


def start_sessions(spec, classes, log=print, key_file=None, cacert=None):
    """The workers of a coordinator's run: a session asked of each worker that answers (side by side); the others are logged and
    left out. Returns every Worker (the ones left out have no run id and describe why)."""
    cfg = pool_config.load_or_exit()  # worker_key_file / worker_cacert (legacy DF_ANDROID_WORKER_KEY_FILE / DF_ANDROID_WORKER_CACERT)
    key_file = key_file or cfg["worker_key_file"]
    cacert = cacert or (cfg["worker_cacert"] if os.path.exists(cfg["worker_cacert"]) else None)
    try:
        hosts = parse_hosts(spec)
    except ValueError as e:
        log(f"android-pool: DF_ANDROID_DISPATCH_HOSTS: {e}: no workers")
        return []
    workers = [Worker(label, url, Client(url, key_file, cacert), log=log) for label, url in hosts]
    threads = [threading.Thread(target=w.start, args=(classes,), daemon=True) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    for w in workers:
        if w.run_id is None:
            log(f"android-pool: {w.note or w.label + ' left out'}")
    return workers


def probe(spec, cacert=None, timeout=4.0):
    """The workers' health side by side, for the coordinator's own /v1/health: [{"label", "url", "ok", "busy", "queued", "size",
    "allowed", "running", "phones"}]."""
    try:
        hosts = parse_hosts(spec)
    except ValueError:
        return []
    out = [None] * len(hosts)

    def one(i, label, url):
        h = health(url, cacert=cacert, timeout=timeout)
        pool = (h or {}).get("pool") or {}
        out[i] = {"label": label, "url": url, "ok": bool(h), "busy": (h or {}).get("busy"), "queued": (h or {}).get("queued"),
                  "size": pool.get("size"), "devices": pool.get("devices") or 0,
                  # for the totals: the emulators its memory guard allows plus its phones (never held back)
                  "allowed": ((pool.get("allowed") or 0) + (pool.get("devices") or 0)) if h else 0, "memory": (h or {}).get("memory"),
                  "running": pool.get("running"),  # its emulators running a test now (None from an older worker)
                  "phones": [p for p in (pool.get("phones") or []) if isinstance(p, dict)][:8]}
    threads = [threading.Thread(target=one, args=(i, label, url), daemon=True) for i, (label, url) in enumerate(hosts)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 2)
    return [o or {"label": hosts[i][0], "url": hosts[i][1], "ok": False, "allowed": 0} for i, o in enumerate(out)]
