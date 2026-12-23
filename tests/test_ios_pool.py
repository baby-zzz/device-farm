"""Tests of the iOS pool service (ios-pool/service/ios_pool_service.py) and the scripts it runs: python3 -m unittest discover -s tests"""
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
# the services' own memory guards stay off in the tests: on a developer's Mac under pressure they would shut its pool down
os.environ["DF_MEM_GUARD"] = "0"
os.environ["DF_LOAD_GUARD"] = "0"  # the load of the Mac these tests run on decides nothing
import _paths  # noqa: E402,F401  (puts shared/ and the Android service on the path)
SERVICE, SCRIPTS = _paths.IOS_SERVICE, _paths.IOS_SCRIPTS
# The service's code has generic defaults: these tests run it with the example project's values (fixtures/ios-project.conf.json)
os.environ["DF_IOS_CONFIG"] = os.path.join(HERE, "fixtures", "ios-project.conf.json")
# the client scripts (pool-service-run.sh, pool-remote-run.sh) read the example project's upload paths from its project file
os.environ["DF_IOS_PROJECT_ENV"] = os.path.join(HERE, "fixtures", "ios-project.env")
spec = importlib.util.spec_from_file_location("svc", os.path.join(SERVICE, "ios_pool_service.py"))
svc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(svc)

TESTS = {"AUITests": {"testOne", "testTwo"}, "BUITests": {"testThree"}}
SWIFT = "final class {c}: XCTestCase {{\n{funcs}\n}}\n"


def sh(*args, cwd=None):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


class CheckoutAfterAKilledGit(unittest.TestCase):
    """A killed git leaves its index.lock; the next run must not fail on it, but a fresh lock may have an owner."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_home, svc.HOME = svc.HOME, self.tmp
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(setattr, svc, "HOME", self.old_home)
        origin = os.path.join(self.tmp, "origin")
        sh("git", "init", "-q", origin)
        self.commits = []
        for text in ("one", "two"):
            with open(os.path.join(origin, "file"), "w") as f:
                f.write(text)
            sh("git", "add", "file", cwd=origin)
            sh("git", "-c", "core.hooksPath=/dev/null", "commit", "-qm", text, cwd=origin)
            self.commits.append(sh("git", "rev-parse", "HEAD", cwd=origin))
        sh("git", "clone", "-q", "--bare", origin, os.path.join(self.tmp, "repo.git"))
        self.work = svc.checkout(self.commits[0])
        self.lock = os.path.join(self.tmp, "repo.git", "worktrees", "src", "index.lock")
        open(self.lock, "w").close()

    def test_a_stale_lock_is_removed(self):
        old = time.time() - svc.GIT_TIMEOUT - 5
        os.utime(self.lock, (old, old))
        svc.checkout(self.commits[1])
        with open(os.path.join(self.work, "file")) as f:
            self.assertEqual(f.read(), "two")
        self.assertFalse(os.path.exists(self.lock))

    def test_a_fresh_lock_is_kept(self):
        with self.assertRaisesRegex(RuntimeError, "index.lock"):
            svc.checkout(self.commits[1])
        self.assertTrue(os.path.exists(self.lock))


class ShutdownStopsTheRun(unittest.TestCase):
    """launchd's SIGTERM must reach the running job's process group so its scripts clean up (cancel their runs on other Macs)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_home, svc.HOME = svc.HOME, self.tmp
        self.run_id = "r1"
        os.makedirs(svc.run_dir(self.run_id))

    def tearDown(self):
        svc.HOME = self.old_home
        svc._state.update(run=None, proc=None)

    def start(self, script):
        proc = subprocess.Popen(["bash", "-c", script], start_new_session=True)
        svc._state.update(run=self.run_id, proc=proc)
        return proc

    def test_the_job_gets_sigterm_and_the_run_is_recorded_cancelled(self):
        marker = os.path.join(self.tmp, "cleaned")
        proc = self.start(f'trap "touch {marker}; exit 0" TERM; sleep 30 & wait')
        time.sleep(0.5)  # the trap is installed
        self.assertEqual(svc.stop_for_shutdown(grace=5), self.run_id)
        self.assertTrue(os.path.exists(marker), "the job's own cleanup did not run")
        self.assertIsNotNone(proc.poll())
        with open(os.path.join(svc.run_dir(self.run_id), "status.json")) as f:
            status = json.load(f)
        self.assertEqual((status["status"], status["exit"]), ("cancelled", 75))

    def test_a_job_that_ignores_sigterm_is_killed_after_the_grace_period(self):
        proc = self.start('trap "" TERM; sleep 30')
        time.sleep(0.5)
        started = time.time()
        svc.stop_for_shutdown(grace=1)
        self.assertLess(time.time() - started, 10)
        self.assertIsNotNone(proc.wait(timeout=5))

    def test_nothing_running_is_fine(self):
        svc._state.update(run=None, proc=None)
        self.assertIsNone(svc.stop_for_shutdown(grace=1))

    def test_a_child_that_outlives_its_leader_is_killed_too(self):
        # the leader exits on SIGTERM at once; its child (a leg blocked in a hung xcodebuild defers bash's SIGTERM) must not keep running
        pidfile = os.path.join(self.tmp, "child")
        proc = self.start(f'bash -c \'trap "" TERM; echo $$ > {pidfile}; sleep 60\' & wait')
        for _ in range(50):
            if os.path.exists(pidfile) and open(pidfile).read().strip():
                break
            time.sleep(0.1)
        child = int(open(pidfile).read())
        svc.stop_for_shutdown(grace=1)
        self.assertIsNotNone(proc.wait(timeout=5))
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(child, signal.SIGKILL)
            self.fail("the child outlived the stop")


class RunProcessLeavesNothingBehind(unittest.TestCase):
    """A run that ends (or is stopped at its time limit) leaves no process of its group running: a straggler held the UI lock of the next runs."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = (svc.HOME, svc.STOP_GRACE, svc.CONFIG.get("timeout"))
        svc.HOME, svc.STOP_GRACE = self.tmp, 1
        os.makedirs(svc.run_dir("r1"))

    def tearDown(self):
        svc.HOME, svc.STOP_GRACE, svc.CONFIG["timeout"] = self.old
        svc._state.update(proc=None)

    def child_gone(self, pidfile):
        child = int(open(pidfile).read())
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.1)
        os.kill(child, signal.SIGKILL)
        return False

    def test_a_straggler_of_a_finished_run_is_killed(self):
        pidfile = os.path.join(self.tmp, "child")
        svc.CONFIG["timeout"] = 30
        code = svc.run_process("r1", ["bash", "-c", f'bash -c \'trap "" TERM; echo $$ > {pidfile}; sleep 60\' & sleep 0.5; exit 3'], self.tmp, dict(os.environ))
        self.assertEqual(code, 3)
        self.assertTrue(self.child_gone(pidfile), "the straggler outlived its run")

    def test_a_straggler_of_a_timed_out_run_is_killed(self):
        pidfile = os.path.join(self.tmp, "child")
        svc.CONFIG["timeout"] = 1
        started = time.time()
        code = svc.run_process("r1", ["bash", "-c", f'bash -c \'trap "" TERM; echo $$ > {pidfile}; sleep 60\' & wait'], self.tmp, dict(os.environ))
        self.assertEqual(code, 75)
        self.assertLess(time.time() - started, 15)
        self.assertTrue(self.child_gone(pidfile), "the straggler outlived its run")


class Validation(unittest.TestCase):
    def good(self, **over):
        body = {"commit": "a" * 40, "size": 2, "plan": [[0, "AUITests/testOne", 10], [1, "BUITests", 5]]}
        body.update(over)
        return body

    def test_accepts_a_valid_request(self):
        req = svc.validate_request(self.good(), TESTS)
        self.assertEqual(req["plan_lines"], ["0 AUITests/testOne 10", "1 BUITests 5"])
        self.assertEqual((req["runtime"], req["coverage"]), ("iOS-27-2", "NO"))

    def test_refuses_bad_input(self):
        cases = [
            ("not-an-object", []),
            ("invalid-commit", self.good(commit="main")),
            ("invalid-commit", self.good(commit="A" * 40)),
            ("invalid-size", self.good(size=0)),
            ("invalid-size", self.good(size=99)),
            ("invalid-size", self.good(size=True)),
            ("invalid-environment", self.good(runtime="iOS-27-0; rm -rf /")),
            ("invalid-environment", self.good(deviceType="iPad-1")),
            ("invalid-environment", self.good(coverage="MAYBE")),
            ("invalid-plan", self.good(plan=[])),
            ("invalid-plan", self.good(plan=[[0, "AUITests"]])),
            ("invalid-plan", self.good(plan=[[5, "AUITests", 1]])),
            ("invalid-plan", self.good(plan=[[0, "AUITests/../x", 1]])),
            ("invalid-plan", self.good(plan=[[0, "AUITests", -1]])),
            ("unknown-test", self.good(plan=[[0, "NopeUITests", 1]])),
            ("unknown-test", self.good(plan=[[0, "AUITests/testNope", 1]])),
        ]
        for code, body in cases:
            with self.assertRaises(svc.Refused, msg=code) as raised:
                svc.validate_request(body, TESTS)
            self.assertEqual(raised.exception.status, 400)
            if code != "not-an-object":
                self.assertEqual(raised.exception.error, code)

    def test_a_plan_may_hold_the_unit_tests_item_and_nothing_else_of_theirs(self):
        req = svc.validate_request(self.good(plan=[[0, "ExampleTests/all", 250], [1, "AUITests", 5]]), svc.with_unit(TESTS))
        self.assertEqual(req["plan_lines"], ["0 ExampleTests/all 250", "1 AUITests 5"])
        for name in ("ExampleTests/other", "ExampleTests/all/x"):
            with self.assertRaises(svc.Refused):
                svc.validate_request(self.good(plan=[[0, name, 1]]), svc.with_unit(TESTS))
        with self.assertRaises(svc.Refused):  # only through with_unit: the UI tests alone do not have it
            svc.validate_request(self.good(plan=[[0, "ExampleTests/all", 1]]), TESTS)

    def test_available_tests_reads_swift_sources(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "AUITests.swift"), "w").write("func testOne() {}\nfunc helper() {}\nfunc testTwo() {}")
            open(os.path.join(d, "Other.swift"), "w").write("func testX() {}")
            self.assertEqual(svc.available_tests(d), {"AUITests": {"testOne", "testTwo"}})
        self.assertEqual(svc.available_tests("/nonexistent"), {})


class DispatchValidation(unittest.TestCase):
    def test_accepts_and_refuses(self):
        ok = svc.validate_dispatch_request({"commit": "a" * 40, "classes": ["AUITests"], "skip": ["AUITests/testOne"], "coverage": "YES"}, TESTS)
        self.assertEqual((ok["classes"], ok["skip"], ok["coverage"]), (["AUITests"], ["AUITests/testOne"], "YES"))
        self.assertEqual(svc.validate_dispatch_request({"commit": "a" * 40}, TESTS)["classes"], [])
        self.assertEqual([svc.validate_dispatch_request(dict({"commit": "a" * 40}, **extra), TESTS)["unit"] for extra in ({}, {"unit": True})], [False, True])
        for body, code in (
            ({"commit": "main"}, "invalid-commit"),
            ({"commit": "a" * 40, "coverage": "x"}, "invalid-environment"),
            ({"commit": "a" * 40, "classes": ["AUITests/testOne"]}, "invalid-plan"),
            ({"commit": "a" * 40, "classes": "AUITests"}, "invalid-plan"),
            ({"commit": "a" * 40, "skip": ["Nope/testX"]}, "unknown-test"),
            ({"commit": "a" * 40, "skip": ["AUITests; rm -rf /"]}, "invalid-plan"),
            ({"commit": "a" * 40, "unit": "yes"}, "invalid-plan"),
            # the unit tests only through "unit", never as a named class
            ({"commit": "a" * 40, "classes": ["ExampleTests"]}, "unknown-test"),
        ):
            with self.assertRaises(svc.Refused) as raised:
                svc.validate_dispatch_request(body, TESTS)
            self.assertEqual(raised.exception.error, code)


class Auth(unittest.TestCase):
    def test_authenticate(self):
        keys = [{"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"secret").hexdigest()}]
        self.assertEqual(svc.authenticate("Bearer secret", keys)["id"], "ci")
        self.assertIsNone(svc.authenticate("Bearer wrong", keys))
        self.assertIsNone(svc.authenticate("secret", keys))
        self.assertIsNone(svc.authenticate(None, keys))
        self.assertIsNone(svc.authenticate("Bearer secret", []))

    def test_load_keys_tolerates_a_missing_or_broken_file(self):
        self.assertEqual(svc.load_keys("/nonexistent"), [])
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            f.write("{nope")
            f.flush()
            self.assertEqual(svc.load_keys(f.name), [])


class FakeDevice:
    """A stand-in for the device worker, for the coordinator's tests: records what it is sent, answers as `state` says."""

    def __init__(self, name="Test iPhone"):
        self.name = name
        self.state = {"available": True, "reason": "", "final": "passed", "log": "device: ✔ BUITests/testThree 4.0 s\n"}
        self.trees, self.runs, self.deleted, self.pauses = [], [], [], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, status, payload, ctype="application/json"):
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self):
                return self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/v1/health":
                    st = fake.state
                    device = {"available": st["available"], "state": "available" if st["available"] else "away", "reason": st["reason"], "name": fake.name,
                              "model": "iPhone XR", "os": "18.7"}
                    if st.get("paused"):
                        device.update(paused=st["paused"], paused_usable=st.get("paused_usable", True))
                    return self.reply(200, {"ok": True, "busy": False, "mode": "device", "device": device})
                if path.endswith("/log"):
                    offset = int(self.path.split("offset=")[1]) if "offset=" in self.path else 0
                    return self.reply(200, fake.state["log"].encode()[offset:], "text/plain")
                if path.endswith("/results"):
                    buf = io.BytesIO()
                    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                        info = tarfile.TarInfo("results/TestResults-fake-device.xcresult")
                        info.type = tarfile.DIRTYPE
                        info.mode = 0o755
                        tar.addfile(info)
                        payload = b"device\n"
                        info = tarfile.TarInfo("results/TestResults-fake-device.xcresult/Info.plist")
                        info.size = 0
                        tar.addfile(info, io.BytesIO(b""))
                        info = tarfile.TarInfo("results/TestResults-fake-device.xcresult/Info.txt")
                        info.size = len(payload)
                        tar.addfile(info, io.BytesIO(payload))
                        evil = tarfile.TarInfo("../escape.txt")
                        evil.size = 1
                        tar.addfile(evil, io.BytesIO(b"x"))
                    return self.reply(200, buf.getvalue(), "application/gzip")
                st = fake.state
                payload = {"status": st["final"]}
                if st["final"] == "unavailable":
                    payload["reason"] = st["reason"]
                return self.reply(200, payload)

            def do_POST(self):
                data = self.body()
                if self.path == "/v1/device/pause":
                    if self.headers.get("Authorization") != "Bearer k-device":
                        return self.reply(401, {"error": "unauthorized"})
                    fake.pauses.append(("POST", json.loads(data)))
                    return self.reply(200, {"paused": {"until": time.time() + 60}})
                if self.path == "/v1/trees":
                    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                        fake.trees.append(sorted(m.name for m in tar.getmembers() if m.isreg()))
                    return self.reply(201, {"tree": "aaaaaaaaaaaa"})
                fake.runs.append(json.loads(data))
                if self.headers.get("Authorization") != "Bearer k-device":
                    return self.reply(401, {"error": "unauthorized"})
                return self.reply(202, {"id": "bbbbbbbbbbbb", "status": "queued"})

            def do_DELETE(self):
                if self.path == "/v1/device/pause":
                    fake.pauses.append(("DELETE", None))
                    return self.reply(200, {"paused": None, "was_paused": True})
                fake.deleted.append(self.path)
                return self.reply(200, {"status": "cancelled"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class Service(unittest.TestCase):
    """The whole service against a local origin repository: provenance, validation, a run, busy, timeout."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = cls.tmp.name
        cls.origin = os.path.join(t, "origin")
        sh("git", "init", "-q", "-b", "main", cls.origin)
        os.makedirs(os.path.join(cls.origin, "ios/ExampleUITests"))
        os.makedirs(os.path.join(cls.origin, "ios/scripts"))
        for c, funcs in (("AUITests", ["testOne", "testTwo"]), ("BUITests", ["testThree"])):
            open(os.path.join(cls.origin, f"ios/ExampleUITests/{c}.swift"), "w").write(SWIFT.format(c=c, funcs="\n".join(f"func {f}() {{}}" for f in funcs)))
        cls.write_pool_test("echo \"plan: $(cat \"$IOS_POOL_PLAN_FILE\" | tr '\\n' ';') size=$IOS_POOL_SIZE\"; echo ok > \"$RESULTS_DIR/r.txt\"; exit 0")
        sh("git", "add", "-A", cwd=cls.origin)
        sh("git", "commit", "-qm", "one", cwd=cls.origin)
        cls.good_commit = sh("git", "rev-parse", "HEAD", cwd=cls.origin)
        sh("git", "checkout", "-q", "-b", "side", cwd=cls.origin)
        open(os.path.join(cls.origin, "side.txt"), "w").write("x")
        sh("git", "add", "-A", cwd=cls.origin)
        sh("git", "commit", "-qm", "side", cwd=cls.origin)
        cls.side_commit = sh("git", "rev-parse", "HEAD", cwd=cls.origin)
        sh("git", "checkout", "-q", "main", cwd=cls.origin)

        svc.HOME = os.path.join(t, "home")
        os.makedirs(svc.HOME)
        svc.CONFIG.update(repo=cls.origin, branch="main", tls=False, listen="127.0.0.1:0", keys=os.path.join(t, "keys.json"), timeout=20, keep=2)
        json.dump(
            {"keys": [
                {"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"k-ci").hexdigest()},
                {"id": "ro", "role": "read", "sha256": hashlib.sha256(b"k-ro").hexdigest()},
                {"id": "other", "role": "commit", "sha256": hashlib.sha256(b"k-other").hexdigest()},
                {"id": "hook", "role": "upload", "sha256": hashlib.sha256(b"k-hook").hexdigest()},
                {"id": "mac1", "role": "branch", "sha256": hashlib.sha256(b"k-branch").hexdigest()},
                {"id": "coord", "role": "coordinator", "sha256": hashlib.sha256(b"k-coord").hexdigest()},
            ]},
            open(svc.CONFIG["keys"], "w"),
        )
        cls.server = svc.make_server()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        try:
            cls.tmp.cleanup()
        except OSError:  # the service's thread may still write a log line while the directory goes: not a test failure
            shutil.rmtree(cls.tmp.name, ignore_errors=True)

    @classmethod
    def write_pool_test(cls, body):
        path = os.path.join(cls.origin, "ios/scripts/pool-test.sh")
        open(path, "w").write("#!/bin/bash\n" + body + "\n")

    def call(self, method, path, body=None, key="k-ci"):
        req = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode())
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
                return r.status, (json.loads(data) if r.headers["Content-Type"] == "application/json" else data)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def request(self, commit=None, **over):
        body = {"commit": commit or self.good_commit, "size": 2, "plan": [[0, "AUITests/testOne", 3], [1, "BUITests", 3]]}
        body.update(over)
        return body

    def wait(self, run_id, until=("passed", "failed", "timeout", "error")):
        for _ in range(200):
            _, status = self.call("GET", f"/v1/runs/{run_id}")
            if status["status"] in until:
                return status
            time.sleep(0.1)
        self.fail("run did not finish")

    def test_health_needs_no_key(self):
        self.assertEqual(self.call("GET", "/v1/health", key=None)[1]["ok"], True)

    def test_ui_needs_no_key(self):
        code, data = self.call("GET", "/", key=None)
        self.assertEqual(code, 200)
        html_text = data.decode("utf-8")
        self.assertIn("Example iOS Simulator Pool", html_text)
        self.assertIn("Total Capacity", html_text)
        self.assertIn("Pool State", html_text)
        self.assertIn("Recent Errors", html_text)

    def test_ui_state_needs_no_key(self):
        code, data = self.call("GET", "/v1/ui-state", key=None)
        self.assertEqual(code, 200)
        self.assertEqual(data["service"], "ios-pool")
        self.assertIn("pool", data)
        self.assertIn("nodes", data)
        self.assertIn("status", data)
        self.assertIn("recent_runs", data)
        self.assertIn("errors", data)

    def test_requires_a_key(self):
        self.assertEqual(self.call("POST", "/v1/runs", self.request(), key=None)[0], 401)
        self.assertEqual(self.call("POST", "/v1/runs", self.request(), key="wrong")[0], 401)
        self.assertEqual(self.call("GET", "/v1/runs/aaaaaaaaaaaa", key=None)[0], 401)

    def test_a_read_key_cannot_start_runs(self):
        self.assertEqual(self.call("POST", "/v1/runs", self.request(), key="k-ro")[0], 403)

    def test_refuses_a_commit_that_is_not_on_main(self):
        status, body = self.call("POST", "/v1/runs", self.request(commit=self.side_commit))
        self.assertEqual((status, body["error"]), (403, "not-on-main"))
        status, body = self.call("POST", "/v1/runs", self.request(commit="b" * 40))
        self.assertEqual((status, body["error"]), (403, "not-on-main"))

    def test_refuses_bad_requests_and_unknown_tests(self):
        self.assertEqual(self.call("POST", "/v1/runs", self.request(size=0))[1]["error"], "invalid-size")
        self.assertEqual(self.call("POST", "/v1/runs", self.request(plan=[[0, "AUITests/testNope", 1]]))[1]["error"], "unknown-test")
        self.assertEqual(self.call("POST", "/v1/runs", self.request(commit="main"))[1]["error"], "invalid-commit")

    def test_a_run_passes_and_returns_its_results(self):
        status, body = self.call("POST", "/v1/runs", self.request())
        self.assertEqual(status, 202)
        final = self.wait(body["id"])
        self.assertEqual((final["status"], final["exit"]), ("passed", 0))
        self.assertIn("plan: 0 AUITests/testOne 3;1 BUITests 3; size=2", final["log_tail"])
        _, log = self.call("GET", f"/v1/runs/{body['id']}/log")
        self.assertIn(b"size=2", log)
        _, tgz = self.call("GET", f"/v1/runs/{body['id']}/results")
        self.assertTrue(tgz[:2] == b"\x1f\x8b")
        self.assertEqual(self.call("GET", "/v1/runs/zzzzzzzzzzzz")[0], 404)

    def test_a_failing_run_is_reported_and_a_busy_service_says_so(self):
        release = self.hold_release()
        self.write_pool_test(f"while [ ! -e {release} ]; do sleep 0.1; done; exit 1")
        sh("git", "commit", "-qam", "slow-fail", cwd=self.origin)
        commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        status, body = self.call("POST", "/v1/runs", self.request(commit=commit))
        self.assertEqual(status, 202)
        self.wait_running(body["id"])
        # a second request waits in the queue behind the running one, and runs after it
        status2, queued = self.call("POST", "/v1/runs", self.request(commit=commit))
        self.assertEqual((status2, queued["status"], queued["position"]), (202, "queued", 1))
        health = self.call("GET", "/v1/health", key=None)[1]
        self.assertEqual((health["busy"], health["queued"], health["mode"]), (True, 1, "worker"))
        self.assertEqual(self.call("GET", f"/v1/runs/{queued['id']}")[1]["position"], 1)
        open(release, "w").close()  # let the runs finish
        final = self.wait(body["id"])
        self.assertEqual((final["status"], final["exit"]), ("failed", 1))
        self.assertEqual(self.wait(queued["id"])["status"], "failed")

    def test_a_full_queue_refuses_more(self):
        release = self.hold_release()
        self.write_pool_test(f"while [ ! -e {release} ]; do sleep 0.1; done; exit 0")
        sh("git", "commit", "-qam", "slow", cwd=self.origin)
        commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        svc.CONFIG["max_queue"] = 1
        try:
            first = self.call("POST", "/v1/runs", self.request(commit=commit))
            self.wait_running(first[1]["id"])  # it has left the queue, so the next one fills it
            ids = [first] + [self.call("POST", "/v1/runs", self.request(commit=commit)) for _ in range(2)]
        finally:
            svc.CONFIG["max_queue"] = 8
        codes = [c for c, _ in ids]
        self.assertEqual(codes[:2], [202, 202])
        self.assertEqual((codes[2], ids[2][1]["error"]), (429, "queue-full"))
        open(release, "w").close()  # let the runs finish
        for _, body in ids[:2]:
            self.wait(body["id"])

    def hold_release(self):
        """A unique file path: a fake test run that waits for it stays running until the test lets it go (no fixed sleeps)."""
        return os.path.join(self.tmp.name, f"release-{uuid.uuid4().hex}")

    def wait_running(self, run_id):
        """Until the run has left the queue and runs (a loaded machine takes a while to start it)."""
        for _ in range(200):
            if self.call("GET", f"/v1/runs/{run_id}")[1]["status"] == "running":
                return
            time.sleep(0.1)
        self.fail("the run never started")

    def slow_commit(self, body="sleep 60"):
        self.write_pool_test(f"{body}  # {uuid.uuid4().hex}")  # unique, so every test gets a commit of its own
        sh("git", "commit", "-qam", "slow", cwd=self.origin)
        return sh("git", "rev-parse", "HEAD", cwd=self.origin)

    def test_cancel_stops_a_running_run_and_frees_a_queued_one(self):
        commit = self.slow_commit()
        _, running = self.call("POST", "/v1/runs", self.request(commit=commit))
        for _ in range(100):  # until it really runs
            if self.call("GET", f"/v1/runs/{running['id']}")[1]["status"] == "running":
                break
            time.sleep(0.1)
        _, queued = self.call("POST", "/v1/runs", self.request(commit=commit))
        self.assertEqual(self.call("DELETE", f"/v1/runs/{queued['id']}", key="k-other")[1]["error"], "forbidden")
        self.assertEqual(self.call("DELETE", f"/v1/runs/{queued['id']}")[1]["status"], "cancelled")
        self.assertEqual(self.call("GET", f"/v1/runs/{queued['id']}")[1]["status"], "cancelled")
        self.assertEqual(self.call("GET", "/v1/health", key=None)[1]["queued"], 0)
        self.assertEqual(self.call("DELETE", f"/v1/runs/{running['id']}")[1]["status"], "cancelling")
        final = self.wait(running["id"], until=("cancelled", "passed", "failed", "timeout", "error"))
        self.assertEqual((final["status"], final["exit"]), ("cancelled", 75))
        self.assertEqual(self.call("DELETE", f"/v1/runs/{running['id']}")[0], 409)
        self.assertEqual(self.call("DELETE", "/v1/runs/zzzzzzzzzzzz")[0], 404)
        self.assertEqual(self.call("DELETE", f"/v1/runs/{running['id']}", key=None)[0], 401)

    def test_the_client_cancels_its_run_when_it_is_aborted(self):
        commit = self.slow_commit()
        d = tempfile.mkdtemp()
        open(os.path.join(d, "key"), "w").write("k-ci\n")
        open(os.path.join(d, "plan.txt"), "w").write("0 AUITests 3\n")
        env = dict(os.environ, DF_IOS_POOL_KEY_FILE=os.path.join(d, "key"), RESULTS_DIR=os.path.join(d, "out"), DF_IOS_POOL_POLL="0.3")
        proc = subprocess.Popen(["bash", os.path.join(SCRIPTS, "pool-remote-run.sh"), self.base, "1", "iOS-27-0", os.path.join(d, "plan.txt"), commit], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        first = proc.stdout.readline()  # "pool-remote: run <id> started on ..."
        run_id = first.split()[2]
        time.sleep(1.5)
        proc.terminate()
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 75)
        self.assertIn("cancelled", out)
        self.assertEqual(self.wait(run_id, until=("cancelled", "passed", "failed", "timeout", "error"))["status"], "cancelled")

    def test_the_client_cancels_its_run_instead_of_leaving_it_queued_on_a_busy_service(self):
        commit = self.slow_commit()
        _, busy = self.call("POST", "/v1/runs", self.request(commit=commit))  # the service is occupied
        d = tempfile.mkdtemp()
        open(os.path.join(d, "key"), "w").write("k-ci\n")
        open(os.path.join(d, "plan.txt"), "w").write("0 AUITests 3\n")
        env = dict(os.environ, DF_IOS_POOL_KEY_FILE=os.path.join(d, "key"), RESULTS_DIR=os.path.join(d, "out"), DF_IOS_POOL_POLL="0.3")
        done = subprocess.run(["bash", os.path.join(SCRIPTS, "pool-remote-run.sh"), self.base, "1", "iOS-27-0", os.path.join(d, "plan.txt"), commit],
                              env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 75)
        self.assertIn("busy", done.stderr)
        self.assertEqual(self.call("GET", "/v1/health", key=None)[1]["queued"], 0, "the client's run stayed queued on the service")
        self.call("DELETE", f"/v1/runs/{busy['id']}")
        self.wait(busy["id"], until=("cancelled", "passed", "failed", "timeout", "error"))

    def test_a_run_over_its_time_limit_is_stopped(self):
        self.write_pool_test("sleep 30")
        sh("git", "commit", "-qam", "hang", cwd=self.origin)
        commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        svc.CONFIG["timeout"] = 1
        try:
            _, body = self.call("POST", "/v1/runs", self.request(commit=commit))
            final = self.wait(body["id"])
        finally:
            svc.CONFIG["timeout"] = 20
        self.assertEqual((final["status"], final["exit"]), ("timeout", 75))

    def client(self, commit, plan_lines, key="k-ci"):
        d = tempfile.mkdtemp()
        open(os.path.join(d, "key"), "w").write(key + "\n")
        open(os.path.join(d, "plan.txt"), "w").write(plan_lines)
        env = dict(os.environ, DF_IOS_POOL_KEY_FILE=os.path.join(d, "key"), RESULTS_DIR=os.path.join(d, "out"), DF_IOS_POOL_POLL="0.2")
        done = subprocess.run(["bash", os.path.join(SCRIPTS, "pool-remote-run.sh"), self.base, "2", "iOS-27-0", os.path.join(d, "plan.txt"), commit], env=env, capture_output=True, text=True, timeout=60)
        return done, d

    def test_the_client_runs_a_plan_and_collects_results(self):
        self.write_pool_test("echo ran-$IOS_POOL_SIZE; echo ok > \"$RESULTS_DIR/TestResults.txt\"; exit 0")
        sh("git", "commit", "-qam", "client-ok", cwd=self.origin)
        done, d = self.client(sh("git", "rev-parse", "HEAD", cwd=self.origin), "0 AUITests/testOne 3\n1 BUITests 4\n")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("ran-2", done.stdout)
        self.assertTrue(os.path.exists(os.path.join(d, "out", "TestResults.txt")))

    def test_the_client_reports_a_refusal_as_not_run(self):
        done, _ = self.client(self.side_commit, "0 AUITests 3\n")
        self.assertEqual(done.returncode, 75)
        self.assertIn("not-on-main", done.stderr)
        done, _ = self.client(self.good_commit, "0 AUITests 3\n", key="wrong")
        self.assertEqual(done.returncode, 75)

    def test_the_coordinator_queues_and_dispatches_across_the_hosts(self):
        os.makedirs(os.path.join(self.origin, "ios/scripts"), exist_ok=True)
        open(os.path.join(self.origin, "ios/scripts/pool-dispatch.sh"), "w").write(
            "#!/bin/bash\necho \"dispatch hosts=$IOS_POOL_HOSTS commit=$IOS_POOL_COMMIT skip=$IOS_POOL_SKIP cov=$IOS_COVERAGE classes=$*\"\n"
            "mkdir -p build/TestResults-x.xcresult; touch build/TestResults-x.xcresult/Info.plist; echo ok > build/pool-run-x-1.log; echo stale > build/other.txt; exit 0\n")
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "-qm", "dispatch", cwd=self.origin)
        commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        svc.CONFIG["dispatch_hosts"] = "local:2 https://w:1|1"
        try:
            self.assertEqual(self.call("GET", "/v1/health", key=None)[1]["mode"], "coordinator")
            self.assertEqual(self.call("POST", "/v1/runs", {"commit": commit, "classes": ["Nope"]})[1]["error"], "unknown-test")
            status, body = self.call("POST", "/v1/runs", {"commit": commit, "classes": ["AUITests"], "skip": ["AUITests/testTwo"], "coverage": "YES"})
            self.assertEqual((status, body["status"]), (202, "queued"))
            final = self.wait(body["id"])
            self.assertEqual((final["status"], final["exit"]), ("passed", 0))
            self.assertIn(f"hosts=local:2 https://w:1|1 commit={commit} skip=AUITests/testTwo cov=YES classes=AUITests", final["log_tail"])
            results = os.listdir(os.path.join(svc.HOME, "runs", body["id"], "results"))
            self.assertEqual(sorted(results), ["TestResults-x.xcresult", "pool-run-x-1.log"])
        finally:
            svc.CONFIG["dispatch_hosts"] = ""

    def service_client(self, commit, key="k-ci", extra=None, cwd=None):
        d = tempfile.mkdtemp()
        open(os.path.join(d, "key"), "w").write(key + "\n")
        env = dict(os.environ, DF_IOS_POOL_KEY_FILE=os.path.join(d, "key"), RESULTS_DIR=os.path.join(d, "out"), DF_IOS_POOL_POLL="0.3", **(extra or {}))
        return subprocess.Popen(["bash", os.path.join(SCRIPTS, "pool-service-run.sh"), self.base, commit], env=env, cwd=cwd,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True), d

    def branch_commit(self, script):
        """A commit on a side branch of the origin (never on main): its own dispatch stub. Returns the commit; main stays checked out."""
        branch = f"side-{uuid.uuid4().hex[:8]}"
        sh("git", "checkout", "-qb", branch, cwd=self.origin)
        try:
            os.makedirs(os.path.join(self.origin, "ios/scripts"), exist_ok=True)
            open(os.path.join(self.origin, "ios/scripts/pool-dispatch.sh"), "w").write("#!/bin/bash\n" + script + f"  # {uuid.uuid4().hex}\n")
            sh("git", "add", "-A", cwd=self.origin)
            sh("git", "commit", "-qm", "branch", cwd=self.origin)
            return sh("git", "rev-parse", "HEAD", cwd=self.origin)
        finally:
            sh("git", "checkout", "-q", "main", cwd=self.origin)

    def test_a_branch_build_uploads_its_tree_with_the_unit_tests(self):
        # A CI server's branch build (key role "branch"): its commit is not on main, so the client sends the commit's tree, with the unit tests
        commit = self.branch_commit('echo "branch-run classes=$*"; echo "pool 1: ✔ ExampleTests/all 2.0 s"; mkdir -p build/TestResults-b.xcresult; touch build/TestResults-b.xcresult/Info.plist; exit 0')
        with self.coordinator():
            proc, d = self.service_client(commit, key="k-branch", extra={"IOS_POOL_UNIT": "1", "IOS_COVERAGE": "NO"}, cwd=self.origin)
            out, _ = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, out)
            self.assertIn(f"pool-service: {commit} is not on main (not-on-main): uploading its tree", out)
            self.assertIn("branch-run classes=AUITests BUITests ExampleTests", out)
            self.assertIn("✔ ExampleTests/all", out)
            self.assertTrue(os.path.isdir(os.path.join(d, "out", "TestResults-b.xcresult")))
            # a key that may only start runs of main (role "commit") cannot upload: never run, 76
            proc, _ = self.service_client(commit, key="k-ci", extra={"IOS_POOL_UNIT": "1"}, cwd=self.origin)
            out, _ = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 76, out)
            self.assertIn("refused the run (HTTP 403)", out)
        # POST /v1/runs takes the branch key's role: a branch commit is refused for not being on main, never as forbidden
        status, body = self.call("POST", "/v1/runs", {"commit": commit}, key="k-branch")
        self.assertEqual((status, body.get("error")), (403, "not-on-main"))

    def coordinator_commit(self, script):
        os.makedirs(os.path.join(self.origin, "ios/scripts"), exist_ok=True)
        open(os.path.join(self.origin, "ios/scripts/pool-dispatch.sh"), "w").write("#!/bin/bash\n" + script + f"  # {uuid.uuid4().hex}\n")
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "-qm", "coordinator", cwd=self.origin)
        return sh("git", "rev-parse", "HEAD", cwd=self.origin)

    def test_the_service_client_runs_a_commit_and_collects_the_bundles(self):
        commit = self.coordinator_commit("echo skip=$IOS_POOL_SKIP cov=$IOS_COVERAGE; mkdir -p build/TestResults-a.xcresult; touch build/TestResults-a.xcresult/Info.plist; exit 0")
        svc.CONFIG["dispatch_hosts"] = "local:2"
        try:
            proc, d = self.service_client(commit, extra={"IOS_COVERAGE": "YES", "IOS_POOL_SKIP": "AUITests/testOne"})
            out, _ = proc.communicate(timeout=60)
        finally:
            svc.CONFIG["dispatch_hosts"] = ""
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("skip=AUITests/testOne cov=YES", out)
        self.assertIn(f"pool-service: bundle {d}/out/TestResults-a.xcresult", out)
        self.assertTrue(os.path.isdir(os.path.join(d, "out", "TestResults-a.xcresult")))

    def test_the_service_client_reports_a_run_that_never_started_as_76(self):
        svc.CONFIG["dispatch_hosts"] = "local:2"
        try:
            proc, _ = self.service_client(self.side_commit)
            out, _ = proc.communicate(timeout=60)
            self.assertEqual((proc.returncode, "not-on-main" in out), (76, True))
            proc, _ = self.service_client(self.good_commit, key="wrong")
            proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 76)
        finally:
            svc.CONFIG["dispatch_hosts"] = ""

    def test_the_service_client_cancels_its_run_when_aborted(self):
        commit = self.coordinator_commit("sleep 60")
        svc.CONFIG["dispatch_hosts"] = "local:2"
        try:
            proc, _ = self.service_client(commit)
            first = proc.stdout.readline()
            run_id = first.split()[2]
            time.sleep(1.5)
            proc.terminate()
            out, _ = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 75)
            self.assertEqual(self.wait(run_id, until=("cancelled", "passed", "failed", "timeout", "error"))["status"], "cancelled")
        finally:
            svc.CONFIG["dispatch_hosts"] = ""

    # --- memoized results and uploads -------------------------------------------------------------------------------------
    def counting_commit(self, exit_code=0):
        """A commit whose dispatch stub counts its runs in a file and leaves one result bundle; returns (commit, counter file)."""
        counter = os.path.join(tempfile.mkdtemp(), "runs")
        commit = self.coordinator_commit(f"echo run >> {counter}; rm -rf build/TestResults-m.xcresult; mkdir -p build/TestResults-m.xcresult; touch build/TestResults-m.xcresult/Info.plist; echo bundle > build/TestResults-m.xcresult/Info.txt; exit {exit_code}")
        return commit, counter

    def archive(self, commit):
        # as a client uploads it: the UI_PATHS the commit has, without the excluded store screenshots
        paths = [p for p in svc.UI_PATHS if subprocess.run(["git", "cat-file", "-e", f"{commit}:{p}"], cwd=self.origin, capture_output=True).returncode == 0]
        out = subprocess.run(["git", "archive", "--format=tar.gz", commit, "--", *paths, ":(exclude)ios/fastlane"], cwd=self.origin, check=True,
                             capture_output=True).stdout
        return out

    def upload(self, data, key="k-hook", query="coverage=NO"):
        req = urllib.request.Request(self.base + "/v1/uploads?" + query, data=data, method="POST", headers={"Authorization": f"Bearer {key}", "Content-Type": "application/gzip"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def lines(self, counter):
        return len(open(counter).read().split()) if os.path.exists(counter) else 0

    def coordinator(self):
        class Ctx:
            def __enter__(ctx):
                svc.CONFIG["dispatch_hosts"] = "local:2 https://w:1|1"
            def __exit__(ctx, *a):
                svc.CONFIG["dispatch_hosts"] = ""
        return Ctx()

    def test_the_content_key_of_a_commit_equals_that_of_its_unpacked_archive(self):
        commit, _ = self.counting_commit()
        d = tempfile.mkdtemp()
        subprocess.run(["tar", "-xzf", "-", "-C", d], input=self.archive(commit), check=True)
        self.assertEqual(svc.ui_key_dir(d), svc.ui_key_commit(self.origin, commit))
        open(os.path.join(d, "ios", "extra.txt"), "w").write("x")
        self.assertNotEqual(svc.ui_key_dir(d), svc.ui_key_commit(self.origin, commit))

    def test_the_app_store_screenshots_are_neither_uploaded_nor_in_the_key(self):
        commit, _ = self.counting_commit()
        os.makedirs(os.path.join(self.origin, "ios/fastlane/screenshots"), exist_ok=True)
        open(os.path.join(self.origin, "ios/fastlane/screenshots/1.png"), "w").write(uuid.uuid4().hex)
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "-qm", "screenshots", cwd=self.origin)
        shots = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        self.assertEqual(svc.ui_key_commit(self.origin, shots), svc.ui_key_commit(self.origin, commit))
        d = tempfile.mkdtemp()
        subprocess.run(["tar", "-xzf", "-", "-C", d], input=self.archive(shots), check=True)
        self.assertFalse(os.path.exists(os.path.join(d, "ios", "fastlane")))
        self.assertEqual(svc.ui_key_dir(d), svc.ui_key_commit(self.origin, shots))
        # anything else under ios/ still counts
        open(os.path.join(self.origin, "ios/other.txt"), "w").write(uuid.uuid4().hex)
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "-qm", "other", cwd=self.origin)
        self.assertNotEqual(svc.ui_key_commit(self.origin, sh("git", "rev-parse", "HEAD", cwd=self.origin)), svc.ui_key_commit(self.origin, shots))

    def test_a_passed_run_answers_the_same_content_without_running(self):
        commit, counter = self.counting_commit()
        with self.coordinator():
            _, first = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
            self.assertEqual(self.wait(first["id"])["status"], "passed")
            status, second = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
            self.assertEqual((status, second["status"], second["cached"]), (202, "passed", True))
            done = self.call("GET", f"/v1/runs/{second['id']}")[1]
            self.assertEqual((done["status"], done["cached"]), ("passed", True))
            self.assertIn("nothing ran", done["log_tail"])
            _, tgz = self.call("GET", f"/v1/runs/{second['id']}/results")
            self.assertIn(b"TestResults-m", subprocess.run(["tar", "-tzf", "-"], input=tgz, capture_output=True).stdout)
            self.assertEqual(self.lines(counter), 1)
            # another coverage setting, or fewer skips than the stored run, is another question: it runs
            _, third = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            self.assertNotIn("cached", third)
            self.wait(third["id"])
            self.assertEqual(self.lines(counter), 2)

    def test_a_failed_run_is_never_replayed(self):
        commit, counter = self.counting_commit(exit_code=1)
        with self.coordinator():
            for _ in range(2):
                _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
                self.assertNotIn("cached", body)
                self.assertEqual(self.wait(body["id"])["status"], "failed")
            self.assertEqual(self.lines(counter), 2)
            content = svc.ui_key_commit(self.origin, commit)
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=YES")[1]["state"], "failed")

    def test_a_hook_upload_runs_the_tree_and_a_ci_run_then_gets_the_stored_result(self):
        commit, counter = self.counting_commit()
        content = svc.ui_key_commit(self.origin, commit)
        with self.coordinator():
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=YES")[1]["state"], "none")
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=YES", key=None)[0], 401)
            status, body = self.upload(self.archive(commit), query="coverage=YES")
            self.assertEqual((status, body["status"], body["content"]), (202, "queued", content))
            self.assertIn(self.call("GET", f"/v1/results/{content}?coverage=YES")[1]["state"], ("queued", "running", "passed"))
            self.assertEqual(self.wait(body["id"])["status"], "passed")
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=YES")[1], {"state": "passed", "id": body["id"], "cached": True})
            # A CI server asks for the commit: the stored result of the upload answers, nothing runs again
            status, ci = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
            self.assertEqual((status, ci["status"], ci["cached"]), (202, "passed", True))
            self.assertEqual(self.lines(counter), 1)
            # a second upload of the same tree is answered at once too
            self.assertTrue(self.upload(self.archive(commit), query="coverage=YES")[1]["cached"])

    def test_uploads_are_for_the_upload_role_and_are_checked(self):
        commit, _ = self.counting_commit()
        with self.coordinator():
            self.assertEqual(self.upload(self.archive(commit), key="k-ci")[0], 403)
            self.assertEqual(self.upload(self.archive(commit), key="wrong")[0], 401)
            self.assertEqual(self.upload(b"not a tarball")[1]["error"], "invalid-upload")
            for name, kind in (("../evil", tarfile.REGTYPE), ("ios/link", tarfile.SYMTYPE), ("other/file", tarfile.REGTYPE), ("/abs/file", tarfile.REGTYPE)):
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                    info = tarfile.TarInfo(name)
                    info.type = kind
                    info.linkname = "x" if kind == tarfile.SYMTYPE else ""
                    tar.addfile(info, io.BytesIO(b""))
                status, body = self.upload(buf.getvalue())
                self.assertEqual((status, body["error"]), (400, "invalid-upload"), name)
            self.assertEqual(self.upload(self.archive(commit), query="coverage=MAYBE")[0], 400)
            self.assertEqual(self.upload(self.archive(commit), query="skip=Nope/testX")[1]["error"], "unknown-test")
        self.assertEqual(self.upload(self.archive(commit))[0], 403)  # not a coordinator

    def send_tree(self, data, key="k-coord"):
        req = urllib.request.Request(self.base + "/v1/trees", data=data, method="POST", headers={"Authorization": f"Bearer {key}", "Content-Type": "application/gzip"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_a_worker_runs_a_tree_its_coordinator_sends(self):
        self.write_pool_test("echo \"tree-run plan=$(tr '\\n' ';' < \"$IOS_POOL_PLAN_FILE\") size=$IOS_POOL_SIZE\"; echo ok > \"$RESULTS_DIR/r.txt\"; exit 0")
        sh("git", "commit", "-qam", "tree-worker", cwd=self.origin)
        archive = self.archive(sh("git", "rev-parse", "HEAD", cwd=self.origin))
        # only the coordinator's key sends trees, and not to a coordinator
        self.assertEqual(self.send_tree(archive, key="k-ci")[0], 403)
        self.assertEqual(self.send_tree(archive, key="k-hook")[0], 403)
        self.assertEqual(self.send_tree(archive, key="wrong")[0], 401)
        self.assertEqual(self.send_tree(b"not a tarball")[1]["error"], "invalid-upload")
        with self.coordinator():
            self.assertEqual(self.send_tree(archive)[0], 403)
        status, sent = self.send_tree(archive)
        self.assertEqual(status, 201)
        # a run of the tree: validated against that tree's tests, started by the coordinator key only
        plan = [[0, "AUITests/testOne", 3], [1, "BUITests", 3]]
        self.assertEqual(self.call("POST", "/v1/runs", {"tree": sent["tree"], "size": 2, "plan": plan}, key="k-ci")[0], 403)
        self.assertEqual(self.call("POST", "/v1/runs", {"tree": "0" * 12, "size": 2, "plan": plan}, key="k-coord")[1]["error"], "unknown-tree")
        self.assertEqual(self.call("POST", "/v1/runs", {"tree": sent["tree"], "size": 2, "plan": [[0, "Nope/testX", 3]]}, key="k-coord")[1]["error"], "unknown-test")
        status, run = self.call("POST", "/v1/runs", {"tree": sent["tree"], "size": 2, "plan": plan}, key="k-coord")
        self.assertEqual((status, run["status"]), (202, "queued"))
        final = self.wait(run["id"])
        self.assertEqual((final["status"], final["exit"]), ("passed", 0))
        self.assertIn("tree-run plan=0 AUITests/testOne 3;1 BUITests 3; size=2", final["log_tail"])
        self.assertTrue(os.path.exists(os.path.join(svc.HOME, "runs", run["id"], "results", "r.txt")))
        self.assertFalse(os.path.exists(os.path.join(svc.HOME, "trees", sent["tree"])))  # the run took the tree away

    def test_the_dispatcher_sends_the_tree_to_a_worker_and_the_client_runs_it(self):
        self.write_pool_test("echo client-tree-ran; echo ok > \"$RESULTS_DIR/TestResults.txt\"; exit 0")
        sh("git", "commit", "-qam", "tree-client", cwd=self.origin)
        tree = tempfile.mkdtemp()
        subprocess.run(["tar", "-xzf", "-", "-C", tree], input=self.archive(sh("git", "rev-parse", "HEAD", cwd=self.origin)), check=True)
        d = tempfile.mkdtemp()
        open(os.path.join(d, "key"), "w").write("k-coord\n")
        open(os.path.join(d, "plan.txt"), "w").write("0 AUITests/testOne 3\n1 BUITests 4\n")
        env = dict(os.environ, DF_IOS_POOL_KEY_FILE=os.path.join(d, "key"), RESULTS_DIR=os.path.join(d, "out"), DF_IOS_POOL_POLL="0.2", IOS_POOL_TREE=tree)
        done = subprocess.run(["bash", os.path.join(SCRIPTS, "pool-remote-run.sh"), self.base, "2", "iOS-27-0", os.path.join(d, "plan.txt"), "-"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("tree sent to", done.stdout)
        self.assertIn("client-tree-ran", done.stdout)
        self.assertTrue(os.path.exists(os.path.join(d, "out", "TestResults.txt")))

    def merge_stub(self, ok):
        stub = os.path.join(tempfile.mkdtemp(), "merge.sh")
        body = 'out=""; while [ $# -gt 0 ]; do [ "$1" = --output-path ] && out=$2; shift; done; mkdir -p "$out"; echo merged > "$out/Info.txt"; exit 0' if ok \
            else 'echo "no coverage data" >&2; exit 1'
        open(stub, "w").write("#!/bin/bash\n" + body + "\n")
        os.chmod(stub, 0o755)
        return [stub]

    def test_a_coverage_run_returns_its_result_bundles_as_one(self):
        commit = self.coordinator_commit("for i in 1 2 3; do rm -rf build/TestResults-a$i-pool$i.xcresult; mkdir -p build/TestResults-a$i-pool$i.xcresult; touch build/TestResults-a$i-pool$i.xcresult/Info.plist; done; echo log > build/pool-run-a-1.log; exit 0")
        saved = svc.CONFIG["merge_cmd"]
        try:
            with self.coordinator():
                svc.CONFIG["merge_cmd"] = self.merge_stub(ok=True)
                # coverage NO: the bundles stay as the Simulators wrote them
                status, run = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
                self.wait(run["id"])
                names = sorted(os.listdir(os.path.join(svc.HOME, "runs", run["id"], "results")))
                self.assertEqual([n for n in names if n.endswith(".xcresult")], ["TestResults-a1-pool1.xcresult", "TestResults-a2-pool2.xcresult", "TestResults-a3-pool3.xcresult"])
                # coverage YES: one merged bundle, the logs stay
                commit = self.coordinator_commit("rm -rf build/TestResults-*; for i in 1 2 3; do rm -rf build/TestResults-b$i-pool$i.xcresult; mkdir -p build/TestResults-b$i-pool$i.xcresult; touch build/TestResults-b$i-pool$i.xcresult/Info.plist; done; echo log > build/pool-run-b-1.log; exit 0")
                status, run = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
                final = self.wait(run["id"])
                results = os.path.join(svc.HOME, "runs", run["id"], "results")
                names = sorted(os.listdir(results))
                self.assertEqual([n for n in names if n.endswith(".xcresult")], [f"TestResults-{run['id']}-ui.xcresult"])
                self.assertIn("pool-run-b-1.log", names)
                self.assertIn("merged 3 result bundles", final["log_tail"])
                # a merge that fails keeps every bundle and says so
                svc.CONFIG["merge_cmd"] = self.merge_stub(ok=False)
                commit = self.coordinator_commit("rm -rf build/TestResults-*; for i in 1 2; do rm -rf build/TestResults-c$i-pool$i.xcresult; mkdir -p build/TestResults-c$i-pool$i.xcresult; touch build/TestResults-c$i-pool$i.xcresult/Info.plist; done; exit 0")
                status, run = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
                final = self.wait(run["id"])
                results = os.path.join(svc.HOME, "runs", run["id"], "results")
                self.assertEqual([n for n in sorted(os.listdir(results)) if n.endswith(".xcresult")], ["TestResults-c1-pool1.xcresult", "TestResults-c2-pool2.xcresult"])
                self.assertIn("could not merge the result bundles, keeping them separate: no coverage data", final["log_tail"])
        finally:
            svc.CONFIG["merge_cmd"] = saved

    def test_an_upload_run_is_dispatched_to_every_host_with_the_tree(self):
        commit = self.coordinator_commit("echo \"hosts=$IOS_POOL_HOSTS tree=$IOS_POOL_TREE\"; test -d \"$IOS_POOL_TREE/ios\" && echo tree-there; exit 0")
        with self.coordinator():
            status, body = self.upload(self.archive(commit))
            self.assertEqual(status, 202)
            final = self.wait(body["id"])
        self.assertEqual(final["status"], "passed")
        self.assertIn("hosts=local:2 https://w:1|1", final["log_tail"])
        self.assertIn("tree-there", final["log_tail"])

    def raw_get(self, path, key="k-ci"):
        req = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read(), r.headers

    def test_the_log_can_be_read_from_an_offset(self):
        self.write_pool_test("echo first-line; sleep 3; echo second-line; exit 0")
        sh("git", "commit", "-qam", f"scroll {uuid.uuid4().hex}", cwd=self.origin)
        commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        _, body = self.call("POST", "/v1/runs", self.request(commit=commit))
        run_id, offset, seen = body["id"], 0, b""
        for _ in range(100):  # the first line is there while the run still runs
            _, data, headers = self.raw_get(f"/v1/runs/{run_id}/log?offset={offset}")
            seen += data
            offset = int(headers["X-Log-Offset"])
            if b"first-line" in seen:
                break
            time.sleep(0.1)
        self.assertIn(b"first-line", seen)
        self.assertNotIn(b"second-line", seen)
        self.assertEqual(self.call("GET", f"/v1/runs/{run_id}")[1]["status"], "running")
        self.wait(run_id)
        _, rest, headers = self.raw_get(f"/v1/runs/{run_id}/log?offset={offset}")
        self.assertIn(b"second-line", rest)
        self.assertNotIn(b"first-line", rest)  # only what is new
        self.assertEqual(int(headers["X-Log-Offset"]), int(headers["X-Log-Size"]))
        self.assertEqual(self.raw_get(f"/v1/runs/{run_id}/log?offset=999999")[1], b"")  # past the end: nothing
        whole = self.raw_get(f"/v1/runs/{run_id}/log")[1]
        self.assertTrue(whole.startswith(b"first-line") and b"second-line" in whole)
        with self.assertRaises(urllib.error.HTTPError) as bad:
            self.raw_get(f"/v1/runs/{run_id}/log?offset=x")
        self.assertEqual(bad.exception.code, 400)

    def test_the_clients_print_the_log_while_the_run_goes(self):
        commit = self.coordinator_commit("echo live-first; sleep 4; echo live-second; exit 0")
        svc.CONFIG["dispatch_hosts"] = "local:2"
        try:
            proc, _ = self.service_client(commit)
            seen = []
            for line in proc.stdout:
                seen.append(line)
                if "live-first" in line:
                    self.assertIsNone(proc.poll(), "the client printed the first line only when the run was over")
                    break
            out, _ = proc.communicate(timeout=60)
        finally:
            svc.CONFIG["dispatch_hosts"] = ""
        text = "".join(seen) + out
        self.assertEqual((proc.returncode, text.count("live-first"), text.count("live-second")), (0, 1, 1), text)

    def versioned_commit(self, extra=None, remove=None):
        """A coordinator commit whose dispatch stub reports ios/VERSION and whether ios/only-in-y.txt exists."""
        version = uuid.uuid4().hex
        open(os.path.join(self.origin, "ios", "VERSION"), "w").write(version)
        for name, content in (extra or {}).items():
            open(os.path.join(self.origin, name), "w").write(content)
        for name in remove or []:
            os.unlink(os.path.join(self.origin, name))
        commit = self.coordinator_commit('echo "ver=$(cat VERSION) extra=$(ls only-in-y.txt 2>/dev/null || echo none)"; exit 0')
        return commit, version

    def log_of(self, run_id):
        return self.raw_get(f"/v1/runs/{run_id}/log")[1].decode()

    def test_an_upload_runs_in_the_main_tree_and_the_next_commit_gets_its_own_files_back(self):
        with self.coordinator():
            x, vx = self.versioned_commit()
            self.assertIn(f"ver={vx} extra=none", self.log_of(self.run_commit(x)))
            y, vy = self.versioned_commit(extra={"ios/only-in-y.txt": "y"})
            status, body = self.upload(self.archive(y), query="coverage=YES")
            self.assertEqual(status, 202)
            self.wait(body["id"])
            self.assertIn(f"ver={vy} extra=only-in-y.txt", self.log_of(body["id"]))
            self.assertTrue(os.path.isdir(os.path.join(svc.HOME, "src")))
            self.assertFalse(os.path.exists(os.path.join(svc.HOME, "upload-src", "ios", "VERSION")))  # it did not need a tree of its own
            z, vz = self.versioned_commit(remove=["ios/only-in-y.txt"]) if os.path.exists(os.path.join(self.origin, "ios/only-in-y.txt")) else self.versioned_commit()
            self.assertIn(f"ver={vz} extra=none", self.log_of(self.run_commit(z)))

    def test_an_upload_brings_its_own_native_texts_and_they_are_in_the_key(self):
        # The unit tests compare the string catalog with texts/native (CatalogTests): a branch's upload that changes both must
        # not run against main's older texts and a change of the texts alone is other content
        os.makedirs(os.path.join(self.origin, "texts", "native"), exist_ok=True)
        texts = os.path.join(self.origin, "texts", "native", "en.json")
        stub = 'echo "texts=$(cat ../texts/native/en.json)"; exit 0'
        with self.coordinator():
            open(texts, "w").write("main")
            x = self.coordinator_commit(stub)
            self.assertIn("texts=main", self.log_of(self.run_commit(x)))
            open(texts, "w").write("branch")
            sh("git", "commit", "-qam", "texts", cwd=self.origin)
            y = sh("git", "rev-parse", "HEAD", cwd=self.origin)
            self.assertNotEqual(svc.ui_key_commit(self.origin, y), svc.ui_key_commit(self.origin, x))
            d = tempfile.mkdtemp()
            subprocess.run(["tar", "-xzf", "-", "-C", d], input=self.archive(y), check=True)
            self.assertEqual(svc.ui_key_dir(d), svc.ui_key_commit(self.origin, y))
            status, body = self.upload(self.archive(y), query="coverage=YES")
            self.assertEqual(status, 202)
            self.wait(body["id"])
            self.assertIn("texts=branch", self.log_of(body["id"]))

    def run_commit(self, commit):
        _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
        self.assertEqual(self.wait(body["id"])["status"], "passed")
        return body["id"]

    def test_old_runs_are_pruned(self):
        for _ in range(4):
            self.write_pool_test("exit 0")
            _, body = self.call("POST", "/v1/runs", self.request())
            if "id" in body:
                self.wait(body["id"])
        self.assertLessEqual(len(os.listdir(os.path.join(svc.HOME, "runs"))), svc.CONFIG["keep"])


    # --- the memo per test class ------------------------------------------------------------------------------------------
    def controlled_commit(self):
        """A commit whose dispatch stub does what a control directory says (outside the repo, so the content key stays): prints its
        classes and the lines in <ctl>/out, leaves a new result bundle, exits with <ctl>/code. Returns (commit, ctl)."""
        ctl = tempfile.mkdtemp()
        open(os.path.join(ctl, "out"), "w").write("")
        open(os.path.join(ctl, "code"), "w").write("0")
        commit = self.coordinator_commit(
            f'rm -rf build/TestResults-*; echo "classes=[$*]" | tee -a {ctl}/calls; cat {ctl}/out; b=build/TestResults-$(date +%s%N)-$$.xcresult; mkdir -p "$b"; touch "$b/Info.plist"; echo "$*" > "$b/Info.txt"; exit $(cat {ctl}/code)')
        return commit, ctl

    def control(self, ctl, out="", code=0):
        open(os.path.join(ctl, "out"), "w").write(out)
        open(os.path.join(ctl, "code"), "w").write(str(code))

    def calls(self, ctl):
        return open(os.path.join(ctl, "calls")).read().split("\n")[:-1] if os.path.exists(os.path.join(ctl, "calls")) else []

    def bundles(self, run_id):
        results = os.path.join(svc.HOME, "runs", run_id, "results")
        return sorted(open(os.path.join(results, n, "Info.txt")).read().strip() for n in os.listdir(results) if n.endswith(".xcresult"))

    def test_a_run_of_some_classes_is_not_a_pass_of_the_others(self):
        commit, ctl = self.controlled_commit()
        content = svc.ui_key_commit(self.origin, commit)
        with self.coordinator():
            _, first = self.call("POST", "/v1/runs", {"commit": commit, "classes": ["AUITests"], "coverage": "NO"})
            self.assertEqual(self.wait(first["id"])["status"], "passed")
            # only AUITests passed: the content as a whole is not
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=NO")[1]["state"], "none")
            # the same classes again: from the store
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "classes": ["AUITests"], "coverage": "NO"})[1].get("cached"))
            # everything: only BUITests runs, AUITests' stored bundle joins the results
            _, full = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            self.assertNotIn("cached", full)
            done = self.wait(full["id"])
            self.assertEqual(done["status"], "passed")
            self.assertIn("1 classes came from stored passes of the same content (AUITests", done["log_tail"])
            self.assertEqual(self.bundles(full["id"]), ["AUITests", "BUITests"])
        self.assertEqual(self.calls(ctl), ["classes=[AUITests]", "classes=[BUITests]"])
        with self.coordinator():
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=NO")[1], {"state": "passed", "id": full["id"], "cached": True})
            _, again = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            self.assertTrue(again["cached"])
            # the composed run holds both classes: one stored run answers
            self.assertEqual(self.call("GET", f"/v1/runs/{again['id']}")[1]["sources"], [full["id"]])
            self.assertEqual(self.bundles(again["id"]), ["AUITests", "BUITests"])
        self.assertEqual(len(self.calls(ctl)), 2)

    def test_the_unit_tests_are_one_more_class_of_the_run_and_of_the_memo(self):
        commit, ctl = self.controlled_commit()
        content = svc.ui_key_commit(self.origin, commit)
        with self.coordinator():
            # every class named to the dispatcher, the unit tests among them; their line fails: the UI classes are kept, not the unit tests
            self.control(ctl, out="pool 1: ✔ AUITests/testOne 1.0 s\npool 1: ✔ AUITests/testTwo 1.0 s\npool 2: ✔ BUITests/testThree 1.0 s\n"
                                  "pool 3: ✘ ExampleTests/all 250.0 s\n", code=1)
            _, first = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO", "unit": True})
            self.assertEqual(self.wait(first["id"])["status"], "failed")
            # the hooks ask about the UI tests: passed, whatever the unit tests did
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=NO")[1]["state"], "passed")
            # again with the unit tests: only they run
            self.control(ctl, out="pool 1: ✔ ExampleTests/all 240.0 s\n", code=0)
            _, second = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO", "unit": True})
            self.assertEqual(self.wait(second["id"])["status"], "passed")
            # and once more: all from the store, nothing runs
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO", "unit": True})[1].get("cached"))
            # some classes with the unit tests: the named class and the unit tests, nothing else
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "classes": ["AUITests"], "coverage": "NO", "unit": True})[1].get("cached"))
        self.assertEqual(self.calls(ctl), ["classes=[AUITests BUITests ExampleTests]", "classes=[ExampleTests]"])

    def test_the_classes_that_passed_in_a_failed_run_are_kept(self):
        commit, ctl = self.controlled_commit()
        content = svc.ui_key_commit(self.origin, commit)
        with self.coordinator():
            # AUITests passed (testTwo after a retry), BUITests failed
            self.control(ctl, "[w] pool 1: ✔ AUITests/testOne 3.0 s\n[w] pool 2: ✘ AUITests/testTwo 4.1 s\n[w] pool 2: ✔ AUITests/testTwo 3.9 s\n"
                              "[w] pool 1: ✘ BUITests/testThree 2.0 s\n", code=1)
            _, first = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(first["id"])
            self.assertEqual(done["status"], "failed")
            self.assertIn("stored as passed for the next run: AUITests", done["log_tail"])
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=NO")[1]["state"], "failed")
            # a test that only failed, or never reported, keeps its class out
            self.control(ctl, "[w] pool 1: ✘ BUITests/testThree 2.0 s\n", code=1)
            _, second = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            self.assertEqual(self.wait(second["id"])["status"], "failed")
            self.control(ctl, "", code=0)
            _, third = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            self.assertEqual(self.wait(third["id"])["status"], "passed")
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})[1]["cached"])
        self.assertEqual(self.calls(ctl), ["classes=[]", "classes=[BUITests]", "classes=[BUITests]"])

    def test_a_pass_is_never_replaced_by_a_narrower_one_and_skips_are_respected(self):
        commit, ctl = self.controlled_commit()
        content = svc.ui_key_commit(self.origin, commit)
        with self.coordinator():
            # a run that skipped AUITests/testTwo: AUITests is stored with that skip
            _, first = self.call("POST", "/v1/runs", {"commit": commit, "skip": ["AUITests/testTwo"], "coverage": "NO"})
            self.wait(first["id"])
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "skip": ["AUITests/testTwo"], "coverage": "NO"})[1]["cached"])
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=NO")[1]["state"], "none")
            # nothing skipped: AUITests runs again (BUITests is reused), then the broader pass is stored
            _, full = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            self.wait(full["id"])
            self.assertEqual(self.calls(ctl)[-1], "classes=[AUITests]")
            rec = svc.memo_read(content, "NO")
            self.assertEqual(rec["classes"]["AUITests"]["skip"], [])
            # a narrower pass that comes later does not replace it
            svc.memo_record(full["id"], {"content": content, "coverage": "NO", "tests": rec["tests"], "ran": {"AUITests": ["testOne"]}}, "passed")
            self.assertEqual(svc.memo_read(content, "NO")["classes"]["AUITests"]["skip"], [])
            self.assertEqual(self.call("GET", f"/v1/results/{content}?coverage=NO")[1]["state"], "passed")
        self.assertEqual(len(self.calls(ctl)), 2)

    def test_a_partial_coverage_run_merges_the_reused_bundles_with_its_own(self):
        commit, ctl = self.controlled_commit()
        saved = svc.CONFIG["merge_cmd"]
        try:
            with self.coordinator():
                svc.CONFIG["merge_cmd"] = self.merge_stub(ok=True)
                self.control(ctl, "pool 1: ✔ AUITests/testOne 1.0 s\npool 1: ✔ AUITests/testTwo 1.0 s\n", code=1)
                _, first = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
                self.wait(first["id"])
                self.control(ctl, "", code=0)
                _, second = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "YES"})
                done = self.wait(second["id"])
                self.assertEqual(done["status"], "passed")
                self.assertIn("merged 2 result bundles", done["log_tail"])
                self.assertEqual(self.bundles(second["id"]), ["merged"])
        finally:
            svc.CONFIG["merge_cmd"] = saved

    def test_an_upload_reuses_and_feeds_the_class_memo(self):
        commit, ctl = self.controlled_commit()
        with self.coordinator():
            _, first = self.call("POST", "/v1/runs", {"commit": commit, "classes": ["BUITests"], "coverage": "NO"})
            self.wait(first["id"])
            status, up = self.upload(self.archive(commit))
            self.assertEqual(self.wait(up["id"])["status"], "passed")
            self.assertTrue(self.upload(self.archive(commit))[1]["cached"])
        self.assertEqual(self.calls(ctl), ["classes=[BUITests]", "classes=[AUITests]"])

    def test_the_memo_keeps_only_the_runs_its_newest_records_point_at(self):
        saved = svc.CONFIG["memo_keep"]
        svc.CONFIG["memo_keep"] = 1
        try:
            with self.coordinator():
                ids = []
                for _ in range(2):
                    commit, _ = self.controlled_commit()
                    _, run = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
                    self.wait(run["id"])
                    ids.append(run["id"])
            self.assertEqual(os.listdir(os.path.join(svc.memo_dir(), "runs")), [ids[1]])
            self.assertEqual(len([n for n in os.listdir(svc.memo_dir()) if n.endswith(".json")]), 1)
            self.assertFalse(os.path.exists(os.path.join(svc.HOME, "memo")))
        finally:
            svc.CONFIG["memo_keep"] = saved

    def test_a_stored_run_with_an_unfinished_result_bundle_is_not_reused(self):
        run = "deadbeef0001"
        base = svc.memo_run_dir(run)
        os.makedirs(os.path.join(base, "TestResults-ok.xcresult"))
        open(os.path.join(base, "TestResults-ok.xcresult", "Info.plist"), "w").close()
        os.makedirs(os.path.join(base, "TestResults-bad.xcresult"))  # Xcode never finished writing it: no Info.plist
        rec = {"classes": {"AUITests": {"run": run, "skip": []}}}
        try:
            self.assertEqual(svc.incomplete_bundles(base), ["TestResults-bad.xcresult"])
            self.assertEqual(svc.memo_plan(rec, {"AUITests": ["testA"]}), ({}, ["AUITests"]))
            shutil.rmtree(os.path.join(base, "TestResults-bad.xcresult"))
            self.assertEqual(list(svc.memo_plan(rec, {"AUITests": ["testA"]})[0]), ["AUITests"])
        finally:
            shutil.rmtree(base, ignore_errors=True)

    # --- tail mode: the coordinator hands a running worker's Simulators their next batch -----------------------------------
    def tail_commit(self):
        """A commit whose pool-test.sh stub behaves like pool-test.sh in tail mode for Simulator 0: idle, its batches, then done."""
        self.write_pool_test(
            'd="$IOS_POOL_TAIL_DIR"; [ -n "$d" ] || { echo no-tail; exit 1; }; echo 0 > "$d/idle-0"; echo up > "$d/health-0"; k=0\n'
            'until [ -f "$d/offline-0-1" ] || [ -f "$d/done" ]; do sleep 0.05; done; [ -f "$d/offline-0-1" ] && echo "down timed out" > "$d/health-0"\n'
            'for _ in $(seq 1 400); do\n'
            '  if [ -f "$d/batch-0-$((k + 1)).txt" ]; then k=$((k + 1)); echo "ran batch $k: $(tr "\\n" " " < "$d/batch-0-$k.txt")"; echo $k > "$d/idle-0"\n'
            '  elif [ -f "$d/done" ]; then echo tail-done; exit 0; fi; sleep 0.05\n'
            'done; exit 1')
        sh("git", "commit", "-qam", f"tail {uuid.uuid4().hex}", cwd=self.origin)
        return sh("git", "rev-parse", "HEAD", cwd=self.origin)

    def wait_for(self, run_id, check):
        for _ in range(200):
            status = self.call("GET", f"/v1/runs/{run_id}")[1]
            if check(status):
                return status
            time.sleep(0.05)
        self.fail(f"no such state: {status}")

    def test_a_tail_run_takes_its_batches_from_the_key_that_started_it(self):
        commit = self.tail_commit()
        # tail mode may start a Simulator with nothing planned; without it a plan is required
        self.assertEqual(self.call("POST", "/v1/runs", self.request(commit=commit, plan=[]))[0], 400)
        status, run = self.call("POST", "/v1/runs", self.request(commit=commit, plan=[], tail=True))
        self.assertEqual(status, 202)
        rid = run["id"]
        self.wait_for(rid, lambda st: st.get("tail", {}).get("idle", {}).get("0") == 0)
        post = lambda body, key="k-ci": self.call("POST", f"/v1/runs/{rid}/tail", body, key=key)
        # the watchdog takes Simulator 0 out: it says it is down
        self.assertEqual(post({"offline": 7})[0], 400)
        self.assertEqual(post({"offline": 0}), (200, {"offline": 0, "n": 1}))
        self.assertEqual(self.wait_for(rid, lambda st: st["tail"]["health"].get("0") == "down timed out")["tail"]["health"], {"0": "down timed out"})
        self.assertEqual(post({"sim": 0, "batch": 1, "tests": ["AUITests/testOne"]}, key="k-other")[0], 403)
        self.assertEqual(post({"sim": 0, "batch": 1, "tests": ["AUITests/testNope"]})[1]["error"], "unknown-test")
        self.assertEqual(post({"sim": 0, "batch": 2, "tests": ["AUITests/testOne"]})[1]["error"], "out-of-order")
        self.assertEqual(post({"sim": 5, "batch": 1, "tests": ["AUITests/testOne"]})[0], 400)
        self.assertEqual(post({"sim": 0, "batch": 1, "tests": ["AUITests/testOne", "BUITests/testThree"]}), (200, {"sim": 0, "batch": 1}))
        self.wait_for(rid, lambda st: st.get("tail", {}).get("idle", {}).get("0") == 1)
        self.assertEqual(post({"done": True}), (200, {"done": True}))
        final = self.wait(rid)
        self.assertEqual(final["status"], "passed")
        self.assertIn("ran batch 1: AUITests/testOne BUITests/testThree", final["log_tail"])
        self.assertIn("tail-done", final["log_tail"])
        self.assertEqual(post({"done": True})[1]["error"], "finished")

    def test_a_run_not_in_tail_mode_takes_no_batches(self):
        self.write_pool_test("exit 0")
        sh("git", "commit", "-qam", f"plain {uuid.uuid4().hex}", cwd=self.origin)
        _, run = self.call("POST", "/v1/runs", self.request(commit=sh("git", "rev-parse", "HEAD", cwd=self.origin)))
        self.wait(run["id"])
        self.assertNotIn("tail", self.call("GET", f"/v1/runs/{run['id']}")[1])
        self.assertEqual(self.call("POST", f"/v1/runs/{run['id']}/tail", {"done": True})[1]["error"], "not-tail")
        self.assertEqual(self.call("POST", "/v1/runs/0123456789ab/tail", {"done": True})[0], 404)

    # --- the device lane --------------------------------------------------------------------------------------------------------
    def device_commit(self, labels="BUITests\n"):
        """A controlled commit (see controlled_commit) whose ios/ExampleUITests/device-tests.txt says `labels`. Returns (commit, ctl)."""
        open(os.path.join(self.origin, "ios/ExampleUITests/device-tests.txt"), "w").write(labels)
        return self.controlled_commit()

    def lane(self, fake):
        """The coordinator's device lane pointed at a FakeDevice (a key file, a fast poll), caches reset; restored afterwards."""
        key = os.path.join(tempfile.mkdtemp(), "device-key")
        open(key, "w").write("k-device\n")

        class Ctx:
            def __enter__(ctx):
                ctx.saved = {k: svc.CONFIG[k] for k in ("device_url", "device_key_file", "device_cacert", "device_poll")}
                svc.CONFIG.update(device_url=fake.url, device_key_file=key, device_cacert="/nonexistent", device_poll=0.05)
                svc.reset_device_cache()
                return fake

            def __exit__(ctx, *a):
                svc.CONFIG.update(ctx.saved)
                svc.reset_device_cache()

        return Ctx()

    def two_phones(self, first, second):
        """The device lane with two phones: `device_url` (the first, key file `device-key`) and `device_urls` "pro=<url>" (key file device-key-pro)."""
        key = os.path.join(tempfile.mkdtemp(), "device-key")
        open(key, "w").write("k-device\n")
        open(os.path.join(svc.HOME, "device-key-pro"), "w").write("k-device\n")

        class Ctx:
            def __enter__(ctx):
                ctx.saved = {k: svc.CONFIG[k] for k in ("device_url", "device_urls", "device_key_file", "device_cacert", "device_poll")}
                svc.CONFIG.update(device_url=first.url, device_urls=[f"pro={second.url}"], device_key_file=key, device_cacert="/nonexistent", device_poll=0.05)
                svc.reset_device_cache()

            def __exit__(ctx, *a):
                svc.CONFIG.update(ctx.saved)
                svc.reset_device_cache()
                os.unlink(os.path.join(svc.HOME, "device-key-pro"))

        return Ctx()

    def test_phones_are_named_and_classes_are_dealt_over_them(self):
        saved = {k: svc.CONFIG[k] for k in ("device_url", "device_urls")}
        try:
            svc.CONFIG.update(device_url="https://192.0.2.38:8445", device_urls=["pro=https://192.0.2.38:8446", "https://192.0.2.38:8447", "pro=https://x:1"])
            self.assertEqual([(p["name"], p["url"]) for p in svc.phones()],
                             [("device", "https://192.0.2.38:8445"), ("pro", "https://192.0.2.38:8446"), ("192-0-2-38-8447", "https://192.0.2.38:8447")])
            self.assertTrue(svc.phones()[1]["key_file"].endswith("device-key-pro") and svc.phones()[1]["cacert"].endswith("device-cert-pro.pem"))
            self.assertIsNone(svc.find_phone(""))  # several phones: a name is needed
            self.assertEqual(svc.find_phone("pro")["url"], "https://192.0.2.38:8446")
            svc.CONFIG.update(device_url="", device_urls=[])
            self.assertFalse(svc.device_configured())
            svc.CONFIG.update(device_urls=["https://h:1"])
            self.assertTrue(svc.device_configured())
            self.assertEqual(svc.find_phone("")["name"], "h-1")
        finally:
            svc.CONFIG.update(saved)
        self.assertEqual(svc.split_classes({"A": ["1", "2", "3"], "B": ["1"], "C": ["1", "2"]}, 2), [{"A": ["1", "2", "3"]}, {"C": ["1", "2"], "B": ["1"]}])
        self.assertEqual(svc.split_classes({"A": ["1"]}, 3), [{"A": ["1"]}, {}, {}])

    def test_the_labelled_classes_go_to_both_phones_and_a_phone_that_is_away_gives_its_share_to_the_other(self):
        commit, ctl = self.device_commit("AUITests\nBUITests\n")
        xr, pro = FakeDevice("Test iPhone XR"), FakeDevice("Test iPhone Pro")
        with self.coordinator(), self.two_phones(xr, pro):
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            # AUITests has two tests, BUITests one: the bigger goes first to the first phone, the other to the second
            self.assertEqual(([r["classes"] for r in xr.runs], [r["classes"] for r in pro.runs]), ([["AUITests"]], [["BUITests"]]))
            self.assertEqual(done["destinations"]["AUITests"], {"destination": "device", "device": "Test iPhone XR"})
            self.assertEqual(done["destinations"]["BUITests"], {"destination": "device", "device": "Test iPhone Pro"})
            self.assertIn("AUITests device (Test iPhone XR, iPhone XR, iOS 18.7); BUITests device (Test iPhone Pro, iPhone XR, iOS 18.7)", done["log_tail"])
            self.assertEqual(self.calls(ctl), [])  # nothing left for the Simulators
            self.assertEqual((self.memo_classes(commit, "simulator"), self.memo_classes(commit, "device")), ([], ["AUITests", "BUITests"]))
            # the dashboard lists each phone, paused with its own name
            phones = [n for n in self.call("GET", "/v1/ui-state", key=None)[1]["nodes"] if n.get("role") == "device"]
            self.assertEqual(sorted(n["key"] for n in phones), ["device", "pro"])
            self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 5}, key="k-hook")[1]["error"], "device-required")
            self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 5, "device": "nope"}, key="k-hook")[1]["error"], "unknown-device")
            self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 5, "device": "pro"}, key="k-hook")[0], 200)
            self.assertEqual((len(xr.pauses), len(pro.pauses)), (0, 1))
            self.assertEqual(self.call("DELETE", "/v1/device/pause?device=pro", key="k-hook")[0], 200)
            self.assertEqual(self.call("POST", "/v1/nodes/pause", {"node": "pro"}, key="k-hook")[1]["error"], "use-device-pause")
            # the second phone away: the whole lane is the first phone's
            pro.state.update(available=False, reason="the phone is locked")
            svc.reset_device_cache()
            xr.runs.clear()
            pro.runs.clear()
            commit2, ctl2 = self.device_commit("AUITests\nBUITests\n")
            _, body = self.call("POST", "/v1/runs", {"commit": commit2, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual(done["status"], "passed")
            self.assertEqual(([sorted(r["classes"]) for r in xr.runs], pro.runs), ([["AUITests", "BUITests"]], []))

    def memo_classes(self, commit, dest):
        rec = svc.memo_read(svc.ui_key_commit(self.origin, commit), "NO", dest)
        return sorted((rec or {}).get("classes", {}))

    def test_labelled_classes_run_on_the_phone_beside_the_simulators_and_are_stored_per_destination(self):
        commit, ctl = self.device_commit()
        fake = FakeDevice()
        with self.coordinator(), self.lane(fake):
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            # the Simulators got the others, the phone the labelled class (a tree, never a commit or a plan)
            self.assertEqual(self.calls(ctl), ["classes=[AUITests]"])
            self.assertEqual([r["classes"] for r in fake.runs], [["BUITests"]])
            self.assertEqual(fake.runs[0]["coverage"], "NO")
            self.assertNotIn("commit", fake.runs[0])
            self.assertIn("ios/ExampleUITests/device-tests.txt", fake.trees[0])
            self.assertFalse([n for n in fake.trees[0] if n.startswith(("ios/fastlane", "ios/build"))])
            # reported per class, in the log and the status; the device's result bundle joins the run's results
            self.assertEqual(done["destinations"]["AUITests"], {"destination": "simulator"})
            self.assertEqual(done["destinations"]["BUITests"], {"destination": "device", "device": "Test iPhone"})
            self.assertIn("destinations: AUITests simulator; BUITests device (Test iPhone, iPhone XR, iOS 18.7)", done["log_tail"])
            self.assertIn("device: ✔ BUITests/testThree", done["log_tail"])
            self.assertIn("device", self.bundles(body["id"]))
            # stored per destination: the phone's class in the device record only
            self.assertEqual((self.memo_classes(commit, "simulator"), self.memo_classes(commit, "device")), (["AUITests"], ["BUITests"]))
            # the same again: answered from the store, nothing ran
            again = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})[1]
            self.assertTrue(again["cached"])
            self.assertEqual((len(fake.runs), len(self.calls(ctl))), (1, 1))
            self.assertEqual(self.call("GET", f"/v1/runs/{again['id']}")[1]["status"], "passed")
            # the phone goes away: the device pass is not a Simulator pass, so BUITests runs on a Simulator now, a fallback
            fake.state.update(available=False, reason="the phone is locked")
            svc.reset_device_cache()
            away = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})[1]
            self.assertNotIn("cached", away)
            done = self.wait(away["id"])
            self.assertEqual(done["status"], "passed")
            self.assertEqual(self.calls(ctl)[1:], ["classes=[BUITests]"])
            self.assertEqual(len(fake.runs), 1)
            self.assertEqual(done["destinations"]["BUITests"], {"destination": "simulator", "fallback": True, "reason": "the phone is locked"})
            self.assertEqual(done["destinations"]["AUITests"]["destination"], "stored")
            self.assertEqual(self.memo_classes(commit, "simulator"), ["AUITests", "BUITests"])
            # and now either destination answers: away from the Simulator record, back from the device record
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})[1]["cached"])
            fake.state.update(available=True, reason="")
            svc.reset_device_cache()
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})[1]["cached"])
            self.assertEqual(self.call("GET", f"/v1/results/{svc.ui_key_commit(self.origin, commit)}?coverage=NO")[1]["state"], "passed")

    def test_only_the_labelled_class_needs_no_simulator_run(self):
        commit, ctl = self.device_commit()
        fake = FakeDevice()
        with self.coordinator(), self.lane(fake):
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "classes": ["BUITests"], "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            self.assertEqual(self.calls(ctl), [])
            self.assertEqual([r["classes"] for r in fake.runs], [["BUITests"]])

    def test_a_phone_that_drops_out_after_the_start_sends_its_classes_to_the_simulators(self):
        commit, ctl = self.device_commit()
        fake = FakeDevice()
        fake.state.update(final="unavailable", reason="Timed out waiting for the device", log="device: unavailable: Timed out waiting for the device\n")
        with self.coordinator(), self.lane(fake):
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            # not a failure: the Simulators ran the class afterwards
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            self.assertEqual(self.calls(ctl), ["classes=[AUITests]", "classes=[BUITests]"])
            self.assertEqual(done["destinations"]["BUITests"]["fallback"], True)
            self.assertIn("Timed out waiting for the device", done["destinations"]["BUITests"]["reason"])
            self.assertEqual((self.memo_classes(commit, "simulator"), self.memo_classes(commit, "device")), (["AUITests", "BUITests"], []))
            # the phone is back before a hook asks: its class has only that Simulator pass, which still answers the hooks (it
            # passed; a fallback is not a failure), or every push of this tip would wait for a run nobody started
            fake.state.update(final="passed", available=True, reason="")
            svc.reset_device_cache()
            self.assertEqual(self.call("GET", f"/v1/results/{svc.ui_key_commit(self.origin, commit)}?coverage=NO")[1]["state"], "passed")

    def test_a_failing_device_test_fails_the_run_and_is_never_replayed_on_a_simulator(self):
        commit, ctl = self.device_commit()
        self.control(ctl, out="✔ AUITests/testOne 1.0 s\n✔ AUITests/testTwo 1.0 s\n")
        fake = FakeDevice()
        fake.state.update(final="failed", log="device: ✘ BUITests/testThree 4.0 s\n")
        with self.coordinator(), self.lane(fake):
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual((done["status"], done["exit"]), ("failed", 1))
            self.assertEqual(self.calls(ctl), ["classes=[AUITests]"])
            self.assertEqual((self.memo_classes(commit, "simulator"), self.memo_classes(commit, "device")), (["AUITests"], []))
            self.assertEqual(self.call("GET", f"/v1/results/{svc.ui_key_commit(self.origin, commit)}?coverage=NO")[1]["state"], "failed")

    def test_a_simulator_failure_does_not_hide_a_device_pass(self):
        commit, ctl = self.device_commit()
        self.control(ctl, out="✘ AUITests/testOne 1.0 s\n", code=1)
        fake = FakeDevice()
        with self.coordinator(), self.lane(fake):
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual((done["status"], done["exit"]), ("failed", 1))
            self.assertEqual((self.memo_classes(commit, "simulator"), self.memo_classes(commit, "device")), ([], ["BUITests"]))

    def test_an_unreachable_device_worker_means_simulators_only(self):
        commit, ctl = self.device_commit()
        fake = FakeDevice()
        with self.coordinator(), self.lane(fake):
            svc.CONFIG["device_url"] = "http://127.0.0.1:1"
            svc.reset_device_cache()
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            self.assertEqual(self.calls(ctl), ["classes=[AUITests BUITests]"])
            self.assertIn("not reachable", done["destinations"]["BUITests"]["reason"])
            self.assertEqual(fake.runs, [])

    def test_without_a_device_lane_nothing_changes_and_the_labels_are_ignored(self):
        commit, ctl = self.device_commit()
        with self.coordinator():
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual(done["status"], "passed")
            self.assertEqual(self.calls(ctl), ["classes=[]"])
            self.assertEqual({c: e["destination"] for c, e in done["destinations"].items()}, {"AUITests": "simulator", "BUITests": "simulator"})
            self.assertNotIn("destinations:", done["log_tail"])  # the log line is only for a run with a device lane
            self.assertEqual(self.memo_classes(commit, "device"), [])

    def test_an_uploaded_tree_runs_its_labelled_classes_on_the_phone_too(self):
        commit, ctl = self.device_commit("AUITests # the first\n")
        fake = FakeDevice()
        fake.state["log"] = "device: ✔ AUITests/testOne 1.0 s\ndevice: ✔ AUITests/testTwo 1.0 s\n"
        with self.coordinator(), self.lane(fake):
            status, up = self.upload(self.archive(commit))
            self.assertEqual(status, 202)
            done = self.wait(up["id"])
            self.assertEqual(done["status"], "passed")
            self.assertEqual(self.calls(ctl), ["classes=[BUITests]"])
            self.assertEqual([r["classes"] for r in fake.runs], [["AUITests"]])
            self.assertEqual(done["destinations"]["AUITests"]["destination"], "device")

    def test_the_dashboard_lists_the_phone_and_whether_it_is_away(self):
        fake = FakeDevice()
        with self.coordinator(), self.lane(fake):
            nodes = self.call("GET", "/v1/ui-state", key=None)[1]["nodes"]
            phone = [n for n in nodes if n.get("role") == "device"][0]
            self.assertEqual((phone["ok"], phone["allowed"]), (True, 1))
            self.assertIn("Test iPhone, iPhone XR, iOS 18.7", phone["label"])
            fake.state.update(available=False, reason="the phone is locked")
            svc.reset_device_cache()
            phone = [n for n in self.call("GET", "/v1/ui-state", key=None)[1]["nodes"] if n.get("role") == "device"][0]
            self.assertEqual((phone["ok"], phone["error"]), (False, "the phone is locked"))

    # --- pausing the phone (README "Pausing the phone") -------------------------------------------------------------------------
    PAUSED = {"until": 4102444800, "reason": "soak test", "by": "hook", "since": 1}

    def test_a_paused_phone_is_a_fallback_for_ci_and_an_explicit_run_may_still_use_it(self):
        commit, ctl = self.device_commit()
        fake = FakeDevice()
        fake.state.update(available=False, reason="paused until 14:30: soak test", paused=self.PAUSED, paused_usable=True)
        with self.coordinator(), self.lane(fake):
            # normal CI (key role commit, no flag): Simulators, a fallback with the reason, nothing sent to the phone, nobody waits
            _, body = self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})
            done = self.wait(body["id"])
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            self.assertEqual(self.calls(ctl), ["classes=[AUITests BUITests]"])
            self.assertEqual(fake.runs, [])
            self.assertEqual(done["destinations"]["BUITests"], {"destination": "simulator", "fallback": True, "reason": "paused until 14:30: soak test"})
            # the pause also holds for runs of the branch key and of an upload, flag or no flag from a key that may not ask
            self.assertEqual(self.call("POST", "/v1/runs", {"commit": commit, "use_paused_device": True}, key="k-branch")[0], 403)
            self.assertEqual(self.call("POST", "/v1/runs", {"commit": commit, "use_paused_device": True}, key="k-branch")[1]["error"], "paused-device-forbidden")
            self.assertEqual(self.upload(self.archive(commit), key="k-branch", query="use_paused_device=1")[1]["error"], "paused-device-forbidden")
            self.assertEqual(self.call("POST", "/v1/runs", {"commit": commit, "use_paused_device": "yes"})[1]["error"], "invalid")
            self.assertEqual(fake.runs, [])
            # POST /v1/runs refuses the flag for the commit key too: the soak goes through an upload
            self.assertEqual(self.call("POST", "/v1/runs", {"commit": commit, "use_paused_device": True}, key="k-ci")[1]["error"], "paused-device-forbidden")
            self.assertEqual(self.call("POST", "/v1/runs", {"commit": commit, "use_paused_device": True}, key="k-coord")[0], 403)
            # asked for explicitly (upload, key role upload): runs on the phone, told so, never answered from a stored device pass
            for _ in range(2):
                status, body = self.upload(self.archive(commit), query="use_paused_device=1")
                self.assertEqual(status, 202)
                self.assertNotIn("cached", body)
                done = self.wait(body["id"])
                self.assertEqual((done["status"], done["exit"]), ("passed", 0))
                self.assertEqual(done["destinations"]["BUITests"], {"destination": "device", "device": "Test iPhone", "paused": True})
                self.assertIn("paused phone, asked for", done["log_tail"])
            self.assertEqual([(r["classes"], r.get("use_paused_device")) for r in fake.runs], [(["BUITests"], True)] * 2)
            self.assertEqual(len(fake.runs), 2)
            # a paused phone that is not otherwise fine (cooling, locked, away) is not used even when asked for
            fake.state.update(paused_usable=False)
            svc.reset_device_cache()
            commit2, _ = self.device_commit("BUITests # again\n")
            _, body = self.upload(self.archive(commit2), query="use_paused_device=1")
            done = self.wait(body["id"])
            self.assertEqual(done["destinations"]["BUITests"]["destination"], "simulator")
            self.assertEqual(len(fake.runs), 2)

    def test_the_flag_changes_nothing_while_the_phone_is_not_paused(self):
        commit, ctl = self.device_commit()
        fake = FakeDevice()
        with self.coordinator(), self.lane(fake):
            _, body = self.upload(self.archive(commit), query="use_paused_device=1")
            done = self.wait(body["id"])
            self.assertEqual(done["destinations"]["BUITests"], {"destination": "device", "device": "Test iPhone"})
            self.assertNotIn("use_paused_device", fake.runs[0])
            self.assertTrue(self.call("POST", "/v1/runs", {"commit": commit, "coverage": "NO"})[1]["cached"])

    def test_the_coordinator_forwards_a_pause_and_a_resume_to_the_device_worker(self):
        fake = FakeDevice()
        with self.coordinator(), self.lane(fake):
            status, body = self.call("POST", "/v1/device/pause", {"minutes": 90, "reason": "soak\ntest"}, key="k-hook")
            self.assertEqual(status, 200)
            self.assertEqual(fake.pauses, [("POST", {"minutes": 90, "reason": "soak test", "by": "hook"})])
            self.assertEqual(self.call("POST", "/v1/device/pause", {}, key="k-hook")[0], 200)
            self.assertEqual(fake.pauses[-1], ("POST", {"minutes": svc.PAUSE_DEFAULT_MINUTES, "reason": "manual use", "by": "hook"}))
            self.assertEqual(self.call("DELETE", "/v1/device/pause", key="k-hook")[1]["was_paused"], True)
            self.assertEqual(fake.pauses[-1], ("DELETE", None))
            # roles: only the developers' key; the CI keys, a read key, the coordinator role and no key are refused, nothing forwarded
            n = len(fake.pauses)
            for key in ("k-ci", "k-branch", "k-coord", "k-ro"):
                self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 5}, key=key)[0], 403, key)
                self.assertEqual(self.call("DELETE", "/v1/device/pause", key=key)[0], 403, key)
            self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 5}, key=None)[0], 401)
            # a pause that is too long, or malformed, is refused here and never forwarded
            for bad in ({"minutes": 1441}, {"minutes": 0}, {"minutes": -3}, {"minutes": "60"}, {"minutes": True}, {"reason": 5}):
                self.assertEqual(self.call("POST", "/v1/device/pause", bad, key="k-hook")[0], 400, bad)
            self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 1441}, key="k-hook")[1]["error"], "pause-too-long")
            self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 1440}, key="k-hook")[0], 200)
            self.assertEqual(len(fake.pauses), n + 1)
            # the dashboard row shows PAUSED with the end time and the reason
            fake.state.update(available=False, reason="paused until 14:30: soak test", paused=self.PAUSED)
            svc.reset_device_cache()
            phone = [x for x in self.call("GET", "/v1/ui-state", key=None)[1]["nodes"] if x.get("role") == "device"][0]
            self.assertEqual((phone["phase"], phone["note"]), ("PAUSED", "paused until 14:30: soak test"))
            rows = svc.render_nodes_rows([phone])
            self.assertIn("PAUSED", rows)
            self.assertIn("paused until 14:30: soak test", rows)
        # an unreachable worker is a 502, and a coordinator without a device lane has nothing to pause
        with self.coordinator():
            self.assertEqual(self.call("POST", "/v1/device/pause", {}, key="k-hook")[0], 404)
        dead = FakeDevice()
        dead.server.shutdown()
        dead.server.server_close()
        with self.coordinator(), self.lane(dead):
            self.assertEqual(self.call("POST", "/v1/device/pause", {}, key="k-hook")[1]["error"], "device-worker-unreachable")

    # --- pausing a node (README "Pausing a node") -------------------------------------------------------------------------------
    def node_pause_cleanup(self):
        def clean():
            try:
                os.unlink(svc._node_pause_file())
            except OSError:
                pass
            svc._ios_workers_cache["at"] = 0.0
        clean()
        self.addCleanup(clean)

    def test_a_node_pause_is_authorized_like_the_phones_and_validated(self):
        self.node_pause_cleanup()
        with self.coordinator():
            ok = {"node": "https://w:1", "minutes": 30, "reason": "maintenance\nwindow"}
            status, body = self.call("POST", "/v1/nodes/pause", ok, key="k-hook")
            self.assertEqual(status, 200)
            self.assertEqual((body["node"], body["paused"]["reason"], body["paused"]["by"]), ("https://w:1", "maintenance window", "hook"))
            self.assertRegex(body["text"], r"^paused until .*: maintenance window$")
            self.assertEqual(self.call("DELETE", "/v1/nodes/pause?node=https%3A%2F%2Fw%3A1", key="k-hook")[1], {"node": "https://w:1", "paused": None, "was_paused": True})
            self.assertEqual(self.call("DELETE", "/v1/nodes/pause?node=local", key="k-hook")[1]["was_paused"], False)
            # exactly the phone's roles: the CI keys, a read key, the coordinator role and no key are refused and nothing is written
            for key in ("k-ci", "k-branch", "k-coord", "k-ro"):
                self.assertEqual(self.call("POST", "/v1/nodes/pause", ok, key=key)[0], 403, key)
                self.assertEqual(self.call("DELETE", "/v1/nodes/pause?node=local", key=key)[0], 403, key)
            self.assertEqual(self.call("POST", "/v1/nodes/pause", ok, key=None)[0], 401)
            self.assertEqual(self.call("DELETE", "/v1/nodes/pause?node=local", key=None)[0], 401)
            self.assertEqual(svc.load_node_pauses(), {})
            # only a known dispatch host; the phone has its own endpoint; a bad or too long pause is refused
            self.assertEqual(self.call("POST", "/v1/nodes/pause", {"node": "https://other:1"}, key="k-hook")[1]["error"], "unknown-node")
            self.assertEqual(self.call("POST", "/v1/nodes/pause", {}, key="k-hook")[0], 404)
            self.assertEqual(self.call("POST", "/v1/nodes/pause", {"node": "device"}, key="k-hook")[1]["error"], "use-device-pause")
            for bad in ({"minutes": 1441}, {"minutes": 0}, {"minutes": "60"}, {"minutes": True}, {"reason": 5}):
                self.assertEqual(self.call("POST", "/v1/nodes/pause", dict(bad, node="local"), key="k-hook")[0], 400, bad)
            self.assertEqual(self.call("POST", "/v1/nodes/pause", {"node": "local", "minutes": 1440}, key="k-hook")[0], 200)
            self.assertEqual(self.call("POST", "/v1/nodes/pause", {"node": "local"}, key="k-hook")[1]["paused"]["until"] - time.time() > 3500, True)  # default 60 min
        # without dispatch hosts (a worker) there are no nodes to pause
        self.assertEqual(self.call("POST", "/v1/nodes/pause", {"node": "local"}, key="k-hook")[1]["error"], "not-a-coordinator")

    def test_a_node_pause_shows_in_health_and_the_dashboard_survives_a_restart_and_expires(self):
        self.node_pause_cleanup()
        with self.coordinator():
            self.call("POST", "/v1/nodes/pause", {"node": "https://w:1", "minutes": 30, "reason": "maintenance"}, key="k-hook")
            health = self.call("GET", "/v1/health", key=None)[1]
            self.assertEqual(list(health["paused_nodes"]), ["https://w:1"])
            self.assertEqual(health["paused_nodes"]["https://w:1"]["reason"], "maintenance")
            nodes = {n["url"]: n for n in self.call("GET", "/v1/ui-state", key=None)[1]["nodes"]}
            worker, local = nodes["https://w:1"], nodes["local"]
            self.assertEqual((worker["phase"], worker["allowed"], worker["key"], worker["pausable"]), ("PAUSED", 0, "https://w:1", True))
            self.assertRegex(worker["note"], r"^paused until .*: maintenance$")
            self.assertFalse(local.get("paused"))
            self.assertNotIn('onclick="pauseNode(this)"', svc.render_nodes_rows([worker, local]))  # signed out: no buttons
            rows = svc.render_nodes_rows([worker, local], {"admin": True})
            self.assertIn("PAUSED", rows)
            self.assertIn("paused until", rows)
            self.assertIn('onclick="resumeNode(this)"', rows)
            self.assertIn('data-node="https://w:1"', rows)
            self.assertIn('onclick="pauseNode(this)"', rows)  # the local Mac's row still offers Pause
            page = svc.render_ui_html(self.call("GET", "/v1/ui-state", key=None)[1])
            self.assertIn("function pauseNode", page)
            self.assertIn("<th>Pause</th>", page)
            # a restart reads the same file; an expired pause is gone, and so is its badge
            self.assertEqual(list(svc.load_node_pauses()), ["https://w:1"])
            self.assertEqual(svc.load_node_pauses(now=time.time() + 31 * 60), {})
            svc.set_node_pause("local", 1, "short", "hook", now=time.time() - 120)
            self.assertEqual(list(svc.load_node_pauses()), ["https://w:1"])
            with open(svc._node_pause_file(), "w") as f:
                f.write("{damaged")
            self.assertEqual(svc.load_node_pauses(), {})
            self.assertEqual(self.call("DELETE", "/v1/nodes/pause?node=https%3A%2F%2Fw%3A1", key="k-hook")[0], 200)
            self.assertNotIn("paused_nodes", {k: v for k, v in self.call("GET", "/v1/health", key=None)[1].items() if v})

    def test_a_paused_worker_mac_gets_no_new_tests_while_a_running_run_finishes_and_resume_puts_it_back(self):
        self.node_pause_cleanup()
        gate = os.path.join(tempfile.mkdtemp(), "go")
        commit = self.coordinator_commit(f'echo "paused=[$IOS_POOL_PAUSED]"; for i in $(seq 1 100); do [ -f {gate} ] && break; sleep 0.1; done; echo finished; exit 0')
        with self.coordinator():
            _, first = self.call("POST", "/v1/runs", {"commit": commit, "classes": ["AUITests"]})
            self.wait(first["id"], until=("running",))
            # paused while the run is going: it finishes, it is not turned away, and it was planned with the worker
            self.assertEqual(self.call("POST", "/v1/nodes/pause", {"node": "https://w:1", "minutes": 10, "reason": "maintenance"}, key="k-hook")[0], 200)
            open(gate, "w").close()
            done = self.wait(first["id"])
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            self.assertIn("paused=[]", done["log_tail"])
            # the next run's dispatch is told the paused host
            _, second = self.call("POST", "/v1/runs", {"commit": commit, "classes": ["BUITests"]})  # another class: not answered from the stored result
            self.assertIn("paused=[https://w:1]", self.wait(second["id"])["log_tail"])
            self.call("DELETE", "/v1/nodes/pause?node=https%3A%2F%2Fw%3A1", key="k-hook")
            _, third = self.call("POST", "/v1/runs", {"commit": commit, "classes": ["AUITests"], "coverage": "YES"})
            self.assertIn("paused=[]", self.wait(third["id"])["log_tail"])

    def test_the_device_worker_pauses_resumes_and_lets_a_running_run_finish(self):
        worker, ctl = self.device_worker()
        commit, _ = self.counting_commit()
        archive = self.archive(commit)
        script = os.path.join(ctl, "script.sh")
        text = open(script).read().replace("echo \"cwd=", "sleep 1.5; echo \"cwd=", 1)
        with open(script, "w") as f:
            f.write(text)
        with worker:
            try:
                # only the coordinator's key, and not for an unknown body
                for key in ("k-ci", "k-hook", "k-branch", "k-ro"):
                    self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 5}, key=key)[0], 403, key)
                self.assertEqual(self.call("DELETE", "/v1/device/pause", key="k-hook")[0], 403)
                self.assertEqual(self.call("POST", "/v1/device/pause", {"minutes": 1441}, key="k-coord")[1]["error"], "pause-too-long")
                # a run going when the pause is set finishes: it is not killed, and not turned away
                tree = self.send_tree(archive)[1]["tree"]
                _, run = self.call("POST", "/v1/runs", {"tree": tree, "classes": ["AUITests"]}, key="k-coord")
                self.wait(run["id"], until=("running",))
                status, set_ = self.call("POST", "/v1/device/pause", {"minutes": 30, "reason": "soak test", "by": "hook"}, key="k-coord")
                self.assertEqual(status, 200)
                self.assertEqual((set_["paused"]["reason"], set_["paused"]["by"]), ("soak test", "hook"))
                self.assertEqual(self.wait(run["id"])["status"], "passed")
                # now: away with the reason and the paused field, whatever the phone itself says
                health = self.call("GET", "/v1/health", key=None)[1]["device"]
                self.assertEqual((health["available"], health["state"]), (False, "away"))
                self.assertRegex(health["reason"], r"^paused until .*: soak test$")
                self.assertEqual((health["paused"]["reason"], health["paused"]["by"], health["paused_usable"]), ("soak test", "hook", True))
                # a normal run is turned away before anything is built; one that asks for the paused phone runs
                tree = self.send_tree(archive)[1]["tree"]
                done = self.run_tree(tree)
                self.assertEqual((done["status"], done["exit"]), ("unavailable", 77))
                self.assertRegex(done["reason"], r"^paused until")
                self.assertNotIn("cwd=", done["log_tail"])
                tree = self.send_tree(archive)[1]["tree"]
                _, run = self.call("POST", "/v1/runs", {"tree": tree, "classes": ["AUITests"], "use_paused_device": True}, key="k-coord")
                done = self.wait(run["id"])
                self.assertEqual((done["status"], done["exit"]), ("passed", 0))
                self.assertIn("running on it because this run asked for it", done["log_tail"])
                tree = self.send_tree(archive)[1]["tree"]
                self.assertEqual(self.call("POST", "/v1/runs", {"tree": tree, "classes": ["AUITests"], "use_paused_device": 1}, key="k-coord")[1]["error"], "invalid")
                # resume ends it at once
                self.assertEqual(self.call("DELETE", "/v1/device/pause", key="k-coord")[1], {"paused": None, "was_paused": True})
                health = self.call("GET", "/v1/health", key=None)[1]["device"]
                self.assertEqual((health["available"], health["paused"]), (True, None))
                self.assertEqual(self.call("DELETE", "/v1/device/pause", key="k-coord")[1]["was_paused"], False)
            finally:
                svc.clear_pause()

    def test_a_locked_phone_is_not_used_even_for_an_explicit_run_during_a_pause(self):
        worker, ctl = self.device_worker(locked=True)
        commit, _ = self.counting_commit()
        with worker:
            try:
                self.call("POST", "/v1/device/pause", {"minutes": 5}, key="k-coord")
                health = self.call("GET", "/v1/health", key=None)[1]["device"]
                self.assertEqual((health["available"], health["paused_usable"]), (False, False))
                tree = self.send_tree(self.archive(commit))[1]["tree"]
                _, run = self.call("POST", "/v1/runs", {"tree": tree, "classes": ["AUITests"], "use_paused_device": True}, key="k-coord")
                done = self.wait(run["id"], until=("passed", "failed", "unavailable"))
                self.assertEqual(done["status"], "unavailable")
            finally:
                svc.clear_pause()

    # --- the device worker (this file with DF_IOS_DEVICE=1) -------------------------------------------------------------------
    def device_worker(self, locked=False, script_exit=0):
        """The service in device mode with a fake devicectl and a fake device script; returns (context manager, control dir)."""
        ctl = tempfile.mkdtemp()
        device = {"identifier": "CORE-1", "hardwareProperties": {"udid": "UDID-1", "marketingName": "iPhone XR"},
                  "deviceProperties": {"name": "Test iPhone", "osVersionNumber": "18.7"}, "connectionProperties": {"tunnelState": "connected", "pairingState": "paired"}}
        json.dump({"result": {"devices": [device]}}, open(os.path.join(ctl, "list.json"), "w"))
        json.dump({"result": {"passcodeRequired": locked}}, open(os.path.join(ctl, "lockState.json"), "w"))
        open(os.path.join(ctl, "devicectl"), "w").write(
            '#!/bin/bash\nout=""; mode=""\nwhile [ $# -gt 0 ]; do case $1 in --json-output) out=$2; shift 2;; list|lockState) mode=$1; shift;; *) shift;; esac; done\n'
            f'cp "{ctl}/$mode.json" "$out"\n')
        open(os.path.join(ctl, "script.sh"), "w").write(
            '#!/bin/bash\necho "cwd=$(basename $(pwd)) udid=$DEVICE_UDID classes=$DF_IOS_DEVICE_CLASSES skip=$DF_IOS_DEVICE_SKIP team=$DF_IOS_DEVICE_TEAM settings=$DF_IOS_DEVICE_BUILD_SETTINGS"\n'
            'mkdir -p "$RESULTS_DIR/TestResults-$DF_IOS_DEVICE_STAMP-device.xcresult"; echo device > "$RESULTS_DIR/TestResults-$DF_IOS_DEVICE_STAMP-device.xcresult/Info.txt"\n'
            f'echo "device: ✔ BUITests/testThree 1.0 s"; exit $(cat {ctl}/exit)\n')
        open(os.path.join(ctl, "exit"), "w").write(str(script_exit))
        os.chmod(os.path.join(ctl, "devicectl"), 0o755)

        class Ctx:
            def __enter__(ctx):
                ctx.saved = {k: svc.CONFIG[k] for k in ("device", "device_udid", "devicectl", "device_script", "device_lock_check")}
                svc.CONFIG.update(device=True, device_udid="UDID-1", devicectl=[os.path.join(ctl, "devicectl")], device_script=os.path.join(ctl, "script.sh"), device_lock_check=True)
                svc._probe_cache.update(at=0.0, value=None)

            def __exit__(ctx, *a):
                svc.CONFIG.update(ctx.saved)
                svc._probe_cache.update(at=0.0, value=None)

        return Ctx(), ctl

    def test_the_device_worker_reports_the_phone_and_runs_the_trees_its_coordinator_sends(self):
        worker, ctl = self.device_worker()
        commit, _ = self.counting_commit()
        archive = self.archive(commit)
        with worker:
            health = self.call("GET", "/v1/health", key=None)[1]
            self.assertEqual(health["mode"], "device")
            self.assertEqual({k: health["device"][k] for k in ("available", "name", "model", "os")}, {"available": True, "name": "Test iPhone", "model": "iPhone XR", "os": "18.7"})
            # trees only, from the coordinator's key only
            self.assertEqual(self.call("POST", "/v1/runs", {"commit": commit, "classes": ["AUITests"]}, key="k-coord")[1]["error"], "tree-required")
            self.assertEqual(self.send_tree(archive, key="k-ci")[0], 403)
            tree = self.send_tree(archive)[1]["tree"]
            self.assertEqual(self.call("POST", "/v1/runs", {"tree": tree, "classes": ["AUITests"]}, key="k-ci")[0], 403)
            self.assertEqual(self.call("POST", "/v1/runs", {"tree": tree, "classes": ["Nope"]}, key="k-coord")[1]["error"], "unknown-test")
            self.assertEqual(self.call("POST", "/v1/runs", {"tree": tree, "classes": []}, key="k-coord")[1]["error"], "invalid-plan")
            status, run = self.call("POST", "/v1/runs", {"tree": tree, "classes": ["AUITests"], "udid": "other"}, key="k-coord")
            self.assertEqual(status, 202)
            done = self.wait(run["id"])
            self.assertEqual((done["status"], done["exit"]), ("passed", 0))
            # the phone is the worker's own setting (never the request's); the class list reaches the script
            self.assertIn("cwd=ios udid=UDID-1 classes=AUITests skip= team=TEAM123456 settings=EXAMPLE_CODE_SIGN_STYLE=Manual\nEXAMPLE_APP_PROFILE=Test Device - app\nEXAMPLE_TESTS_PROFILE=Test Device - tests", done["log_tail"])
            self.assertIn("device: ✔ BUITests/testThree", done["log_tail"])
            # what the run made is gone: its tree and its workspace (DerivedData stays)
            self.assertFalse(os.path.exists(os.path.join(svc.HOME, "trees", tree)))
            self.assertFalse(os.path.exists(os.path.join(svc.HOME, "work", "src")))
            results = os.path.join(svc.HOME, "runs", run["id"], "results")
            self.assertTrue([n for n in os.listdir(results) if n.endswith("-device.xcresult")])

    def run_tree(self, tree, classes=("AUITests",)):
        status, run = self.call("POST", "/v1/runs", {"tree": tree, "classes": list(classes)}, key="k-coord")
        self.assertEqual(status, 202)
        return self.wait(run["id"], until=("passed", "failed", "timeout", "error", "unavailable", "cancelled"))

    def test_a_locked_or_missing_phone_ends_the_run_unavailable_without_building(self):
        commit, _ = self.counting_commit()
        for locked in (True,):
            worker, ctl = self.device_worker(locked=locked)
            with worker:
                health = self.call("GET", "/v1/health", key=None)[1]["device"]
                self.assertEqual((health["available"], health["reason"]), (False, "the phone is locked"))
                tree = self.send_tree(self.archive(commit))[1]["tree"]
                done = self.run_tree(tree)
                self.assertEqual((done["status"], done["exit"], done["reason"]), ("unavailable", 77, "the phone is locked"))
                self.assertNotIn("cwd=", done["log_tail"])
                self.assertFalse(os.path.exists(os.path.join(svc.HOME, "trees", tree)))
        worker, ctl = self.device_worker()
        os.remove(os.path.join(ctl, "list.json"))
        json.dump({"result": {"devices": []}}, open(os.path.join(ctl, "list.json"), "w"))
        with worker:
            self.assertEqual(self.call("GET", "/v1/health", key=None)[1]["device"]["reason"], "the phone is not attached")

    def test_a_script_that_says_the_phone_could_not_run_it_is_unavailable_and_a_failing_one_is_failed(self):
        commit, _ = self.counting_commit()
        archive = self.archive(commit)
        for code, expected in ((77, "unavailable"), (1, "failed"), (75, "timeout")):
            worker, ctl = self.device_worker(script_exit=code)
            with worker:
                done = self.run_tree(self.send_tree(archive)[1]["tree"])
                self.assertEqual((done["status"], done["exit"]), (expected, code))


class ClassMemo(unittest.TestCase):
    def test_needed_tests_follow_the_classes_and_skips(self):
        tests = {"AUITests": ["testOne", "testTwo"], "BUITests": ["testThree"], "Empty": []}
        self.assertEqual(svc.needed_tests(tests, [], []), {"AUITests": ["testOne", "testTwo"], "BUITests": ["testThree"]})
        self.assertEqual(svc.needed_tests(tests, ["AUITests"], ["AUITests/testOne"]), {"AUITests": ["testTwo"]})
        self.assertEqual(svc.needed_tests(tests, [], ["BUITests/testThree"]), {"AUITests": ["testOne", "testTwo"]})

    def test_passed_classes_from_the_log(self):
        ran = {"AUITests": ["testOne", "testTwo"], "BUITests": ["testThree"]}
        log = "pool 1: ✔ AUITests/testOne 1.0 s\n[m] pool 2: ✘ AUITests/testTwo 1.0 s\n[m] pool 2: ✔ AUITests/testTwo 1.2 s\nBUITests/testThree passed\n"
        self.assertEqual(svc.passed_classes(log, ran, "failed"), {"AUITests"})
        self.assertEqual(svc.passed_classes("", ran, "passed"), {"AUITests", "BUITests"})
        self.assertEqual(svc.passed_classes("✔ AUITests/testOne 1.0 s\n", ran, "failed"), set())



class FakePressure:
    """A pressure source and clock for the memory guard: level/free set by the test, time moved by the test."""

    def __init__(self, level=1, free=60):
        self.level, self.free, self.now = level, free, 1000.0

    def __call__(self):
        return self.level, self.free

    def clock(self):
        return self.now


def make_guard(size, fake, **cfg):
    config = {"enabled": True, "level": 2, "min_free_pct": 0, "interval": 5, "shrink_after": 30, "cooldown": 120, "grow_after": 600}
    config.update(cfg)
    return svc.memory_guard.MemoryGuard(size=size, source=fake, clock=fake.clock, log=lambda _: None, config=config)


def advance(guard, fake, seconds, step=5):
    steps = []
    end = fake.now + seconds
    while fake.now < end:
        fake.now += step
        s = guard.sample()
        if s:
            steps.append((round(fake.now - 1000), s, guard.allowed()))
    return steps


class MemoryGuard(unittest.TestCase):
    """The guard module (shared/memory_guard.py, also used by the Android pool, whose suite tests it in full) and the service's use of it."""

    def test_shrinks_one_at_a_time_to_one_and_grows_back_to_the_configured_size(self):
        fake = FakePressure(level=4)
        guard = make_guard(6, fake)
        steps = advance(guard, fake, 1200)
        self.assertEqual([a for _, _, a in steps], [5, 4, 3, 2, 1])  # one per cooldown, never below 1
        self.assertEqual([t for t, _, _ in steps], [35, 155, 275, 395, 515])
        fake.level = 1
        steps = advance(guard, fake, 6000)
        self.assertEqual([a for _, _, a in steps], [2, 3, 4, 5, 6])  # one per normal window, never above 6
        self.assertEqual(guard.allowed(), 6)

    def test_before_the_size_is_known_it_counts_what_it_withholds(self):
        fake = FakePressure(level=2)
        guard = make_guard(None, fake)
        advance(guard, fake, 40)
        self.assertEqual((guard.withheld, guard.allowed(), guard.allowed(4), guard.allowed(1)), (1, None, 3, 1))
        guard.note_size(4)
        guard.note_size(2)  # a smaller request does not lower the configured size
        self.assertEqual(guard.size, 4)

    def test_the_dispatchers_count_sets_the_size_also_below_the_largest_seen(self):
        fake = FakePressure(level=4)
        guard = make_guard(6, fake)
        guard.set_size(8)  # learned from the runs: above the configured 6
        self.assertEqual((guard.size, guard.allowed()), (8, 8))
        advance(guard, fake, 40)
        self.assertEqual(guard.allowed(), 7)
        guard.set_size(1)  # never withholds the last one
        self.assertEqual((guard.size, guard.withheld, guard.allowed()), (1, 0, 1))
        guard.set_size(0)  # not a count: unchanged
        self.assertEqual(guard.size, 1)

    def test_the_coordinators_pool_follows_the_count_its_dispatcher_chose(self):
        tmp = tempfile.mkdtemp()
        old_home, old_hosts, old_size = svc.HOME, svc.CONFIG["dispatch_hosts"], svc.GUARD.size
        svc.HOME, svc.CONFIG["dispatch_hosts"] = tmp, "local:6:1.2:iOS-27-2 https://192.0.2.38:8443|3|1|iOS-27-2"
        try:
            self.assertIsNone(svc.learned_local_size())
            self.assertEqual(svc.initial_pool_size(), 6)
            with open(svc.local_size_file(), "w") as f:
                json.dump({"size": 8}, f)
            self.assertEqual(svc.initial_pool_size(), 8)
            svc.GUARD.size, svc.GUARD.withheld = 6, 0  # nothing withheld: no Simulator is shut down
            svc.memory_sample(svc.GUARD, None)
            self.assertEqual(svc.GUARD.size, 8)
            with open(svc.local_size_file(), "w") as f:
                f.write("{broken")
            self.assertIsNone(svc.learned_local_size())
            svc.memory_sample(svc.GUARD, None)  # an unreadable file changes nothing
            self.assertEqual(svc.GUARD.size, 8)
            svc.CONFIG["dispatch_hosts"] = ""  # a worker: its size comes from the coordinator's requests, not this file
            with open(svc.local_size_file(), "w") as f:
                json.dump({"size": 3}, f)
            svc.memory_sample(svc.GUARD, None)
            self.assertEqual(svc.GUARD.size, 8)
        finally:
            svc.HOME, svc.CONFIG["dispatch_hosts"], svc.GUARD.size = old_home, old_hosts, old_size

    def test_the_node_list_shows_the_simulators_the_dispatcher_boots(self):
        class Answer:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"ok": True, "busy": False, "queued": 0, "memory": {"size": 5, "withheld": 0, "allowed": 5}}).encode()

        old_hosts, old_size, old_withheld, old_open = svc.CONFIG["dispatch_hosts"], svc.GUARD.size, svc.GUARD.withheld, svc.urllib.request.urlopen
        svc.CONFIG["dispatch_hosts"] = "local:6:1.2:iOS-27-2 https://192.0.2.38:8443|3|1|iOS-27-2"
        svc.GUARD.size, svc.GUARD.withheld = 8, 0
        svc.urllib.request.urlopen = lambda *a, **k: Answer()
        svc._ios_workers_cache["at"] = 0
        try:
            nodes = {n["url"]: n for n in svc.probe_ios_workers()}
            self.assertEqual((nodes["local"]["size"], nodes["local"]["allowed"]), (8, 8))  # configured 6, the dispatcher boots 8
            worker = nodes["https://192.0.2.38:8443"]
            self.assertEqual((worker["size"], worker["allowed"]), (5, 5))  # configured 3, sent 5
        finally:
            svc.CONFIG["dispatch_hosts"], svc.GUARD.size, svc.GUARD.withheld = old_hosts, old_size, old_withheld
            svc.urllib.request.urlopen = old_open
            svc._ios_workers_cache["at"] = 0

    def test_the_coordinators_size_comes_from_its_own_host_spec(self):
        self.assertEqual(svc.local_pool_size("local:6:1.2:iOS-27-2 https://192.0.2.38:8443|6|1|iOS-27-2"), 6)
        self.assertIsNone(svc.local_pool_size("https://192.0.2.38:8443|6|1"))
        self.assertIsNone(svc.local_pool_size(""))


class LoadCooldown(unittest.TestCase):
    """The coordinator's use of the load cooldown (memory_guard.LoadGuard itself is tested in the Android pool's suite)."""
    W = "https://192.0.2.38:8443"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = (svc.probe_ios_workers, svc.load_node_pauses, svc.run_dir, dict(svc.GUARD.load.cfg), svc.device_status, svc.phones, svc.CONFIG["dispatch_hosts"])
        self.nodes = [self.node("local"), self.node(self.W)]
        svc.probe_ios_workers = lambda ttl=10.0: self.nodes
        svc.load_node_pauses = lambda now=None: {}
        svc.run_dir = lambda run_id: self.tmp

    def tearDown(self):
        svc.probe_ios_workers, svc.load_node_pauses, svc.run_dir, cfg, svc.device_status, svc.phones, svc.CONFIG["dispatch_hosts"] = self.old
        svc.GUARD.load.cfg.update(cfg)
        shutil.rmtree(self.tmp)

    def node(self, url, cpu=None, ok=True):
        load = {"cooling": cpu is not None, "cpu_pct": cpu or 30, "load1": 200.0, "cores": 14, "resume_pct": 50}
        return {"label": url, "url": url, "role": "worker", "ok": ok, "size": 3, "allowed": 3, "memory": {"free_pct": 40, "load": load}}

    def log(self):
        with open(os.path.join(self.tmp, "log")) as f:
            return f.read()

    def test_an_overloaded_mac_is_left_out_of_a_new_run(self):
        self.assertEqual(svc.hosts_without_tests("r"), set())
        self.nodes[1] = self.node(self.W, 97)
        self.assertEqual(svc.hosts_without_tests("r"), {self.W})
        self.assertIn("overloaded (CPU 97 %, load 200 on 14 cores)", self.log())

    def test_a_workers_old_higher_limit_is_not_shown(self):
        answer = {"ok": True, "busy": False, "queued": 0, "memory": {"size": 6, "withheld": 0, "allowed": 6}}

        class Reply(io.BytesIO):
            status = 200
        saved = svc.urllib.request.urlopen, svc.CONFIG["dispatch_hosts"]
        svc.urllib.request.urlopen = lambda *a, **k: Reply(json.dumps(answer).encode())
        svc.CONFIG["dispatch_hosts"] = f"{self.W}|2|1|iOS-27-2"
        try:
            seen = []
            for size, withheld in ((6, 0), (6, 1), (3, 0), (None, 0)):
                answer["memory"].update(size=size, withheld=withheld, allowed=(size or 9) - withheld)
                node = self.old[0](ttl=-1)[0]
                seen.append((node["size"], node["allowed"]))
            self.assertEqual(seen, [(4, 4), (4, 3), (3, 3), (2, 2)])
        finally:
            svc.urllib.request.urlopen, svc.CONFIG["dispatch_hosts"] = saved
            svc._ios_workers_cache.update(at=0, value=[])

    def test_a_paused_mac_stays_out_and_an_older_service_says_nothing(self):
        svc.load_node_pauses = lambda now=None: {"local": {}}
        self.nodes[1]["memory"] = {"free_pct": 40}
        self.assertEqual(svc.hosts_without_tests("r"), {"local"})

    def test_with_every_mac_overloaded_the_run_waits_then_uses_the_least_loaded(self):
        self.nodes = [self.node("local", 95), self.node(self.W, 99)]
        svc.GUARD.load.cfg["max_wait"] = 0.1
        self.assertEqual(svc.hosts_without_tests("r", tick=0.02), {self.W})
        self.assertIn("local, the least loaded, runs the tests", self.log())
        svc.GUARD.load.cfg["max_wait"] = 60
        threading.Timer(0.1, lambda: self.nodes.__setitem__(1, self.node(self.W))).start()
        self.assertEqual(svc.hosts_without_tests("r", tick=0.02), {"local"})  # a cooldown ended meanwhile
        self.nodes[1] = self.node(self.W, 99)
        svc._state["cancelled"].add("gone")
        try:
            self.assertIsNone(svc.hosts_without_tests("gone", tick=0.02))
        finally:
            svc._state["cancelled"].discard("gone")

    def test_a_phone_on_an_overloaded_mac_gives_its_classes_to_the_simulators(self):
        svc.CONFIG["dispatch_hosts"] = f"local:6:1.2:iOS-27-2 {self.W}|2|1|iOS-27-2"
        svc.phones = lambda: [{"name": "pro", "url": "https://192.0.2.38:8446"}]
        svc.device_status = lambda phone, ttl=10.0: {"available": True, "reason": ""}
        self.assertEqual(len(svc.eligible_phones()), 1)
        self.nodes[1] = self.node(self.W, 97)
        self.assertEqual(svc.eligible_phones(), [])
        self.assertIn("its Mac is overloaded", svc.device_reason())

    def test_each_cooldown_lowers_the_limit_by_one_and_a_quiet_day_gives_one_back(self):
        mg, day = svc.memory_guard, 86400
        load = mg.LoadGuard(source=lambda: None, log=lambda t: None, config={"regrow": day}, release=lambda users: False)

        def guard(**kw):
            return mg.MemoryGuard(size=4, source=lambda: (1, 80), log=lambda t: None, load=load, step_down=True, **kw)
        g = guard()
        g.note_load("cooldown", now=1000)
        for t in range(1005, 2000, 5):  # it goes on, and ends: one cooldown is one step
            g.note_load("resume" if t == 1500 else None, now=t)
        self.assertEqual((g.allowed(), g.snapshot()["withheld"]), (3, 1))
        g.withheld = 1  # the memory guard's own step comes on top
        self.assertEqual((g.allowed(), g.snapshot()["withheld"]), (2, 2))
        g.withheld = 0
        for t in (3000, 4000, 5000, 6000):
            g.note_load("cooldown", now=t)
        self.assertEqual((g.allowed(), g.cooldowns), (1, 3))  # never below one Simulator, and nothing piles up
        path = os.path.join(self.tmp, "guard.json")
        g.write(path)
        g = guard(state=mg.read_state(path))  # a restart
        self.assertEqual(g.allowed(), 1)
        g.note_load(None, now=6000 + day - 1)
        self.assertEqual(g.allowed(), 1)
        for n, allowed in ((1, 2), (2, 3), (3, 4), (4, 4)):
            g.note_load(None, now=6000 + n * day)
            self.assertEqual(g.allowed(), allowed)
        self.assertTrue(svc.GUARD.step_down)

    def test_the_dashboard_shows_the_load_and_the_cooldown(self):
        svc.CONFIG["dispatch_hosts"] = f"local:6:1.2:iOS-27-2 {self.W}|2|1|iOS-27-2"
        svc.phones = lambda: []
        self.nodes[1] = self.node(self.W, 97)
        state = svc.build_ui_state()
        self.assertEqual([(n.get("phase"), n["allowed"]) for n in state["nodes"]], [(None, 3), ("COOLDOWN", 0)])
        self.assertEqual(state["pool"]["total_allowed"], 3)
        rows = svc.render_nodes_rows(state["nodes"])
        self.assertIn("COOLDOWN (load)</span>", rows)
        self.assertIn("CPU 97 %, load 200 on 14 cores", rows)
        self.assertIn("CPU 30 %", rows)  # every node shows its load, not only an overloaded one
        self.nodes[1]["memory"]["load"]["release"] = True
        rows = svc.render_nodes_rows(svc.build_ui_state()["nodes"])
        self.assertIn("COOLDOWN (release)</span>", rows)
        self.assertIn("a release runs here, CPU 97 %", rows)


class RetireSimulators(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.calls = os.path.join(self.tmp, "calls")
        fake = os.path.join(self.tmp, "simctl.py")
        booted = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
            {"name": f"DF Pool {i}", "udid": f"U{i}", "state": "Booted"} for i in (1, 2, 3, 4)] + [{"name": "iPhone 18 Pro", "udid": "X", "state": "Booted"}]}}
        with open(fake, "w") as f:
            f.write("import json, sys\n"
                    f"open({self.calls!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                    f"print(json.dumps({booted!r}) if sys.argv[1] == 'list' else '')\n")
        self.old, self.old_state = dict(svc.CONFIG), dict(svc._state)
        svc.CONFIG["simctl"] = [sys.executable, fake]

    def tearDown(self):
        svc.CONFIG.clear()
        svc.CONFIG.update(self.old)
        svc._state.clear()
        svc._state.update(self.old_state)
        shutil.rmtree(self.tmp)

    def shutdowns(self):
        try:
            with open(self.calls) as f:
                return [ln.split()[1] for ln in f if ln.startswith("shutdown")]
        except OSError:
            return []

    def test_withheld_simulators_are_shut_down_only_while_no_run_goes(self):
        fake = FakePressure(level=2)
        guard = make_guard(4, fake)
        svc.memory_sample(guard, None)
        self.assertEqual(self.shutdowns(), [])  # nothing withheld
        advance(guard, fake, 40)
        advance(guard, fake, 120)               # 2 withheld: 2 of 4 receive tests
        svc._state["run"] = "abcdefabcdef"      # a run goes: its Simulators are pool-test.sh's
        svc.memory_sample(guard, None)
        self.assertEqual(self.shutdowns(), [])
        svc._state["run"] = None
        svc.memory_sample(guard, None)
        svc.memory_sample(guard, None)          # once per decision
        self.assertEqual(self.shutdowns(), ["U3", "U4"])  # only pool Simulators above the allowed count; never another Simulator

    def test_health_reports_the_guard(self):
        fake = FakePressure(level=2)
        guard = make_guard(4, fake)
        advance(guard, fake, 40)
        old = svc.GUARD
        svc.GUARD = guard
        try:
            handler = svc.Handler.__new__(svc.Handler)
            handler.path = "/v1/health"
            handler.headers, handler.client_address = {}, ("127.0.0.1", 0)
            sent = {}
            handler.send_json = lambda status, payload: sent.update(status=status, payload=payload)
            handler.do_GET()
        finally:
            svc.GUARD = old
        memory = sent["payload"]["memory"]
        self.assertEqual((memory["withheld"], memory["allowed"], memory["size"], memory["pressure"]), (1, 3, 4, "warn"))


class DeviceLaneUnits(unittest.TestCase):
    LIST = {"result": {"devices": [{"identifier": "CORE-1", "hardwareProperties": {"udid": "UDID-1", "marketingName": "iPhone XR"},
                                    "deviceProperties": {"name": "Test iPhone", "osVersionNumber": "18.7"},
                                    "connectionProperties": {"tunnelState": "connected", "pairingState": "paired"}}]}}

    def test_the_label_file_lists_classes_one_per_line_with_comments(self):
        text = "# header\nMonitorUITests\n  PlaybackUITests   # trailing\n\nnot a class!\nMonitorUITests\nAlertsUITests\n"
        self.assertEqual(svc.parse_device_labels(text), ["MonitorUITests", "PlaybackUITests", "AlertsUITests"])
        self.assertEqual(svc.parse_device_labels(""), [])
        self.assertEqual(svc.parse_device_labels(None), [])

    def test_labels_count_only_with_a_device_lane_and_only_for_existing_classes(self):
        tests = {"AUITests": {"testOne"}, "BUITests": {"testThree"}}
        saved = svc.CONFIG["device_url"]
        try:
            svc.CONFIG["device_url"] = ""
            self.assertEqual(svc.labelled_classes("AUITests\n", tests), [])
            svc.CONFIG["device_url"] = "http://127.0.0.1:1"
            self.assertEqual(svc.labelled_classes("AUITests\nGoneUITests\n", tests), ["AUITests"])
        finally:
            svc.CONFIG["device_url"] = saved

    def test_the_phones_state_from_devicectl(self):
        state = lambda listing, lock: svc.parse_device_state(listing, lock, "UDID-1")  # noqa: E731
        ok = state(self.LIST, {"result": {"passcodeRequired": False}})
        self.assertEqual((ok["available"], ok["state"], ok["name"], ok["model"], ok["os"]), (True, "available", "Test iPhone", "iPhone XR", "18.7"))
        self.assertEqual(state(self.LIST, {"result": {"passcodeRequired": True}})["reason"], "the phone is locked")
        self.assertEqual(state(self.LIST, None)["reason"], "the phone does not answer")
        self.assertEqual(state({"result": {"devices": []}}, {})["reason"], "the phone is not attached")
        self.assertEqual(state({}, {})["available"], False)
        away = json.loads(json.dumps(self.LIST))
        away["result"]["devices"][0]["connectionProperties"]["tunnelState"] = "unavailable"
        self.assertEqual(state(away, {})["reason"], "the phone is not reachable")
        unpaired = json.loads(json.dumps(self.LIST))
        unpaired["result"]["devices"][0]["connectionProperties"]["pairingState"] = "unpaired"
        self.assertEqual(state(unpaired, {})["reason"], "the phone is not paired")
        # matched by UDID or by CoreDevice identifier
        self.assertTrue(svc.parse_device_state(self.LIST, {}, "CORE-1")["available"])

    def test_exit_codes_combine_failure_over_not_fully_tested_over_pass(self):
        self.assertEqual(svc.combine_codes([0, None]), 0)
        self.assertEqual(svc.combine_codes([None, 75]), 75)
        self.assertEqual(svc.combine_codes([0, 0]), 0)
        self.assertEqual(svc.combine_codes([0, 75]), 75)
        self.assertEqual(svc.combine_codes([1, 75]), 1)
        self.assertEqual(svc.combine_codes([75, 1, 0]), 1)

    def test_a_packed_tree_is_what_a_worker_accepts_and_leaves_out_fastlane_build_and_links(self):
        root = tempfile.mkdtemp()
        for rel in ("ios/App/a.swift", "ios/fastlane/shot.png", "ios/build/DerivedData/x", "contracts/c.json", "shared/config.json", "server/other.js",
                    "texts/native/en.json", "texts/other.json"):
            os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
            open(os.path.join(root, rel), "w").write("x")
        os.symlink("/etc/passwd", os.path.join(root, "ios", "App", "link"))
        archive = os.path.join(tempfile.mkdtemp(), "t.tgz")
        svc.pack_tree(root, archive)
        with tarfile.open(archive) as tar:
            self.assertEqual(sorted(m.name for m in tar.getmembers() if m.isreg()),
                             ["contracts/c.json", "ios/App/a.swift", "shared/config.json", "texts/native/en.json"])
        out = tempfile.mkdtemp()
        svc.unpack_upload(archive, out)
        self.assertTrue(os.path.isfile(os.path.join(out, "ios", "App", "a.swift")))

    def test_the_destination_line_names_every_class_and_why_a_fallback_happened(self):
        request = {"ran": {"AUITests": ["t"], "BUITests": ["t"]}, "fell_back": {"BUITests": "the phone is locked"}, "ran_device": {"CUITests": ["t"]},
                   "reused": {"DUITests": {"destination": "simulator"}}, "reused_device": {"EUITests": {}}}
        report = svc.destination_report(request, {"name": "Test iPhone"})
        self.assertEqual(report["BUITests"], {"destination": "simulator", "fallback": True, "reason": "the phone is locked"})
        self.assertEqual(report["EUITests"], {"destination": "stored", "stored_on": "device"})
        line = svc.destination_line(report, {"name": "Test iPhone", "model": "iPhone XR", "os": "18.7"})
        self.assertEqual(line, "df-ios-pool: destinations: AUITests simulator; BUITests simulator (fallback: the phone is locked); "
                               "CUITests device (Test iPhone, iPhone XR, iOS 18.7); DUITests stored pass (simulator); EUITests stored pass (device)\n")

    def test_the_memo_paths_differ_by_destination_and_pruning_keeps_both_records_of_a_key(self):
        self.assertNotEqual(svc.memo_path("a" * 64, "NO"), svc.memo_path("a" * 64, "NO", "device"))
        self.assertTrue(svc.memo_path("a" * 64, "NO", "device").endswith("-NO-device.json"))
        saved = (svc.HOME, svc.CONFIG["memo_keep"])
        svc.HOME = tempfile.mkdtemp()
        svc.CONFIG["memo_keep"] = 1
        try:
            os.makedirs(svc.memo_dir())
            for i, name in enumerate(("old-NO.json", "old-NO-device.json", "new-NO.json", "new-NO-device.json")):
                path = os.path.join(svc.memo_dir(), name)
                open(path, "w").write("{}")
                os.utime(path, (1000 + i, 1000 + i))
            svc.memo_prune()
            self.assertEqual(sorted(os.listdir(svc.memo_dir())), ["new-NO-device.json", "new-NO.json"])
        finally:
            svc.HOME, svc.CONFIG["memo_keep"] = saved

    def test_device_results_are_extracted_by_plain_names_only(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("results/TestResults-x-device.xcresult/Info.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"d"))
            for bad in ("../escape.txt", "/abs.txt", "other/file.txt"):
                info = tarfile.TarInfo(bad)
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
            link = tarfile.TarInfo("results/link")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)
        out = tempfile.mkdtemp()
        svc.extract_device_results(buf.getvalue(), out)
        self.assertEqual(os.listdir(out), ["TestResults-x-device.xcresult"])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(out), "escape.txt")))


INFO = "BatteryCurrentCapacity: {lvl}\nBatteryIsCharging: {chg}\nExternalChargeCapable: true\nExternalConnected: {ext}\nFullyCharged: {full}\nHasBattery: true\n"
IOREG = "<dict><key>Temperature</key>\n<integer>3339</integer>\n<key>VirtualTemperature</key><integer>3339</integer></dict>"


def power(lvl=100, chg=False, ext=True, full=False, temp=None):
    return {"battery": True, "level": lvl, "charging": chg, "full": full, "plugged": ext, "temp": temp}


class PhonePause(unittest.TestCase):
    """The phone's timed pause: parsing, the persisted state, expiry, the probe, the CLI, metrics and the badge."""

    def setUp(self):
        self.saved = (svc.HOME, dict(svc.CONFIG))
        svc.HOME = tempfile.mkdtemp()
        svc.CONFIG["device_udid"] = "UDID-1"
        svc._power_cache.update(at=0.0, value=None, read=False)
        svc._probe_cache.update(at=0.0, value=None)

    def tearDown(self):
        shutil.rmtree(svc.HOME, ignore_errors=True)
        svc.HOME = self.saved[0]
        svc.CONFIG.clear()
        svc.CONFIG.update(self.saved[1])
        svc._probe_cache.update(at=0.0, value=None)

    def probe(self, power_now=None):
        orig = (svc._devicectl_json, svc.read_power)
        svc._devicectl_json = lambda args, timeout: DeviceLaneUnits.LIST if args[0] == "list" else {"result": {"passcodeRequired": False}}
        svc.read_power = lambda: power_now or power(100, full=True)
        svc._power_cache.update(at=0.0, value=None, read=False)
        svc._probe_cache.update(at=0.0, value=None)
        try:
            return svc.probe_device(ttl=0)
        finally:
            svc._devicectl_json, svc.read_power = orig

    def test_a_request_defaults_to_an_hour_and_is_refused_above_24_hours(self):
        self.assertEqual(svc.parse_pause_request({}), (60, "manual use"))
        self.assertEqual(svc.parse_pause_request({"minutes": 1440, "reason": "  soak\ttest\n"}), (1440, "soak test"))
        self.assertEqual(svc.parse_pause_request({"minutes": 0.5})[0], 0.5)
        self.assertEqual(len(svc.parse_pause_request({"reason": "x" * 500})[1]), 120)
        self.assertEqual(svc.parse_pause_request({"reason": "  "})[1], "manual use")
        for bad, error in (({"minutes": 1441}, "pause-too-long"), ({"minutes": 0}, "invalid-minutes"), ({"minutes": "5"}, "invalid-minutes"),
                           ({"minutes": float("nan")}, "invalid-minutes"), ({"reason": ["x"]}, "invalid-reason"), ([], "invalid")):
            with self.assertRaises(svc.Refused) as caught:
                svc.parse_pause_request(bad)
            self.assertEqual((caught.exception.status, caught.exception.error), (400, error))

    def test_a_pause_is_kept_owner_only_survives_a_restart_and_expires(self):
        pause = svc.set_pause(30, "soak", "cli:alice", now=1000.0)
        self.assertEqual((pause["until"], pause["since"], pause["by"]), (1000.0 + 1800, 1000.0, "cli:alice"))
        self.assertEqual(os.stat(svc._pause_file()).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(svc._pause_file() + ".tmp"))
        # "a restart": nothing is held in memory, the file is read again
        self.assertEqual(svc.load_pause(now=1500.0), {"until": 2800.0, "reason": "soak", "by": "cli:alice", "since": 1000.0})
        self.assertIsNone(svc.load_pause(now=2800.0))  # expired entries are ignored (the file may stay)
        self.assertIsNone(svc.load_pause(now=9999.0))
        for junk in ("not json", "[]", '{"until": "tomorrow"}', '{"until": true}', "{}"):
            open(svc._pause_file(), "w").write(junk)
            self.assertIsNone(svc.load_pause(now=1.0), junk)
        self.assertTrue(svc.clear_pause())
        self.assertFalse(svc.clear_pause())
        self.assertIsNone(svc.load_pause())
        self.assertRegex(svc.pause_text({"until": time.time() + 600, "reason": "soak"}), r"^paused until \d\d:\d\d: soak$")
        self.assertRegex(svc.pause_text({"until": time.time() + 3 * 86400, "reason": "soak"}), r"^paused until \w{3} \d\d:\d\d: soak$")

    def test_a_paused_phone_is_away_with_the_reason_and_resumes_and_expires(self):
        self.assertTrue(self.probe()["available"])
        svc.set_pause(30, "soak test", "cli:me")
        info = self.probe()
        self.assertEqual((info["available"], info["state"]), (False, "away"))
        self.assertRegex(info["reason"], r"^paused until \d\d:\d\d: soak test$")
        self.assertEqual((info["paused"]["reason"], info["paused"]["by"], info["paused_usable"]), ("soak test", "cli:me", True))
        svc.clear_pause()
        info = self.probe()
        self.assertEqual((info["available"], info["paused"], info["paused_usable"]), (True, None, False))
        # expiry on its own: the until has passed (the file is still there)
        svc.set_pause(30, "soak", "x", now=time.time() - 3600)
        self.assertTrue(os.path.exists(svc._pause_file()))
        info = self.probe()
        self.assertEqual((info["available"], info["paused"]), (True, None))

    def test_the_cool_down_and_the_charge_watch_go_on_underneath_a_pause(self):
        svc.set_pause(30, "soak", "x")
        info = self.probe(power(45, chg=True))
        self.assertTrue(info["cooling"])
        self.assertFalse(info["paused_usable"])  # resting: not even an explicit run may use it
        self.assertRegex(info["reason"], r"^paused until")
        # a charge fault is still counted, kept and reported (metrics, alert) while paused
        info = self.probe(power(60, chg=False, ext=True))
        self.assertEqual(info["charge"], "discharging")
        kept = svc.load_phone_state()
        kept["fault_since"] = time.time() - 3600
        svc.save_phone_state(kept)
        info = self.probe(power(60, chg=False, ext=True))
        self.assertEqual(info["charge"], "failed")
        text = svc.phone_metrics(info, label="n", now=1)
        self.assertIn('charge_failed{host="n",udid="UDID-1",model="iPhone XR"} 1', text)
        self.assertIn('paused{host="n",udid="UDID-1",model="iPhone XR"} 1', text)
        self.assertIn('device_cooling{host="n",udid="UDID-1",model="iPhone XR"} 1', svc.phone_metrics(self.probe(power(45, chg=True)), "n", 1))

    def test_the_paused_gauge_is_0_when_not_paused(self):
        info = self.probe()
        self.assertIn('df_ios_pool_device_paused{host="n",udid="UDID-1",model="iPhone XR"} 0\n', svc.phone_metrics(info, "n", 1))
        svc.set_pause(5, "x", "y")
        self.assertIn('df_ios_pool_device_paused{host="n",udid="UDID-1",model="iPhone XR"} 1\n', svc.phone_metrics(self.probe(), "n", 1))

    def test_the_badge_and_the_row_show_paused_before_anything_else(self):
        node = {"label": "iPhone", "url": "u", "ok": False, "size": 1, "allowed": 0, "paused": {"until": 1, "reason": "r"}, "cooling": True, "charging": False,
                "note": "paused until 14:30: soak test", "running": 0}
        self.assertEqual(svc.node_phase(node), "PAUSED")
        self.assertIn("badge-paused", svc.status_badge(node))
        self.assertIn("PAUSED", svc.status_badge(dict(node, busy=True)))
        rows = svc.render_nodes_rows([node])
        self.assertIn("PAUSED", rows)
        self.assertIn("paused until 14:30: soak test", rows)
        self.assertEqual(svc.node_phase({"paused": None, "cooling": False}), None)

    def test_the_host_cli_pauses_shows_and_resumes_through_the_state_file(self):
        import contextlib
        os.environ["BZ_POOL_HOME"] = svc.HOME
        try:
            def run(*argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = svc.cli(list(argv))
                return code, out.getvalue()
            self.assertEqual(run("status"), (0, "not paused\n"))
            code, out = run("pause", "--minutes", "45", "--reason", "soak session")
            self.assertEqual(code, 0)
            self.assertRegex(out, r"^paused until \d\d:\d\d: soak session$")
            pause = svc.load_pause()
            self.assertEqual(pause["reason"], "soak session")
            self.assertTrue(pause["by"].startswith("cli:"))
            self.assertAlmostEqual(pause["until"] - pause["since"], 45 * 60, delta=1)
            self.assertIn("soak session", run("status")[1])
            self.assertEqual(run("pause")[0], 0)  # the defaults: an hour
            self.assertAlmostEqual(svc.load_pause()["until"] - svc.load_pause()["since"], 3600, delta=1)
            code, out = run("pause", "--minutes", "1441")
            self.assertEqual(code, 2)
            self.assertIn("24 hours", out)
            self.assertEqual(svc.load_pause()["reason"], "manual use")  # the refused request changed nothing
            self.assertEqual(run("resume"), (0, "resumed\n"))
            self.assertEqual(run("resume"), (0, "was not paused\n"))
            self.assertIsNone(svc.load_pause())
        finally:
            del os.environ["BZ_POOL_HOME"]


class PhonePower(unittest.TestCase):
    """The phone's battery: reading, the cool-down, the not-charging fault, the kept state, metrics and the dashboard's badges."""

    def setUp(self):
        self.saved = (svc.HOME, svc.CONFIG["device_udid"], dict(svc.CONFIG))
        svc.HOME = tempfile.mkdtemp()
        svc.CONFIG["device_udid"] = "UDID-1"
        svc._power_cache.update(at=0.0, value=None, read=False)

    def tearDown(self):
        shutil.rmtree(svc.HOME, ignore_errors=True)
        svc.HOME = self.saved[0]
        svc.CONFIG.clear()
        svc.CONFIG.update(self.saved[2])

    def test_ideviceinfo_and_the_ioreg_temperature_are_parsed(self):
        p = svc.parse_battery(INFO.format(lvl=100, chg="false", ext="true", full="true"), IOREG)
        self.assertEqual((p["level"], p["charging"], p["full"], p["plugged"], p["temp"]), (100, False, True, True, 33.39))
        p = svc.parse_battery(INFO.format(lvl=42, chg="true", ext="true", full="false"))
        self.assertEqual((p["level"], p["charging"], p["temp"]), (42, True, None))
        self.assertIsNone(svc.parse_battery("ERROR: Could not connect to lockdownd\n"))
        self.assertIsNone(svc.parse_battery(""))
        self.assertIsNone(svc.parse_battery(INFO.format(lvl=50, chg="true", ext="true", full="false"), "<key>Temperature</key><integer>0</integer>")["temp"])

    def test_the_fault_rule(self):
        self.assertEqual(svc.charge_fault(power(60)), "plugged in but not charging")
        self.assertEqual(svc.charge_fault(power(60, ext=False)), "not plugged in")
        self.assertEqual(svc.charge_fault(power(60, chg=True)), "")
        self.assertEqual(svc.charge_fault(power(60, full=True)), "")
        self.assertEqual(svc.charge_fault(power(95)), "")  # above the threshold: full enough
        self.assertEqual(svc.charge_fault(power(80)), "")  # a deliberate 80 % limit: not charging at hold_min % or more is no fault
        self.assertEqual(svc.charge_fault(power(75)), "")
        self.assertEqual(svc.charge_fault(power(74)), "plugged in but not charging")
        self.assertEqual(svc.charge_fault(None), "")
        self.assertEqual(svc.charge_fault(dict(power(10), battery=False)), "")

    def test_cool_down_has_hysteresis_and_the_fault_and_heat_rest_the_phone(self):
        self.assertEqual(svc.cool_down(power(60, chg=True), False)[0], False)
        resting, why = svc.cool_down(power(49, chg=True), False)
        self.assertTrue(resting)
        self.assertIn("battery 49 %", why)
        self.assertIn("80 %", why)
        self.assertTrue(svc.cool_down(power(60, chg=True), True)[0])  # still resting at 60 %
        self.assertTrue(svc.cool_down(power(79, chg=True), True)[0])
        self.assertFalse(svc.cool_down(power(80, chg=True, temp=30), True)[0])
        self.assertTrue(svc.cool_down(power(85, chg=True, temp=40), True)[0])  # charged but not cool yet (above 37)
        self.assertTrue(svc.cool_down(power(85, chg=True, temp=42), False)[0])  # hot
        self.assertFalse(svc.cool_down(power(85, chg=True, temp=41.9), False)[0])
        self.assertTrue(svc.cool_down(power(70), False)[0])  # not charging at 70 %: a fault rests it though it is above 50
        self.assertIn("plugged in but not charging", svc.cool_down(power(70), False)[1])
        self.assertTrue(svc.cool_down(power(85, ext=True), True)[0] is False)  # resting at 85 % and charged: resumes (no fault above 75)
        self.assertEqual(svc.cool_down(None, True), (False, ""))
        self.assertEqual(svc.cool_down(dict(power(10), battery=False), False), (False, ""))

    def test_a_fault_becomes_failed_after_the_grace_time_and_clears_when_charging(self):
        kept = {}
        self.assertEqual(svc.watch_charge(power(60), kept, 1000.0), "plugged in but not charging")
        self.assertEqual(kept["charge"], "discharging")
        svc.watch_charge(power(60), kept, 1000.0 + svc.CONFIG["phone_failed_after"] - 1)
        self.assertEqual(kept["charge"], "discharging")
        svc.watch_charge(power(61), kept, 1000.0 + svc.CONFIG["phone_failed_after"])
        self.assertEqual(kept["charge"], "failed")
        svc.watch_charge(power(61), kept, 1000.0 + 9999)
        self.assertEqual(kept["charge"], "failed")  # stays failed while the fault lasts
        self.assertEqual(svc.watch_charge(power(61, chg=True), kept, 1000.0 + 10000), "")
        self.assertEqual(kept["charge"], "ok")
        self.assertNotIn("fault_since", kept)

    def test_the_state_outlives_a_run_and_a_restart_and_is_read_without_watch_only(self):
        orig = svc.read_power
        svc.read_power = lambda: power(49, chg=True)
        try:
            first = svc.phone_check(True, ttl=0, now=10.0)
            self.assertTrue(first["cooling"])
            self.assertTrue(first["charging"])
            svc.read_power = lambda: power(60, chg=True)
            svc._power_cache.update(read=False)
            second = svc.phone_check(True, ttl=0, now=20.0)  # "the next run" (a fresh cache, as after a restart): 60 % is still resting
            self.assertTrue(second["cooling"])
            self.assertEqual(json.load(open(os.path.join(svc.HOME, "phone-state.json")))["cooling"], True)
            # a run is going (no watch): a drain to 30 % and no charge changes nothing in the state
            svc.read_power = lambda: power(30)
            during = svc.phone_check(False, ttl=0, now=30.0)
            self.assertEqual(during["charge"], "ok")
            self.assertEqual(during["power"]["level"], 30)
            self.assertEqual(svc.load_phone_state()["charge"], "ok")
            svc.read_power = lambda: power(81, chg=True, temp=30)
            self.assertFalse(svc.phone_check(True, ttl=0, now=40.0)["cooling"])
            self.assertFalse(svc.load_phone_state()["cooling"])
        finally:
            svc.read_power = orig

    def test_an_unreadable_phone_keeps_the_kept_state(self):
        svc.save_phone_state({"cooling": True, "why": "battery 40 %", "charge": "failed"})
        orig = svc.read_power
        svc.read_power = lambda: None
        try:
            got = svc.phone_check(True, ttl=0, now=5.0)
        finally:
            svc.read_power = orig
        self.assertEqual((got["power"], got["cooling"], got["charge"]), (None, True, "failed"))

    def test_read_power_runs_the_tools_read_only_and_survives_their_absence(self):
        fake = os.path.join(svc.HOME, "fake")
        open(fake, "w").write("#!/bin/sh\ncat <<EOF\n" + INFO.format(lvl=88, chg="true", ext="true", full="false") + "EOF\n")
        os.chmod(fake, 0o755)
        svc.CONFIG["ideviceinfo"] = [fake]
        svc.CONFIG["idevicediagnostics"] = ["/nonexistent/idevicediagnostics"]
        got = svc.read_power()
        self.assertEqual((got["level"], got["charging"], got["temp"]), (88, True, None))
        svc.CONFIG["ideviceinfo"] = ["/nonexistent/ideviceinfo"]
        self.assertIsNone(svc.read_power())
        svc.CONFIG["device_udid"] = ""
        self.assertIsNone(svc.read_power())

    def test_a_resting_phone_is_away_so_its_classes_fall_back(self):
        orig = (svc._devicectl_json, svc.read_power)
        svc._devicectl_json = lambda args, timeout: DeviceLaneUnits.LIST if args[0] == "list" else {"result": {"passcodeRequired": False}}
        svc.read_power = lambda: power(45, chg=True)
        svc._probe_cache.update(at=0.0, value=None)
        try:
            info = svc.probe_device(ttl=0)
        finally:
            svc._devicectl_json, svc.read_power = orig
            svc._probe_cache.update(at=0.0, value=None)
        self.assertFalse(info["available"])
        self.assertEqual(info["state"], "away")
        self.assertTrue(info["reason"].startswith("the phone rests: battery 45 %"))
        self.assertTrue(info["cooling"] and info["charging"])
        self.assertEqual(info["power"]["level"], 45)
        self.assertEqual(info["charge"], "ok")

    def test_a_charged_phone_is_available_and_health_carries_the_power(self):
        orig = (svc._devicectl_json, svc.read_power)
        svc._devicectl_json = lambda args, timeout: DeviceLaneUnits.LIST if args[0] == "list" else {"result": {"passcodeRequired": False}}
        svc.read_power = lambda: power(100, full=True, temp=33.4)
        svc._probe_cache.update(at=0.0, value=None)
        try:
            info = svc.probe_device(ttl=0)
        finally:
            svc._devicectl_json, svc.read_power = orig
            svc._probe_cache.update(at=0.0, value=None)
        self.assertTrue(info["available"])
        self.assertEqual((info["power"]["level"], info["power"]["temp"], info["charge"], info["cooling"]), (100, 33.4, "ok", False))

    def test_metrics(self):
        info = {"udid": "UDID-1", "model": "iPhone XR", "power": power(55, temp=36.5), "charge": "failed", "cooling": True}
        text = svc.phone_metrics(info, label="mac-a.example", now=1700000000)
        for line in ('df_ios_pool_device_up{host="mac-a.example",udid="UDID-1",model="iPhone XR"} 1',
                     'df_ios_pool_device_battery_percent{host="mac-a.example",udid="UDID-1",model="iPhone XR"} 55',
                     'df_ios_pool_device_temperature_celsius{host="mac-a.example",udid="UDID-1",model="iPhone XR"} 36.5',
                     'df_ios_pool_device_cooling{host="mac-a.example",udid="UDID-1",model="iPhone XR"} 1',
                     'df_ios_pool_device_not_charging{host="mac-a.example",udid="UDID-1",model="iPhone XR"} 1',
                     'df_ios_pool_device_charge_failed{host="mac-a.example",udid="UDID-1",model="iPhone XR"} 1',
                     "df_ios_pool_device_updated_seconds 1700000000"):
            self.assertIn(line + "\n", text)
        down = svc.phone_metrics({"udid": 'U"1', "model": "", "power": None, "charge": "ok", "cooling": False}, label="n", now=1)
        self.assertIn('up{host="n",udid="U_1",model=""} 0', down)
        self.assertNotIn("battery_percent{", down)
        self.assertIn('charge_failed{host="n",udid="UDID-1",model="iPhone XR"} 0', svc.phone_metrics(dict(info, charge="discharging"), "n", 1))
        self.assertIn('not_charging{host="n",udid="UDID-1",model="iPhone XR"} 1', svc.phone_metrics(dict(info, charge="discharging"), "n", 1))

    def test_the_metrics_file_is_written_atomically_or_in_place(self):
        path = os.path.join(svc.HOME, "m.prom")
        svc.write_metrics(path, "a 1\n")
        self.assertEqual(open(path).read(), "a 1\n")
        self.assertFalse(os.path.exists(path + ".tmp"))
        os.chmod(svc.HOME, 0o555)  # a directory the service cannot write to, a file it owns: rewritten in place
        try:
            svc.write_metrics(path, "b 2\n")
            self.assertEqual(open(path).read(), "b 2\n")
        finally:
            os.chmod(svc.HOME, 0o755)

    def test_the_loop_writes_the_metrics_when_a_file_is_set(self):
        path = os.path.join(svc.HOME, "loop.prom")
        svc.CONFIG["metrics_file"] = path
        orig = svc.probe_device
        seen = []
        svc.probe_device = lambda ttl=5.0, watch=True: seen.append(watch) or {"udid": "U", "model": "XR", "power": power(90), "charge": "ok", "cooling": False}
        try:
            svc.phone_loop(once=True)
            with svc._cv:
                svc._state["run"] = "r1"
            try:
                svc.phone_loop(once=True)
            finally:
                with svc._cv:
                    svc._state["run"] = None
        finally:
            svc.probe_device = orig
        self.assertEqual(seen, [True, False])  # the charge watch only while no run is going
        self.assertIn("df_ios_pool_device_battery_percent", open(path).read())

    def test_the_badge_shows_charging_or_discharging_only_for_a_resting_phone(self):
        self.assertIn("CHARGING", svc.status_badge({"cooling": True, "charging": True, "busy": False}))
        self.assertNotIn("DISCHARGING", svc.status_badge({"cooling": True, "charging": True}))
        self.assertIn("badge-discharging", svc.status_badge({"cooling": True, "charging": False}))
        self.assertIn("DISCHARGING", svc.status_badge({"cooling": True, "charging": False, "busy": True}))
        self.assertIn("IDLE", svc.status_badge({"cooling": False, "charging": True}))
        self.assertIn("BUSY", svc.status_badge({"busy": True}))
        self.assertEqual(svc.node_phase({"cooling": True, "charging": True}), "CHARGING")
        self.assertIsNone(svc.node_phase({"cooling": False}))
        rows = svc.render_nodes_rows([{"label": "iPhone", "url": "u", "ok": False, "size": 1, "allowed": 0, "cooling": True, "charging": False, "battery": 41,
                                       "running": 0}])
        self.assertIn("DISCHARGING", rows)
        self.assertIn("battery 41 %", rows)
        self.assertIn("0 running", rows)  # nothing may run on it now: no "of 0"
        self.assertIn("(auto -1)", rows)

    def test_the_capacity_is_what_can_run_now_with_the_reduction_beside_it(self):
        # eight slots, the memory guard holds one back: capacity 7, "(auto -1)", and the running line counts against 7
        cell = svc.capacity_cell({"size": 8, "allowed": 7, "running": 0})
        self.assertTrue(cell.startswith("7 <span"))
        self.assertIn("(auto -1)", cell)
        self.assertIn("0 of 7 running", cell)
        self.assertNotIn("allowed", cell)
        # nothing held back: the slot count alone
        plain = svc.capacity_cell({"size": 4, "allowed": 4, "running": 1})
        self.assertTrue(plain.startswith("4<br>"))
        self.assertNotIn("auto -", plain)
        self.assertIn("1 of 4 running", plain)
        # the guard lowered the limit while tests ran: no "8 of 7"
        self.assertEqual(svc.running_text({"running": 8, "size": 8, "allowed": 7}), "8 running")
        self.assertEqual(svc.capacity_numbers({"size": 3, "allowed": 0}), (0, 3))

    def test_the_dashboard_shows_n_of_m_running(self):
        self.assertEqual(svc.running_text({"running": 0, "size": 8, "allowed": 7}), "0 of 7 running")
        self.assertEqual(svc.running_text({"running": 3, "size": 6}), "3 of 6 running")
        self.assertEqual(svc.running_text({"running": 0, "size": 1}), "0 of 1 running")
        self.assertEqual(svc.running_text({"size": 6}), "")
        self.assertIn("3 of 6 running", svc.render_nodes_rows([{"label": "w", "url": "u", "ok": True, "size": 6, "allowed": 6, "running": 3, "busy": True}]))

    def test_running_counts_the_simulators_a_run_uses(self):
        with svc._cv:
            saved = (svc._state["run"], svc._state.get("req"))
            svc._state["run"], svc._state["req"] = "r1", {"size": 6, "plan_lines": ["0 A/t 5", "0 A/u 5", "2 B/t 5", "5 C/t 1"]}
        try:
            self.assertEqual(svc.running_count(), 3)
            svc._state["req"] = {"size": 6, "tail": True, "plan_lines": []}
            self.assertEqual(svc.running_count(), 6)
            svc._state["req"] = {"size": 2, "plan_lines": ["0 A/t 5"]}
            self.assertEqual(svc.running_count(), 1)
            svc._state["run"] = None
            self.assertEqual(svc.running_count(), 0)
            svc.CONFIG["device"] = True
            svc._state["run"] = "r2"
            self.assertEqual(svc.running_count(), 1)
        finally:
            with svc._cv:
                svc._state["run"], svc._state["req"] = saved

class Configuration(unittest.TestCase):
    """DEFAULTS are today's values; DF_IOS_ and the legacy names override them; the project's names reach the scripts."""

    def load(self, env=None, conf=None):
        saved = dict(os.environ)
        for k in [k for k in os.environ if k.startswith(("DF_IOS_", "BZ_POOL_", "BZ_DEVICE_"))]:
            del os.environ[k]
        os.environ.update(env or {})
        if conf is not None:
            path = os.path.join(tempfile.mkdtemp(), "c.json")
            with open(path, "w") as f:
                json.dump(conf, f)
            os.environ["DF_IOS_CONFIG"] = path
        try:
            return svc.load_config()
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_the_defaults_are_generic(self):
        """No project, host, path or account in the code: a project's values are in its own config files (CONFIG.md)."""
        c = self.load()
        self.assertEqual((c["listen"], c["timeout"], c["keep"], c["tls"], c["max_queue"], c["merge_cmd"]), ("0.0.0.0:8443", 1500, 5, True, 8, ["xcrun", "xcresulttool", "merge"]))
        self.assertEqual((c["repo"], c["ssh_key"], c["key_scheme"], c["key_paths"], c["key_exclude"], c["work_subdir"]), ("", "", "device-farm-ios-v1", ["ios"], [], "ios"))
        self.assertEqual((c["ui_tests_glob"], c["device_labels_file"]), ("", ""))
        for key in svc.REQUIRED_PROJECT_KEYS:
            self.assertEqual(c[key], "", key)
        self.assertEqual((c["device_app_profile"], c["device_tests_profile"], c["device_team"], c["device_build_settings"], c["device_udid"]), ("", "", "", [], ""))
        self.assertEqual((c["dashboard_title"], c["metric_prefix"], c["simulator_prefix"], c["host_labels"]), ("Pool | iOS", "df_ios_pool", "DF Pool", {}))
        self.assertEqual(c["cert"], os.path.join(svc.HOME, "tls", "cert.pem"))
        # a checkout: the folders beside ios-pool/service/ (an installed copy has them next to the code, root-owned: the next test)
        pool = os.path.dirname(SERVICE)
        self.assertEqual(c["scripts_dir"], os.path.join(pool, "scripts"))
        self.assertEqual(c["hooks_dir"], os.path.join(pool, "hooks.d"))
        self.assertEqual(c["device_script"], os.path.join(pool, "device-worker", "device-test.sh"))

    def test_the_installed_layout_wins_over_the_checkout_layout(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("scripts", "hooks.d"):
                os.makedirs(os.path.join(d, name))
            open(os.path.join(d, "device-test.sh"), "w").close()
            old, svc.HERE = svc.HERE, d
            try:
                c = self.load()
                self.assertEqual((c["scripts_dir"], c["hooks_dir"], c["device_script"]),
                                 (os.path.join(d, "scripts"), os.path.join(d, "hooks.d"), os.path.join(d, "device-test.sh")))
            finally:
                svc.HERE = old

    def test_the_shared_modules_come_from_shared(self):
        for module in (svc.memory_guard, svc.df_config, svc.df_oidc, svc.df_localauth):
            self.assertEqual(os.path.dirname(os.path.abspath(module.__file__)), os.path.abspath(_paths.SHARED), module.__name__)

    def test_the_state_directory_default_is_generic_and_the_legacy_variable_still_works(self):
        self.assertEqual(svc.legacy_compat()[2], "BZ_POOL_HOME")
        out = subprocess.run([sys.executable, "-c", "import importlib.util as u; s=u.spec_from_file_location('s', %r); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.HOME)" % os.path.join(SERVICE, "ios_pool_service.py")],
                             capture_output=True, text=True, env={k: v for k, v in os.environ.items() if not k.startswith(("DF_IOS_", "BZ_POOL_"))} | {"BZ_POOL_HOME": "/old/home", "DF_IOS_CONFIG": ""})
        self.assertEqual(out.stdout.strip(), "/old/home")

    def test_the_project_keys_are_required_to_start(self):
        self.assertEqual(svc.missing_project_settings(self.load()), list(svc.REQUIRED_PROJECT_KEYS))
        self.assertEqual(svc.missing_project_settings(self.load(env={"DF_IOS_XCODE_PROJECT": "A.xcodeproj"}))[0], "xcode_scheme")
        self.assertEqual(svc.missing_project_settings(svc.CONFIG), [])  # the test project's file names them all

    def test_every_key_has_an_environment_name_and_the_new_names_are_the_ones_the_installers_write(self):
        for key, default in svc.DEFAULTS.items():
            if isinstance(default, bool):
                continue
            value = "7" if isinstance(default, int) else ("1.5" if isinstance(default, float) else ("a b" if isinstance(default, list) else ('{"a": "b"}' if isinstance(default, dict) else "v")))
            got = self.load({"DF_IOS_" + key.upper(): value})[key]
            self.assertNotEqual(got, default, key)

    def test_simulator_prefix_names_the_pool_simulators_to_retire(self):
        saved = dict(svc.CONFIG)
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            devices = [{"name": f"Own Pool {i}", "udid": f"U{i}", "state": "Booted"} for i in (1, 2, 3)] + [{"name": "DF Pool 9", "udid": "X", "state": "Booted"}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"devices": {"r": devices}}), stderr="")
        old_run = svc.subprocess.run
        svc.subprocess.run = fake
        try:
            svc.CONFIG["simulator_prefix"] = "Own Pool"
            self.assertEqual(svc.retire_simulators(1), ["Own Pool 2", "Own Pool 3"])
            self.assertEqual(svc.base_env()["DF_IOS_SIM_PREFIX"], "Own Pool")
        finally:
            svc.subprocess.run = old_run
            svc.CONFIG.clear()
            svc.CONFIG.update(saved)

    def test_device_build_settings_get_the_profiles_and_the_team(self):
        saved = dict(svc.CONFIG)
        try:
            svc.CONFIG.update(device_app_profile="A", device_tests_profile="T", device_team="TEAM", device_build_settings=["X={app_profile}", "Y={tests_profile}/{team}", "Z=1"])
            self.assertEqual(svc.device_build_settings(), ["X=A", "Y=T/TEAM", "Z=1"])
        finally:
            svc.CONFIG.clear()
            svc.CONFIG.update(saved)

    def test_legacy_names_still_work_and_df_names_win(self):
        c = self.load({"BZ_POOL_RUN_TIMEOUT": "99", "BZ_POOL_TLS": "0", "BZ_DEVICE_BATTERY_LOW": "40", "BZ_POOL_DEVICE": "1", "BZ_POOL_MERGE_CMD": "a b"})
        self.assertEqual((c["timeout"], c["tls"], c["phone_battery_low"], c["device"], c["merge_cmd"]), (99, False, 40.0, True, ["a", "b"]))
        self.assertEqual(self.load({"BZ_POOL_RUN_TIMEOUT": "99", "DF_IOS_TIMEOUT": "7"})["timeout"], 7)

    def test_file_then_environment_and_unknown_keys(self):
        self.assertEqual(self.load(conf={"xcode_scheme": "Other", "host_labels": {"h": "x"}})["host_labels"], {"h": "x"})
        self.assertEqual(self.load({"DF_IOS_XCODE_SCHEME": "Env"}, {"xcode_scheme": "File"})["xcode_scheme"], "Env")
        with self.assertRaises(SystemExit):
            self.load(conf={"nonsense": 1})

    def test_scripts_get_the_xcode_names(self):
        env = svc.base_env()
        for key, value in (("DF_IOS_PROJECT", "Example.xcodeproj"), ("DF_IOS_SCHEME", "Example"), ("DF_IOS_UI_TARGET", "ExampleUITests"), ("DF_IOS_UNIT_TARGET", "ExampleTests"), ("DF_IOS_APP_ID", "com.example.app")):
            self.assertEqual(env[key], value)
        self.assertEqual(env["DF_HOOKS_DIR"], svc.CONFIG["hooks_dir"])
        self.assertEqual(env["DF_IOS_SIM_PREFIX"], svc.CONFIG["simulator_prefix"])

    def test_scripts_get_everything_an_installed_copy_needs(self):
        saved = dict(svc.CONFIG)
        try:
            svc.CONFIG.update(ui_lock_dir="/l/ui.lock", key_paths=["ios", "contracts"], key_exclude=["ios/fastlane", "ios/x"], durations_seed="")
            env = svc.base_env()
            self.assertEqual(env["DF_IOS_PROJECT_ENV"], "")  # the installed scripts read no project file
            self.assertEqual((env["DF_IOS_UI_LOCK_DIR"], env["DF_IOS_UPLOAD_PATHS"], env["DF_IOS_UPLOAD_EXCLUDE"]), ("/l/ui.lock", "ios contracts", "ios/fastlane ios/x"))
            self.assertNotIn("DF_IOS_DURATIONS_SEED", env)  # none installed: the plan falls back to the test counts
            svc.CONFIG["durations_seed"] = "/opt/x/durations-seed.json"
            self.assertEqual(svc.base_env()["DF_IOS_DURATIONS_SEED"], "/opt/x/durations-seed.json")
        finally:
            svc.CONFIG.clear()
            svc.CONFIG.update(saved)

    def test_the_durations_seed_installed_next_to_the_code_is_found(self):
        with tempfile.TemporaryDirectory() as d:
            old = svc.HERE
            svc.HERE = d
            try:
                self.assertEqual(self.load()["durations_seed"], "")
                open(os.path.join(d, "durations-seed.json"), "w").write("{}")
                self.assertEqual(self.load()["durations_seed"], os.path.join(d, "durations-seed.json"))
                self.assertEqual(self.load({"DF_IOS_DURATIONS_SEED": "/s.json"})["durations_seed"], "/s.json")
            finally:
                svc.HERE = old

    def test_scripts_dir_relative_is_in_the_work_tree_absolute_is_an_installed_copy(self):
        saved = svc.CONFIG["scripts_dir"]
        try:
            svc.CONFIG["scripts_dir"] = "ios/scripts"
            self.assertEqual(svc.script_path("/w", "pool-test.sh"), "/w/ios/scripts/pool-test.sh")
            svc.CONFIG["scripts_dir"] = "/opt/x/scripts"
            self.assertEqual(svc.script_path("/w", "pool-test.sh"), "/opt/x/scripts/pool-test.sh")
        finally:
            svc.CONFIG["scripts_dir"] = saved

    def test_host_labels_and_the_fallback_for_an_address(self):
        saved = svc.CONFIG["host_labels"]
        try:
            svc.CONFIG["host_labels"] = {"192.0.2.7": "seven"}
            hosts = svc.parse_ios_dispatch_spec("https://192.0.2.7:8443|3 https://192.0.2.8:8443|3 https://mac-a.example:8443|2")
            self.assertEqual([h["label"] for h in hosts], ["seven", "192.0.2.8", "mac-a"])
        finally:
            svc.CONFIG["host_labels"] = saved

    def test_the_content_key_scheme_is_configurable(self):
        saved = svc.CONFIG["key_scheme"]
        try:
            a = svc.content_key([("ios", "x")])
            svc.CONFIG["key_scheme"] = "other-v1"
            self.assertNotEqual(a, svc.content_key([("ios", "x")]))
            svc.CONFIG["key_scheme"] = saved
            self.assertEqual(a, hashlib.sha256(b"ios-ui-content-v1\nios x\n").hexdigest())
        finally:
            svc.CONFIG["key_scheme"] = saved

    def test_metric_prefix(self):
        saved = svc.CONFIG["metric_prefix"]
        try:
            svc.CONFIG["metric_prefix"] = "x_pool"
            text = svc.phone_metrics({"udid": "U", "model": "M", "power": {"level": 50}}, "h", 1)
            self.assertIn('x_pool_device_up{host="h",udid="U",model="M"} 1', text)
            self.assertNotIn("df_ios_pool", text)
        finally:
            svc.CONFIG["metric_prefix"] = saved



class OidcDashboardHttp(unittest.TestCase):
    """The dashboard's OIDC sign-in (README "Signing in") against a fake provider: buttons only for an administrator, the pause endpoints take
    the session cookie with the Origin and X-Requested-With checks, the bearer key path is unchanged."""
    PUBLIC = "https://ios-pool.example.test"

    @classmethod
    def setUpClass(cls):
        import http.client
        sys.path.insert(0, HERE)
        import df_oidc
        from test_df_oidc import FakeProvider
        cls.http_client, cls.df_oidc = http.client, df_oidc
        cls.tmp = tempfile.mkdtemp()
        cls.provider = FakeProvider()
        cls.old = (svc.HOME, dict(svc.CONFIG), svc.OIDC)
        svc.HOME = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(svc.HOME, "runs"))
        with open(os.path.join(cls.tmp, "keys.json"), "w") as f:
            json.dump({"keys": [{"id": "hook", "role": "upload", "sha256": hashlib.sha256(b"k-hook").hexdigest()},
                                {"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"k-ci").hexdigest()}]}, f)
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, keys=os.path.join(cls.tmp, "keys.json"), dispatch_hosts="local:2")
        svc.OIDC = df_oidc.Oidc(cls.provider.issuer, "device-farm-dashboard", "groups", "farm-admins", cls.PUBLIC)
        cls.server = svc.make_server()
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.provider.stop()
        svc.HOME, config, svc.OIDC = cls.old
        svc.CONFIG.clear()
        svc.CONFIG.update(config)
        shutil.rmtree(cls.tmp)

    def tearDown(self):
        try:
            os.unlink(svc._node_pause_file())
        except OSError:
            pass

    def raw(self, method, path, body=None, headers=None):
        conn = self.http_client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        data = json.dumps(body).encode() if body is not None else None
        hdrs = dict(headers or {})
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=hdrs)
        response = conn.getresponse()
        payload = response.read()
        conn.close()
        return response.status, response, payload

    def sign_in(self, claims):
        self.provider.claims = claims
        status, response, _ = self.raw("GET", "/oidc/login?return=/", headers={"Host": "evil.example"})
        self.assertEqual(status, 302)
        location = response.getheader("Location")
        self.assertIn(urllib.parse.quote(self.PUBLIC + "/oidc/callback", safe=""), location)
        self.assertNotIn("evil.example", location)
        query = self.provider.issue_code(location)
        status, response, _ = self.raw("GET", "/oidc/callback?" + urllib.parse.urlencode({"code": query["code"][0], "state": query["state"][0]}))
        self.assertEqual(status, 200)
        cookie = response.getheader("Set-Cookie")
        self.assertIn("SameSite=Strict", cookie)
        return {"Cookie": cookie.split(";")[0]}

    def admin(self):
        headers = self.sign_in({"sub": "a1", "preferred_username": "alice", "name": "Alice", "groups": ["farm-admins"]})
        return dict(headers, Origin=self.PUBLIC, **{"X-Requested-With": "dashboard"})

    def page(self, headers=None):
        status, _, payload = self.raw("GET", "/", headers=headers)
        self.assertEqual(status, 200)
        return payload.decode()

    BUTTON = 'data-node="local" data-role="coordinator"'  # the server-rendered button's attributes (the page's script builds the same markup from pieces)

    def test_1_signed_out_there_are_no_buttons_and_a_sign_in_link(self):
        page = self.page()
        self.assertNotIn(self.BUTTON, page)
        self.assertIn('href="/oidc/login?return=/">Sign in</a>', page)
        for key_code in ("sessionStorage", "Key (role upload)"):
            self.assertNotIn(key_code, page)
        state = json.loads(self.raw("GET", "/v1/ui-state")[2])
        self.assertEqual(state["auth"], {"enabled": True, "oidc": True, "local": False, "signed_in": False, "admin": False, "name": ""})

    def test_2_an_administrator_sees_the_buttons_and_the_name(self):
        headers = self.admin()
        page = self.page(headers)
        self.assertIn(self.BUTTON, page)
        self.assertIn("Signed in as Alice", page)
        self.assertNotIn("access-1", page)

    def test_3_a_signed_in_non_administrator_sees_no_buttons_and_gets_403(self):
        headers = self.sign_in({"sub": "r1", "preferred_username": "reader", "groups": ["someone-else"]})
        page = self.page(headers)
        self.assertNotIn(self.BUTTON, page)
        self.assertIn("(read only)", page)
        headers.update(Origin=self.PUBLIC, **{"X-Requested-With": "dashboard"})
        status, _, payload = self.raw("POST", "/v1/nodes/pause", {"node": "local", "minutes": 5}, headers)
        self.assertEqual((status, json.loads(payload)["error"]), (403, "forbidden"))
        self.assertEqual(svc.load_node_pauses(), {})

    def test_4_pausing_with_the_cookie_records_the_name_and_resumes(self):
        headers = self.admin()
        status, _, payload = self.raw("POST", "/v1/nodes/pause", {"node": "local", "minutes": 5, "reason": "soak"}, headers)
        self.assertEqual(status, 200, payload)
        self.assertEqual(svc.load_node_pauses()["local"]["by"], "oidc:alice")
        status, _, payload = self.raw("DELETE", "/v1/nodes/pause?node=local", None, headers)
        self.assertEqual((status, json.loads(payload)["was_paused"]), (200, True))

    def test_5_a_missing_or_foreign_origin_or_header_is_refused(self):
        headers = self.admin()
        for bad in ({"Origin": None}, {"Origin": "https://evil.example"}, {"X-Requested-With": None}, {"X-Requested-With": "XMLHttpRequest"}):
            sent = {k: v for k, v in dict(headers, **bad).items() if v is not None}
            status, _, payload = self.raw("POST", "/v1/nodes/pause", {"node": "local", "minutes": 5}, sent)
            self.assertEqual((status, json.loads(payload)["error"]), (403, "csrf"), bad)
        self.assertEqual(svc.load_node_pauses(), {})
        self.assertEqual(self.raw("POST", "/v1/nodes/pause", {"node": "local"}, {"Origin": self.PUBLIC, "X-Requested-With": "dashboard"})[0], 401)
        self.assertEqual(self.raw("POST", "/v1/nodes/pause", {"node": "local"}, {"Cookie": "df_session=forged"})[0], 401)

    def test_6_a_cookie_opens_nothing_but_the_pause_endpoints(self):
        headers = self.admin()
        self.assertEqual(self.raw("DELETE", "/v1/runs/" + "0" * 12, None, headers)[0], 401)
        self.assertEqual(self.raw("GET", "/v1/runs/" + "0" * 12, None, headers)[0], 401)

    def test_7_the_bearer_key_path_is_unchanged(self):
        status, _, payload = self.raw("POST", "/v1/nodes/pause", {"node": "local", "minutes": 5}, {"Authorization": "Bearer k-hook"})
        self.assertEqual((status, json.loads(payload)["paused"]["by"]), (200, "hook"))
        self.assertEqual(self.raw("DELETE", "/v1/nodes/pause?node=local", None, {"Authorization": "Bearer k-hook"})[0], 200)
        self.assertEqual(self.raw("POST", "/v1/nodes/pause", {"node": "local"}, {"Authorization": "Bearer k-ci"})[0], 403)

    def test_8_with_oidc_off_there_are_no_buttons_and_no_sign_in_link(self):
        saved = svc.OIDC
        svc.OIDC = self.df_oidc.Oidc()
        try:
            page = self.page()
            self.assertNotIn(self.BUTTON, page)
            self.assertNotIn("/oidc/login", page.split("function dfAuthBar")[0])
            self.assertEqual(self.raw("GET", "/oidc/login")[0], 404)
            self.assertEqual(self.raw("POST", "/v1/nodes/pause", {"node": "local"}, {"Origin": self.PUBLIC, "X-Requested-With": "dashboard"})[0], 401)
        finally:
            svc.OIDC = saved


sys.path.insert(0, HERE)
class LocalSignInHttp(unittest.TestCase):
    """The break-glass local sign-in (README "Break-glass local sign-in") end to end over HTTP, with NO OIDC provider configured: the form, the
    session cookie, the pause endpoint's acceptance with `by` local:<name>, and the origin rules (public_url or a listed direct address)."""
    PASSWORD = "correct horse battery"

    @classmethod
    def setUpClass(cls):
        import http.client
        import df_localauth
        import df_oidc
        cls.http_client, cls.df_localauth, cls.df_oidc = http.client, df_localauth, df_oidc
        cls.tmp = tempfile.mkdtemp()
        cls.old = (svc.HOME, dict(svc.CONFIG), svc.OIDC, svc.LOCAL)
        svc.HOME = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(svc.HOME, "runs"))
        with open(os.path.join(cls.tmp, "keys.json"), "w") as f:
            json.dump({"keys": []}, f)
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, keys=os.path.join(cls.tmp, "keys.json"), dispatch_hosts="local:2")
        cls.local = df_localauth.LocalAuth(os.path.join(cls.tmp, df_localauth.DB_NAME), True, log=lambda line: None)
        cls.secret = cls.local.add("alice", cls.PASSWORD)
        svc.LOCAL = cls.local
        svc.OIDC = df_oidc.Oidc()
        cls.server = svc.make_server()
        cls.port = cls.server.server_address[1]
        cls.origin = f"http://127.0.0.1:{cls.port}"  # stands in for the coordinator's direct https address (loopback http is the test exception)
        svc.OIDC = df_oidc.Oidc(local_admin=True, allowed_origins=[cls.origin])  # no issuer, no public_url
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        svc.HOME, config, svc.OIDC, svc.LOCAL = cls.old
        svc.CONFIG.clear()
        svc.CONFIG.update(config)
        shutil.rmtree(cls.tmp)

    def raw(self, method, path, body=None, headers=None, form=None):
        conn = self.http_client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = dict(headers or {})
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=hdrs)
        response = conn.getresponse()
        payload = response.read()
        conn.close()
        return response.status, response, payload

    def sign_in(self, origin=None, password=None, code=None):
        _, _, page = self.raw("GET", "/local/login")
        token = re.search(r'name="token" value="([^"]+)"', page.decode()).group(1)
        step = int(time.time() // 30)
        code = code or self.df_localauth.totp_code(self.secret, step)
        form = {"token": token, "username": "alice", "password": password or self.PASSWORD, "code": code}
        headers = {} if origin is False else {"Origin": origin or self.origin}
        return self.raw("POST", "/local/login", headers=headers, form=form)

    def test_1_with_no_oidc_the_page_offers_only_the_local_sign_in_and_no_buttons(self):
        status, _, payload = self.raw("GET", "/")
        page = payload.decode()
        self.assertEqual(status, 200)
        self.assertIn('href="/local/login">Sign in with a local account</a>', page)
        self.assertNotIn('data-node="local" data-role="coordinator"', page)
        self.assertNotIn('<a href="/oidc/login?return=/">Sign in</a>', page.split("function dfAuthBar")[0])
        self.assertEqual(self.raw("GET", "/oidc/login")[0], 404)
        self.assertEqual(self.raw("GET", "/local/login")[0], 200)

    def test_2_signing_in_shows_the_buttons_and_pausing_records_local_name(self):
        status, response, _ = self.sign_in()
        self.assertEqual(status, 200)
        cookie = response.getheader("Set-Cookie")
        for attribute in ("Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(attribute, cookie)
        headers = {"Cookie": cookie.split(";")[0], "Origin": self.origin, "X-Requested-With": "dashboard"}
        page = self.raw("GET", "/", headers=headers)[2].decode()
        self.assertIn('data-node="local" data-role="coordinator"', page)
        self.assertIn("Signed in as local:alice", page)
        status, _, payload = self.raw("POST", "/v1/nodes/pause", {"node": "local", "minutes": 5, "reason": "soak", "by": "spoofed"}, headers)
        self.assertEqual(status, 200, payload)
        self.assertEqual(svc.load_node_pauses()["local"]["by"], "local:alice")
        self.assertEqual(self.raw("DELETE", "/v1/nodes/pause?node=local", None, headers)[0], 200)
        self.assertEqual(self.raw("POST", "/v1/nodes/pause", {"node": "local", "minutes": 5}, dict(headers, Origin="https://evil.example"))[0], 403)
        self.assertEqual(self.raw("GET", "/v1/runs/" + "0" * 12, None, headers)[0], 401)  # the cookie opens nothing but the pause endpoints

    def test_3_a_wrong_password_or_origin_signs_nobody_in(self):
        self.assertEqual(self.sign_in(password="wrong password here")[0], 401)
        self.assertEqual(self.sign_in(origin="https://evil.example")[0], 403)
        self.assertEqual(self.sign_in(origin=False)[0], 403)
        self.assertEqual(svc.load_node_pauses(), {})

    def tearDown(self):
        try:
            os.unlink(svc._node_pause_file())
        except OSError:
            pass

    def test_4_with_the_feature_off_there_is_no_form_and_no_link(self):
        saved = (svc.OIDC, svc.LOCAL)
        svc.OIDC, svc.LOCAL = self.df_oidc.Oidc(), self.df_localauth.LocalAuth(self.local.db_path, False, log=lambda line: None)
        try:
            self.assertNotIn("/local/login", self.raw("GET", "/")[2].decode().split("function dfAuthBar")[0])
            self.assertEqual(self.raw("GET", "/local/login")[0], 404)
            self.assertEqual(self.raw("POST", "/local/login", headers={"Origin": self.origin}, form={"username": "alice"})[0], 404)
        finally:
            svc.OIDC, svc.LOCAL = saved


class FaviconHttp(unittest.TestCase):
    """The dashboard's optional icon (CONFIG.md "favicon"): nothing without the setting; with it a keyless GET /favicon.ico, the link in every page,
    and a refusal to start with an unusable file. The image bytes are generated here (this repository holds no image)."""
    PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")

    @classmethod
    def setUpClass(cls):
        import http.client
        import df_favicon
        cls.http_client, cls.df_favicon = http.client, df_favicon
        cls.tmp = tempfile.mkdtemp()
        cls.old = (svc.HOME, dict(svc.CONFIG), svc.OIDC, svc.LOCAL)
        svc.HOME = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(svc.HOME, "runs"))
        with open(os.path.join(svc.HOME, "keys.json"), "w") as f:
            json.dump({"keys": []}, f)
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, keys=os.path.join(svc.HOME, "keys.json"), dispatch_hosts="local:2")
        svc.OIDC = cls.df_oidc_off()
        svc.LOCAL = None
        cls.server = svc.make_server()
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @staticmethod
    def df_oidc_off():
        import df_oidc
        return df_oidc.Oidc()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.df_favicon.configure("")
        svc.HOME, config, svc.OIDC, svc.LOCAL = cls.old
        svc.CONFIG.clear()
        svc.CONFIG.update(config)
        shutil.rmtree(cls.tmp)

    def setUp(self):
        self.df_favicon.configure("")

    def icon(self, name="icon.png", data=None, mode=0o644):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(self.PNG if data is None else data)
        os.chmod(path, mode)
        return path

    def get(self, path, headers=None):
        conn = self.http_client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, response, body

    def test_the_default_is_no_icon(self):
        self.assertEqual(svc.DEFAULTS["favicon"], "")
        self.assertEqual(svc.CONFIG["favicon"], "")

    def test_unset_there_is_no_icon_route_and_no_link(self):
        status, _, body = self.get("/favicon.ico")
        self.assertEqual(status, self.get("/not-an-icon.ico")[0])  # what any unknown path answers
        self.assertEqual(body, self.get("/not-an-icon.ico")[2])
        page = self.get("/")[2].decode()
        self.assertNotIn('rel="icon"', page)
        self.assertNotIn("__FAVICON__", page)

    def test_set_the_icon_is_served_without_a_key_with_its_headers(self):
        self.df_favicon.configure(self.icon())
        status, response, body = self.get("/favicon.ico")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.PNG)
        self.assertEqual(response.getheader("Content-Type"), "image/png")
        self.assertEqual(response.getheader("Cache-Control"), "public, max-age=86400")
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")

    def test_the_content_type_follows_the_extension(self):
        for name, ctype in (("a.ico", "image/x-icon"), ("a.svg", "image/svg+xml"), ("a.jpg", "image/jpeg"), ("a.jpeg", "image/jpeg"), ("a.gif", "image/gif"), ("a.PNG", "image/png")):
            self.df_favicon.configure(self.icon(name, b"x"))
            self.assertEqual(self.get("/favicon.ico")[1].getheader("Content-Type"), ctype, name)

    def test_the_bytes_are_read_once_at_start_up(self):
        path = self.icon()
        self.df_favicon.configure(path)
        with open(path, "wb") as f:
            f.write(b"changed")
        self.assertEqual(self.get("/favicon.ico")[2], self.PNG)

    def test_the_link_is_in_the_dashboard_page(self):
        self.df_favicon.configure(self.icon())
        page = self.get("/")[2].decode()
        self.assertIn('<link rel="icon" href="/favicon.ico">', page.split("</head>")[0])

    def test_the_icon_does_not_open_any_other_route(self):
        self.df_favicon.configure(self.icon())
        for path in ("/v1/runs/" + "a" * 12, "/v1/results/" + "a" * 64, "/favicon.ico/x", "/favicon.icon", "/v1/favicon.ico"):
            self.assertEqual(self.get(path)[0], 401 if path.startswith("/v1/") else self.get("/not-a-route")[0], path)

    def test_a_bad_file_stops_the_service_at_start_up_naming_the_key(self):
        big = self.icon("big.png", b"x" * (1024 * 1024 + 1))
        cases = {"missing": os.path.join(self.tmp, "none.png"), "oversize": big, "world-writable": self.icon("w.png", mode=0o666),
                 "group-writable": self.icon("g.png", mode=0o664), "wrong extension": self.icon("i.bmp"), "a directory": self.tmp}
        for what, path in cases.items():
            svc.CONFIG["favicon"] = path
            try:
                with self.assertRaises(SystemExit, msg=what) as stop:
                    svc.load_favicon()
            finally:
                svc.CONFIG["favicon"] = ""
            self.assertIn("favicon", str(stop.exception), what)
            self.assertFalse(self.df_favicon.enabled(), what)

    def test_a_good_file_is_loaded_by_the_start_up_check(self):
        svc.CONFIG["favicon"] = self.icon()
        try:
            svc.load_favicon()
        finally:
            svc.CONFIG["favicon"] = ""
        self.assertEqual(self.get("/favicon.ico")[0], 200)

    def test_the_sign_in_pages_carry_the_link_only_when_an_icon_is_set(self):
        import df_localauth
        import df_oidc
        for build in (lambda: df_oidc._page(200, "Sign in", "<p>x</p>"), lambda: df_localauth._page(200, "<p>x</p>")):
            _, headers, page = build()
            self.assertNotIn(b'rel="icon"', page)
            self.assertNotIn("img-src", dict(headers).get("Content-Security-Policy", ""))
        self.df_favicon.configure(self.icon())
        for build in (lambda: df_oidc._page(200, "Sign in", "<p>x</p>"), lambda: df_localauth._page(200, "<p>x</p>")):
            _, headers, page = build()
            self.assertIn(b'<link rel="icon" href="/favicon.ico">', page.split(b"</head>")[0])
        self.assertIn("img-src 'self'", dict(df_localauth._page(200, "<p>x</p>")[1])["Content-Security-Policy"])

    def test_the_environment_override_sets_the_key(self):
        old = os.environ.get("DF_IOS_FAVICON")
        os.environ["DF_IOS_FAVICON"] = "/x/icon.png"
        try:
            self.assertEqual(svc.load_config()["favicon"], "/x/icon.png")
        finally:
            if old is None:
                os.environ.pop("DF_IOS_FAVICON")
            else:
                os.environ["DF_IOS_FAVICON"] = old




from test_df_oidc import OidcTests  # noqa: E402,F401  (df_oidc.py's tests run with this file too)
from test_df_localauth import CliTests, FormTests, NoOidcAndOriginTests, StoreTests, TotpTests  # noqa: E402,F401  (df_localauth.py's tests run with this file too)

if __name__ == "__main__":
    unittest.main()
