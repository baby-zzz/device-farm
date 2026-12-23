"""Tests of the Android pool service and its runner: python3 -m unittest discover -s tests"""
import base64
import hashlib
import importlib.util
import io
import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
# the services' own memory guards stay off in the tests: on a developer's Mac under pressure they would shut its pool down
os.environ["DF_MEM_GUARD"] = "0"
os.environ["DF_LOAD_GUARD"] = "0"  # the load of the Mac these tests run on decides nothing
import _paths  # noqa: E402,F401  (puts shared/ and android-pool/service/ on the path)
SERVICE, SHARED = _paths.SERVICE, _paths.SHARED


def _project_config():
    """The pool's code has generic defaults: these tests run it with the test project's values (fixtures/project.conf.json), and with the
    example plugin in fixtures/plugins/, which the service and the runner load from there (plugin_dir)."""
    with open(os.path.join(HERE, "fixtures", "project.conf.json"), encoding="utf-8") as f:
        data = json.load(f)
    data["plugin_dir"] = os.path.join(HERE, "fixtures", "plugins")
    path = os.path.join(tempfile.mkdtemp(prefix="df-ap-test-conf-"), "pool.conf")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return path


os.environ["DF_ANDROID_CONFIG"] = _project_config()


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SERVICE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ep = load("emulator_pool", "emulator_pool.py")
sys.modules["emulator_pool"] = ep
svc = load("svc", "android_pool_service.py")
import memory_guard as mg  # noqa: E402

KT_E2E = """package app.example.e2e

import org.junit.Test

abstract class BaseCase {
    @Test
    fun inheritedIsNotListed() {}
}

class JourneysE2eTest : BaseCase() {
    private class Helper {
        fun notATest() {}
    }

    @Test
    fun bugReportIsSent() {}

    @Test
    @SdkSuppress(minSdkVersion = 26)
    fun profileIsEditedAndSaved() {
    }

    fun helper() {}
}

private class NotPublic {
    @Test
    fun hidden() {}
}
"""
KT_STREAM = """package app.example.streaming

class PeerLoopbackTest {
    @Test fun cameraAndMonitorConnect() {}
}
"""


def sh(*args, cwd=None):
    # without git's GIT_* variables: run from a git hook, GIT_DIR / GIT_INDEX_FILE would point these throwaway repositories' commands
    # at the repository being committed to (git init made it bare, git add filled its index)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        write(os.path.join(self.tmp, "kotlin/app/example/e2e/JourneysE2eTest.kt"), KT_E2E)
        write(os.path.join(self.tmp, "kotlin/app/example/streaming/PeerLoopbackTest.kt"), KT_STREAM)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_top_level_concrete_classes_and_their_test_functions(self):
        found = ep.discover_tests(self.tmp)
        self.assertEqual(sorted(found), ["JourneysE2eTest", "PeerLoopbackTest"])
        self.assertEqual(found["JourneysE2eTest"], {"fqcn": "app.example.e2e.JourneysE2eTest", "tests": ["bugReportIsSent", "profileIsEditedAndSaved"]})
        self.assertEqual(found["PeerLoopbackTest"]["tests"], ["cameraAndMonitorConnect"])

    def test_a_simple_name_defined_twice_is_left_out(self):
        write(os.path.join(self.tmp, "kotlin/app/other/PeerLoopbackTest.kt"), KT_STREAM.replace("app.example.streaming", "app.other"))
        self.assertNotIn("PeerLoopbackTest", ep.discover_tests(self.tmp))

    @unittest.skipUnless(os.environ.get("DF_ANDROID_TEST_REAL_SUITE"), "set DF_ANDROID_TEST_REAL_SUITE to a real androidTest source directory (a project's own suite; its names are JourneysE2eTest)")
    def test_the_real_suite_is_found(self):
        found = ep.discover_tests(os.environ["DF_ANDROID_TEST_REAL_SUITE"])
        self.assertIn("JourneysE2eTest", found)
        self.assertNotIn("E2eTestCase", found)
        self.assertGreaterEqual(sum(len(v["tests"]) for v in found.values()), 10)


PASS = """INSTRUMENTATION_STATUS: class=app.X
INSTRUMENTATION_STATUS: current=1
INSTRUMENTATION_STATUS: test=testA
INSTRUMENTATION_STATUS_CODE: 1
INSTRUMENTATION_STATUS: class=app.X
INSTRUMENTATION_STATUS: current=1
INSTRUMENTATION_STATUS: test=testA
INSTRUMENTATION_STATUS_CODE: 0
INSTRUMENTATION_RESULT: stream=

Time: 3.2

OK (1 test)


INSTRUMENTATION_CODE: -1
"""
FAIL = """INSTRUMENTATION_STATUS: class=app.X
INSTRUMENTATION_STATUS: test=testA
INSTRUMENTATION_STATUS_CODE: 1
INSTRUMENTATION_STATUS: class=app.X
INSTRUMENTATION_STATUS: stack=java.lang.AssertionError: tab-monitor never appeared
\tat app.X.testA(X.kt:12)
\tat java.lang.reflect.Method.invoke(Native Method)

INSTRUMENTATION_STATUS: test=testA
INSTRUMENTATION_STATUS_CODE: -2
INSTRUMENTATION_RESULT: stream=
FAILURES!!!
INSTRUMENTATION_CODE: -1
"""
ASSUME = PASS.replace("INSTRUMENTATION_STATUS_CODE: 0", "INSTRUMENTATION_STATUS_CODE: -4")
CRASH = """INSTRUMENTATION_STATUS: class=app.X
INSTRUMENTATION_STATUS: test=testA
INSTRUMENTATION_STATUS_CODE: 1
INSTRUMENTATION_RESULT: shortMsg=Process crashed.
INSTRUMENTATION_CODE: 0
"""


class ParseInstrument(unittest.TestCase):
    def test_pass_fail_skip_and_crash(self):
        self.assertEqual(ep.instrument_outcome(PASS, "app.X", "testA"), ("passed", ""))
        status, detail = ep.instrument_outcome(FAIL, "app.X", "testA")
        self.assertEqual(status, "failed")
        self.assertIn("tab-monitor never appeared", detail)
        self.assertIn("X.kt:12", detail)
        self.assertEqual(ep.instrument_outcome(ASSUME, "app.X", "testA")[0], "skipped")
        status, detail = ep.instrument_outcome(CRASH, "app.X", "testA")
        self.assertEqual(status, "failed")
        self.assertIn("Process crashed", detail)
        self.assertEqual(ep.instrument_outcome("", "app.X", "testA")[0], "failed")

    def test_a_pass_followed_by_a_crash_of_the_process_is_a_failure(self):
        text = PASS.replace("INSTRUMENTATION_CODE: -1", "INSTRUMENTATION_RESULT: shortMsg=Process crashed.\nINSTRUMENTATION_CODE: 0")
        self.assertEqual(ep.instrument_outcome(text, "app.X", "testA")[0], "failed")

    def test_time_limit_follows_the_recorded_duration_within_bounds(self):
        self.assertEqual(ep.test_timeout(None), ep.CFG["min_timeout"])
        self.assertEqual(ep.test_timeout(100), 300)
        self.assertEqual(ep.test_timeout(10000), ep.CFG["max_timeout"])


class Junit(unittest.TestCase):
    def test_report_is_well_formed_and_counts(self):
        xml = ep.junit_xml("app.X", [{"test": "a", "status": "passed", "seconds": 1.5, "detail": "", "note": "attempt 1: failed <&>"},
                                     {"test": "b", "status": "failed", "seconds": 2, "detail": "boom <x>\nat y", "note": ""},
                                     {"test": "c", "status": "skipped", "seconds": 0, "detail": "", "note": ""}])
        root = ET.fromstring(xml)
        self.assertEqual((root.get("tests"), root.get("failures"), root.get("skipped")), ("3", "1", "1"))
        self.assertEqual(root.find("testcase[@name='b']/failure").get("message"), "boom <x>")
        self.assertIn("<&>", root.find("testcase[@name='a']/system-out").text)


class FakeSlot:
    def __init__(self, index, script=None, recover=None):
        self.index = index
        self.script = script or {}   # test -> list of statuses, consumed per call
        self.recoveries = list(recover or [])
        self.ran = []

    def run(self, test, timeout):
        self.ran.append(test)
        time.sleep(0.01)
        plan = self.script.get(test)
        status = plan.pop(0) if plan else "passed"
        return status, 1.0, f"{status} on {self.index}"

    def recover(self):
        ok = self.recoveries.pop(0) if self.recoveries else True
        return ok, "up" if ok else "still stuck"


def quiet(_):
    pass


class SchedulerTests(unittest.TestCase):
    def test_every_test_runs_once_longest_first(self):
        a, b = FakeSlot(0), FakeSlot(1)
        tests = [f"C/t{i}" for i in range(9)]
        final = ep.Scheduler([a, b], tests, {"C/t8": 500}, log=quiet).run()
        self.assertEqual(sorted(final), sorted(tests))
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual(sorted(a.ran + b.ran), sorted(tests))
        self.assertEqual((a.ran + b.ran)[0] if a.ran[0] == "C/t8" or b.ran[0] == "C/t8" else None, "C/t8")

    def test_a_failure_runs_again_and_a_later_pass_counts(self):
        slot = FakeSlot(0, {"C/flaky": ["failed", "passed"], "C/broken": ["failed", "failed"]})
        sched = ep.Scheduler([slot], ["C/flaky", "C/broken", "C/fine"], {}, attempts=2, log=quiet)
        final = sched.run()
        self.assertEqual(final["C/flaky"][0], "passed")
        self.assertEqual(final["C/broken"][0], "failed")
        self.assertEqual(slot.ran.count("C/broken"), 2)
        self.assertEqual([h[0] for h in sched.history["C/flaky"]], ["failed", "passed"])

    def test_a_stuck_emulator_is_taken_out_its_test_runs_elsewhere_and_it_comes_back(self):
        stuck = FakeSlot(0, {"C/t0": ["infra"]}, recover=[False, True])
        other = FakeSlot(1)
        lines = []
        sched = ep.Scheduler([stuck, other], [f"C/t{i}" for i in range(6)], {"C/t0": 100}, probe_every=0.01, log=lines.append)
        final = sched.run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()), final)
        self.assertEqual(sched.tries["C/t0"], 1)  # the infrastructure failure is not an attempt
        self.assertTrue(any("taken out" in ln for ln in lines))
        self.assertTrue(any("back in the pool" in ln for ln in lines))

    def test_when_every_emulator_is_down_the_rest_fails_as_not_run(self):
        slot = FakeSlot(0, {"C/t0": ["infra"]}, recover=[False] * 100)
        final = ep.Scheduler([slot], ["C/t0", "C/t1"], {"C/t0": 900}, probe_every=0.01, log=quiet).run()
        self.assertEqual({t: s for t, (s, _, _) in final.items()}, {"C/t0": "failed", "C/t1": "failed"})
        self.assertIn("no emulator", final["C/t1"][2])

    def test_a_test_that_keeps_breaking_emulators_fails(self):
        slot = FakeSlot(0, {"C/bad": ["infra"] * 5})
        final = ep.Scheduler([slot], ["C/bad", "C/ok"], {"C/bad": 9}, max_infra=3, probe_every=0.01, log=quiet).run()
        self.assertEqual(final["C/bad"][0], "failed")
        self.assertEqual(final["C/ok"][0], "passed")

    def test_emulators_that_become_ready_later_join_the_run(self):
        first, late = FakeSlot(0), FakeSlot(1)

        def producer(add):
            add(first)
            time.sleep(0.05)  # the second emulator is still booting: the first has started testing
            add(late)

        sched = ep.Scheduler([], [f"C/t{i}" for i in range(30)], {}, log=quiet)
        final = sched.run(producer)
        self.assertEqual(len(final), 30)
        self.assertTrue(first.ran and late.ran, (len(first.ran), len(late.ran)))
        self.assertGreater(len(first.ran), len(late.ran))

    def test_no_emulator_at_all_runs_nothing(self):
        sched = ep.Scheduler([], ["C/t0"], {}, log=quiet)
        final = sched.run(lambda add: None)
        self.assertEqual(final["C/t0"][0], "failed")
        self.assertEqual(sched.slots, [])

    def test_reports_mark_flaky_tests(self):
        tmp = tempfile.mkdtemp()
        try:
            final = {"C/a": ("passed", 2.0, ""), "C/b": ("failed", 3.0, "boom")}
            flaky = ep.write_reports(tmp, final, {"C": "app.C"}, {"C/a": [("failed", 1.0, "x", 0), ("passed", 2.0, "", 1)]})
            self.assertEqual(flaky, ["C/a"])
            with open(os.path.join(tmp, "summary.json")) as f:
                self.assertEqual(json.load(f)["C/a"], {"status": "passed", "seconds": 2.0, "flaky": True})
            self.assertTrue(os.path.exists(os.path.join(tmp, "junit", "TEST-app.C.xml")))
        finally:
            shutil.rmtree(tmp)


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
    lines = []
    guard = mg.MemoryGuard(size=size, source=fake, clock=fake.clock, log=lines.append, config=config)
    return guard, lines


def advance(guard, fake, seconds, step=5):
    """Samples every `step` s for `seconds`; returns the steps taken."""
    steps = []
    end = fake.now + seconds
    while fake.now < end:
        fake.now += step
        s = guard.sample()
        if s:
            steps.append((round(fake.now - 1000), s, guard.allowed()))
    return steps


class MemoryGuardTests(unittest.TestCase):
    def test_sustained_pressure_shrinks_one_at_a_time_after_each_cooldown_down_to_one(self):
        fake = FakePressure(level=2)
        guard, lines = make_guard(3, fake)
        steps = advance(guard, fake, 600)
        # the first elevated sample is at 5 s: a step 30 s later, the next one a cooldown (120 s) after it, then the floor of 1
        self.assertEqual([(t, s, a) for t, s, a in steps], [(35, "shrink", 2), (155, "shrink", 1)])
        self.assertEqual(guard.allowed(), 1)
        self.assertEqual(guard.withheld, 2)
        self.assertTrue(all("receive new tests" in ln for ln in lines))

    def test_never_below_one_even_under_critical_pressure_for_long(self):
        fake = FakePressure(level=4)
        guard, _ = make_guard(2, fake)
        advance(guard, fake, 3600)
        self.assertEqual((guard.allowed(), guard.withheld), (1, 1))
        self.assertEqual(guard.allowed(1), 1)

    def test_a_short_spike_changes_nothing(self):
        fake = FakePressure(level=2)
        guard, _ = make_guard(3, fake)
        advance(guard, fake, 25)
        fake.level = 1
        advance(guard, fake, 10)
        fake.level = 2
        self.assertEqual(advance(guard, fake, 25), [])  # the window starts again after a normal sample
        self.assertEqual(guard.allowed(), 3)

    def test_cooldown_between_steps(self):
        fake = FakePressure(level=2)
        guard, _ = make_guard(4, fake, cooldown=300)
        steps = advance(guard, fake, 400)
        self.assertEqual([t for t, _, _ in steps], [35, 335])

    def test_normal_pressure_grows_back_one_at_a_time_and_stops_at_the_configured_size(self):
        fake = FakePressure(level=2)
        guard, _ = make_guard(3, fake)
        advance(guard, fake, 600)
        self.assertEqual(guard.allowed(), 1)
        fake.level = 1
        start = round(fake.now - 1000)
        steps = advance(guard, fake, 3600)
        self.assertEqual([(t - start, s, a) for t, s, a in steps], [(605, "grow", 2), (1205, "grow", 3)])
        self.assertEqual((guard.allowed(), guard.withheld), (3, 0))  # the configured size, never above it
        self.assertEqual(guard.allowed(3), 3)

    def test_growing_needs_a_whole_normal_window_after_pressure(self):
        fake = FakePressure(level=2)
        guard, _ = make_guard(3, fake)
        advance(guard, fake, 40)
        fake.level = 1
        advance(guard, fake, 500)
        fake.level = 2
        advance(guard, fake, 10)
        fake.level = 1
        self.assertEqual(advance(guard, fake, 500), [])
        self.assertEqual(guard.allowed(), 2)

    def test_the_default_policy_acts_only_at_or_below_15_percent_free(self):
        saved = {k: os.environ.pop(k) for k in ("DF_MEM_GUARD_LEVEL", "DF_MEM_GUARD_MIN_FREE_PCT") if k in os.environ}
        try:
            defaults = mg.config_from_env()
        finally:
            os.environ.update(saved)
        self.assertEqual((defaults["level"], defaults["min_free_pct"]), (0, 15))
        fake = FakePressure(level=4, free=16)  # critical pressure but more than 15 % free: nothing is withheld
        guard, _ = make_guard(3, fake, level=defaults["level"], min_free_pct=defaults["min_free_pct"])
        advance(guard, fake, 600)
        self.assertEqual(guard.allowed(), 3)
        fake.free = 15
        advance(guard, fake, 40)
        self.assertEqual(guard.allowed(), 2)
        fake.free = None  # the free percentage unreadable: the level alone (off) is not a signal, nothing changes
        advance(guard, fake, 3600)
        self.assertEqual(guard.allowed(), 2)

    def test_the_free_percentage_counts_only_when_configured(self):
        fake = FakePressure(level=1, free=5)
        guard, _ = make_guard(3, fake)
        advance(guard, fake, 600)
        self.assertEqual(guard.allowed(), 3)
        guard.cfg["min_free_pct"] = 10
        advance(guard, fake, 40)
        self.assertEqual(guard.allowed(), 2)

    def test_an_unreadable_pressure_changes_nothing_and_off_withholds_nothing(self):
        fake = FakePressure(level=None, free=None)
        guard, _ = make_guard(3, fake)
        advance(guard, fake, 600)
        self.assertEqual(guard.allowed(), 3)
        fake.level = 2
        advance(guard, fake, 40)
        self.assertEqual(guard.allowed(), 2)
        guard.cfg["enabled"] = False
        guard.sample()
        self.assertEqual(guard.allowed(), 3)

    def test_the_state_file_and_a_stale_or_missing_one(self):
        tmp = tempfile.mkdtemp()
        try:
            fake = FakePressure(level=2)
            guard, _ = make_guard(3, fake)
            advance(guard, fake, 40)
            path = os.path.join(tmp, "memory-guard.json")
            data = guard.write(path)
            self.assertEqual((data["withheld"], data["allowed"], data["pressure"], data["size"]), (1, 2, "warn", 3))
            self.assertEqual(mg.allowed_from_file(path, 3), 2)
            self.assertEqual(mg.allowed_from_file(path, 1), 1)
            self.assertEqual(mg.allowed_from_file(os.path.join(tmp, "missing.json"), 3), 3)
            data["updated"] -= 3600
            with open(path, "w") as f:
                json.dump(data, f)
            self.assertEqual(mg.allowed_from_file(path, 3), 3)  # the service is not running: nothing is withheld
        finally:
            shutil.rmtree(tmp)

    def test_the_kernel_signal_is_readable(self):
        level, free = mg.read_pressure()
        if sys.platform == "darwin":
            self.assertIn(level, (1, 2, 4))
            self.assertTrue(0 <= free <= 100)

    @unittest.skipUnless(os.path.isfile(os.path.join(os.path.dirname(HERE), "ios-pool", "service", "memory_guard.py")) or os.environ.get("DF_ANDROID_TEST_OTHER_MEMORY_GUARD"),
                         "the iOS pool's copy is not in this checkout (set DF_ANDROID_TEST_OTHER_MEMORY_GUARD to compare one)")
    def test_both_services_ship_the_same_module(self):
        other = os.environ.get("DF_ANDROID_TEST_OTHER_MEMORY_GUARD") or os.path.join(os.path.dirname(HERE), "ios-pool", "service", "memory_guard.py")
        with open(os.path.join(SHARED, "memory_guard.py"), "rb") as a, open(other, "rb") as b:
            self.assertEqual(a.read(), b.read(), "shared/memory_guard.py and the other pool's copy must be equal")


class Gate:
    """The memory guard as the Scheduler sees it: a value the test changes, and how often it was asked."""

    def __init__(self, allowed):
        self.allowed, self.calls = allowed, 0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            self.calls += 1
            return self.allowed


class ParkingSlot(FakeSlot):
    def __init__(self, index, seconds=0.01, **kw):
        super().__init__(index, **kw)
        self.seconds, self.parks, self.wakes, self.running = seconds, 0, 0, None
        self.interrupted = False

    def run(self, test, timeout):
        self.running = test
        time.sleep(self.seconds)
        self.running = None
        self.ran.append(test)
        return "passed", self.seconds, ""

    def park(self):
        if self.running:
            self.interrupted = True
        self.parks += 1

    def recover(self):
        self.wakes += 1
        return True, "up"


class SchedulerMemoryGuardTests(unittest.TestCase):
    def test_the_guard_is_asked_before_each_test(self):
        a, b = FakeSlot(0), FakeSlot(1)
        gate = Gate(None)
        tests = [f"C/t{i}" for i in range(12)]
        final = ep.Scheduler([a, b], tests, {}, log=quiet, gate=gate).run()
        self.assertEqual(len(final), 12)
        self.assertGreaterEqual(gate.calls, 12)

    def test_floor_of_one_emulator_receives_every_test(self):
        slots = [FakeSlot(i) for i in range(3)]
        lines = []
        final = ep.Scheduler(slots, [f"C/t{i}" for i in range(9)], {}, log=lines.append, gate=Gate(0), gate_every=0.01).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual((len(slots[0].ran), slots[1].ran, slots[2].ran), (9, [], []))
        self.assertTrue(any("pool 3: memory pressure: gets no new tests" in ln for ln in lines))

    def test_the_first_emulator_that_is_up_is_the_one_kept(self):
        down = FakeSlot(0, {"C/t0": ["infra"]}, recover=[False] * 1000)
        up = FakeSlot(1)
        sched = ep.Scheduler([down, up], [f"C/t{i}" for i in range(5)], {"C/t0": 100}, log=quiet, probe_every=0.01, gate=Gate(1), gate_every=0.01)
        final = sched.run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()), final)
        self.assertEqual(len(up.ran), 5)

    def test_a_busy_emulator_finishes_its_test_and_then_gets_no_more(self):
        a, b = ParkingSlot(0, seconds=0.02), ParkingSlot(1, seconds=0.3)
        gate = Gate(2)
        sched = ep.Scheduler([a, b], [f"C/t{i}" for i in range(20)], {}, log=quiet, gate=gate, gate_every=0.01, park_after=0.05)

        def squeeze():
            while b.running is None:
                time.sleep(0.001)
            gate.allowed = 1  # pressure while b runs a test
        threading.Thread(target=squeeze, daemon=True).start()
        final = sched.run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()), final)
        self.assertEqual(len(b.ran), 1)        # its running test finished and counted
        self.assertFalse(b.interrupted)         # it was never shut down while it ran a test
        self.assertEqual(b.parks, 1)            # held back long enough while idle: shut down
        self.assertEqual(len(a.ran), 19)

    def test_back_in_rotation_when_the_pressure_is_gone(self):
        a, b = ParkingSlot(0, seconds=0.02), ParkingSlot(1, seconds=0.02)
        gate = Gate(1)
        lines = []
        sched = ep.Scheduler([a, b], [f"C/t{i}" for i in range(40)], {}, log=lines.append, gate=gate, gate_every=0.01, park_after=0.0)

        def relax():
            while len(a.ran) < 10:
                time.sleep(0.001)
            gate.allowed = 2
        threading.Thread(target=relax, daemon=True).start()
        final = sched.run()
        self.assertEqual(len(final), 40)
        self.assertTrue(b.ran, "the held-back emulator got tests again")
        self.assertEqual((b.parks, b.wakes), (1, 1))  # parked while held back, readied before its first test
        self.assertTrue(any("pool 2: memory pressure lower: receives tests again" in ln for ln in lines))

    def test_a_run_boots_only_the_allowed_emulators_and_parks_the_rest(self):
        tmp = tempfile.mkdtemp()
        old = dict(ep.CFG)
        try:
            path = os.path.join(tmp, "memory-guard.json")
            with open(path, "w") as f:
                json.dump({"withheld": 2, "updated": time.time()}, f)
            ep.CFG["guard_file"] = path
            self.assertEqual(ep.guard_gate(3)(), 1)
            slot = ep.parked_slot(2, ["a.apk", "t.apk"], tmp, {"C": "app.C"})
            self.assertEqual((slot.parked, slot.apks, slot.index), (True, ["a.apk", "t.apk"], 2))
            ep.CFG["guard_file"] = os.path.join(tmp, "none.json")
            self.assertEqual(ep.guard_gate(3)(), 3)
        finally:
            ep.CFG.clear()
            ep.CFG.update(old)
            shutil.rmtree(tmp)


class FakeCpu:
    """A CPU at `pct` %: `source` reads its ticks since boot (100 per second), wrapping like macOS's 32-bit counters."""

    def __init__(self, pct=10, start=0):
        self.pct, self.now, self.busy, self.total = pct, 1000.0, start, start
        self.release = False  # whether a release step runs on the host
        self.swap_mb_s, self.swap_bytes = 0, 0  # read back from swap; None: unreadable

    def __call__(self):
        return None if self.pct is None else (int(self.busy) % 2 ** 32, int(self.total) % 2 ** 32)

    def run(self, guard, seconds, step=5):
        steps = []
        for _ in range(int(seconds / step)):
            self.now += step
            self.total += 100 * step
            self.busy += (self.pct or 0) * step
            self.swap_bytes += (self.swap_mb_s or 0) * 1e6 * step
            s = guard.sample()
            if s:
                steps.append(s)
        return steps


def load_guard(cpu, **cfg):
    config = {"enabled": True, "enter_pct": 90, "window": 300, "resume_pct": 50, "resume_window": 60, "max_wait": 600,
              "swap_enter": 32, "swap_window": 120, "swap_resume": 8}
    return mg.LoadGuard(source=cpu, clock=lambda: cpu.now, log=quiet, config=dict(config, **cfg), release=lambda users: cpu.release,
                        swap=lambda: None if cpu.swap_mb_s is None else cpu.swap_bytes)


class LoadGuardTests(unittest.TestCase):
    def test_five_busy_minutes_start_the_cooldown_and_a_minute_below_half_ends_it(self):
        cpu = FakeCpu(99)
        guard = load_guard(cpu)
        self.assertEqual(cpu.run(guard, 290), [])
        self.assertEqual(cpu.run(guard, 20), ["cooldown"])
        cpu.pct = 60  # lower, but not below 50 %: still draining
        self.assertEqual(cpu.run(guard, 600), [])
        self.assertTrue(guard.snapshot()["cooling"])
        cpu.pct = 20
        self.assertEqual(cpu.run(guard, 60), ["resume"])
        self.assertFalse(guard.snapshot()["cooling"])
        self.assertEqual(cpu.run(guard, 600), [])  # the busy minutes before it do not start another

    def test_a_short_peak_and_a_busy_host_below_the_limit_change_nothing(self):
        cpu = FakeCpu(100)
        guard = load_guard(cpu)
        steps = cpu.run(guard, 200)
        cpu.pct = 40
        steps += cpu.run(guard, 300)
        cpu.pct = 85
        self.assertEqual(steps + cpu.run(guard, 1800), [])

    def test_the_counters_may_wrap(self):
        cpu = FakeCpu(20, start=2 ** 32 - 5000)
        guard = load_guard(cpu)
        self.assertEqual(cpu.run(guard, 900), [])
        self.assertEqual(guard.snapshot()["cpu_pct"], 20)

    def test_an_unreadable_cpu_or_a_disabled_guard_holds_nothing(self):
        cpu = FakeCpu(99)
        guard = load_guard(cpu)
        cpu.run(guard, 400)
        cpu.pct = None
        cpu.run(guard, 5)
        self.assertFalse(guard.snapshot()["cooling"])
        off = load_guard(FakeCpu(99), enabled=False)
        self.assertEqual(off.source.run(off, 900), [])

    def test_a_mac_that_reads_back_from_swap_cools_down_with_an_idle_cpu(self):
        cpu = FakeCpu(50)
        guard = load_guard(cpu)
        cpu.swap_mb_s = 20  # it uses its swap, below the limit
        self.assertEqual(cpu.run(guard, 1800), [])
        cpu.swap_mb_s = 800
        self.assertEqual(cpu.run(guard, 10), [])  # a burst: 8 GB for a big app coming back
        cpu.swap_mb_s = 0
        self.assertEqual(cpu.run(guard, 300), [])
        cpu.swap_mb_s = 200
        self.assertEqual(cpu.run(guard, 110), [])
        self.assertEqual(cpu.run(guard, 30), ["cooldown"])
        snap = guard.snapshot()
        self.assertTrue(snap["cooling"] and snap["swapping"] and snap["since"])
        self.assertIn("200 MB/s read back from swap", mg.load_text({"load": snap}))
        cpu.swap_mb_s = 15  # lower, but still swapping
        self.assertEqual(cpu.run(guard, 600), [])
        cpu.swap_mb_s = 1  # the CPU at 50 % does not hold it: it was not the reason
        self.assertEqual(cpu.run(guard, 65), ["resume"])
        self.assertFalse(guard.snapshot()["cooling"])
        self.assertEqual(cpu.run(guard, 600), [])

    def test_cpu_and_swap_together_are_one_cooldown(self):
        cpu = FakeCpu(99)
        guard = load_guard(cpu)
        cpu.swap_mb_s = 200
        self.assertEqual(cpu.run(guard, 600), ["cooldown"])
        cpu.pct = 10
        self.assertEqual(cpu.run(guard, 300), [])  # the swap still holds it
        cpu.swap_mb_s = 0
        self.assertEqual(cpu.run(guard, 65), ["resume"])

    def test_an_unreadable_or_disabled_swap_signal_holds_nothing(self):
        cpu = FakeCpu(10)
        guard = load_guard(cpu)
        cpu.swap_mb_s = 200
        self.assertEqual(cpu.run(guard, 200), ["cooldown"])
        cpu.swap_mb_s = None
        self.assertEqual(cpu.run(guard, 5), ["resume"])
        for cfg in ({"swap_enter": 0}, {"enabled": False}):
            cpu = FakeCpu(10)
            cpu.swap_mb_s = 200
            self.assertEqual(cpu.run(load_guard(cpu, **cfg), 600), [])

    def test_a_swapping_host_is_chosen_after_a_busy_one(self):
        self.assertEqual(mg.least_loaded({"a": {"cpu_pct": 50, "swapping": True}, "b": {"cpu_pct": 95}}), "b")
        self.assertEqual(mg.least_loaded({"a": {"cpu_pct": 50, "swapping": True}, "b": {"cpu_pct": 20, "release": True}}), "a")

    @unittest.skipUnless(sys.platform == "darwin", "macOS's counter")
    def test_the_swap_counter_is_vm_stats(self):
        def vm_stat():
            out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=20).stdout
            return int(out.split("Swapins:")[1].split(".")[0]) * os.sysconf("SC_PAGE_SIZE")
        low = vm_stat()
        read = mg.read_swap_ins()
        # The kernel adds up per-CPU counters without a lock, so two reads can differ by a little while the host swaps hard
        # (seen: 1.3 MB lower on a host with 29 GB of swap in use). The tolerance is far below what a wrong counter would give.
        slack = 16 * 1024 * 1024
        self.assertLessEqual(low - slack, read)
        self.assertLessEqual(read, vm_stat() + slack)

    def test_a_release_holds_the_host_at_once_and_until_two_minutes_after_its_last_step(self):
        cpu = FakeCpu(10)
        guard = load_guard(cpu, release_hold=120)
        cpu.run(guard, 60)
        self.assertFalse(guard.snapshot()["cooling"])
        cpu.release = True
        cpu.run(guard, 5)
        snap = guard.snapshot()
        self.assertTrue(snap["cooling"] and snap["release"] and snap["since"])
        self.assertIn("a release runs here, CPU 10 %", mg.load_text({"load": snap}))
        cpu.release = False
        cpu.run(guard, 100)  # between two stages
        self.assertTrue(guard.snapshot()["cooling"])
        cpu.release = True
        cpu.run(guard, 5)
        cpu.release = False
        cpu.run(guard, 100)
        self.assertTrue(guard.snapshot()["cooling"])
        cpu.run(guard, 30)
        self.assertFalse(guard.snapshot()["cooling"] or guard.snapshot()["release"])
        cpu.release = True
        guard.cfg["enabled"] = False
        cpu.run(guard, 5)
        self.assertFalse(guard.snapshot()["cooling"])

    def test_the_host_with_a_release_is_the_last_choice(self):
        self.assertEqual(mg.least_loaded({"a": {"cpu_pct": 20, "release": True}, "b": {"cpu_pct": 99}}), "b")

    def test_a_release_step_is_seen_in_the_process_list_of_its_account(self):
        me = pwd.getpwuid(os.getuid()).pw_name
        self.assertFalse(mg.release_step_runs(""))
        self.assertFalse(mg.release_step_runs("no-such-account-here"))
        step = subprocess.Popen([sys.executable, "-c", "import time; print(flush=True); time.sleep(60)", "/w/job@tmp/durable-1a2b/script.sh"], stdout=subprocess.PIPE)
        try:
            step.stdout.readline()
            self.assertTrue(mg.release_step_runs(f"no-such-account-here, {me}"))
        finally:
            step.kill()
            step.wait()
            step.stdout.close()

    def test_this_hosts_cpu_can_be_read(self):
        busy, total = mg.read_cpu_ticks()
        self.assertTrue(0 <= busy and 0 < total)

    def test_the_state_file_carries_it_and_an_old_state_says_nothing(self):
        tmp = tempfile.mkdtemp()
        try:
            cpu = FakeCpu(99)
            guard = mg.MemoryGuard(size=3, source=lambda: (1, 80), log=quiet, load=load_guard(cpu))
            cpu.run(guard.load, 400)
            path = os.path.join(tmp, "g.json")
            guard.write(path)
            state = mg.read_state(path)
            self.assertEqual(mg.load_cooldown(state)["cpu_pct"], 99)
            self.assertIn("CPU 99 %", mg.load_text(state))
            self.assertEqual(state["allowed"], 3)  # the memory guard's own decision is untouched
            for old in (None, {}, {"withheld": 1}, {"load": None}, {"load": {"cooling": False}}):
                self.assertIsNone(mg.load_cooldown(old))
        finally:
            shutil.rmtree(tmp)


class SchedulerLoadCooldownTests(unittest.TestCase):
    HOT = {"cooling": True, "cpu_pct": 97, "load1": 500.0, "cores": 14, "resume_pct": 50}

    def slots(self):
        local, remote = [FakeSlot(0), FakeSlot(1)], [FakeSlot(0), FakeSlot(1)]
        for s in remote:
            s.host, s.name = "w1", f"w1 pool {s.index + 1}"
        return local, remote

    def test_an_overloaded_host_gets_nothing_and_the_others_run_everything(self):
        local, remote = self.slots()
        local[1].device = True  # a phone on it: driven by the overloaded host, held back too
        lines = []
        final = ep.Scheduler(local + remote, [f"C/t{i}" for i in range(12)], {}, log=lines.append, cool_every=0.01,
                             load_of=lambda host: None if host else self.HOT).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual((local[0].ran, local[1].ran), ([], []))
        self.assertEqual(len([ln for ln in lines if "overloaded" in ln]), 1)  # once per host

    def test_it_finishes_what_it_runs_and_is_back_after_the_cooldown_without_being_shut_down(self):
        a, b = ParkingSlot(0, seconds=0.02), ParkingSlot(0, seconds=0.1)
        b.host, b.name = "w1", "w1 pool 1"
        hot = {"w1": None}
        lines = []
        sched = ep.Scheduler([a, b], [f"C/t{i}" for i in range(60)], {}, log=lines.append, cool_every=0.01, park_after=0.0, load_of=lambda host: hot.get(host))

        def heat():
            while b.running is None:
                time.sleep(0.001)
            hot["w1"] = self.HOT
            n = len(a.ran)
            while len(a.ran) < n + 15:
                time.sleep(0.001)
            self.during = len(b.ran)
            hot["w1"] = None
        threading.Thread(target=heat, daemon=True).start()
        final = sched.run()
        self.assertEqual(len(final), 60)
        self.assertEqual(self.during, 1)      # only the test it was running
        self.assertGreater(len(b.ran), 1)     # back in rotation
        self.assertEqual((b.parks, b.interrupted), (0, False))
        self.assertTrue(any("load cooldown over" in ln for ln in lines))

    def test_when_every_host_stays_overloaded_the_least_loaded_one_ends_the_run(self):
        local, remote = self.slots()
        lines = []
        t0 = time.time()
        final = ep.Scheduler(local + remote, [f"C/t{i}" for i in range(6)], {}, log=lines.append, cool_every=0.01, load_max_wait=0.3,
                             load_of=lambda host: dict(self.HOT, cpu_pct=80) if host else self.HOT).run()
        self.assertGreaterEqual(time.time() - t0, 0.25)
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual((local[0].ran, local[1].ran), ([], []))
        self.assertTrue(any("w1, the least loaded, takes tests" in ln for ln in lines))

    def test_an_unreadable_load_holds_nothing_back(self):
        def broken(host):
            raise OSError("no state")
        slot = FakeSlot(0)
        self.assertEqual(len(ep.Scheduler([slot], ["C/a", "C/b"], {}, log=quiet, load_of=broken).run()), 2)

    def test_a_workers_answers_carry_its_load(self):
        class Client:
            def call(self, method, path, *a, **k):
                return 200, {"status": "running", "allowed": 2, "load": SchedulerLoadCooldownTests.HOT}
        w = pw.Worker("w1", "https://w1", Client(), log=quiet)
        w.run_id = "abc"
        self.assertIsNone(w.load())
        w.poll()
        self.assertEqual(w.load()["cpu_pct"], 97)
        w.client.call = lambda *a, **k: (200, {"status": "running", "allowed": 2})  # an older worker
        w.poll()
        self.assertIsNone(w.load())


class LoadCooldownService(unittest.TestCase):
    def setUp(self):
        self.tmp, self.old_guard, self.old_run_dir = tempfile.mkdtemp(), svc.GUARD, svc.run_dir
        self.cpu = FakeCpu(99)
        svc.GUARD = mg.MemoryGuard(size=3, source=lambda: (1, 80), log=quiet, load=load_guard(self.cpu))
        svc.run_dir = lambda run_id: self.tmp

    def tearDown(self):
        svc.GUARD, svc.run_dir = self.old_guard, self.old_run_dir
        shutil.rmtree(self.tmp)

    def test_a_run_waits_for_the_cooldown_and_can_be_cancelled_meanwhile(self):
        self.assertTrue(svc.wait_for_load("r1", tick=0.01))  # not overloaded: at once, nothing logged
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "log")))
        self.cpu.run(svc.GUARD.load, 400)
        done = []
        t = threading.Thread(target=lambda: done.append(svc.wait_for_load("r1", tick=0.01)))
        t.start()
        time.sleep(0.1)
        self.assertEqual(done, [])
        self.cpu.pct = 10
        self.cpu.run(svc.GUARD.load, 100)
        t.join(5)
        self.assertEqual(done, [True])
        with open(os.path.join(self.tmp, "log")) as f:
            self.assertIn("is overloaded (CPU", f.read())
        self.cpu.pct = 99
        self.cpu.run(svc.GUARD.load, 400)
        svc._state["cancelled"].add("r2")
        self.assertFalse(svc.wait_for_load("r2", tick=0.01))
        svc.GUARD.load.cfg["max_wait"] = 0.05
        self.assertTrue(svc.wait_for_load("r1", tick=0.01))  # overloaded for too long: it starts anyway

    def test_the_dashboard_shows_the_load_and_the_cooldown(self):
        self.cpu.run(svc.GUARD.load, 400)
        state = svc.build_ui_state()
        node = state["nodes"][0]
        self.assertEqual((node["phase"], node["allowed"], state["pool"]["total_allowed"]), ("COOLDOWN", 0, 0))
        page = svc.render_ui_html(dict(state, auth={}))
        self.assertIn("COOLDOWN (load)</span>", page)
        self.assertIn("CPU 99 %", page)
        rows = svc.cooldown_phones([{"allowed": 1, "note": "80 %"}], svc.GUARD.snapshot(), [])
        self.assertEqual((rows[0]["allowed"], rows[0]["note"]), (0, "80 %; its host is overloaded"))


class ServiceMemoryGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.calls = os.path.join(self.tmp, "calls")
        runner = os.path.join(self.tmp, "runner.py")
        write(runner, f"import sys\nopen({self.calls!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n")
        self.old = dict(svc.CONFIG)
        svc.CONFIG["runner"] = [sys.executable, runner]
        self.old_state = dict(svc._state)

    def tearDown(self):
        svc.CONFIG.clear()
        svc.CONFIG.update(self.old)
        svc._state.clear()
        svc._state.update(self.old_state)
        shutil.rmtree(self.tmp)

    def retire_calls(self):
        try:
            with open(self.calls) as f:
                return f.read().split("\n")[:-1]
        except OSError:
            return []

    def test_withheld_emulators_are_shut_down_only_between_runs_and_once_per_decision(self):
        fake = FakePressure(level=2)
        guard, _ = make_guard(3, fake)
        svc.memory_sample(guard, None)
        self.assertEqual(self.retire_calls(), [])  # nothing withheld
        advance(guard, fake, 40)
        svc._state["run"] = "abc123abc123"  # a run goes: its emulators are the runner's
        svc.memory_sample(guard, "shrink")
        self.assertEqual(self.retire_calls(), [])
        svc._state["run"] = None
        svc.memory_sample(guard, None)
        svc.memory_sample(guard, None)
        self.assertEqual(self.retire_calls(), ["retire 2"])
        advance(guard, fake, 200)
        svc.memory_sample(guard, "shrink")
        self.assertEqual(self.retire_calls(), ["retire 2", "retire 1"])

    def test_health_reports_the_guard(self):
        fake = FakePressure(level=2)
        guard, _ = make_guard(3, fake)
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
        self.assertEqual(sent["payload"]["pool"]["allowed"], 2)
        self.assertEqual((sent["payload"]["memory"]["pressure"], sent["payload"]["memory"]["withheld"]), ("warn", 1))


FAKE_GRADLEW = r"""#!/bin/bash
# the unit build of emulator_pool.gradle_unit: DF_ANDROID_TEST_FAKE_UNIT=pass|fail|compile|infra
junit() { mkdir -p "$1/build/test-results/testDebugUnitTest"; cat > "$1/build/test-results/testDebugUnitTest/TEST-$2.xml"; }
case $DF_ANDROID_TEST_FAKE_UNIT in
  pass|fail)
    junit app com.example.AppTest <<<'<testsuite><testcase classname="com.example.AppTest" name="works"/></testsuite>'
    if [ "$DF_ANDROID_TEST_FAKE_UNIT" = fail ]; then
      junit feature/auth com.example.AuthTest <<<'<testsuite><testcase classname="com.example.AuthTest" name="signsIn"><failure message="no"/></testcase></testsuite>'
      exit 1
    fi
    junit feature/auth com.example.AuthTest <<<'<testsuite><testcase classname="com.example.AuthTest" name="signsIn"/></testsuite>'
    mkdir -p app/build/reports/kover && echo '<report/>' > app/build/reports/kover/reportDebug.xml ;;
  compile) echo "e: file:///x/AuthTest.kt:3:1 Unresolved reference 'nope'."; exit 1 ;;
  *) echo "Gradle build daemon disappeared unexpectedly"; exit 1 ;;
esac
"""


class UnitBuild(unittest.TestCase):
    """emulator_pool.gradle_unit: the unit tests' Gradle build in the pool, its verdict and its reports."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.android = os.path.join(self.tmp, "work", "android")
        write(os.path.join(self.android, "gradlew"), FAKE_GRADLEW)
        os.chmod(os.path.join(self.android, "gradlew"), 0o755)
        # an earlier run's results in the reused checkout: never reported as this run's
        write(os.path.join(self.android, "feature/old/build/test-results/testDebugUnitTest/TEST-Old.xml"), "<testsuite/>")
        self.results = os.path.join(self.tmp, "results")
        os.makedirs(self.results)

    def tearDown(self):
        os.environ.pop("DF_ANDROID_TEST_FAKE_UNIT", None)
        shutil.rmtree(self.tmp)

    def unit(self, mode):
        os.environ["DF_ANDROID_TEST_FAKE_UNIT"] = mode
        return ep.gradle_unit(os.path.join(self.tmp, "work"), self.results)

    def test_a_pass_brings_its_junit_and_kover_back_under_their_android_paths(self):
        status, _, _ = self.unit("pass")
        self.assertEqual(status, "passed")
        unit = os.path.join(self.results, "unit")
        self.assertTrue(os.path.isfile(os.path.join(unit, "app/build/test-results/testDebugUnitTest/TEST-com.example.AppTest.xml")))
        self.assertTrue(os.path.isfile(os.path.join(unit, "feature/auth/build/test-results/testDebugUnitTest/TEST-com.example.AuthTest.xml")))
        self.assertTrue(os.path.isfile(os.path.join(unit, "app/build/reports/kover/reportDebug.xml")))
        self.assertFalse(os.path.exists(os.path.join(unit, "feature/old")))
        self.assertTrue(os.path.isfile(os.path.join(self.results, "unit-gradle.log")))

    def test_a_failed_test_and_a_compile_error_are_verdicts(self):
        status, _, detail = self.unit("fail")
        self.assertEqual(status, "failed")
        self.assertIn("AuthTest.signsIn", detail)
        status, _, detail = self.unit("compile")
        self.assertEqual(status, "failed")
        self.assertIn("did not compile", detail)

    def test_a_gradle_failure_without_a_failed_test_is_no_verdict(self):
        self.assertEqual(self.unit("infra")[0], "infra")
        os.environ["DF_ANDROID_TEST_FAKE_UNIT"] = "infra"
        self.assertEqual(ep.run_unit_only(type("A", (), {"work": os.path.join(self.tmp, "work"), "results": self.results})()), 2)

    def test_the_unit_tests_alone_report_one_item_and_no_junit_of_their_own(self):
        os.environ["DF_ANDROID_TEST_FAKE_UNIT"] = "pass"
        self.assertEqual(ep.run_unit_only(type("A", (), {"work": os.path.join(self.tmp, "work"), "results": self.results})()), 0)
        with open(os.path.join(self.results, "summary.json")) as f:
            self.assertEqual(json.load(f)["AndroidUnitTests/all"]["status"], "passed")
        self.assertEqual(os.listdir(os.path.join(self.results, "junit")), [])


class StopLeavesNothingBehind(unittest.TestCase):
    """A run that ends, times out or is stopped leaves no process of its group running (a child that ignores SIGTERM included)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = (svc.HOME, svc.STOP_GRACE, svc.CONFIG.get("timeout"))
        svc.HOME, svc.STOP_GRACE = self.tmp, 1
        os.makedirs(svc.run_dir("r1"))
        self.pidfile = os.path.join(self.tmp, "child")
        self.straggler = f'bash -c \'trap "" TERM; echo $$ > {self.pidfile}; sleep 60\' &'

    def tearDown(self):
        svc.HOME, svc.STOP_GRACE, svc.CONFIG["timeout"] = self.old
        svc._state.update(run=None, proc=None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def child_gone(self):
        for _ in range(50):
            if os.path.exists(self.pidfile) and open(self.pidfile).read().strip():
                break
            time.sleep(0.1)
        child = int(open(self.pidfile).read())
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.1)
        os.kill(child, signal.SIGKILL)
        return False

    def test_a_straggler_of_a_finished_run_is_killed(self):
        svc.CONFIG["timeout"] = 30
        self.assertEqual(svc.run_process("r1", ["bash", "-c", self.straggler + " sleep 0.5; exit 3"], self.tmp, dict(os.environ)), 3)
        self.assertTrue(self.child_gone(), "the straggler outlived its run")

    def test_a_straggler_of_a_timed_out_run_is_killed(self):
        svc.CONFIG["timeout"] = 1
        started = time.time()
        self.assertEqual(svc.run_process("r1", ["bash", "-c", self.straggler + " wait"], self.tmp, dict(os.environ)), 75)
        self.assertLess(time.time() - started, 15)
        self.assertTrue(self.child_gone(), "the straggler outlived its run")

    def test_shutdown_kills_a_child_that_outlives_its_leader(self):
        proc = subprocess.Popen(["bash", "-c", self.straggler + " wait"], start_new_session=True)
        svc._state.update(run="r1", proc=proc)
        time.sleep(0.5)
        self.assertEqual(svc.stop_for_shutdown(grace=1), "r1")
        self.assertIsNotNone(proc.wait(timeout=5))
        self.assertTrue(self.child_gone(), "the child outlived the stop")


class Keys(unittest.TestCase):
    def test_only_a_matching_hash_authenticates(self):
        keys = [{"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"secret").hexdigest()}]
        self.assertEqual(svc.authenticate("Bearer secret", keys)["id"], "ci")
        self.assertIsNone(svc.authenticate("Bearer other", keys))
        self.assertIsNone(svc.authenticate("secret", keys))
        self.assertIsNone(svc.authenticate(None, keys))


TESTS = {"JourneysE2eTest": ["bugReportIsSent", "profileIsEditedAndSaved"], "PeerLoopbackTest": ["cameraAndMonitorConnect"]}


class Validation(unittest.TestCase):
    def test_names_must_be_tests_of_the_commit(self):
        ok = svc.validate_request({"commit": "a" * 40, "classes": ["JourneysE2eTest"], "skip": ["JourneysE2eTest/bugReportIsSent"]}, TESTS)
        self.assertEqual(ok["classes"], ["JourneysE2eTest"])
        for body, error in (({"commit": "A" * 40}, "invalid-commit"), ({"commit": "a" * 39}, "invalid-commit"),
                            ({"commit": "a" * 40, "classes": ["Nope"]}, "unknown-test"),
                            ({"commit": "a" * 40, "skip": ["JourneysE2eTest/nope"]}, "unknown-test"),
                            ({"commit": "a" * 40, "classes": ["JourneysE2eTest/bugReportIsSent"]}, "invalid-plan"),
                            ({"commit": "a" * 40, "classes": ["x; rm -rf /"]}, "invalid-plan"),
                            ({"commit": "a" * 40, "classes": "JourneysE2eTest"}, "invalid-plan"),
                            ({"commit": "a" * 40, "size": 99}, "invalid"), ([], "invalid")):
            with self.assertRaises(svc.Refused) as ctx:
                svc.validate_request(body, TESTS)
            self.assertEqual(ctx.exception.error, error, body)

    def test_needed_tests(self):
        self.assertEqual(svc.needed_tests(TESTS, [], ["JourneysE2eTest/bugReportIsSent"]),
                         {"JourneysE2eTest": ["profileIsEditedAndSaved"], "PeerLoopbackTest": ["cameraAndMonitorConnect"]})
        self.assertEqual(svc.needed_tests(TESTS, ["PeerLoopbackTest"], []), {"PeerLoopbackTest": ["cameraAndMonitorConnect"]})
        self.assertEqual(svc.needed_tests(TESTS, [], ["PeerLoopbackTest"]), {"JourneysE2eTest": TESTS["JourneysE2eTest"]})


def tgz(entries):
    """entries: [(name, bytes | None for a dir | ('link', target))]"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif isinstance(data, tuple):
                info.type, info.linkname = tarfile.SYMTYPE, data[1]
                tar.addfile(info)
            else:
                info.size, info.mode = len(data), 0o4755
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Uploads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def unpack(self, entries):
        archive = os.path.join(self.tmp, "a.tgz")
        with open(archive, "wb") as f:
            f.write(tgz(entries))
        dest = os.path.join(self.tmp, "out")
        os.makedirs(dest, exist_ok=True)
        svc.unpack_upload(archive, dest)
        return dest

    def test_the_three_paths_unpack_and_the_wrapper_stays_executable_without_setuid(self):
        dest = self.unpack([("android", None), ("android/gradlew", b"#!/bin/sh\n"), ("contracts/x.json", b"{}"), ("server/config/origins.js", b"x")])
        mode = os.stat(os.path.join(dest, "android", "gradlew")).st_mode & 0o7777
        self.assertEqual(mode, 0o700)
        self.assertTrue(os.path.exists(os.path.join(dest, "server", "config", "origins.js")))

    def test_links_escapes_and_other_paths_are_refused(self):
        for entries in ([("android/x", ("link", "/etc/passwd"))], [("android/../../x", b"x")], [("/android/x", b"x")],
                        [("ios/x", b"x")], [("server/index.js", b"x")]):
            with self.assertRaises(svc.Refused, msg=entries):
                self.unpack(entries)


class Memo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_home, svc.HOME = svc.HOME, self.tmp

    def tearDown(self):
        svc.HOME = self.old_home
        shutil.rmtree(self.tmp)

    def finish(self, request, summary, status):
        """A run that ran request["ran"] with the given per-test outcome."""
        run_id = request["_id"]
        results = os.path.join(svc.run_dir(run_id), "results")
        os.makedirs(os.path.join(results, "junit"), exist_ok=True)
        with open(os.path.join(results, "summary.json"), "w") as f:
            json.dump({t: {"status": s} for t, s in summary.items()}, f)
        for cls in request["ran"]:
            write(os.path.join(results, "junit", f"TEST-app.{cls}.xml"), "<testsuite/>")
        write(os.path.join(svc.run_dir(run_id), "log"), "log\n")
        return svc.memo_record(run_id, request, status)

    def plan(self, classes=(), skip=(), tests=TESTS):
        request = {"commit": "a" * 40, "classes": list(classes), "skip": list(skip)}
        kind, run_id = svc.answer_or_plan(request, "c" * 64, tests, "ci")
        request["_id"] = run_id
        return kind, run_id, request

    def test_a_unit_pass_is_stored_with_its_reports_and_a_unit_failure_is_not(self):
        kind, run_id, req = self.plan(tests=svc.with_unit(TESTS))
        self.assertIn("AndroidUnitTests", req["ran"])
        kover = os.path.join(svc.run_dir(run_id), "results", "unit", "app", "build", "reports", "kover", "reportDebug.xml")
        write(kover, "<report/>")
        self.finish(req, {"JourneysE2eTest/bugReportIsSent": "passed", "JourneysE2eTest/profileIsEditedAndSaved": "passed",
                          "PeerLoopbackTest/cameraAndMonitorConnect": "passed", "AndroidUnitTests/all": "failed"}, "failed")
        kind, run_id, req = self.plan(tests=svc.with_unit(TESTS))
        self.assertEqual((kind, list(req["ran"])), ("new", ["AndroidUnitTests"]))  # a failure is never stored
        self.assertFalse(os.path.exists(os.path.join(svc.run_dir(run_id), "results", "unit")))
        write(os.path.join(svc.run_dir(run_id), "results", "unit", "app", "build", "reports", "kover", "reportDebug.xml"), "<report/>")
        self.assertEqual(self.finish(req, {"AndroidUnitTests/all": "passed"}, "passed"), ["AndroidUnitTests"])
        kind, run_id, req = self.plan(tests=svc.with_unit(TESTS))
        self.assertEqual(kind, "cached")
        self.assertTrue(os.path.isfile(os.path.join(svc.run_dir(run_id), "results", "unit", "app", "build", "reports", "kover", "reportDebug.xml")))
        self.assertEqual(svc.lookup_state("c" * 64, [])["state"], "passed")  # the e2e classes alone

    def test_a_unit_request_adds_its_item_to_named_classes(self):
        req = svc.validate_request({"commit": "a" * 40, "classes": ["PeerLoopbackTest"], "unit": True}, svc.with_unit(TESTS))
        self.assertEqual(req["classes"], ["PeerLoopbackTest", "AndroidUnitTests"])
        with self.assertRaises(svc.Refused):  # without the unit flag the item is no test of the commit
            svc.validate_request({"commit": "a" * 40, "classes": ["AndroidUnitTests"]}, TESTS)

    def test_a_passed_class_is_not_run_again_and_a_fully_stored_request_is_answered(self):
        kind, _, req = self.plan()
        self.assertEqual(kind, "new")
        self.assertEqual(sorted(req["ran"]), ["JourneysE2eTest", "PeerLoopbackTest"])
        kept = self.finish(req, {"JourneysE2eTest/bugReportIsSent": "passed", "JourneysE2eTest/profileIsEditedAndSaved": "passed",
                                 "PeerLoopbackTest/cameraAndMonitorConnect": "failed"}, "failed")
        self.assertEqual(kept, ["JourneysE2eTest"])
        state = svc.lookup_state("c" * 64, [])
        self.assertEqual(state["state"], "failed")
        # per class, for a client that shards over several services and merges their stores
        self.assertEqual((state["classes"], state["needed"]), (["JourneysE2eTest"], ["JourneysE2eTest", "PeerLoopbackTest"]))
        self.assertEqual(svc.lookup_state("c" * 64, ["JourneysE2eTest"])["needed"], ["PeerLoopbackTest"])
        self.assertEqual(svc.lookup_state("d" * 64, []), {"state": "none", "classes": [], "needed": []})
        kind, run_id, req = self.plan()
        self.assertEqual((kind, list(req["ran"])), ("new", ["PeerLoopbackTest"]))
        self.assertTrue(os.path.exists(os.path.join(svc.run_dir(run_id), "results", "junit", "TEST-app.JourneysE2eTest.xml")))
        self.finish(req, {"PeerLoopbackTest/cameraAndMonitorConnect": "passed"}, "passed")
        self.assertEqual(svc.lookup_state("c" * 64, [])["state"], "passed")
        kind, run_id, _ = self.plan()
        self.assertEqual(kind, "cached")
        with open(os.path.join(svc.run_dir(run_id), "status.json")) as f:
            self.assertEqual(json.load(f)["status"], "passed")
        self.assertEqual(len(os.listdir(os.path.join(svc.run_dir(run_id), "results", "junit"))), 2)

    def test_a_pass_that_skipped_a_test_does_not_answer_a_request_that_runs_it(self):
        _, _, req = self.plan(skip=["JourneysE2eTest/bugReportIsSent"])
        self.finish(req, {"JourneysE2eTest/profileIsEditedAndSaved": "passed", "PeerLoopbackTest/cameraAndMonitorConnect": "passed"}, "passed")
        self.assertEqual(svc.lookup_state("c" * 64, ["JourneysE2eTest/bugReportIsSent"])["state"], "passed")
        self.assertNotEqual(svc.lookup_state("c" * 64, [])["state"], "passed")
        kind, _, req = self.plan()
        self.assertEqual((kind, list(req["ran"])), ("new", ["JourneysE2eTest"]))
        # the full pass replaces the narrower one; a narrower one never replaces a wider one
        self.finish(req, {"JourneysE2eTest/bugReportIsSent": "passed", "JourneysE2eTest/profileIsEditedAndSaved": "passed"}, "passed")
        rec = svc.memo_read("c" * 64)
        self.assertEqual(rec["classes"]["JourneysE2eTest"]["skip"], [])

    def test_skipping_everything_is_refused(self):
        with self.assertRaises(svc.Refused):
            self.plan(skip=["JourneysE2eTest", "PeerLoopbackTest"])


class GitEnvironment(unittest.TestCase):
    """A git hook's GIT_DIR / GIT_INDEX_FILE must never reach the service's git commands (or the tests' throwaway repositories)."""

    def test_inherited_git_variables_are_dropped(self):
        tmp = tempfile.mkdtemp()
        decoy = os.path.join(tmp, "decoy.git")
        subprocess.run(["git", "init", "-q", decoy], check=True, env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        with open(os.path.join(decoy, ".git", "config")) as f:
            before = f.read()
        old = {k: os.environ.get(k) for k in ("GIT_DIR", "GIT_INDEX_FILE")}
        os.environ.update(GIT_DIR=os.path.join(decoy, ".git"), GIT_INDEX_FILE=os.path.join(decoy, ".git", "index"))
        try:
            svc.git(["init", "--bare", "-q", os.path.join(tmp, "bare.git")])
            sh("git", "init", "-q", os.path.join(tmp, "work"))
            self.assertNotIn("GIT_DIR", svc.git_env())
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        with open(os.path.join(decoy, ".git", "config")) as f:
            self.assertEqual(f.read(), before, "the decoy repository was changed")
        self.assertTrue(os.path.isfile(os.path.join(tmp, "bare.git", "HEAD")))
        self.assertTrue(os.path.isdir(os.path.join(tmp, "work", ".git")))
        shutil.rmtree(tmp)


class CommitOnMain(unittest.TestCase):
    """The service fetches main itself; a commit that is not in main's history is refused."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin")
        sh("git", "init", "-q", "-b", "main", self.origin)
        write(os.path.join(self.origin, "android/app/src/androidTest/kotlin/J.kt"), KT_E2E)
        write(os.path.join(self.origin, "contracts/a.json"), "{}")
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "-q", "-m", "one", cwd=self.origin)
        self.main_commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        sh("git", "checkout", "-q", "-b", "side", cwd=self.origin)
        write(os.path.join(self.origin, "android/x.txt"), "x")
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "-q", "-m", "side", cwd=self.origin)
        self.side_commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        sh("git", "checkout", "-q", "main", cwd=self.origin)
        self.old = dict(svc.CONFIG)
        svc.CONFIG["repo"] = self.origin
        self.bare = os.path.join(self.tmp, "service", "repo.git")

    def tearDown(self):
        svc.CONFIG.clear()
        svc.CONFIG.update(self.old)
        shutil.rmtree(self.tmp)

    def test_main_commits_pass_others_are_refused(self):
        svc.ensure_commit_on_main(self.main_commit, self.bare)
        self.assertEqual(svc.tests_of_commit(self.bare, self.main_commit), {"JourneysE2eTest": ["bugReportIsSent", "profileIsEditedAndSaved"]})
        for commit in (self.side_commit, "f" * 40):
            with self.assertRaises(svc.Refused) as ctx:
                svc.ensure_commit_on_main(commit, self.bare)
            self.assertEqual(ctx.exception.status, 403)

    def test_the_key_of_a_commit_and_of_its_unpacked_tree_agree(self):
        svc.ensure_commit_on_main(self.main_commit, self.bare)
        tree = os.path.join(self.tmp, "tree")
        os.makedirs(tree)
        archive = sh("git", "-C", self.origin, "archive", "--format=tar", "-o", os.path.join(self.tmp, "t.tar"), self.main_commit, "android", "contracts")
        del archive
        with tarfile.open(os.path.join(self.tmp, "t.tar")) as tar:
            tar.extractall(tree)
        self.assertEqual(svc.key_of_dir(tree), svc.key_of_commit(self.bare, self.main_commit))


FAKE_RUNNER = r'''
import json, os, sys, time
args = sys.argv[1:]
if args[0] != "run":
    sys.exit(0)
opts = dict(zip(args[1::2], args[2::2]))
tests = [ln.strip() for ln in open(opts["--tests-file"]) if ln.strip()]
fail = set(os.environ.get("DF_ANDROID_TEST_FAKE_FAIL", "").split(","))
time.sleep(float(os.environ.get("DF_ANDROID_TEST_FAKE_SLEEP", "0.2")))
os.makedirs(os.path.join(opts["--results"], "junit"), exist_ok=True)
summary = {t: {"status": "failed" if t in fail else "passed", "seconds": 1} for t in tests}
json.dump(summary, open(os.path.join(opts["--results"], "summary.json"), "w"))
for cls in {t.split("/")[0] for t in tests} - {"AndroidUnitTests"}:
    open(os.path.join(opts["--results"], "junit", f"TEST-app.{cls}.xml"), "w").write("<testsuite/>")
if "AndroidUnitTests/all" in tests:
    unit = os.path.join(opts["--results"], "unit", "app", "build", "test-results", "testDebugUnitTest")
    os.makedirs(unit, exist_ok=True)
    open(os.path.join(unit, "TEST-app.UnitTest.xml"), "w").write("<testsuite/>")
    os.makedirs(os.path.join(opts["--results"], "unit", "app", "build", "reports", "kover"), exist_ok=True)
    open(os.path.join(opts["--results"], "unit", "app", "build", "reports", "kover", "reportDebug.xml"), "w").write("<report/>")
for t in tests:
    print(("pool 1: ✘ " if t in fail else "pool 1: ✔ ") + t + " 1.0 s")
if os.environ.get("DF_ANDROID_TEST_FAKE_CRASH"):
    sys.exit(2)
sys.exit(1 if fail & set(tests) else 0)
'''


class Http(unittest.TestCase):
    """The whole service on loopback without TLS, with a fake runner and a local origin repository."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.origin = os.path.join(cls.tmp, "origin")
        sh("git", "init", "-q", "-b", "main", cls.origin)
        write(os.path.join(cls.origin, "android/app/src/androidTest/kotlin/J.kt"), KT_E2E)
        write(os.path.join(cls.origin, "android/app/src/androidTest/kotlin/P.kt"), KT_STREAM)
        write(os.path.join(cls.origin, "contracts/a.json"), "{}")
        sh("git", "add", "-A", cwd=cls.origin)
        sh("git", "commit", "-q", "-m", "one", cwd=cls.origin)
        cls.commit = sh("git", "rev-parse", "HEAD", cwd=cls.origin)
        runner = os.path.join(cls.tmp, "fake_runner.py")
        write(runner, FAKE_RUNNER)
        cls.old_home, cls.old = svc.HOME, dict(svc.CONFIG)
        svc.HOME = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(svc.HOME, "runs"))
        keys = {"keys": [{"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"k-commit").hexdigest()},
                         {"id": "dev", "role": "upload", "sha256": hashlib.sha256(b"k-upload").hexdigest()},
                         {"id": "other", "role": "commit", "sha256": hashlib.sha256(b"k-other").hexdigest()},
                         {"id": "ci", "role": "branch", "sha256": hashlib.sha256(b"k-branch").hexdigest()}]}
        write(os.path.join(svc.HOME, "keys.json"), json.dumps(keys))
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, repo=cls.origin, keys=os.path.join(svc.HOME, "keys.json"),
                          runner=[sys.executable, runner])
        cls.server = svc.make_server()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        svc.HOME = cls.old_home
        svc.CONFIG.clear()
        svc.CONFIG.update(cls.old)
        shutil.rmtree(cls.tmp)

    def call(self, method, path, body=None, key="k-commit", raw=None, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        if data is not None:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                payload = r.read()
                return r.status, (json.loads(payload) if r.headers.get("Content-Type") == "application/json" else payload)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def wait(self, run_id, key="k-commit"):
        for _ in range(200):
            status, body = self.call("GET", f"/v1/runs/{run_id}", key=key)
            if body.get("status") not in ("queued", "running"):
                return body
            time.sleep(0.05)
        self.fail("the run did not finish")

    def test_1_a_commit_runs_then_is_answered_from_the_store(self):
        status, body = self.call("POST", "/v1/runs", {"commit": self.commit})
        self.assertEqual(status, 202, body)
        done = self.wait(body["id"])
        self.assertEqual(done["status"], "passed", done)
        self.assertIn("✔ JourneysE2eTest/bugReportIsSent", done["log_tail"])
        status, results = self.call("GET", f"/v1/runs/{body['id']}/results")
        with tarfile.open(fileobj=io.BytesIO(results)) as tar:
            self.assertIn("results/junit/TEST-app.JourneysE2eTest.xml", tar.getnames())
        status, again = self.call("POST", "/v1/runs", {"commit": self.commit})
        self.assertEqual((status, again["status"], again.get("cached")), (202, "passed", True))
        status, offset = self.call("GET", f"/v1/runs/{body['id']}/log?offset=0")
        self.assertIn(b"PeerLoopbackTest", offset)

    def test_2_roles_owners_and_bad_input(self):
        self.assertEqual(self.call("POST", "/v1/runs", {"commit": self.commit}, key="wrong")[0], 401)
        self.assertEqual(self.call("POST", "/v1/runs", {"commit": self.commit}, key=None)[0], 401)
        self.assertEqual(self.call("POST", "/v1/runs", {"commit": self.commit}, key="k-upload")[0], 403)
        self.assertEqual(self.call("POST", "/v1/runs", {"commit": "f" * 40})[0], 403)
        self.assertEqual(self.call("POST", "/v1/runs", {"commit": self.commit, "classes": ["Nope"]})[1]["error"], "unknown-test")
        self.assertEqual(self.call("POST", "/v1/uploads", raw=b"x", key="k-commit", ctype="application/gzip")[0], 403)
        self.assertEqual(self.call("GET", "/v1/health", key=None)[0], 200)
        os.environ["DF_ANDROID_TEST_FAKE_SLEEP"] = "2"
        try:
            status, body = self.call("POST", "/v1/runs", {"commit": self.commit, "skip": ["JourneysE2eTest/bugReportIsSent", "PeerLoopbackTest"]})
            self.assertEqual(status, 202, body)
            if body["status"] != "passed":
                self.assertEqual(self.call("DELETE", f"/v1/runs/{body['id']}", key="k-other")[0], 403)
                self.assertEqual(self.call("DELETE", f"/v1/runs/{body['id']}")[0], 200)
                self.assertEqual(self.wait(body["id"])["status"], "cancelled")
        finally:
            os.environ.pop("DF_ANDROID_TEST_FAKE_SLEEP", None)

    def test_3_an_upload_runs_its_own_tree_and_a_failure_is_reported(self):
        tree = os.path.join(self.tmp, "up")
        sh("git", "-C", self.origin, "archive", "--format=tar", "-o", os.path.join(self.tmp, "up.tar"), "HEAD", "android", "contracts")
        os.makedirs(tree, exist_ok=True)
        with tarfile.open(os.path.join(self.tmp, "up.tar")) as tar:
            tar.extractall(tree)
        write(os.path.join(tree, "android", "changed.txt"), "a change of the developer")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for p in ("android", "contracts"):
                tar.add(os.path.join(tree, p), arcname=p)
        os.environ["DF_ANDROID_TEST_FAKE_FAIL"] = "PeerLoopbackTest/cameraAndMonitorConnect"
        try:
            status, body = self.call("POST", "/v1/uploads", raw=buf.getvalue(), key="k-upload", ctype="application/gzip")
            self.assertEqual(status, 202, body)
            done = self.wait(body["id"], key="k-upload")
            self.assertEqual(done["status"], "failed")
            self.assertEqual(self.call("GET", f"/v1/results/{body['content']}", key="k-upload")[1]["state"], "failed")
        finally:
            os.environ.pop("DF_ANDROID_TEST_FAKE_FAIL", None)
        # the passed class is stored: the next upload of the same tree runs only the failed one
        status, body = self.call("POST", "/v1/uploads", raw=buf.getvalue(), key="k-upload", ctype="application/gzip")
        done = self.wait(body["id"], key="k-upload")
        self.assertEqual(done["status"], "passed")
        status, log = self.call("GET", f"/v1/runs/{body['id']}/log", key="k-upload")
        self.assertNotIn(b"JourneysE2eTest/bugReportIsSent", log.split(b"df-android-pool:")[0])
        self.assertEqual(self.call("GET", f"/v1/results/{body['content']}", key="k-upload")[1]["state"], "passed")

    def test_3b_an_upload_limited_to_classes_runs_only_those(self):
        tree = os.path.join(self.tmp, "up-classes")
        sh("git", "-C", self.origin, "archive", "--format=tar", "-o", os.path.join(self.tmp, "up-classes.tar"), "HEAD", "android", "contracts")
        os.makedirs(tree, exist_ok=True)
        with tarfile.open(os.path.join(self.tmp, "up-classes.tar")) as tar:
            tar.extractall(tree)
        write(os.path.join(tree, "android", "changed.txt"), "another change")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for p in ("android", "contracts"):
                tar.add(os.path.join(tree, p), arcname=p)
        status, body = self.call("POST", "/v1/uploads?classes=PeerLoopbackTest", raw=buf.getvalue(), key="k-upload", ctype="application/gzip")
        self.assertEqual(status, 202, body)
        self.assertEqual(self.wait(body["id"], key="k-upload")["status"], "passed")
        status, log = self.call("GET", f"/v1/runs/{body['id']}/log", key="k-upload")
        self.assertIn(b"PeerLoopbackTest", log)
        self.assertNotIn(b"JourneysE2eTest", log)
        state = self.call("GET", f"/v1/results/{body['content']}", key="k-upload")[1]
        self.assertEqual((state["state"], state["classes"], state["needed"]), ("none", ["PeerLoopbackTest"], ["JourneysE2eTest", "PeerLoopbackTest"]))
        status, body = self.call("POST", "/v1/uploads?classes=Nope", raw=buf.getvalue(), key="k-upload", ctype="application/gzip")
        self.assertEqual((status, body["error"]), (400, "unknown-test"))

    def test_4_a_pool_or_build_failure_is_no_verdict_and_stores_nothing(self):
        write(os.path.join(self.origin, "android/app/src/androidTest/kotlin/Q.kt"), KT_STREAM.replace("PeerLoopbackTest", "OtherTest"))
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "-q", "-m", "two", cwd=self.origin)
        commit = sh("git", "rev-parse", "HEAD", cwd=self.origin)
        os.environ["DF_ANDROID_TEST_FAKE_CRASH"] = "1"
        try:
            status, body = self.call("POST", "/v1/runs", {"commit": commit})
            self.assertEqual(status, 202, body)
            self.assertEqual(self.wait(body["id"])["status"], "error")
        finally:
            os.environ.pop("DF_ANDROID_TEST_FAKE_CRASH", None)
        self.assertEqual(svc.memo_read(svc.key_of_commit(os.path.join(svc.HOME, "repo.git"), commit)), None)

    def results_of(self, run_id, key="k-commit"):
        status, results = self.call("GET", f"/v1/runs/{run_id}/results", key=key)
        self.assertEqual(status, 200)
        with tarfile.open(fileobj=io.BytesIO(results)) as tar:
            return tar.getnames()

    def test_5_unit_mode_runs_the_unit_tests_with_the_e2e_tests_and_stores_them(self):
        status, body = self.call("POST", "/v1/runs", {"commit": self.commit, "unit": True}, key="k-branch")
        self.assertEqual(status, 202, body)
        done = self.wait(body["id"], key="k-branch")
        self.assertEqual(done["status"], "passed", done)
        self.assertIn("AndroidUnitTests/all", done["log_tail"])  # the e2e classes came from test 1's store, the unit item ran
        names = self.results_of(body["id"], key="k-branch")
        self.assertIn("results/unit/app/build/test-results/testDebugUnitTest/TEST-app.UnitTest.xml", names)
        self.assertIn("results/unit/app/build/reports/kover/reportDebug.xml", names)
        self.assertIn("results/junit/TEST-app.JourneysE2eTest.xml", names)
        self.assertNotIn("results/junit/TEST-app.AndroidUnitTests.xml", names)
        # the same content again: answered from the store, unit reports included
        status, again = self.call("POST", "/v1/runs", {"commit": self.commit, "unit": True}, key="k-branch")
        self.assertEqual((again["status"], again.get("cached")), ("passed", True), again)
        self.assertIn("results/unit/app/build/reports/kover/reportDebug.xml", self.results_of(again["id"], key="k-branch"))
        # the hooks' lookup asks about the e2e classes only
        key = svc.key_of_commit(os.path.join(svc.HOME, "repo.git"), self.commit)
        self.assertEqual(self.call("GET", f"/v1/results/{key}")[1]["needed"], ["JourneysE2eTest", "PeerLoopbackTest"])
        self.assertEqual(self.call("POST", "/v1/runs", {"commit": self.commit, "unit": "yes"}, key="k-branch")[1]["error"], "invalid")

    def test_6_a_branch_key_uploads_a_tree_with_its_unit_tests(self):
        tree = os.path.join(self.tmp, "branch.tgz")
        sh("git", "-C", self.origin, "archive", "--format=tar.gz", "-o", tree, self.commit, "android", "contracts")
        with open(tree, "rb") as f:
            raw = f.read()
        status, body = self.call("POST", "/v1/uploads?unit=1&classes=PeerLoopbackTest", raw=raw, key="k-branch", ctype="application/gzip")
        self.assertEqual(status, 202, body)
        done = self.wait(body["id"], key="k-branch") if body["status"] != "passed" else body
        self.assertEqual(done["status"], "passed", done)
        self.assertIn("results/unit/app/build/reports/kover/reportDebug.xml", self.results_of(body["id"], key="k-branch"))
        # a commit key still may not upload; the branch key still may not start sessions
        self.assertEqual(self.call("POST", "/v1/uploads", raw=raw, key="k-commit", ctype="application/gzip")[0], 403)
        self.assertEqual(self.call("POST", "/v1/runs", {"session": True, "classes": {}}, key="k-branch")[0], 403)
        self.assertEqual(self.call("POST", "/v1/runs", {"commit": "f" * 40}, key="k-branch")[1]["error"], "not-on-main")

    def test_ui_page_is_unprotected_and_returns_html(self):
        req = urllib.request.Request(self.base + "/")
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("text/html", r.headers.get("Content-Type"))
            html_text = r.read().decode("utf-8")
            self.assertIn("Example Android Emulator Pool", html_text)
            self.assertIn("Total Capacity", html_text)
            self.assertIn("Pool State", html_text)
            self.assertIn("Recent Errors", html_text)

    def test_ui_state_endpoint_is_unprotected_and_returns_json(self):
        req = urllib.request.Request(self.base + "/v1/ui-state")
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("application/json", r.headers.get("Content-Type"))
            data = json.loads(r.read())
            self.assertEqual(data["service"], "android-pool")
            self.assertIn("pool", data)
            self.assertIn("nodes", data)
            self.assertIn("status", data)
            self.assertIn("recent_runs", data)
            self.assertIn("errors", data)


# --- coordinator and workers ------------------------------------------------------------------------------------------------------
import argparse  # noqa: E402
import contextlib  # noqa: E402
import socket  # noqa: E402

import pool_workers as pw  # noqa: E402

pw.POLL_EVERY = 0.1

# A worker's session runner: emulator_pool.Session with fake emulators (what `emulator_pool.py session` runs with real ones)
FAKE_SESSION = r'''
import os, sys, time
sys.path.insert(0, os.environ["DF_ANDROID_TEST_HERE"])
import emulator_pool as ep
args = sys.argv[1:]
if args[0] != "session":
    sys.exit(0)
opts = dict(zip(args[1::2], args[2::2]))
fail = set(x for x in os.environ.get("DF_ANDROID_TEST_FAKE_FAIL", "").split(",") if x)
seconds = float(os.environ.get("DF_ANDROID_TEST_FAKE_SECONDS", "0.05"))


class FakeEmu:
    def __init__(self, index):
        self.index, self.name, self.serial = index, f"pool {index + 1}", f"fake-{index}"
        self.apks, self.classes, self.results, self.target = [], {}, None, None

    def boot(self):
        time.sleep(0.05)
        return "fake boot", 0.05

    def install(self, apks):
        if open(apks[0]).read() != "APP" or open(apks[1]).read() != "TEST":
            raise RuntimeError("not the coordinator's APKs")
        self.apks, self.target = apks, "app"

    def running(self):
        return False

    def kill(self):
        pass

    def recover(self):
        return True, "up"

    def run(self, test, timeout):
        time.sleep(seconds)
        if test in fail:
            d = os.path.join(self.results, "logcat")
            os.makedirs(d, exist_ok=True)
            open(os.path.join(d, test.replace("/", ".") + "-failed-pool%d-1.txt" % (self.index + 1)), "w").write("E AndroidRuntime: boom\n")
            return "failed", seconds, "boom"
        return "passed", seconds, ""


session = ep.Session(opts["--dir"], opts["--results"], int(opts["--size"]), make_slot=FakeEmu)
sys.exit(session.run(gate=ep.guard_gate(int(opts["--size"]))))
'''


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class WorkerProcess:
    """A real worker service (df-android-pool.py) in a process of its own, on loopback without TLS, with the fake session runner."""

    def __init__(self, tmp, name, size=2, **env):
        self.home = os.path.join(tmp, name)
        os.makedirs(os.path.join(self.home, "runs"))
        keys = {"keys": [{"id": "coord", "role": "coordinator", "sha256": hashlib.sha256(b"k-coord").hexdigest()},
                         {"id": "other", "role": "coordinator", "sha256": hashlib.sha256(b"k-other").hexdigest()},
                         {"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"k-commit").hexdigest()},
                         {"id": "dev", "role": "upload", "sha256": hashlib.sha256(b"k-upload").hexdigest()}]}
        write(os.path.join(self.home, "keys.json"), json.dumps(keys))
        runner = os.path.join(tmp, "fake_session.py")
        if not os.path.exists(runner):
            write(runner, FAKE_SESSION)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        full = {k: v for k, v in os.environ.items() if not k.startswith(("BZ_AP_", "DF_ANDROID_") ) or k == "DF_ANDROID_CONFIG"}
        full.update(DF_ANDROID_STATE_DIR=self.home, DF_ANDROID_STATE=os.path.join(self.home, "pool"), DF_ANDROID_TLS="0", DF_ANDROID_LISTEN=f"127.0.0.1:{self.port}",
                    DF_ANDROID_RUNNER=f"{sys.executable} {runner}", DF_ANDROID_POOL_SIZE=str(size), DF_MEM_GUARD="0", DF_ANDROID_SESSION_IDLE="10",
                    DF_ANDROID_TEST_HERE=SERVICE, DF_ANDROID_HOST_LABEL=name)
        full.update(env)
        self.log = open(os.path.join(tmp, f"{name}.log"), "wb")
        self.proc = subprocess.Popen([sys.executable, os.path.join(SERVICE, "android_pool_service.py")], env=full, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            if pw.health(self.url, timeout=1):
                return
            time.sleep(0.05)
        raise RuntimeError(f"worker {name} did not start")

    def call(self, method, path, body=None, key="k-coord", raw=None, ctype=None):
        with open(os.path.join(self.home, "k.tmp"), "w") as f:
            f.write(key)
        return pw.Client(self.url, os.path.join(self.home, "k.tmp")).call(method, path, body=body, raw=raw, ctype=ctype)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.log.close()


def kt_class(name, n, package="app.example.many"):
    return f"package {package}\n\nclass {name} {{\n" + "".join(f"    @Test\n    fun t{i}() {{}}\n\n" for i in range(n)) + "}\n"


class LocalFake(FakeSlot):
    """The coordinator's own emulator in these tests."""

    def __init__(self, index, seconds=0.05):
        super().__init__(index)
        self.name, self.seconds, self.target = f"orth pool {index + 1}", seconds, None

    def run(self, test, timeout):
        self.ran.append(test)
        time.sleep(self.seconds)
        return "passed", self.seconds, ""


class SchedulerHostsTests(unittest.TestCase):
    def test_each_hosts_memory_guard_holds_back_only_its_own_emulators(self):
        local = [FakeSlot(0), FakeSlot(1)]
        remote = [FakeSlot(0), FakeSlot(1)]
        for s in remote:
            s.host, s.name = "coord", f"coord pool {s.index + 1}"
        lines = []
        gates = {"coord": Gate(1)}
        final = ep.Scheduler(local + remote, [f"C/t{i}" for i in range(24)], {}, log=lines.append, gate=Gate(2), gates=gates,
                             gate_every=0.01, park_after=-1).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertTrue(local[0].ran and local[1].ran and remote[0].ran)
        self.assertEqual(remote[1].ran, [])  # coord's guard allows one: its second emulator gets nothing
        self.assertTrue(any("coord pool 2: memory pressure: gets no new tests (1 emulators of coord receive tests)" in ln for ln in lines))

    def test_a_test_whose_host_fails_goes_to_another_host_without_counting_an_attempt(self):
        lost = FakeSlot(0, {"C/t0": ["infra"]}, recover=[False] * 1000)
        lost.host, lost.name = "w1", "w1 pool 1"
        here = FakeSlot(0)
        lines = []
        sched = ep.Scheduler([lost, here], ["C/t0", "C/t1"], {"C/t0": 100}, log=lines.append, probe_every=0.01)
        final = sched.run()
        self.assertEqual(final["C/t0"][0], "passed")
        self.assertEqual(sched.tries["C/t0"], 1)
        self.assertIn("C/t0", here.ran)
        self.assertTrue(any(ln.startswith("w1 pool 1: emulator taken out of the pool") for ln in lines))
        self.assertEqual(sched.history["C/t0"][0][3], "w1 pool 1")


class SlowSlot(FakeSlot):
    def __init__(self, index, host=None, seconds=0.01, script=None):
        super().__init__(index, script)
        self.host, self.seconds = host, seconds
        self.name = f"{host or 'here'} pool {index + 1}"

    def run(self, test, timeout):
        self.ran.append(test)
        time.sleep(self.seconds)
        plan = self.script.get(test)
        status = plan.pop(0) if plan else "passed"
        return status, self.seconds, f"{status} on {self.name}"


class ElsewhereFirstTests(unittest.TestCase):
    """A test that failed (or broke its emulator) runs again on another host, else another emulator, before the same one (the
    worker-a run: three startup ANRs retried on the same overloaded emulators)."""

    def test_a_failed_test_runs_again_on_another_host_even_when_its_own_emulator_is_free_first(self):
        sick = SlowSlot(0, host=None, seconds=0.01, script={"C/t0": ["failed", "failed"]})
        sick.name = "worker-a pool 1"
        busy = SlowSlot(0, host="coord", seconds=0.2)
        sched = ep.Scheduler([sick, busy], ["C/t0", "C/t1"], {"C/t0": 100, "C/t1": 50}, attempts=2, log=quiet, gate_every=0.01)
        final = sched.run()
        self.assertEqual(final["C/t0"][0], "passed")
        self.assertEqual(sick.ran, ["C/t0"])  # never twice on the sick emulator
        self.assertIn("C/t0", busy.ran)
        self.assertEqual([h[3] for h in sched.history["C/t0"]], ["worker-a pool 1", "coord pool 1"])

    def test_an_infrastructure_failure_also_moves_the_test_to_another_host(self):
        sick = SlowSlot(0, script={"C/t0": ["infra"]})
        sick.name = "worker-a pool 1"
        other = SlowSlot(0, host="worker-b", seconds=0.1)
        sched = ep.Scheduler([sick, other], ["C/t0", "C/t1", "C/t2"], {"C/t0": 100}, log=quiet, probe_every=0.01, gate_every=0.01)
        final = sched.run()
        self.assertTrue(all(st == "passed" for st, _, _ in final.values()), final)
        self.assertEqual(sick.ran.count("C/t0"), 1)
        self.assertEqual(sched.history["C/t0"][-1][3], "worker-b pool 1")
        self.assertEqual(sched.tries["C/t0"], 1)

    def test_on_one_host_the_retry_goes_to_another_emulator(self):
        a = SlowSlot(0, seconds=0.01, script={"C/t0": ["failed", "failed"]})
        b = SlowSlot(1, seconds=0.2)
        final = ep.Scheduler([a, b], ["C/t0", "C/t1"], {"C/t0": 100, "C/t1": 50}, log=quiet, gate_every=0.01).run()
        self.assertEqual(final["C/t0"][0], "passed")
        self.assertEqual(a.ran, ["C/t0"])

    def test_with_no_other_emulator_able_to_take_it_the_same_one_runs_it_again(self):
        here, other = SlowSlot(0), SlowSlot(0, host="coord")
        sched = ep.Scheduler([here, other], [], {}, log=quiet)
        sched.avoid["C/t0"].add(ep.slot_key(here))
        self.assertFalse(sched._eligible("C/t0", here))  # coord's emulator can take it: it waits for that one
        self.assertTrue(sched._eligible("C/t0", other))
        for blocked in ("held", "parked", "down"):
            with self.subTest(blocked):
                sched.held.clear()
                other.parked = False
                sched.health[ep.slot_key(other)] = "up"
                if blocked == "held":
                    sched.held.add(ep.slot_key(other))  # held back by coord's memory guard: waiting would never end
                elif blocked == "parked":
                    other.parked = True
                else:
                    sched.health[ep.slot_key(other)] = "down stuck"
                self.assertTrue(sched._eligible("C/t0", here))

    def test_a_test_that_failed_on_every_host_prefers_an_emulator_it_has_not_failed_on(self):
        a, b, c = SlowSlot(0), SlowSlot(1), SlowSlot(0, host="coord")
        sched = ep.Scheduler([a, b, c], [], {}, log=quiet)
        sched.avoid["C/t0"].update({ep.slot_key(a), ep.slot_key(c)})
        self.assertTrue(sched._eligible("C/t0", b))
        self.assertFalse(sched._eligible("C/t0", a))
        self.assertFalse(sched._eligible("C/t0", c))


ANR_LOGCAT = """11-04 00:50:49.191   542  4211 E ActivityManager: ANR in com.google.android.googlequicksearchbox:search
11-04 00:50:49.191   542  4211 E ActivityManager: Reason: No response to onStartJob
11-04 00:51:12.125   542  4567 E ActivityManager: ANR in com.example.app
11-04 00:51:12.125   542  4567 E ActivityManager: PID: 4322
11-04 00:51:12.125   542  4567 E ActivityManager: Reason: Process ProcessRecord{84e72ef 4322:com.example.app/u0a207} failed to complete startup
"""


class StartupAnrTests(unittest.TestCase):
    def test_the_apps_startup_anr_is_recognised_and_nothing_else(self):
        self.assertTrue(ep.startup_anr(ANR_LOGCAT, "com.example.app"))
        self.assertFalse(ep.startup_anr(ANR_LOGCAT.replace("failed to complete startup", "Input dispatching timed out"), "com.example.app"))
        self.assertFalse(ep.startup_anr(ANR_LOGCAT, "app.other"))
        self.assertFalse(ep.startup_anr(ANR_LOGCAT.replace("com.example.app/", "com.example.app.test/"), "com.example.app"))
        self.assertFalse(ep.startup_anr(None, "com.example.app"))

    def _emulator(self, logcat, instrument_out):
        emu = ep.Emulator(0)
        emu.classes, emu.target, emu.component = {"C": "app.C"}, "com.example.app", "com.example.app.test/runner"
        calls = []

        def adb(serial, args, timeout=30, check=False):
            calls.append(args)
            if args[:2] == ["logcat", "-d"]:
                return 0, logcat
            if args[:2] == ["shell", "getprop"]:
                return 0, "1"
            if args[:3] == ["shell", "pm", "path"]:
                return 0, "package:/system/framework/framework-res.apk"
            return 0, ""

        class Proc:
            def communicate(self, timeout=None):
                return instrument_out, None

        return emu, calls, adb, Proc

    def _run(self, logcat, out):
        emu, calls, adb, proc = self._emulator(logcat, out)
        old_adb, old_popen = ep.adb, ep.subprocess.Popen
        ep.adb, ep.subprocess.Popen = adb, lambda *a, **k: proc()
        try:
            return emu, emu.run("C/t", 60), calls
        finally:
            ep.adb, ep.subprocess.Popen = old_adb, old_popen

    CRASHED = "INSTRUMENTATION_RESULT: shortMsg=Process crashed.\nINSTRUMENTATION_CODE: 0\n"

    def test_a_test_without_result_after_a_startup_anr_is_an_infrastructure_failure(self):
        emu, (status, _, detail), _ = self._run(ANR_LOGCAT, self.CRASHED)
        self.assertEqual(status, "infra")
        self.assertIn("failed to complete startup", detail)
        self.assertIsNotNone(emu.overloaded_at)

    def test_a_crash_without_that_anr_stays_a_test_failure(self):
        emu, (status, _, detail), _ = self._run("nothing here", self.CRASHED)
        self.assertEqual(status, "failed")
        self.assertIn("no result for the test", detail)
        self.assertIsNone(emu.overloaded_at)

    def test_an_assertion_failure_with_that_anr_in_the_log_stays_a_test_failure(self):
        out = ("INSTRUMENTATION_STATUS: class=app.C\nINSTRUMENTATION_STATUS: test=t\nINSTRUMENTATION_STATUS_CODE: 1\n"
               "INSTRUMENTATION_STATUS: class=app.C\nINSTRUMENTATION_STATUS: test=t\nINSTRUMENTATION_STATUS: stack=AssertionError\n"
               "INSTRUMENTATION_STATUS_CODE: -2\nINSTRUMENTATION_CODE: -1\n")
        _, (status, _, _), _ = self._run(ANR_LOGCAT, out)
        self.assertEqual(status, "failed")

    def test_after_a_startup_anr_recover_rests_and_checks_instead_of_booting_again(self):
        emu = ep.Emulator(0)
        emu.overloaded_at = time.time() - 1000  # rested long enough already
        emu.healthy = lambda: (True, "up")
        emu.kill = lambda: self.fail("an overloaded emulator is not killed")
        self.assertEqual(emu.recover(), (True, "up"))
        self.assertIsNone(emu.overloaded_at)

    def test_a_rested_emulator_that_fails_its_check_is_booted_again(self):
        emu = ep.Emulator(0)
        emu.overloaded_at = time.time() - 1000
        emu.healthy = lambda: (False, "adb gets no answer")
        booted = []
        emu.kill = lambda: booted.append("kill")

        def boot():
            booted.append("boot")
            raise RuntimeError("no boot in this test")

        emu.boot = boot
        ok, why = emu.recover()
        self.assertFalse(ok)
        self.assertEqual(booted, ["kill", "boot"])


class PhoneTests(unittest.TestCase):
    """Phones on USB (README "Phones on USB"): slots after the emulators that the memory guard never holds back and that are never
    shut down, booted or wiped."""

    def test_a_phone_takes_tests_while_the_memory_guard_holds_back_the_emulators(self):
        emus = [FakeSlot(i) for i in range(2)]
        phone = FakeSlot(2)
        phone.device = True
        lines = []
        final = ep.Scheduler(emus + [phone], [f"C/t{i}" for i in range(12)], {}, log=lines.append, gate=Gate(1), gate_every=0.01).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual(emus[1].ran, [])            # held back by the guard
        self.assertTrue(emus[0].ran and phone.ran)   # the floor emulator and the phone share the queue
        self.assertFalse(any("pool 3: memory pressure" in ln for ln in lines))

    def test_a_phone_slot_never_shuts_the_phone_down(self):
        calls = []
        old = ep.adb
        ep.adb = lambda serial, args, timeout=30, check=False: (calls.append((serial, args)) or (0, ""))
        try:
            phone = ep.device_slots(2, ["ABC123"])[0]
            self.assertEqual((phone.index, phone.serial, phone.device), (2, "ABC123", True))
            self.assertEqual(phone.install_args, ("--user", "0"))
            phone.kill()
            phone.park()
            self.assertEqual(calls, [])              # no app yet: nothing at all
            phone.target = "com.example.app"
            phone.kill()
            self.assertEqual(calls, [("ABC123", ["shell", "am", "force-stop", "com.example.app"])])
            self.assertRaises(RuntimeError, phone.make_ready_snapshot)
        finally:
            ep.adb = old

    def test_an_unauthorized_or_locked_phone_is_down_with_the_reason(self):
        old = ep.adb
        answers = {"devices": "List of devices attached\nABC123\tunauthorized\n"}
        ep.adb = lambda serial, args, timeout=30, check=False: (0, answers.get(args[0], ""))
        try:
            phone = ep.DeviceSlot(1, "ABC123")
            ok, why = phone.recover()
            self.assertFalse(ok)
            self.assertIn("Always allow", why)
            answers["devices"] = "List of devices attached\nABC123\tdevice\n"
            answers["shell"] = "1"
            phone.locked = lambda: True
            ok, why = phone.recover()
            self.assertFalse(ok)
            self.assertIn("locked", why)
        finally:
            ep.adb = old

    def test_a_phone_is_named_after_its_model_and_rests_only_without_a_pin(self):
        calls, answers = [], {"devices": "List of devices attached\n5VT7N16324000104 device usb:1X product:angler model:Nexus_6P device:angler\n"}
        old = ep.adb

        def fake(serial, args, timeout=30, check=False):
            calls.append((serial, tuple(args)))
            if args[:2] == ["shell", "locksettings"]:
                return 0, answers["verify"]
            return 0, answers.get(args[0], "")
        ep.adb = fake
        try:
            phone = ep.DeviceSlot(0, "5VT7N16324000104")
            self.assertEqual(phone.state(), "device")
            self.assertTrue(phone.name.endswith("Nexus 6P"), phone.name)
            answers["verify"] = "Lock credential verified successfully"
            self.assertTrue(phone.rest())
            self.assertIn(("5VT7N16324000104", ("shell", "input", "keyevent", "KEYCODE_SLEEP")), calls)
            pixel = ep.DeviceSlot(1, "59180DLCH008M3")
            answers["verify"] = "User has a lock credential, but old credential was not provided"
            calls.clear()
            self.assertFalse(pixel.rest())                                   # a PIN: the screen stays on
            self.assertFalse(any("KEYCODE_SLEEP" in c[1] for c in calls))
            pixel.wake()
            self.assertIn(("59180DLCH008M3", ("shell", "settings", "put", "global", "stay_on_while_plugged_in", "7")), calls)
        finally:
            ep.adb = old

    def test_a_resting_phone_sleeps_and_is_woken_for_its_next_test(self):
        emu, phone = FakeSlot(0), FakeSlot(1)
        events = []
        phone.rest, phone.wake = (lambda: events.append("rest")), (lambda: events.append("wake"))
        answers = ["battery 49 %"] * 2
        phone.cooling = lambda: answers.pop(0) if answers else None
        ep.Scheduler([emu, phone], [f"C/t{i}" for i in range(20)], {}, log=quiet, cool_every=0.02).run()
        self.assertEqual(events, ["rest", "wake"])

    def test_stopping_the_pool_keeps_adb_for_the_phones(self):
        old_adb, old_devices, old_slot, calls = ep.adb, list(ep.CFG["usb_devices"]), ep.make_slot, []
        ep.adb = lambda serial, args, timeout=30, check=False: (calls.append(args) or (1, ""))
        ep.make_slot = lambda i: argparse.Namespace(running=lambda: False)  # never this host's own pool emulators
        ep.CFG["usb_devices"] = ["ABC123"]
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ep.main(["stop-all"]), 0)
            self.assertNotIn(["kill-server"], calls)
            self.assertIn("adb server stays up for the phones", out.getvalue())
        finally:
            ep.adb, ep.CFG["usb_devices"], ep.make_slot = old_adb, old_devices, old_slot

    def test_the_coordinator_knows_a_workers_last_slots_are_phones(self):
        w = pw.Worker("trk", "https://x", None, log=quiet)
        w.size, w.devices = 3, 1
        slots = [pw.RemoteSlot(w, i) for i in range(3)]
        self.assertEqual([s.device for s in slots], [False, False, True])
        self.assertEqual(slots[2].name, "trk pool 3 (phone)")

    BATTERY_6P = "Current Battery Service state:\n  USB powered: true\n  present: true\n  level: 49\n  scale: 100\n  temperature: 282\n"
    THERMAL_NO_HAL = "Thermal Status: 0\nCached temperatures:\nHAL Ready: false\n"

    def test_a_phones_power_state_is_read_from_dumpsys(self):
        power = ep.parse_power(self.BATTERY_6P, self.THERMAL_NO_HAL)
        self.assertEqual(power, {"battery": True, "level": 49, "temp": 28.2, "thermal": None,  # no thermal HAL: status ignored
                                 "plugged": True, "status": None, "charging_state": None})
        power = ep.parse_power(self.BATTERY_6P.replace("level: 49", "level: 90"), "Thermal Status: 2\nHAL Ready: true\n")
        self.assertEqual((power["level"], power["thermal"]), (90, 2))
        self.assertFalse(ep.parse_power("error: device offline", "")["battery"])

    def test_a_phone_rests_below_50_or_when_hot_until_80_and_cool(self):
        def p(level, temp=30.0, thermal=0):
            return {"battery": True, "level": level, "temp": temp, "thermal": thermal}
        self.assertEqual(ep.cool_down(p(60), False), (False, ""))
        self.assertTrue(ep.cool_down(p(49), False)[0])
        self.assertTrue(ep.cool_down(p(90, temp=42.0), False)[0])          # a warm battery (phones without a thermal HAL)
        self.assertTrue(ep.cool_down(p(90, thermal=2), False)[0])          # throttling
        self.assertFalse(ep.cool_down(p(90, thermal=1), False)[0])         # LIGHT is not throttling yet
        self.assertTrue(ep.cool_down(p(60), True)[0])                      # resting: 60 % is not enough
        self.assertTrue(ep.cool_down(p(85, temp=39.0), True)[0])           # charged but still warm
        self.assertTrue(ep.cool_down(p(85, thermal=2), True)[0])
        self.assertEqual(ep.cool_down(p(80, temp=36.5), True), (False, ""))
        self.assertIn("tests again at 80 %", ep.cool_down(p(49), False)[1])
        self.assertEqual(ep.cool_down({"battery": False, "level": None}, True), (False, ""))

    NEXUS_NOT_CHARGING = ("Current Battery Service state:\n  AC powered: false\n  USB powered: true\n  status: 3\n  present: true\n"
                          "  level: 60\n  scale: 100\n  temperature: 300\n  Charging state: 0\n")
    PIXEL_HOLDING = ("Current Battery Service state:\n  USB powered: true\n  status: 4\n  present: true\n  level: 80\n  scale: 100\n"
                     "  temperature: 337\n  Charging state: 4\n  Charging policy: 2\n")

    def test_a_phone_that_should_charge_and_does_not_is_a_fault(self):
        nexus = ep.parse_power(self.NEXUS_NOT_CHARGING, self.THERMAL_NO_HAL)
        self.assertEqual((nexus["plugged"], nexus["status"], nexus["charging_state"]), (True, 3, 0))
        self.assertEqual(ep.charge_fault(nexus), "plugged in but not charging")
        self.assertFalse(ep.charging(nexus))
        self.assertEqual(ep.charge_fault({**nexus, "status": 2}), "")                     # charging
        self.assertEqual(ep.charge_fault({**nexus, "status": 5}), "")                     # full
        self.assertEqual(ep.charge_fault({**nexus, "level": 95}), "")                     # full enough: recharges later
        self.assertEqual(ep.charge_fault({**nexus, "plugged": False}), "not plugged in")
        self.assertEqual(ep.charge_fault({**nexus, "charging_state": 3}), "")             # paused while hot: the cool-down's
        self.assertEqual(ep.charge_fault({**nexus, "status": None}), "")                  # unknown: never a fault
        pixel = ep.parse_power(self.PIXEL_HOLDING, "Thermal Status: 0\nHAL Ready: true\n")
        self.assertEqual(ep.charge_fault(pixel), "")                                      # its 80 % limit on purpose
        self.assertEqual(ep.charge_fault({**pixel, "level": 74}), "")                     # drifted below the limit, still holding
        self.assertEqual(ep.charge_fault({**pixel, "level": 69}), "plugged in but not charging")
        self.assertEqual(ep.cool_down({**pixel, "level": 74}, False), (False, ""))
        self.assertEqual(ep.cool_down({**pixel, "level": 74}, True), (False, ""))         # it would never reach 80 %: back on duty
        self.assertTrue(ep.cool_down({**pixel, "level": 74, "temp": 39.0}, True)[0])      # but only once cool
        self.assertTrue(ep.cool_down({**pixel, "level": 69}, True)[0])
        self.assertTrue(ep.cool_down({**pixel, "level": 74, "plugged": False}, True)[0])
        resting, why = ep.cool_down(nexus, False)                                        # 60 % but not charging: it rests
        self.assertTrue(resting)
        self.assertIn("battery 60 %, 30.0 °C, plugged in but not charging", why)
        self.assertTrue(ep.cool_down({**nexus, "level": 85}, True)[0])                   # 85 % still not charging: rests on
        self.assertEqual(ep.cool_down({**nexus, "level": 85, "status": 2}, True), (False, ""))

    def test_a_phone_that_does_not_charge_has_its_usb_reattached_then_fails(self):
        tmp, old_state = tempfile.mkdtemp(), ep.STATE
        ep.STATE = tmp
        phone = ep.DeviceSlot(1, "5VT7N16324000104")
        tries = []
        phone.reattach_usb = lambda: tries.append(1) or True
        power = ep.parse_power(self.NEXUS_NOT_CHARGING, self.THERMAL_NO_HAL)
        kept = {}
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                phone.watch_charge(power, kept, 1000.0)
                self.assertEqual((kept["charge"], tries), ("discharging", []))       # a grace first: no flicker re-attaches
                phone.watch_charge(power, kept, 1061.0)
                self.assertEqual((kept["tries"], len(tries)), (1, 1))
                phone.watch_charge(power, kept, 1200.0)
                self.assertEqual(len(tries), 1)                                       # 300 s apart
                phone.watch_charge(power, kept, 1361.0)
                self.assertEqual(len(tries), 2)
                phone.watch_charge(power, kept, 1500.0)
                self.assertEqual(kept["charge"], "discharging")
                phone.watch_charge(power, kept, 1661.0)                               # the last try did not help either
                self.assertEqual((kept["charge"], len(tries)), ("failed", 2))
                phone.watch_charge(power, kept, 2000.0)
                self.assertEqual((kept["charge"], len(tries)), ("failed", 2))         # no more tries: a person replugs it
                self.assertEqual(phone.watch_charge({**power, "status": 2}, kept, 2100.0), "")
                self.assertEqual(kept, {"charge": "ok"})
            log = out.getvalue()
            self.assertIn("plugged in but not charging (battery 60 %): rests; the pool re-attaches its USB", log)
            self.assertIn("re-attached its USB (try 2 of 2)", log)
            self.assertIn("needs a person", log)
            self.assertIn("charging again", log)
        finally:
            ep.STATE = old_state
            shutil.rmtree(tmp)

    def test_reattaching_a_phones_usb_switches_its_function_and_back(self):
        calls, old_adb, old_sleep = [], ep.adb, ep.time.sleep

        def fake(serial, args, timeout=30, check=False):
            calls.append(tuple(args))
            return 0, "mtp,adb\n" if args[-1] == "getFunctions" else ""
        ep.adb, ep.time.sleep = fake, (lambda s: None)
        try:
            self.assertTrue(ep.DeviceSlot(0, "X").reattach_usb())
        finally:
            ep.adb, ep.time.sleep = old_adb, old_sleep
        self.assertEqual(calls[1], ("shell", "nohup sh -c 'svc usb setFunctions mtp; sleep 3; svc usb setFunctions mtp' >/dev/null 2>&1 &"))
        self.assertEqual(calls[2], ("wait-for-device",))

    def test_a_phones_charge_watch_is_kept_with_its_cool_down(self):
        tmp, old_state, old_adb = tempfile.mkdtemp(), ep.STATE, ep.adb
        ep.STATE = tmp
        ep.adb = lambda serial, args, timeout=30, check=False: (0, self.NEXUS_NOT_CHARGING if args[-1] == "battery" else self.THERMAL_NO_HAL)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                phone = ep.DeviceSlot(0, "ABC123")
                self.assertIn("plugged in but not charging", phone.cooling(now=1000.0))
                self.assertEqual(phone.charge, "discharging")
            kept = ep.DeviceSlot(0, "ABC123")._load_state()
            self.assertEqual((kept["cooling"], kept["charge"], kept["charging"], kept["fault_since"]), (True, "discharging", False, 1000.0))
        finally:
            ep.STATE, ep.adb = old_state, old_adb
            shutil.rmtree(tmp)

    def test_a_phone_on_the_network_that_does_not_charge_is_never_reattached_and_needs_a_person(self):
        tmp, old_state = tempfile.mkdtemp(), ep.STATE
        ep.STATE = tmp
        phone = ep.DeviceSlot(1, "192.0.2.201:5555")  # adb over TCP: no USB cable the pool could re-attach
        tries = []
        phone.reattach_usb = lambda: tries.append(1) or True
        power = ep.parse_power(self.NEXUS_NOT_CHARGING, self.THERMAL_NO_HAL)
        kept = {}
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                phone.watch_charge(power, kept, 1000.0)
                self.assertEqual((kept["charge"], tries), ("discharging", []))
                phone.watch_charge(power, kept, 1061.0)                               # after the grace: failed at once, no re-attach
                self.assertEqual((kept["charge"], tries), ("failed", []))
                phone.watch_charge(power, kept, 2000.0)
                self.assertEqual(tries, [])
            log = out.getvalue()
            self.assertIn("it is on the network, so the pool cannot re-attach a cable: check its charger", log)
            self.assertIn("needs a person (check its charger and cable)", log)
            self.assertNotIn("re-attached its USB", log)
        finally:
            ep.STATE = old_state
            shutil.rmtree(tmp)

    def test_a_phone_on_the_network_shows_network_as_its_endpoint(self):
        self.assertTrue(ep.network_serial("192.0.2.201:5555"))
        self.assertFalse(ep.network_serial("5VT7N16324000104"))
        self.assertFalse(ep.network_serial("emulator-5554"))
        phones = [{"serial": "192.0.2.201:5555", "state": "device", "level": 40, "cooling": "battery 40 %", "charging": False, "charge": "failed"},
                  {"serial": "5VT7N16324000104", "state": "device", "level": 90, "cooling": None, "charging": True, "charge": "ok"}]
        rows = svc.phone_nodes("coord", phones, False, 0)
        self.assertEqual([r["url"] for r in rows], ["network", "usb"])
        self.assertIn("check its charger and cable", rows[0]["note"])
        self.assertNotIn("re-attaches", rows[0]["note"])

    def test_a_resting_phone_says_charging_or_discharging_else_busy_or_idle(self):
        phones = [{"serial": "A", "state": "device", "level": 60, "cooling": "battery 49 %", "charging": True, "charge": "ok"},
                  {"serial": "B", "state": "device", "level": 60, "cooling": "battery 60 %, plugged in but not charging",
                   "charging": False, "charge": "discharging"},
                  {"serial": "C", "state": "device", "level": 97, "cooling": None, "charging": True, "charge": "ok"},
                  {"serial": "D", "state": "device", "level": 40, "cooling": "battery 40 %", "charging": False, "charge": "failed"}]
        rows = svc.phone_nodes("coord", phones, False, 0)
        self.assertEqual([r["phase"] for r in rows], ["CHARGING", "DISCHARGING", None, "DISCHARGING"])
        self.assertIn(">CHARGING<", svc.status_badge(rows[0]))
        self.assertIn(">DISCHARGING<", svc.status_badge(rows[1]))
        self.assertIn(">IDLE<", svc.status_badge(rows[2]))
        self.assertIn(">BUSY<", svc.status_badge(svc.phone_nodes("coord", phones[2:3], True, 0)[0]))
        self.assertIn("unplug it and plug it in again", rows[3]["note"])
        page = svc.render_ui_html({"nodes": rows})
        self.assertIn("badge-charging", page)
        self.assertIn("badge-discharging", page)

    def test_the_runner_notes_which_slots_run_a_test(self):
        tmp, old_state = tempfile.mkdtemp(), ep.STATE
        ep.STATE = tmp
        try:
            local, remote = FakeSlot(2), FakeSlot(0)
            remote.worker = object()                                         # a worker's slot: its own host counts it
            with ep.running(local, "C/t1"), ep.running(remote, "C/t2"):
                with open(ep.running_file(), encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["slots"], {"2": "C/t1"})
            with open(ep.running_file(), encoding="utf-8") as f:
                self.assertEqual(json.load(f)["slots"], {})
        finally:
            ep.STATE = old_state
            shutil.rmtree(tmp)

    def test_a_busy_host_shows_at_least_one_running(self):
        self.assertEqual(svc.shown_running(0, True, 3), 1)
        self.assertEqual(svc.shown_running(2, True, 3), 2)
        self.assertEqual(svc.shown_running(None, True, 3), 1)                 # an older worker that does not say, while busy
        self.assertEqual(svc.shown_running(0, False, 3), 0)
        self.assertIsNone(svc.shown_running(None, False, 3))
        self.assertEqual(svc.shown_running(0, True, 0), 0)                   # a coordinator without emulators of its own

    def test_each_node_shows_how_many_of_its_slots_run_a_test(self):
        tmp, old_state = tempfile.mkdtemp(), ep.STATE
        old_cfg = (svc.CONFIG["size"], list(svc.CONFIG["devices"]), svc.CONFIG["dispatch_hosts"])
        old_status, old_run = svc.phones_status, svc._state["run"]
        ep.STATE = tmp
        svc.CONFIG["size"], svc.CONFIG["devices"], svc.CONFIG["dispatch_hosts"] = 6, ["5VT7N16324000104"], ""
        try:
            with open(ep.running_file(), "w", encoding="utf-8") as f:
                json.dump({"slots": {"0": "C/a", "3": "C/b", "4": "C/c", "6": "C/d"}}, f)
            self.assertEqual(svc.running_counts(), (0, {"5VT7N16324000104": False}))   # no run going: a stale file says nothing
            svc._state["run"] = "0123456789ab"
            self.assertEqual(svc.running_counts(), (3, {"5VT7N16324000104": True}))
            svc.phones_status = lambda ttl=30.0: [{"serial": "5VT7N16324000104", "model": "Nexus 6P", "state": "device", "level": 97,
                                                   "cooling": None, "running": True}]
            state = svc.build_ui_state()
            self.assertEqual((state["nodes"][0]["running"], state["nodes"][0]["size"]), (3, 6))
            self.assertEqual((state["nodes"][1]["running"], state["nodes"][1]["busy"]), (1, True))
            page = svc.render_ui_html(state)
            # counted against what the host's memory guard allows now, which depends on the machine running the test
            for node, started in ((state["nodes"][0], "3 "), (state["nodes"][1], "1 ")):
                self.assertTrue(svc.running_text(node).startswith(started), svc.running_text(node))
                self.assertIn(svc.running_text(node), page)
            self.assertEqual(svc.running_text({"size": 3, "running": None}), "")            # an older worker does not say
            self.assertEqual(svc.running_text({"size": 3, "running": 2, "ok": False}), "")
            self.assertEqual(svc.running_text({"size": 0, "running": 0, "busy": True}), "")  # no "0 of 0 running"
            # the capacity is what can run now; a held-back slot shows as "(auto -N)" and the running line counts against what can run
            self.assertEqual(svc.running_text({"size": 4, "allowed": 2, "running": 0}), "0 of 2 running")
            self.assertEqual(svc.running_text({"size": 4, "allowed": 2, "running": 3}), "3 running")
            cell = svc.capacity_cell({"size": 4, "allowed": 2, "running": 0})
            self.assertTrue(cell.startswith("2 <span") and "(auto -2)" in cell and "allowed" not in cell)
            self.assertNotIn("auto -", svc.capacity_cell({"size": 3, "allowed": 3, "running": 0}))
            with open(ep.running_file(), "w", encoding="utf-8") as f:
                json.dump({"slots": {}}, f)                                  # the run builds the APKs or boots: no test this second
            self.assertEqual(svc.build_ui_state()["nodes"][0]["running"], 1)
        finally:
            ep.STATE = old_state
            svc.CONFIG["size"], svc.CONFIG["devices"], svc.CONFIG["dispatch_hosts"] = old_cfg
            svc.phones_status, svc._state["run"] = old_status, old_run
            shutil.rmtree(tmp)

    def test_the_phones_metrics_name_the_failed_ones(self):
        text = svc.phone_metrics([("coord", {"serial": "5VT7N16324000104", "model": "Nexus 6P", "state": "device", "level": 40,
                                               "cooling": "x", "charge": "failed"}),
                                  ("worker-b", {"serial": "59180DLCH008M3", "model": 'Pixel "10"', "state": "device", "level": 80,
                                              "cooling": None, "charge": "ok"})], now=1700000000)
        self.assertIn('df_android_pool_phone_charge_failed{host="coord",serial="5VT7N16324000104",model="Nexus 6P"} 1', text)
        self.assertIn('df_android_pool_phone_not_charging{host="coord",serial="5VT7N16324000104",model="Nexus 6P"} 1', text)
        self.assertIn('df_android_pool_phone_charge_failed{host="worker-b",serial="59180DLCH008M3",model="Pixel _10_"} 0', text)
        self.assertIn('df_android_pool_phone_battery_percent{host="worker-b",serial="59180DLCH008M3",model="Pixel _10_"} 80', text)
        self.assertTrue(text.endswith("df_android_pool_phones_updated_seconds 1700000000\n"))
        tmp = tempfile.mkdtemp()
        try:
            svc.write_metrics(os.path.join(tmp, "p.prom"), text)
            self.assertEqual(oct(os.stat(os.path.join(tmp, "p.prom")).st_mode & 0o777), "0o644")
        finally:
            shutil.rmtree(tmp)

    def test_a_phones_cool_down_outlives_the_run(self):
        tmp, old_state, old_adb = tempfile.mkdtemp(), ep.STATE, ep.adb
        level = {"v": 49}
        ep.STATE = tmp
        ep.adb = lambda serial, args, timeout=30, check=False: (0, self.BATTERY_6P.replace("level: 49", f"level: {level['v']}")
                                                                    if args[-1] == "battery" else self.THERMAL_NO_HAL)
        try:
            self.assertIn("battery 49 %", ep.DeviceSlot(3, "ABC123").cooling())
            level["v"] = 60
            phone = ep.DeviceSlot(3, "ABC123")                              # the next run: still resting at 60 %
            self.assertIn("battery 60 %", phone.cooling(now=1000.0))
            level["v"] = 81
            self.assertIn("battery 60 %", phone.cooling(now=1010.0))        # read at most every phone_check_every s
            self.assertIsNone(phone.cooling(now=1100.0))
            level["v"] = 60
            self.assertIsNone(ep.DeviceSlot(3, "ABC123").cooling())         # charged once: 60 % is fine again
        finally:
            ep.STATE, ep.adb = old_state, old_adb
            shutil.rmtree(tmp)

    def test_a_cooling_phone_takes_no_tests_until_it_charged(self):
        emu, phone = FakeSlot(0), FakeSlot(1)
        phone.device = True
        answers = ["battery 49 %"] * 3
        phone.cooling = lambda: answers.pop(0) if answers else None
        lines = []
        sched = ep.Scheduler([emu, phone], [f"C/t{i}" for i in range(40)], {}, log=lines.append, cool_every=0.02)
        final = sched.run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertTrue(emu.ran and phone.ran)
        self.assertGreater(len(emu.ran), len(phone.ran))
        self.assertTrue(any("pool 2: cooling down (battery 49 %)" in ln for ln in lines), lines)
        self.assertTrue(any("pool 2: charged and cool again" in ln for ln in lines), lines)

    def test_a_phone_that_never_cools_leaves_its_tests_to_the_others(self):
        emu, phone = FakeSlot(0), FakeSlot(1)
        phone.cooling = lambda: "battery 10 %"
        final = ep.Scheduler([emu, phone], [f"C/t{i}" for i in range(5)], {}, log=quiet, cool_every=0.01).run()
        self.assertEqual(len(final), 5)
        self.assertEqual(phone.ran, [])

    def test_the_coordinator_sees_a_workers_cooling_phone(self):
        w = pw.Worker("trk", "https://x", None, log=quiet)
        w.size, w.devices = 2, 1
        emu, phone = pw.RemoteSlot(w, 0), pw.RemoteSlot(w, 1)
        w.slots_state = {"0": "up", "1": "cooling battery 49 %; tests again at 80 % and 37 °C"}
        self.assertIsNone(emu.cooling())
        self.assertEqual(phone.cooling(), "battery 49 %; tests again at 80 % and 37 °C")
        w.slots_state["1"] = "busy"
        self.assertIsNone(phone.cooling())

    def test_the_dashboard_counts_and_lists_this_macs_phones(self):
        old_devices, old_dispatch, old_status = list(svc.CONFIG["devices"]), svc.CONFIG["dispatch_hosts"], svc.phones_status
        svc.CONFIG["devices"], svc.CONFIG["dispatch_hosts"] = ["5VT7N16324000104"], ""
        svc.phones_status = lambda ttl=30.0: [{"serial": "5VT7N16324000104", "model": "Nexus 6P", "state": "device", "level": 97,
                                               "temp": 30.5, "cooling": None}]
        try:
            state = svc.build_ui_state()
            phone = state["nodes"][1]
            self.assertEqual((phone["label"], phone["url"], phone["size"], phone["allowed"], phone["ok"]),
                             (f"{svc.CONFIG['label']} Nexus 6P (5VT7N16324000104)", "usb", 1, 1, True))
            self.assertEqual(state["pool"]["total_size"], svc.CONFIG["size"] + 1)
            page = svc.render_ui_html(state)
            self.assertIn("Nexus 6P (5VT7N16324000104)", page)
            self.assertIn("battery 97 %, 30.5 °C", page)
        finally:
            svc.CONFIG["devices"], svc.CONFIG["dispatch_hosts"], svc.phones_status = old_devices, old_dispatch, old_status
        rows = svc.phone_nodes("trk", [{"serial": "X", "state": "device", "level": 40, "cooling": "battery 40 %"},
                                       {"serial": "Y", "state": "unauthorized"}], False, 0)
        self.assertEqual([(r["ok"], r["allowed"]) for r in rows], [(True, 0), (False, 0)])
        self.assertEqual(rows[0]["note"], "battery 40 %; cooling down (battery 40 %)")
        self.assertEqual(rows[1]["note"], "USB debugging not authorized for the pool")

class PowerLinkTests(unittest.TestCase):
    """The power link (README "Power link"): a worker whose linked phone rests gets no new tests. No assertion depends on a sleep:
    where a worker must take a test, the local emulator waits for it (an event, with a generous timeout) so the queue is not drained."""

    SERIAL = "192.0.2.201:5555"

    def slots(self, rest, serial=SERIAL, wait_for_worker=False):
        emu, phone = FakeSlot(0), FakeSlot(1)
        phone.device, phone.serial, phone.cooling = True, serial, rest
        worker = [FakeSlot(i) for i in range(2)]
        for s in worker:
            s.host, s.name = "phone-host", f"phone-host pool {s.index + 1}"
        if wait_for_worker:
            got = threading.Event()
            for s in worker:
                inner = s.run
                s.run = lambda test, timeout, inner=inner: (got.set(), inner(test, timeout))[1]
            emu_run = emu.run
            emu.run = lambda test, timeout: (got.wait(10), emu_run(test, timeout))[1]
        return emu, phone, worker

    def run_with(self, phone_cooling, links=None, tests=30, serial=SERIAL, wait_for_worker=False):
        emu, phone, worker = self.slots(phone_cooling, serial, wait_for_worker)
        lines = []
        links = {"phone-host": self.SERIAL} if links is None else links
        sched = ep.Scheduler([emu, phone] + worker, [f"C/t{i}" for i in range(tests)], {}, log=lines.append, cool_every=0.01,
                             power_links=links)
        final = sched.run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        return emu, phone, worker, lines

    def test_a_worker_gets_no_new_tests_while_its_phone_rests_charging_or_discharging(self):
        for why in ("battery 49 %", "battery 60 %, plugged in but not charging"):  # CHARGING and DISCHARGING phases: one rest
            _, phone, worker, lines = self.run_with(lambda why=why: why)
            self.assertEqual(phone.ran, [])
            self.assertEqual(worker[0].ran + worker[1].ran, [], why)   # also at the very start: the link reads the phone itself
            self.assertTrue(any(f"phone-host: no new tests while phone 192.0.2.201:5555 rests ({why})" in ln for ln in lines), lines)

    def test_a_running_test_finishes_and_the_worker_takes_tests_when_the_phone_is_back_on_duty(self):
        state = {"why": None}
        emu, phone, worker = self.slots(lambda: state["why"])
        started, rest_on, rest_done = threading.Event(), threading.Event(), threading.Event()
        lines, lock = [], threading.Lock()

        def log(line):
            with lock:
                lines.append(line)

        def logged(text):
            with lock:
                return any(text in ln for ln in lines)

        def count():
            return len(worker[0].ran) + len(worker[1].ran)

        def until(condition, what):
            deadline = time.time() + 5
            while not condition():
                self.assertLess(time.time(), deadline, what)
                time.sleep(0.005)
        original = worker[0].run
        slow_done = []

        def slow(test, timeout):
            if not slow_done:                     # the first test of worker 1: runs while the phone starts to rest
                slow_done.append(test)
                started.set()
                rest_on.wait(10)
                return original(test, timeout)
            return original(test, timeout)
        worker[0].run = slow
        emu_run = emu.run
        emu.run = lambda test, timeout: (rest_done.wait(10), emu_run(test, timeout))[1]   # keeps the queue non-empty
        sched = ep.Scheduler([emu, phone] + worker, [f"C/t{i}" for i in range(40)], {}, log=log, cool_every=0.01,
                             power_links={"phone-host": self.SERIAL})
        result = {}

        def drive():
            try:
                self.assertTrue(started.wait(10))
                state["why"] = "battery 45 %"
                until(lambda: ep.slot_key(phone) in sched.resting, "the phone never rested")   # its own thread has noticed
                rest_on.set()                     # only now may the running test finish
                until(lambda: logged("no new tests while phone 192.0.2.201:5555 rests (battery 45 %)"), "never withheld")
                until(lambda: len(sched.power_held) == 2, "both worker slots were not withheld")   # the running test has finished
                self.assertEqual(len(worker[0].ran), 1)
                before = count()
                time.sleep(0.2)                   # only to give a wrong implementation the chance to show itself
                result["grew"] = count() - before
                state["why"] = None
                until(lambda: logged("is back on duty"), "never back on duty")
                until(lambda: count() > before, "no new test after the rest")
            except AssertionError as error:
                result["error"] = error
            finally:
                rest_done.set()
        t = threading.Thread(target=drive)
        t.start()
        final = sched.run()
        t.join()
        self.assertNotIn("error", result, result.get("error"))
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual(result["grew"], 0)       # the finishing test was counted before; nothing new while resting

    def test_without_a_link_the_worker_takes_tests_as_before(self):
        _, phone, worker, lines = self.run_with(lambda: "battery 49 %", links={}, wait_for_worker=True)
        self.assertEqual(phone.ran, [])
        self.assertTrue(worker[0].ran or worker[1].ran)
        self.assertFalse(any("no new tests while phone" in ln for ln in lines))

    def test_an_unknown_or_down_phone_withholds_nothing_and_says_so_once(self):
        _, _, worker, lines = self.run_with(lambda: "battery 49 %", serial="OTHER", wait_for_worker=True)  # the serial is no slot here
        self.assertTrue(worker[0].ran or worker[1].ran)
        self.assertEqual(sum("phone not usable in this run" in ln for ln in lines), 1, lines)
        # a phone that is down (offline) does not hold the worker either (decided directly: no thread is involved)
        emu, phone, worker = self.slots(lambda: "battery 49 %")
        sched = ep.Scheduler([emu, phone] + worker, ["C/t0"], {}, log=quiet, cool_every=0.01, power_links={"phone-host": self.SERIAL})
        self.assertTrue(sched._power_rest(worker[0]))      # the phone is up and rests: withheld, read by the link itself
        sched.health[ep.slot_key(phone)] = "down offline"
        self.assertFalse(sched._power_rest(worker[0]))     # the phone is down: the worker is not held (and the hold is released)
        self.assertEqual(sched.power_held, {})

    def test_an_unreadable_phone_withholds_nothing(self):
        def broken():
            raise OSError("adb died")
        _, _, worker, _ = self.run_with(broken, wait_for_worker=True)
        self.assertTrue(worker[0].ran or worker[1].ran)

    def test_the_dashboard_health_and_metrics_say_the_worker_rests(self):
        phones = [{"serial": "192.0.2.201:5555", "model": "Pixel 10 Pro", "state": "device", "level": 45, "temp": 31.0,
                   "cooling": "battery 45 %", "charging": False, "charge": "discharging"}]
        view = svc.power_links_view({"phone-host": "192.0.2.201:5555", "ghost": "NOPE"}, phones)
        self.assertTrue(view["phone-host"]["withheld"])
        self.assertEqual(view["phone-host"]["phase"], "DISCHARGING")
        self.assertEqual(view["phone-host"]["reason"], "no new tests while phone 192.0.2.201:5555 rests (DISCHARGING, battery 45 %, 31.0 °C)")
        self.assertFalse(view["ghost"]["withheld"])                                  # unknown phone: open
        phones[0]["cooling"] = None
        self.assertFalse(svc.power_links_view({"phone-host": "192.0.2.201:5555"}, phones)["phone-host"]["withheld"])
        phones[0].update(cooling="x", level=None)                                     # battery unreadable: open
        self.assertFalse(svc.power_links_view({"phone-host": "192.0.2.201:5555"}, phones)["phone-host"]["withheld"])
        phones[0].update(level=45, cooling="battery 45 %")
        workers = svc.annotate_workers([{"label": "phone-host", "ok": True}, {"label": "other", "ok": True}], {"phone-host": "192.0.2.201:5555"}, phones)
        self.assertTrue(workers[0]["power"]["withheld"])
        self.assertNotIn("power", workers[1])
        text = svc.phone_metrics([("coord", phones[0])], now=1, links={"phone-host": "192.0.2.201:5555"})
        self.assertIn('df_android_pool_worker_power_withheld{worker="phone-host",phone="192.0.2.201:5555"} 1', text)
        row = {"label": "phone-host", "ok": True, "size": 3, "allowed": 3, "busy": False, "phase": "RESTING", "note": view["phone-host"]["reason"],
               "memory": {"free_pct": 50, "pressure": "normal"}}
        self.assertIn("RESTING (phone)", svc.status_badge(row))
        self.assertIn("no new tests while phone", svc.render_ui_html({"nodes": [row]}))

    def test_the_config_key_parses_from_file_and_from_the_environment(self):
        import pool_config
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "pool.conf.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"power_links": {"phone-host": "192.0.2.201:5555"}}, f)
            self.assertEqual(pool_config.load({"DF_ANDROID_CONFIG": path, "DF_ANDROID_STATE_DIR": tmp})["power_links"], {"phone-host": "192.0.2.201:5555"})
            env = {"DF_ANDROID_STATE_DIR": tmp, "DF_ANDROID_POWER_LINKS": '{"w": "S1"}'}
            self.assertEqual(pool_config.load(env)["power_links"], {"w": "S1"})
            self.assertEqual(pool_config.load({"DF_ANDROID_STATE_DIR": tmp})["power_links"], {})
            with self.assertRaises(pool_config.ConfigError):
                pool_config.load({"DF_ANDROID_STATE_DIR": tmp, "DF_ANDROID_POWER_LINKS": "[1]"})
            shipped = os.path.join(HERE, "fixtures", "coordinator.conf.json")
            self.assertEqual(pool_config.load({"DF_ANDROID_CONFIG": shipped, "DF_ANDROID_STATE_DIR": tmp})["power_links"], {"phone-host": "192.0.2.201:5555"})
        finally:
            shutil.rmtree(tmp)


class PausedPhone(ep.DeviceSlot):
    """A real DeviceSlot whose test run is faked, so a pause meets the real cool-down, rest, wake and kill code."""

    def __init__(self, index, serial, seconds=0.02, started=None, release=None):
        super().__init__(index, serial)
        self.ran, self.seconds, self.started, self.release = [], seconds, started, release
        self.target = "com.example.app"

    def run(self, test, timeout):
        self.ran.append(test)
        if self.started:
            self.started.set()
        if self.release:
            self.release.wait(10)
        time.sleep(self.seconds)
        return "passed", self.seconds, ""


class PauseTests(unittest.TestCase):
    """A timed pause of a phone (README "Pausing a phone")."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_state, self.old_adb, self.old_cfg = ep.STATE, ep.adb, dict(ep.CFG)
        ep.STATE = self.tmp
        self.calls = []
        self.answers = {("devices",): "List of devices attached\nPHONE1\tdevice usb:1 model:Pixel_10\n",
                        ("shell", "getprop", "sys.boot_completed"): "1\n",
                        ("shell", "pm", "path"): "package:/system/framework/framework-res.apk\n",
                        ("shell", "pm", "list", "instrumentation"):
                            "instrumentation:com.example.app.test/androidx.test.runner.AndroidJUnitRunner (target=com.example.app)\n"}
        ep.adb = lambda serial, args, timeout=30, check=False: (
            self.calls.append((serial, tuple(args))) or (0, next((v for k, v in self.answers.items() if tuple(args[:len(k)]) == k), "")))
        ep.CFG.update(usb_devices=["PHONE1"], phone_check_every=0.0)

    def tearDown(self):
        ep.STATE, ep.adb = self.old_state, self.old_adb
        ep.CFG.clear()
        ep.CFG.update(self.old_cfg)
        shutil.rmtree(self.tmp)

    def changes(self):
        """The adb commands that are not reads (devices, getprop, dumpsys): what a pause must keep from the phone."""
        return [c for c in self.calls if c[1][0] != "devices" and c[1][:2] != ("shell", "dumpsys") and c[1][:2] != ("shell", "getprop")]

    def pause_for(self, seconds, serial="PHONE1", reason="soak test"):
        entry = ep.set_pause(serial, 1, reason, "me")
        entry["until"] = time.time() + seconds  # shorter than the minimum, for the scheduler tests
        with open(ep.pauses_file(), "w") as f:
            json.dump({serial: entry}, f)

    def test_a_pause_has_a_default_a_maximum_and_a_reason(self):
        entry = ep.set_pause("PHONE1", None, "manual soak\n test", "owner", now=1000.0)
        self.assertEqual(entry["until"], 1000.0 + 60 * 60)
        self.assertEqual(entry["reason"], "manual soak  test")
        self.assertEqual(ep.pause_view(entry), {"until": "1970-01-01T01:16:40Z", "reason": "manual soak  test", "by": "owner"})
        self.assertEqual(ep.set_pause("PHONE1", 1440, "", "", now=1000.0)["until"], 1000.0 + 86400)  # 24 h is the limit
        for minutes, why in ((1441, "too-long"), (0, "invalid-minutes"), (-5, "invalid-minutes"), ("60", "invalid-minutes"), (True, "invalid-minutes")):
            with self.assertRaises(ValueError) as caught:
                ep.set_pause("PHONE1", minutes)
            self.assertEqual(str(caught.exception), why)
        with self.assertRaises(ValueError):
            ep.set_pause("bad serial;rm", 5)
        with self.assertRaises(ValueError):
            ep.set_pause("PHONE1", 5, "x" * 201)

    def test_a_pause_survives_a_restart_is_owner_only_and_expires(self):
        ep.set_pause("PHONE1", 30, "soak", "owner", now=1000.0)
        self.assertEqual(oct(os.stat(ep.pauses_file()).st_mode & 0o777), "0o600")
        self.assertEqual(ep.pause_of("PHONE1", now=1500.0)["reason"], "soak")  # a new process reads the same file
        self.assertIsNone(ep.pause_of("PHONE1", now=1000.0 + 1800.1))          # past `until`: ignored ...
        with open(ep.pauses_file()) as f:
            self.assertEqual(json.load(f), {})                                  # ... and cleaned from the file
        ep.set_pause("PHONE1", 30, now=1000.0)
        ep.set_pause("PHONE2", 5, now=1000.0)
        self.assertEqual(sorted(ep.load_pauses(now=1400.0)), ["PHONE1"])
        self.assertTrue(ep.clear_pause("PHONE1", now=1400.0))
        self.assertFalse(ep.clear_pause("PHONE1", now=1400.0))
        with open(ep.pauses_file(), "w") as f:
            f.write("not json")
        self.assertEqual(ep.load_pauses(), {})                                  # a damaged file is no pause, never a crash

    def test_the_pool_sends_a_paused_phone_nothing(self):
        phone = PausedPhone(0, "PHONE1")
        ep.set_pause("PHONE1", 5)
        self.assertIn("paused until", phone.cooling())
        self.assertFalse(phone.rest())
        phone.wake()
        phone.kill()
        phone.park()
        with self.assertRaises(RuntimeError):
            phone.boot()
        ok, why = phone.recover()
        self.assertFalse(ok)
        self.assertIn("paused until", why)
        ep.end_of_run(phone)
        # not one change: no install, pm clear, force-stop, svc power, KEYCODE_SLEEP or settings; only the battery and thermal reads
        self.assertEqual(self.changes(), [])
        self.assertTrue(any(c[1][:3] == ("shell", "dumpsys", "battery") for c in self.calls))

    def test_a_paused_phone_joins_a_run_left_alone_and_takes_no_tests(self):
        phone = PausedPhone(1, "PHONE1")
        self.pause_for(5)
        up = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ready = ep.ready_pool(0, ["a.apk", "t.apk"], self.tmp, on_ready=up.append, devices=[phone])
        self.assertEqual(ready, [phone])
        self.assertIn("left alone", out.getvalue())
        self.assertEqual(self.calls, [])
        emu = FakeSlot(0)
        lines = []
        final = ep.Scheduler([emu, phone], [f"C/t{i}" for i in range(6)], {}, log=lines.append, cool_every=0.01).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual(phone.ran, [])
        self.assertEqual(len(emu.ran), 6)
        self.assertEqual(self.changes(), [])
        self.assertTrue(any("pool 2 (phone): cooling down (paused until" in ln for ln in lines), lines)

    def test_a_running_test_finishes_then_the_phone_leaves_and_comes_back_checked(self):
        started, release = threading.Event(), threading.Event()
        phone = PausedPhone(1, "PHONE1", started=started, release=release)
        phone.apks, phone.pending_ready = ["a.apk", "t.apk"], False
        emu = FakeSlot(0)
        lines, tests = [], [f"C/t{i}" for i in range(12)]

        def emu_run(test, timeout):
            time.sleep(0.05)
            if test == "C/t11":  # keep the run open until the phone is back (a fixed 12 x 50 ms could end before the 0.6 s pause does)
                deadline = time.time() + 20
                while time.time() < deadline and not any("charged and cool again" in ln for ln in list(lines)):
                    time.sleep(0.02)
            emu.ran.append(test)
            return "passed", 0.05, ""
        emu.run = emu_run
        sched = ep.Scheduler([emu, phone], tests, {}, log=lines.append, cool_every=0.01)
        result = {}
        thread = threading.Thread(target=lambda: result.update(sched.run()))
        thread.start()
        self.assertTrue(started.wait(10))
        self.pause_for(0.6)  # the phone is mid-test
        release.set()
        thread.join(30)
        self.assertEqual(len(result), 12)
        self.assertTrue(all(s == "passed" for s, _, _ in result.values()))
        self.assertGreaterEqual(len(phone.ran), 1)       # its running test was not killed ...
        self.assertTrue(any("cooling down (paused until" in ln for ln in lines), lines)  # ... then it left
        self.assertTrue(any("charged and cool again" in ln for ln in lines), lines)       # the pause ended by itself
        installs = [c for c in self.calls if c[1][:1] == ("install",)]
        self.assertTrue(installs, self.calls)             # checked like after a cool-down: the APKs are installed again
        self.assertIn(("PHONE1", ("uninstall", "com.example.app")), self.calls)

    def test_a_paused_phone_keeps_its_power_watch_and_a_charging_fault_is_not_hidden(self):
        nexus = ep.parse_power(PhoneTests.NEXUS_NOT_CHARGING, PhoneTests.THERMAL_NO_HAL)
        phone = PausedPhone(0, "PHONE1")
        phone.power = lambda: nexus
        reattached = []
        phone.reattach_usb = lambda: reattached.append(1) or True
        ep.set_pause("PHONE1", 1440, "soak", "me", now=1000.0)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            why = phone.cooling(now=1010.0)
            self.assertIn("paused until", why)
            self.assertIn("plugged in but not charging", why)          # the cool-down's reason is still known, with the pause's
            self.assertEqual(phone._load_state()["charge"], "discharging")  # recorded: metrics and health see it
            phone.cooling(now=1010.0 + 3600)                              # an hour later (long past the grace)
        self.assertEqual(phone._load_state()["charge"], "failed")         # the alert's state is reached during the pause ...
        self.assertEqual(reattached, [])                                  # ... without touching the phone's USB
        self.assertIn("while paused", out.getvalue())
        self.assertEqual(self.changes(), [])
        self.assertEqual(phone.rest(), False)                             # and no screen action

    def test_resume_ends_the_pause_at_once(self):
        phone = PausedPhone(0, "PHONE1")
        ep.set_pause("PHONE1", 60)
        self.assertIn("paused", phone.cooling())
        self.assertTrue(ep.clear_pause("PHONE1"))
        self.assertIsNone(phone.cooling())  # not read again within phone_check_every: the first check after a pause is a real one
        self.assertTrue(self.calls)         # power() was read: the normal cool-down check

    def test_the_cli_pauses_resumes_and_lists(self):
        def cli(*args):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = ep.main(list(args))
            return code, out.getvalue()
        os.environ["SUDO_USER"] = "alice"
        try:
            code, text = cli("pause", "PHONE1", "--minutes", "30", "--reason", "manual soak")
        finally:
            del os.environ["SUDO_USER"]
        self.assertEqual(code, 0, text)
        self.assertIn("paused until", text)
        entry = ep.pause_of("PHONE1")
        self.assertEqual((entry["reason"], entry["by"]), ("manual soak", "cli:alice"))
        self.assertIn("PHONE1 paused until", cli("paused")[1])
        self.assertIn("manual soak", cli("paused")[1])
        self.assertEqual(cli("pause", "PHONE1", "--minutes", "1441")[0], 2)
        self.assertEqual(cli("pause", "NOPE")[0], 1)
        code, text = cli("pause", "emulator-5600")
        self.assertEqual(code, 1)
        self.assertIn("emulator", text)
        self.assertEqual(cli("resume", "PHONE1")[0], 0)
        self.assertIsNone(ep.pause_of("PHONE1"))
        self.assertIn("no phone is paused", cli("paused")[1])
        self.assertIn("was not paused", cli("resume", "PHONE1")[1])
        self.assertEqual(self.calls, [])  # the CLI never touches adb

    def test_status_lists_a_paused_phone_without_reading_it(self):
        ep.set_pause("PHONE1", 10, "soak")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ep.main(["status"])
        self.assertIn("PHONE1 device phone Pixel 10 cooling down (paused until", out.getvalue())
        self.assertEqual(self.changes(), [])

    def test_the_service_reports_a_pause_and_reads_nothing_from_the_phone(self):
        old = list(svc.CONFIG["devices"])
        svc.CONFIG["devices"] = ["PHONE1"]
        try:
            ep.set_pause("PHONE1", 20, "soak", "cli:alice")
            rows = svc.read_phones(watch=True)
            self.assertEqual(rows[0]["paused"]["reason"], "soak")
            self.assertEqual(rows[0]["paused"]["by"], "cli:alice")
            self.assertEqual(self.changes(), [])
            node = svc.phone_nodes("coord", [{**rows[0], "state": "device"}], False, 0)[0]
            self.assertEqual((node["phase"], node["allowed"]), ("PAUSED", 0))
            self.assertIn("PAUSED until", node["note"])
            self.assertIn("(soak)", node["note"])
            self.assertIn(">PAUSED<", svc.status_badge(node))
            text = svc.phone_metrics([("coord", rows[0])], now=1)
            self.assertIn('df_android_pool_phone_paused{host="coord",serial="PHONE1",model=""} 1', text)
        finally:
            svc.CONFIG["devices"] = old

    def test_a_workers_paused_phone_is_a_resting_slot_in_its_session(self):
        phone = PausedPhone(2, "PHONE1")
        phone.cool_checked = 0.0
        session = ep.Session.__new__(ep.Session)
        session.states, session.dir, session.lock, session.apks = {"2": "up"}, self.tmp, threading.Lock(), None
        session.apks_ready = threading.Event()
        ep.set_pause("PHONE1", 5)
        with contextlib.redirect_stdout(io.StringIO()):
            session.check_phone(phone)
        self.assertTrue(session.states["2"].startswith("cooling paused until"), session.states)
        ep.clear_pause("PHONE1")
        with contextlib.redirect_stdout(io.StringIO()):
            session.check_phone(phone)
        self.assertTrue(session.states["2"].startswith("cooling paused until"))  # the APKs have not arrived: it stays resting
        session.apks, session.apks_ready = ["a.apk", "t.apk"], threading.Event()
        session.apks_ready.set()
        with contextlib.redirect_stdout(io.StringIO()):
            session.check_phone(phone)
        self.assertEqual(session.states["2"], "up")
        self.assertIn(("PHONE1", ("uninstall", "com.example.app")), self.calls)


class NodePauseTests(unittest.TestCase):
    """A person's pause of a node (README "Pausing a node"): the Scheduler gives a paused worker's (or the coordinator's own) emulators no
    new test, a running test finishes, and the node takes tests again when the pause ends. No assertion depends on a sleep."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_state = ep.STATE
        ep.STATE = self.tmp

    def tearDown(self):
        ep.STATE = self.old_state
        shutil.rmtree(self.tmp)

    def pause(self, node, seconds=3600):
        entry = ep.set_pause(ep.node_key(node), 1, "soak", "boss")
        entry["until"] = time.time() + seconds
        data = ep._read_pauses()
        data[ep.node_key(node)] = entry
        ep._write_pauses(data)

    def slots(self, worker_host="w1"):
        local, worker = FakeSlot(0), FakeSlot(0)
        local.name = "local pool 1"
        worker.host, worker.name = worker_host, f"{worker_host} pool 1"
        return local, worker

    def test_a_paused_worker_takes_no_tests_and_the_run_goes_on_over_the_others(self):
        local, worker = self.slots()
        self.pause("w1")
        lines = []
        final = ep.Scheduler([local, worker], [f"C/t{i}" for i in range(8)], {}, log=lines.append, cool_every=0.01, node_pause=ep.pause_of).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual(worker.ran, [])
        self.assertEqual(len(local.ran), 8)
        self.assertEqual([ln for ln in lines if "paused by the dashboard" in ln].__len__(), 1)
        self.assertTrue(any(ln.startswith("w1: paused by the dashboard (by boss), no new tests: paused until ") and "(soak)" in ln for ln in lines), lines)

    def test_the_coordinators_own_emulators_pause_as_local_and_its_phones_are_left_alone(self):
        local, worker = self.slots()
        phone = FakeSlot(1)
        phone.device, phone.serial, phone.cooling = True, "PHONE1", lambda: None
        self.pause("local")
        got = threading.Event()
        worker_run = worker.run
        worker.run = lambda test, timeout: (got.set(), worker_run(test, timeout))[1]
        phone_run = phone.run
        phone.run = lambda test, timeout: (got.wait(10), phone_run(test, timeout))[1]
        final = ep.Scheduler([local, phone, worker], [f"C/t{i}" for i in range(8)], {}, log=lambda _: None, cool_every=0.01,
                             node_pause=ep.pause_of).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertEqual(local.ran, [])
        self.assertTrue(worker.ran and phone.ran)   # the phone has its own pause: a node pause does not touch it

    def test_a_running_test_finishes_then_the_node_waits_and_takes_tests_again_when_resumed(self):
        local, worker = self.slots()
        started, release, after = threading.Event(), threading.Event(), threading.Event()
        calls = []
        worker_run = worker.run

        def run_worker(test, timeout):
            calls.append(test)
            if len(calls) == 1:
                started.set()
                release.wait(10)
            else:
                after.set()
            return worker_run(test, timeout)
        worker.run = run_worker
        local_run = local.run
        local.run = lambda test, timeout: (after.wait(10), local_run(test, timeout))[1]  # keeps the queue until the worker has run again
        lines = []
        sched = ep.Scheduler([local, worker], [f"C/t{i}" for i in range(6)], {}, log=lines.append, cool_every=0.01, node_pause=ep.pause_of)
        result = {}
        thread = threading.Thread(target=lambda: result.update(final=sched.run()))
        thread.start()
        self.assertTrue(started.wait(10))
        self.pause("w1")
        release.set()                       # the test it runs now finishes ...
        deadline = time.time() + 10
        while not any("paused by the dashboard" in ln for ln in lines) and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(calls), 1)     # ... and the node takes no other
        self.assertEqual(len(worker.ran), 1)
        self.assertTrue(ep.clear_pause(ep.node_key("w1")))
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertTrue(all(s == "passed" for s, _, _ in result["final"].values()))
        self.assertGreater(len(worker.ran), 1)
        self.assertTrue(any(ln == "w1: resumed: receives tests again" for ln in lines), lines)

    def test_a_pause_with_an_until_ends_by_itself(self):
        local, worker = self.slots()
        got = threading.Event()
        worker_run = worker.run
        worker.run = lambda test, timeout: (got.set(), worker_run(test, timeout))[1]
        local_run = local.run
        local.run = lambda test, timeout: (got.wait(10), local_run(test, timeout))[1]
        self.pause("w1", seconds=0.5)
        lines = []
        final = ep.Scheduler([local, worker], [f"C/t{i}" for i in range(6)], {}, log=lines.append, cool_every=0.01, node_pause=ep.pause_of).run()
        self.assertTrue(all(s == "passed" for s, _, _ in final.values()))
        self.assertTrue(worker.ran)           # only possible once the pause had expired
        self.assertTrue(any("w1: resumed" in ln for ln in lines), lines)

    def test_an_unreadable_pause_withholds_nothing_and_no_callable_means_no_pauses(self):
        local, worker = self.slots()
        self.pause("w1")
        got = threading.Event()
        worker_run = worker.run
        worker.run = lambda test, timeout: (got.set(), worker_run(test, timeout))[1]
        local_run = local.run
        local.run = lambda test, timeout: (got.wait(10), local_run(test, timeout))[1]

        def broken(_key):
            raise OSError("unreadable")
        final = ep.Scheduler([local, worker], ["C/a", "C/b", "C/c"], {}, log=lambda _: None, cool_every=0.01, node_pause=broken).run()
        self.assertTrue(worker.ran and all(s == "passed" for s, _, _ in final.values()))
        local2, worker2 = self.slots()
        ep.Scheduler([local2, worker2], ["C/a", "C/b", "C/c", "C/d"], {}, log=lambda _: None).run()   # node_pause=None: the pause file is not read
        self.assertEqual(len(local2.ran) + len(worker2.ran), 4)

    def test_node_keys_are_checked_like_serials(self):
        self.assertEqual(ep.node_key("worker-b"), "node:worker-b")
        ep.set_pause("node:worker-b", 5, "x", "me", now=1000.0)
        self.assertIsNotNone(ep.pause_of("node:worker-b", now=1100.0))
        for bad in ("node:a b", "node:a/b", "node:" + "x" * 65):
            with self.assertRaises(ValueError):
                ep.set_pause(bad, 5)


class PauseHttp(unittest.TestCase):
    """POST/DELETE /v1/phones/<serial>/pause: roles, errors, and a coordinator forwarding to the worker that holds the phone."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.worker = WorkerProcess(cls.tmp, "w1", DF_ANDROID_USB_DEVICES="WPHONE", ADB="/usr/bin/false")
        cls.old_state, cls.old_home, cls.old_cfg, cls.old_read = ep.STATE, svc.HOME, dict(svc.CONFIG), svc.read_phones
        ep.STATE = os.path.join(cls.tmp, "state")
        svc.HOME = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(svc.HOME, "runs"))
        keys = {"keys": [{"id": "boss", "role": "coordinator", "sha256": hashlib.sha256(b"k-coord").hexdigest()},
                         {"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"k-commit").hexdigest()},
                         {"id": "ci", "role": "branch", "sha256": hashlib.sha256(b"k-branch").hexdigest()},
                         {"id": "dev", "role": "upload", "sha256": hashlib.sha256(b"k-upload").hexdigest()},
                         {"id": "rel", "role": "release", "sha256": hashlib.sha256(b"k-rel").hexdigest()}]}
        write(os.path.join(svc.HOME, "keys.json"), json.dumps(keys))
        write(os.path.join(svc.HOME, "worker-key"), "k-coord\n")
        svc.read_phones = lambda watch: [{"serial": "PHONE1", "model": "Pixel", "state": "device", "level": 90, "temp": 30.0, "cooling": None,
                                          "charging": True, "charge": "ok"}]
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, keys=os.path.join(svc.HOME, "keys.json"), devices=["PHONE1"],
                          dispatch_hosts=f"w1={cls.worker.url}", worker_key_file=os.path.join(svc.HOME, "worker-key"), size=2)
        svc._workers_cache["at"] = 0.0
        cls.server = svc.make_server()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.worker.stop()
        ep.STATE, svc.HOME, svc.read_phones = cls.old_state, cls.old_home, cls.old_read
        svc.CONFIG.clear()
        svc.CONFIG.update(cls.old_cfg)
        svc._workers_cache["at"] = 0.0
        shutil.rmtree(cls.tmp)

    def call(self, method, path, body=None, key="k-coord"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def health_phone(self, host="own"):
        status, body = self.call("GET", "/v1/health", key=None)
        self.assertEqual(status, 200)
        if host == "own":
            return body["pool"]["phones"][0]
        return next(w for w in body["workers"] if w["label"] == host)["phones"][0]

    def test_1_only_the_coordinator_role_may_pause(self):
        for key in ("k-commit", "k-branch", "k-rel"):
            self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 5}, key=key)[0], 403, key)
            self.assertEqual(self.call("DELETE", "/v1/phones/PHONE1/pause", key=key)[0], 403, key)
        self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 5}, key="nope")[0], 401)
        self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 5}, key=None)[0], 401)
        self.assertIsNone(ep.pause_of("PHONE1"))

    def test_1b_the_coordinator_also_takes_the_upload_role_and_records_its_key_id(self):
        status, body = self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 5, "by": "spoofed"}, key="k-upload")
        self.assertEqual((status, body["paused"]["by"]), (200, "dev"))
        self.assertEqual(self.call("DELETE", "/v1/phones/PHONE1/pause", key="k-upload")[0], 200)
        status, body = self.call("POST", "/v1/phones/WPHONE/pause", {"minutes": 5, "by": "spoofed"}, key="k-upload")
        self.assertEqual((status, body["paused"]["by"]), (200, "dev"))   # forwarded with the worker key, the caller's id as `by`
        with open(os.path.join(self.worker.home, "pool", "pauses.json")) as f:
            self.assertEqual(json.load(f)["WPHONE"]["by"], "dev")
        self.assertEqual(self.call("DELETE", "/v1/phones/WPHONE/pause", key="k-upload")[0], 200)

    def test_2_pause_health_and_resume_of_a_phone_of_this_host(self):
        status, body = self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 30, "reason": "manual soak"})
        self.assertEqual(status, 200, body)
        self.assertEqual((body["serial"], body["paused"]["reason"], body["paused"]["by"]), ("PHONE1", "manual soak", "boss"))
        self.assertRegex(body["paused"]["until"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        phone = self.health_phone()
        self.assertEqual(phone["paused"], body["paused"])            # at once, not at the next phone round
        status, body = self.call("DELETE", "/v1/phones/PHONE1/pause")
        self.assertEqual((status, body["was_paused"], body["paused"]), (200, True, None))
        self.assertIsNone(self.health_phone()["paused"])
        self.assertFalse(self.call("DELETE", "/v1/phones/PHONE1/pause")[1]["was_paused"])
        status, body = self.call("POST", "/v1/phones/PHONE1/pause", {})  # the defaults: 60 minutes
        self.assertEqual(status, 200)
        self.call("DELETE", "/v1/phones/PHONE1/pause")

    def test_3_limits_unknown_phones_and_emulators(self):
        self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 1441})[1]["error"], "too-long")
        self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 0})[0], 400)
        self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": "x"})[0], 400)
        self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"reason": 5})[0], 400)
        self.assertEqual(self.call("POST", "/v1/phones/PHONE1/pause", {"reason": "x" * 201})[0], 400)
        self.assertEqual(self.call("POST", "/v1/phones/NOPE9/pause", {"minutes": 5})[0], 404)
        self.assertEqual(self.call("DELETE", "/v1/phones/NOPE9/pause")[0], 404)
        for emulator in ("emulator-5600", "127.0.0.1:5565"):
            status, body = self.call("POST", f"/v1/phones/{emulator}/pause", {"minutes": 5})
            self.assertEqual((status, body["error"]), (400, "not-a-phone"), emulator)
        self.assertEqual(self.call("POST", "/v1/phones/bad;serial/pause", {"minutes": 5})[0], 400)
        self.assertIsNone(ep.pause_of("PHONE1"))

    def test_4_the_coordinator_forwards_a_workers_phone_to_that_worker(self):
        status, body = self.call("POST", "/v1/phones/WPHONE/pause", {"minutes": 15, "reason": "soak on the worker"})
        self.assertEqual(status, 200, body)
        self.assertEqual((body["serial"], body["paused"]["reason"], body["paused"]["by"]), ("WPHONE", "soak on the worker", "boss"))
        self.assertIsNone(ep.pause_of("WPHONE"))  # not paused on the coordinator's own state dir
        with open(os.path.join(self.worker.home, "pool", "pauses.json")) as f:  # but in the worker's
            self.assertEqual(list(json.load(f)), ["WPHONE"])
        svc._workers_cache["at"] = 0.0
        self.assertEqual(self.health_phone("w1")["paused"]["reason"], "soak on the worker")  # in the worker's /v1/health, seen on the coordinator
        status, body = self.call("DELETE", "/v1/phones/WPHONE/pause")
        self.assertEqual((status, body["was_paused"]), (200, True))
        with open(os.path.join(self.worker.home, "pool", "pauses.json")) as f:
            self.assertEqual(json.load(f), {})
        self.assertEqual(self.call("POST", "/v1/phones/WPHONE/pause", {"minutes": 5000})[0], 400)  # the worker refuses it too

    def test_5_the_worker_takes_it_from_the_coordinator_key_only(self):
        w = self.worker
        self.assertEqual(w.call("POST", "/v1/phones/WPHONE/pause", {"minutes": 5}, key="k-commit")[0], 403)
        self.assertEqual(w.call("POST", "/v1/phones/WPHONE/pause", {"minutes": 5}, key="k-upload")[0], 403)  # a worker: the coordinator's key only
        self.assertEqual(w.call("POST", "/v1/phones/WPHONE/pause", {"minutes": 5}, key="k-coord")[0], 200)
        self.assertEqual(w.call("POST", "/v1/phones/emulator-5600/pause", {"minutes": 5}, key="k-coord")[0], 400)
        self.assertEqual(w.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 5}, key="k-coord")[0], 404)  # the coordinator's phone, not its
        self.assertEqual(w.call("DELETE", "/v1/phones/WPHONE/pause", key="k-coord")[0], 200)

    def ui_node(self, label):
        status, state = self.call("GET", "/v1/ui-state", key=None)
        self.assertEqual(status, 200)
        return state, next(n for n in state["nodes"] if n["label"] == label)

    def test_6_a_node_pause_is_authorized_exactly_like_a_phone_pause(self):
        for key in ("k-commit", "k-branch", "k-rel"):
            self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {"minutes": 5}, key=key)[0], 403, key)
            self.assertEqual(self.call("DELETE", "/v1/nodes/w1/pause", key=key)[0], 403, key)
        self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {"minutes": 5}, key="nope")[0], 401)
        self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {"minutes": 5}, key=None)[0], 401)
        self.assertEqual(self.call("DELETE", "/v1/nodes/w1/pause", key=None)[0], 401)
        self.assertIsNone(ep.pause_of(ep.node_key("w1")))
        status, body = self.call("POST", "/v1/nodes/w1/pause", {"minutes": 5, "by": "spoofed"}, key="k-upload")
        self.assertEqual((status, body["paused"]["by"]), (200, "dev"))   # the upload key is taken on the coordinator, its id recorded
        self.assertEqual(self.call("DELETE", "/v1/nodes/w1/pause", key="k-upload")[0], 200)
        w = self.worker   # a worker-mode service has no nodes to pause, and keeps its coordinator-key-only rule
        self.assertEqual(w.call("POST", "/v1/nodes/local/pause", {"minutes": 5}, key="k-upload")[0], 403)
        self.assertEqual(w.call("POST", "/v1/nodes/local/pause", {"minutes": 5}, key="k-coord")[1]["error"], "not-a-coordinator")

    def test_7_pause_and_resume_of_a_worker_and_of_the_coordinators_own_emulators(self):
        status, body = self.call("POST", "/v1/nodes/w1/pause", {"minutes": 30, "reason": "soak"})
        self.assertEqual(status, 200, body)
        self.assertEqual((body["node"], body["paused"]["reason"], body["paused"]["by"]), ("w1", "soak", "boss"))
        svc._workers_cache["at"] = 0.0
        _, health = self.call("GET", "/v1/health", key=None)
        self.assertEqual(next(w for w in health["workers"] if w["label"] == "w1")["paused"], body["paused"])
        self.assertIsNone(health["pool"]["paused"])
        state, node = self.ui_node("w1")
        self.assertEqual((node["phase"], node["allowed"], node["paused"], node["pause_path"]), ("PAUSED", 0, body["paused"], "/v1/nodes/w1/pause"))
        self.assertIn("PAUSED until", node["note"])
        page = svc.render_ui_html(dict(state, auth={"admin": True}))
        self.assertIn('data-path="/v1/nodes/w1/pause" data-label="w1" data-paused="1" onclick="nodePause(this)">Resume</button>', page)
        self.assertIn("badge-paused", page)
        self.assertIn("function nodePause", page)
        status, body = self.call("DELETE", "/v1/nodes/w1/pause")
        self.assertEqual((status, body["was_paused"], body["paused"]), (200, True, None))
        svc._workers_cache["at"] = 0.0
        state, node = self.ui_node("w1")
        self.assertIsNone(node["paused"])
        self.assertNotEqual(node["phase"], "PAUSED")
        self.assertIn('data-paused="0" onclick="nodePause(this)">Pause</button>', svc.render_ui_html(dict(state, auth={"admin": True})))
        self.assertNotIn('nodePause(this)">Pause</button>', svc.render_ui_html(state))  # signed out: no buttons
        self.assertFalse(self.call("DELETE", "/v1/nodes/w1/pause")[1]["was_paused"])
        # the coordinator's own emulators
        self.assertEqual(self.call("POST", "/v1/nodes/local/pause", {"minutes": 5})[0], 200)
        _, health = self.call("GET", "/v1/health", key=None)
        self.assertIsNotNone(health["pool"]["paused"])
        state, node = self.ui_node(f"{svc.CONFIG['label']} (local)")
        self.assertEqual((node["phase"], node["allowed"], node["pause_path"]), ("PAUSED", 0, "/v1/nodes/local/pause"))
        self.assertEqual(self.call("DELETE", "/v1/nodes/local/pause")[0], 200)

    def test_8_a_node_pause_needs_a_known_node_and_sane_values_and_survives_a_restart(self):
        self.assertEqual(self.call("POST", "/v1/nodes/nope/pause", {"minutes": 5})[1]["error"], "unknown-node")
        self.assertEqual(self.call("DELETE", "/v1/nodes/nope/pause")[0], 404)
        self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {"minutes": 1441})[1]["error"], "too-long")
        self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {"minutes": 0})[0], 400)
        self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {"reason": 5})[0], 400)
        self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {"reason": "x" * 201})[0], 400)
        self.assertIsNone(ep.pause_of(ep.node_key("w1")))
        self.assertEqual(self.call("POST", "/v1/nodes/w1/pause", {})[0], 200)     # the defaults: 60 minutes
        self.assertEqual(oct(os.stat(ep.pauses_file()).st_mode & 0o777), "0o600")
        env = dict(os.environ, DF_ANDROID_STATE=ep.STATE)   # a new process (a restart) reads the same file
        out = subprocess.run([sys.executable, os.path.join(SERVICE, "emulator_pool.py"), "paused"], env=env, capture_output=True, text=True, timeout=60).stdout
        self.assertIn("node:w1 paused until", out)
        self.assertEqual(svc.node_pause_view("w1")["by"], "boss")
        self.call("DELETE", "/v1/nodes/w1/pause")

    def test_9_a_phone_row_carries_its_pause_for_the_button(self):
        self.call("POST", "/v1/phones/PHONE1/pause", {"minutes": 5})
        _, phone = self.ui_node(next(n["label"] for n in self.call("GET", "/v1/ui-state", key=None)[1]["nodes"] if n.get("serial") == "PHONE1"))
        self.assertEqual((phone["phase"], phone["pause_path"]), ("PAUSED", "/v1/phones/PHONE1/pause"))
        self.assertIsNotNone(phone["paused"])
        self.call("DELETE", "/v1/phones/PHONE1/pause")


class SessionTests(unittest.TestCase):
    """The worker's side of a session, without HTTP: commands as files, results next to them."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.dir = os.path.join(self.tmp, "session")
        os.makedirs(os.path.join(self.dir, "apks"))
        write(os.path.join(self.dir, "classes.json"), json.dumps({"C": "app.C"}))
        write(os.path.join(self.dir, "apks", "app.apk"), "APP")
        write(os.path.join(self.dir, "apks", "test.apk"), "TEST")
        self.old = dict(ep.CFG)

    def tearDown(self):
        ep.CFG.clear()
        ep.CFG.update(self.old)
        shutil.rmtree(self.tmp)

    def make(self, index):
        slot = ParkingSlot(index)
        slot.name, slot.serial, slot.target = f"pool {index + 1}", f"s{index}", None
        slot.boot = lambda: ("boot", 0.0)
        slot.install = lambda apks: setattr(slot, "target", "app")
        slot.running = lambda: False
        slot.kill = lambda: None
        return slot

    def command(self, seq, cmd):
        tmp = os.path.join(self.dir, "cmd", f".{seq:06d}.tmp")
        final = os.path.join(self.dir, "cmd", f"{seq:06d}.json")
        write(tmp, json.dumps(cmd))
        os.replace(tmp, final)

    def result(self, seq, wait=5):
        path = os.path.join(self.dir, "cmd", f"{seq:06d}.result.json")
        for _ in range(int(wait / 0.02)):
            if os.path.exists(path):
                with open(path) as f:
                    return json.load(f)
            time.sleep(0.02)
        self.fail(f"no result for command {seq}")

    def wait_slot(self, slot, want, wait=10):
        """The worker installs the APKs in its own thread after they arrive, and the coordinator sends a test only to a slot whose state it
        has read as "up": wait for that state instead of racing the install (a command before it is answered "not up": infra)."""
        slots = {}
        for _ in range(int(wait / 0.02)):
            try:
                with open(os.path.join(self.dir, "state.json")) as f:
                    slots = json.load(f)["slots"]
            except (OSError, ValueError):
                pass
            if slots.get(str(slot)) == want:
                return
            time.sleep(0.02)
        self.assertEqual(slots.get(str(slot)), want)

    def test_commands_run_per_emulator_and_the_coordinator_ends_the_session(self):
        session = ep.Session(self.dir, os.path.join(self.tmp, "results"), 2, make_slot=self.make)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            t = threading.Thread(target=lambda: setattr(self, "code", session.run(gate=lambda: 1, tick=0.01)))
            t.start()
            want, slots = {"0": "waiting for the APKs", "1": "parked"}, None
            for _ in range(200):
                try:
                    with open(os.path.join(self.dir, "state.json")) as f:
                        slots = json.load(f)["slots"]
                except (OSError, ValueError):
                    pass
                if slots == want:
                    break
                time.sleep(0.01)
            self.assertEqual(slots, want)
            write(os.path.join(self.dir, "apks", "ready"), "")
            self.wait_slot(0, "up")
            self.command(1, {"slot": 0, "test": "C/t0", "timeout": 30})
            self.assertEqual(self.result(1)["status"], "passed")
            self.command(2, {"slot": 1, "test": "C/t1", "timeout": 30})
            self.assertEqual(self.result(2)["status"], "infra")  # parked: not up
            self.command(3, {"slot": 1, "action": "ready"})
            self.assertTrue(self.result(3)["ok"])
            self.command(4, {"slot": 1, "test": "C/t1", "timeout": 30})
            self.assertEqual(self.result(4)["status"], "passed")
            self.command(5, {"slot": 7, "test": "C/t1"})
            self.assertEqual(self.result(5)["status"], "infra")  # no such emulator
            write(os.path.join(self.dir, "done"), "")
            t.join(5)
        self.assertEqual(self.code, 0)
        self.assertIn("pool 1: ✔ C/t0", out.getvalue())

    def test_a_sessions_phone_is_readied_whatever_the_memory_guard_says(self):
        phone = self.make(2)
        phone.device = True
        session = ep.Session(self.dir, os.path.join(self.tmp, "results"), 2, make_slot=self.make, devices=[phone])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            t = threading.Thread(target=lambda: setattr(self, "code", session.run(gate=lambda: 1, tick=0.01)))
            t.start()
            want, slots = {"0": "waiting for the APKs", "1": "parked", "2": "waiting for the APKs"}, None
            for _ in range(200):
                try:
                    with open(os.path.join(self.dir, "state.json")) as f:
                        slots = json.load(f)["slots"]
                except (OSError, ValueError):
                    pass
                if slots == want:
                    break
                time.sleep(0.01)
            self.assertEqual(slots, want)
            write(os.path.join(self.dir, "apks", "ready"), "")
            self.wait_slot(2, "up")
            self.command(1, {"slot": 2, "test": "C/t0", "timeout": 30})
            self.assertEqual(self.result(1)["status"], "passed")
            write(os.path.join(self.dir, "done"), "")
            t.join(5)
        self.assertEqual(self.code, 0)
        self.assertIn("2 emulators and 1 phones", out.getvalue())

    def test_a_sessions_phone_reports_its_cool_down(self):
        ep.CFG["phone_check_every"] = 0.05
        phone = self.make(1)
        phone.device = True
        answers = ["battery 49 %"] * 4
        phone.cooling = lambda: answers.pop(0) if answers else None
        write(os.path.join(self.dir, "apks", "ready"), "")
        session = ep.Session(self.dir, os.path.join(self.tmp, "results"), 1, make_slot=self.make, devices=[phone])
        seen = set()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            t = threading.Thread(target=lambda: setattr(self, "code", session.run(gate=lambda: 1, tick=0.01)))
            t.start()
            for _ in range(300):
                try:
                    with open(os.path.join(self.dir, "state.json")) as f:
                        seen.add(json.load(f)["slots"].get("1"))
                except (OSError, ValueError):
                    pass
                if "cooling battery 49 %" in seen and "up" in seen and not answers:
                    break
                time.sleep(0.01)
            self.command(1, {"slot": 1, "test": "C/t0", "timeout": 30})
            self.assertEqual(self.result(1)["status"], "passed")
            write(os.path.join(self.dir, "done"), "")
            t.join(5)
        self.assertIn("cooling battery 49 %", seen)
        self.assertIn("pool 2: cooling down (battery 49 %)", out.getvalue())
        self.assertIn("pool 2: charged and cool again", out.getvalue())

    def test_a_session_whose_coordinator_stopped_asking_ends(self):
        ep.CFG["session_idle"] = 0.2
        write(os.path.join(self.dir, "apks", "ready"), "")
        session = ep.Session(self.dir, os.path.join(self.tmp, "results"), 1, make_slot=self.make)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = session.run(tick=0.01)
        self.assertEqual(code, 3)
        self.assertIn("the coordinator has not asked", out.getvalue())


class CoordinatorTests(unittest.TestCase):
    """emulator_pool.py run on the coordinator, with fake local emulators and two real worker services (fake emulators): one queue."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        src = os.path.join(cls.tmp, "work", "android", "app", "src", "androidTest", "kotlin")
        write(os.path.join(src, "Many.kt"), kt_class("ManyE2eTest", 12))
        write(os.path.join(src, "Few.kt"), kt_class("FewE2eTest", 4, "app.example.few"))
        write(os.path.join(cls.tmp, "app.apk"), "APP")
        write(os.path.join(cls.tmp, "test.apk"), "TEST")
        write(os.path.join(cls.tmp, "key"), "k-coord\n")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def setUp(self):
        self.workers = []
        self.n = getattr(self, "n", 0)
        self.old_cfg, self.old_state, self.old_ready = dict(ep.CFG), ep.STATE, ep.ready_pool
        self.results = tempfile.mkdtemp(dir=self.tmp)
        ep.STATE = tempfile.mkdtemp(dir=self.tmp)
        ep.CFG.update(host_label="orth", probe_every=0.05)
        self.local = []
        self.local_seconds = 0.05

        def fake_ready_pool(size, apks, results, on_ready=None, devices=()):
            for i in range(size):
                slot = LocalFake(i, self.local_seconds)
                self.local.append(slot)
                on_ready(slot)
            return list(self.local)
        ep.ready_pool = fake_ready_pool
        os.environ["DF_ANDROID_WORKER_KEY_FILE"] = os.path.join(self.tmp, "key")

    def tearDown(self):
        for w in self.workers:
            w.stop()
        ep.CFG.clear()
        ep.CFG.update(self.old_cfg)
        ep.STATE, ep.ready_pool = self.old_state, self.old_ready
        for k in ("DF_ANDROID_DISPATCH_HOSTS", "DF_ANDROID_WORKER_KEY_FILE"):
            os.environ.pop(k, None)

    def worker(self, name, **env):
        w = WorkerProcess(tempfile.mkdtemp(dir=self.tmp), name, **env)
        self.workers.append(w)
        return w

    def run_coordinator(self, hosts, size=1):
        os.environ["DF_ANDROID_DISPATCH_HOSTS"] = hosts
        args = argparse.Namespace(work=os.path.join(self.tmp, "work"), results=self.results, size=size, tests_file=None, skip_build=True,
                                  apk=os.path.join(self.tmp, "app.apk"), test_apk=os.path.join(self.tmp, "test.apk"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = ep.cmd_run(args)
        return code, out.getvalue()

    def summary(self):
        with open(os.path.join(self.results, "summary.json")) as f:
            return json.load(f)

    def test_one_queue_feeds_the_coordinators_and_the_workers_emulators(self):
        # every emulator's test takes long enough that the workers' emulators are up before the coordinator's alone could finish
        self.local_seconds = 0.3
        w1 = self.worker("w1", DF_ANDROID_TEST_FAKE_SECONDS="0.3")
        w2 = self.worker("w2", DF_ANDROID_TEST_FAKE_SECONDS="0.3")
        code, log = self.run_coordinator(f"w1={w1.url} w2={w2.url}")
        self.assertEqual(code, 0, log)
        summary = self.summary()
        self.assertEqual(len(summary), 16)
        self.assertTrue(all(v["status"] == "passed" for v in summary.values()))
        self.assertIn("run: 16 tests on up to 5 emulators (orth 1, w1 2, w2 2)", log)
        self.assertRegex(log, r"android-pool: 5 of 5 emulators ready in [0-9.]+ s \(orth 1, w1 2, w2 2\)")
        for name in ("orth pool 1: ✔", "w1 pool 1: ✔", "w1 pool 2: ✔", "w2 pool 1: ✔", "w2 pool 2: ✔"):
            self.assertIn(name, log)
        junit = sorted(os.listdir(os.path.join(self.results, "junit")))
        self.assertEqual(junit, ["TEST-app.example.few.FewE2eTest.xml", "TEST-app.example.many.ManyE2eTest.xml"])
        # the sessions ended with the run
        for w in (w1, w2):
            runs = os.listdir(os.path.join(w.home, "runs"))
            with open(os.path.join(w.home, "runs", runs[0], "status.json")) as f:
                self.assertEqual(json.load(f)["status"], "done")

    def test_a_worker_that_is_down_is_left_out(self):
        w1 = self.worker("w1")
        code, log = self.run_coordinator(f"w1={w1.url} w2=http://127.0.0.1:{free_port()}")
        self.assertEqual(code, 0, log)
        self.assertIn("android-pool: w2 left out (does not answer", log)
        self.assertRegex(log, r"android-pool: 3 of 3 emulators ready")
        self.assertEqual(len(self.summary()), 16)

    def test_without_its_own_emulators_the_coordinator_still_dispatches(self):
        w1 = self.worker("w1")
        code, log = self.run_coordinator(f"w1={w1.url}", size=0)
        self.assertEqual(code, 0, log)
        self.assertTrue(all(v["status"] == "passed" for v in self.summary().values()))
        self.assertNotIn("orth pool 1: ✔", log)

    def test_a_failure_on_a_worker_fails_the_run_and_its_logcat_comes_back_tagged(self):
        w1 = self.worker("w1", DF_ANDROID_TEST_FAKE_FAIL="FewE2eTest/t1")
        code, log = self.run_coordinator(f"w1={w1.url}", size=0)
        self.assertEqual(code, 1, log)
        self.assertEqual(self.summary()["FewE2eTest/t1"]["status"], "failed")
        self.assertIn("run: FAILED FewE2eTest/t1: boom", log)
        logcat = os.listdir(os.path.join(self.results, "logcat"))
        self.assertTrue(logcat and all(re.fullmatch(r"FewE2eTest\.t1-failed-w1-pool[12]-1\.txt", n) for n in logcat), logcat)

    def test_a_worker_that_drops_mid_run_hands_its_tests_to_the_others(self):
        # w1 is dropped after its first result: the others are slow enough that the queue still holds tests for w1's emulators then
        self.local_seconds = 0.4
        w1 = self.worker("w1", DF_ANDROID_TEST_FAKE_SECONDS="0.3")
        w2 = self.worker("w2", DF_ANDROID_TEST_FAKE_SECONDS="0.4")

        def drop():
            cmd = None
            for _ in range(400):
                runs = os.listdir(os.path.join(w1.home, "runs"))
                cmd = os.path.join(w1.home, "runs", runs[0], "session", "cmd") if runs else None
                if cmd and os.path.isdir(cmd) and len([n for n in os.listdir(cmd) if n.endswith(".result.json")]) >= 1:
                    break
                time.sleep(0.02)
            w1.stop()  # the Mac is gone: its running test and its emulators with it
        threading.Thread(target=drop, daemon=True).start()
        code, log = self.run_coordinator(f"w1={w1.url} w2={w2.url}")
        self.assertEqual(code, 0, log)
        summary = self.summary()
        self.assertEqual(len(summary), 16)
        self.assertTrue(all(v["status"] == "passed" for v in summary.values()), summary)
        self.assertIn("w1 stopped answering", log)
        self.assertIn("goes back to the queue", log)

    def test_a_workers_memory_guard_keeps_its_emulators_from_new_tests(self):
        level, free = mg.read_pressure()
        if free is None:
            self.skipTest("kern.memorystatus_level is not readable here")
        # the coordinator's own emulator must not finish the 16 tests before the worker's session is up and its emulator takes one (on a loaded
        # machine 16 x 0.05 s was shorter than that): like the first test of this class, every emulator's test takes long enough
        self.local_seconds = 0.3
        # 101 % free or less is always "over-subscribed": the guard withholds one emulator at once
        w1 = self.worker("w1", DF_ANDROID_TEST_FAKE_SECONDS="0.3", DF_MEM_GUARD="1", DF_MEM_GUARD_MIN_FREE_PCT="101", DF_MEM_GUARD_SHRINK_AFTER="0", DF_MEM_GUARD_COOLDOWN="0",
                         DF_MEM_GUARD_INTERVAL="0.05", DF_MEM_GUARD_PARK_AFTER="-1")
        for _ in range(100):
            if (pw.health(w1.url) or {}).get("pool", {}).get("allowed") == 1:
                break
            time.sleep(0.05)
        else:
            self.fail("the worker's guard did not withhold an emulator")
        code, log = self.run_coordinator(f"w1={w1.url}")
        self.assertEqual(code, 0, log)
        self.assertIn("w1 pool 1: ✔", log)
        self.assertNotIn("w1 pool 2: ✔", log)
        self.assertRegex(log, r"android-pool: 2 of 3 emulators ready in [0-9.]+ s \(orth 1, w1 1 \(\+1 held back by its memory guard\)\)")


class WorkerSessionHttp(unittest.TestCase):
    """The worker's session endpoints: only the coordinator's key, only the key that started it, only its own APKs and tests."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.w = WorkerProcess(cls.tmp, "w1", DF_ANDROID_TEST_FAKE_SECONDS="0.01")

    @classmethod
    def tearDownClass(cls):
        cls.w.stop()
        shutil.rmtree(cls.tmp)

    def apks(self, names=("app.apk", "test.apk"), texts=("APP", "TEST")):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, text in zip(names, texts):
                info = tarfile.TarInfo(name)
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text.encode()))
        return buf.getvalue()

    def test_roles_owners_and_bad_input(self):
        w = self.w
        session = {"session": True, "classes": {"C": "app.C"}}
        self.assertEqual(w.call("POST", "/v1/runs", session, key="k-commit")[0], 403)
        self.assertEqual(w.call("POST", "/v1/runs", {"session": True, "classes": {"C": "app.D"}})[1]["error"], "invalid-plan")
        self.assertEqual(w.call("POST", "/v1/runs", {"session": True, "classes": {"C;rm": "x"}})[1]["error"], "invalid-plan")
        status, body = w.call("POST", "/v1/runs", session)
        self.assertEqual(status, 202, body)
        run = body["id"]
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/apks", raw=self.apks(), ctype="application/x-tar", key="k-other")[0], 403)
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/apks", raw=self.apks(("app.apk", "../x.apk")), ctype="application/x-tar")[1]["error"],
                         "invalid-apks")
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/apks", raw=self.apks(), ctype="application/x-tar")[0], 200)
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/apks", raw=self.apks(), ctype="application/x-tar")[0], 409)
        for _ in range(100):
            state = w.call("GET", f"/v1/runs/{run}")[1]
            if state.get("session", {}).get("slots", {}).get("0") == "up":
                break
            time.sleep(0.05)
        self.assertEqual(state["allowed"], 2)
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/commands", {"slot": 0, "test": "D/t"})[1]["error"], "unknown-test")
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/commands", {"slot": 2, "test": "C/t"})[1]["error"], "invalid-slot")
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/commands", {"slot": 0, "test": "C/t"}, key="k-other")[0], 403)
        status, body = w.call("POST", f"/v1/runs/{run}/commands", {"slot": 0, "test": "C/t", "timeout": 30})
        self.assertEqual(status, 202, body)
        for _ in range(100):
            answer = w.call("GET", f"/v1/runs/{run}/commands/{body['seq']}")[1]
            if answer.get("done"):
                break
            time.sleep(0.05)
        self.assertEqual(answer["status"], "passed")
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/commands", {"done": True})[0], 200)
        for _ in range(100):
            if w.call("GET", f"/v1/runs/{run}")[1]["status"] == "done":
                break
            time.sleep(0.05)
        self.assertEqual(w.call("GET", f"/v1/runs/{run}")[1]["status"], "done")
        self.assertEqual(w.call("POST", f"/v1/runs/{run}/commands", {"slot": 0, "test": "C/t"})[0], 409)

    def test_a_coordinator_takes_no_sessions_and_reports_its_workers(self):
        old = dict(svc.CONFIG)
        try:
            svc.CONFIG.update(dispatch_hosts=f"w1={self.w.url} w9=http://127.0.0.1:{free_port()}")
            svc._workers_cache["at"] = 0
            handler = svc.Handler.__new__(svc.Handler)
            handler.path = "/v1/health"
            handler.headers, handler.client_address = {}, ("127.0.0.1", 0)
            sent = {}
            handler.send_json = lambda status, payload: sent.update(status=status, payload=payload)
            handler.do_GET()
            payload = sent["payload"]
            self.assertEqual(payload["mode"], "coordinator")
            self.assertEqual([(w["label"], w["ok"]) for w in payload["workers"]], [("w1", True), ("w9", False)])
            self.assertEqual(payload["emulators"], {"size": svc.CONFIG["size"] + 2, "allowed": svc.CONFIG["size"] + 2})
            with self.assertRaises(svc.Refused) as refused:
                handler.handle_session({"session": True, "classes": {"C": "app.C"}}, {"id": "coord", "role": "coordinator"})
            self.assertEqual(refused.exception.status, 409)
        finally:
            svc.CONFIG.clear()
            svc.CONFIG.update(old)

    def test_the_dispatch_hosts_are_parsed(self):
        self.assertEqual(pw.parse_hosts("coord=https://192.0.2.238:8444  https://192.0.2.237:8444/"),
                         [("coord", "https://192.0.2.238:8444"), ("192.0.2.237", "https://192.0.2.237:8444")])
        with self.assertRaises(ValueError):
            pw.parse_hosts("coord=ftp://x")


class PluginSeam(unittest.TestCase):
    """The plugin seam of the service and the runner (CONFIG.md "Plugins"): what a plugin may register and what it may not."""

    def test_routes_have_to_be_new_and_below_v1_and_never_the_core_ones(self):
        api = svc.PluginApi()
        api.route("/v1/extra", ("release",), lambda h, e: None)
        self.assertEqual(api.routes["/v1/extra"][0], ("release",))
        for bad in ("/v1/runs", "/v1/uploads", "/v1/extra", "/x", "/v1/Up", "/v1/a b", "/v1/"):
            with self.assertRaises(ValueError, msg=bad):
                api.route(bad, ("release",), lambda h, e: None)

    def test_without_an_opinion_every_key_may_read_a_run(self):
        api = svc.PluginApi()
        self.assertEqual(api.visibility, [])
        self.assertEqual(api.read_limits, {})
        api.visible(lambda run_id, entry, status: False if entry.get("role") == "x" else None)
        self.assertEqual([r("r", {"role": "x"}, None) for r in api.visibility], [False])
        self.assertEqual([r("r", {"role": "y"}, None) for r in api.visibility], [None])

    def test_a_service_without_plugins_has_no_extra_routes(self):
        import pool_config
        old = dict(svc._C)
        try:
            svc._C.update(plugins=[])
            self.assertEqual(pool_config.load_plugins(svc._C), [])
        finally:
            svc._C.clear()
            svc._C.update(old)
        self.assertEqual(sorted(svc.API.routes), ["/v1/example"])  # this suite's project config lists the example plugin: nothing else is there

    def test_a_plugin_can_add_runner_commands_but_not_replace_the_core_ones(self):
        calls = []
        saved = dict(ep.COMMANDS)
        try:
            ep.add_command("hello", lambda parser: parser.add_argument("--who", default="w"), lambda args: calls.append(args.who) or 0)
            self.assertEqual(ep.main(["hello", "--who", "x"]), 0)
            self.assertEqual(calls, ["x"])
            for taken in ("run", "session", "hello", "stop-all"):
                with self.assertRaises(ValueError):
                    ep.add_command(taken, lambda parser: None, lambda args: 0)
        finally:
            ep.COMMANDS.clear()
            ep.COMMANDS.update(saved)

    def test_without_a_repository_a_commit_run_is_refused_clearly(self):
        old = svc.CONFIG["repo"]
        svc.CONFIG["repo"] = ""
        try:
            with self.assertRaises(svc.Refused) as refused:
                svc.ensure_commit_on_main("a" * 40, os.path.join(tempfile.mkdtemp(), "bare.git"))
            self.assertEqual(refused.exception.error, "no-repository")
        finally:
            svc.CONFIG["repo"] = old

    def test_without_an_app_id_the_test_apk_is_not_installed(self):
        old = ep.CFG["app_id"]
        ep.CFG["app_id"] = ""
        try:
            with self.assertRaises(RuntimeError):
                ep.Emulator(0).install(["/x.apk"])
        finally:
            ep.CFG["app_id"] = old


class OidcDashboardHttp(unittest.TestCase):
    """The dashboard's OIDC sign-in (README "Signing in") against a fake provider: buttons only for an administrator, the pause endpoints take
    the session cookie with the Origin and X-Requested-With checks, the bearer key path is unchanged."""
    PUBLIC = "https://android-pool.example.test"

    @classmethod
    def setUpClass(cls):
        import http.client
        import df_oidc
        from test_df_oidc import FakeProvider
        cls.http_client, cls.df_oidc = http.client, df_oidc
        cls.tmp = tempfile.mkdtemp()
        cls.provider = FakeProvider()
        cls.old = (ep.STATE, svc.HOME, dict(svc.CONFIG), svc.OIDC)
        ep.STATE = os.path.join(cls.tmp, "state")
        svc.HOME = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(svc.HOME, "runs"))
        write(os.path.join(svc.HOME, "keys.json"), json.dumps({"keys": [
            {"id": "boss", "role": "coordinator", "sha256": hashlib.sha256(b"k-coord").hexdigest()},
            {"id": "ci", "role": "commit", "sha256": hashlib.sha256(b"k-commit").hexdigest()}]}))
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, keys=os.path.join(svc.HOME, "keys.json"), devices=[], size=2,
                          dispatch_hosts="w1=http://127.0.0.1:1")
        svc.OIDC = df_oidc.Oidc(cls.provider.issuer, "device-farm-dashboard", "groups", "pool-admins", cls.PUBLIC)
        svc._workers_cache["at"] = 0.0
        cls.server = svc.make_server()
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.provider.stop()
        ep.STATE, svc.HOME, config, svc.OIDC = cls.old
        svc.CONFIG.clear()
        svc.CONFIG.update(config)
        svc._workers_cache["at"] = 0.0
        shutil.rmtree(cls.tmp)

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

    def admin(self, **extra):
        headers = self.sign_in({"sub": "a1", "preferred_username": "alice", "name": "Alice", "groups": ["pool-admins"]})
        return dict(headers, Origin=self.PUBLIC, **{"X-Requested-With": "dashboard"}, **extra)

    def page(self, headers=None):
        status, _, payload = self.raw("GET", "/", headers=headers)
        self.assertEqual(status, 200)
        return payload.decode()

    def test_1_signed_out_there_are_no_buttons_and_a_sign_in_link(self):
        page = self.page()
        self.assertNotIn('nodePause(this)">Pause</button>', page)
        self.assertIn('href="/oidc/login?return=/">Sign in</a>', page)
        for key_code in ("sessionStorage", "Pool key", "prompt('Pool key"):
            self.assertNotIn(key_code, page)
        state = json.loads(self.raw("GET", "/v1/ui-state")[2])
        self.assertEqual(state["auth"], {"enabled": True, "oidc": True, "local": False, "signed_in": False, "admin": False, "name": ""})
        self.assertEqual(json.loads(self.raw("GET", "/oidc/me")[2])["signed_in"], False)

    def test_2_an_administrator_sees_the_buttons_and_the_name(self):
        headers = self.admin()
        page = self.page(headers)
        self.assertIn('onclick="nodePause(this)">Pause</button>', page)
        self.assertIn("Signed in as Alice", page)
        self.assertIn("/oidc/logout", page)
        self.assertNotIn("access-1", page)
        self.assertTrue(json.loads(self.raw("GET", "/oidc/me", headers=headers)[2])["admin"])

    def test_3_a_signed_in_non_administrator_sees_no_buttons_and_gets_403(self):
        headers = self.sign_in({"sub": "r1", "preferred_username": "reader", "groups": ["someone-else"]})
        page = self.page(headers)
        self.assertNotIn('nodePause(this)">Pause</button>', page)
        self.assertIn("(read only)", page)
        headers.update(Origin=self.PUBLIC, **{"X-Requested-With": "dashboard"})
        status, _, payload = self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5}, headers)
        self.assertEqual((status, json.loads(payload)["error"]), (403, "forbidden"))
        self.assertIsNone(ep.pause_of(ep.node_key("local")))

    def test_4_pausing_with_the_cookie_records_the_name_and_resumes(self):
        headers = self.admin()
        status, _, payload = self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5, "reason": "soak", "by": "spoofed"}, headers)
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(payload)["paused"]["by"], "oidc:alice")
        self.assertEqual(ep.pause_of(ep.node_key("local"))["by"], "oidc:alice")
        status, _, payload = self.raw("DELETE", "/v1/nodes/w1/pause", None, headers)
        self.assertEqual((status, json.loads(payload)["was_paused"]), (200, False))
        status, _, payload = self.raw("DELETE", "/v1/nodes/local/pause", None, headers)
        self.assertEqual((status, json.loads(payload)["was_paused"]), (200, True))

    def test_5_a_missing_or_foreign_origin_or_header_is_refused(self):
        headers = self.admin()
        for bad in ({"Origin": None}, {"Origin": "https://evil.example"}, {"X-Requested-With": None}, {"X-Requested-With": "XMLHttpRequest"}):
            sent = {k: v for k, v in dict(headers, **bad).items() if v is not None}
            status, _, payload = self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5}, sent)
            self.assertEqual((status, json.loads(payload)["error"]), (403, "csrf"), bad)
        self.assertIsNone(ep.pause_of(ep.node_key("local")))
        self.assertEqual(self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5}, {"Origin": self.PUBLIC, "X-Requested-With": "dashboard"})[0], 401)
        self.assertEqual(self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5}, {"Cookie": "df_session=forged"})[0], 401)

    def test_6_a_cookie_opens_nothing_but_the_pause_endpoints(self):
        headers = self.admin()
        self.assertEqual(self.raw("POST", "/v1/runs", {"commit": "0" * 40}, headers)[0], 401)
        self.assertEqual(self.raw("DELETE", "/v1/runs/" + "0" * 12, None, headers)[0], 401)
        self.assertEqual(self.raw("GET", "/v1/runs/" + "0" * 12, None, headers)[0], 401)

    def test_7_the_bearer_key_path_is_unchanged(self):
        status, _, payload = self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5, "by": "named"}, {"Authorization": "Bearer k-coord"})
        self.assertEqual((status, json.loads(payload)["paused"]["by"]), (200, "named"))
        self.assertEqual(self.raw("DELETE", "/v1/nodes/local/pause", None, {"Authorization": "Bearer k-coord"})[0], 200)
        self.assertEqual(self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5}, {"Authorization": "Bearer k-commit"})[0], 403)

    def test_8_with_oidc_off_there_are_no_buttons_and_no_sign_in_link(self):
        saved = svc.OIDC
        svc.OIDC = self.df_oidc.Oidc()
        try:
            page = self.page()
            self.assertNotIn('nodePause(this)">Pause</button>', page)
            self.assertNotIn("/oidc/login", page.split("function dfAuthBar")[0])
            self.assertEqual(self.raw("GET", "/oidc/login")[0], 404)
            self.assertEqual(json.loads(self.raw("GET", "/oidc/me")[2])["enabled"], False)
            self.assertEqual(self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5}, {"Origin": self.PUBLIC, "X-Requested-With": "dashboard"})[0], 401)
        finally:
            svc.OIDC = saved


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
        cls.old = (ep.STATE, svc.HOME, dict(svc.CONFIG), svc.OIDC, svc.LOCAL)
        ep.STATE = os.path.join(cls.tmp, "state")
        svc.HOME = os.path.join(cls.tmp, "home")
        os.makedirs(os.path.join(svc.HOME, "runs"))
        write(os.path.join(svc.HOME, "keys.json"), json.dumps({"keys": []}))
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, keys=os.path.join(svc.HOME, "keys.json"), devices=[], size=2, dispatch_hosts="w1=http://127.0.0.1:1")
        svc._workers_cache["at"] = 0.0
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
        ep.STATE, svc.HOME, config, svc.OIDC, svc.LOCAL = cls.old
        svc.CONFIG.clear()
        svc.CONFIG.update(config)
        svc._workers_cache["at"] = 0.0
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
        self.assertNotIn('onclick="nodePause(this)">Pause</button>', page.split("function nodePause")[0])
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
        self.assertIn('onclick="nodePause(this)">Pause</button>', page)
        self.assertIn("Signed in as local:alice", page)
        status, _, payload = self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5, "reason": "soak", "by": "spoofed"}, headers)
        self.assertEqual(status, 200, payload)
        self.assertEqual(ep.pause_of(ep.node_key("local"))["by"], "local:alice")
        self.assertEqual(self.raw("DELETE", "/v1/nodes/local/pause", None, headers)[0], 200)
        self.assertEqual(self.raw("POST", "/v1/nodes/local/pause", {"minutes": 5}, dict(headers, Origin="https://evil.example"))[0], 403)
        self.assertEqual(self.raw("POST", "/v1/runs", {"commit": "0" * 40}, headers)[0], 401)  # the cookie opens nothing but the pause endpoints

    def test_3_a_wrong_password_or_origin_signs_nobody_in(self):
        self.assertEqual(self.sign_in(password="wrong password here")[0], 401)
        self.assertEqual(self.sign_in(origin="https://evil.example")[0], 403)
        self.assertEqual(self.sign_in(origin=False)[0], 403)
        self.assertIsNone(ep.pause_of(ep.node_key("local")))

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
        write(os.path.join(svc.HOME, "keys.json"), json.dumps({"keys": []}))
        svc.CONFIG.update(listen="127.0.0.1:0", tls=False, keys=os.path.join(svc.HOME, "keys.json"), devices=[], size=2, dispatch_hosts="")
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
        self.assertEqual(svc.pool_config.DEFAULTS["favicon"], "")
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
        out = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import pool_config as c; print(c.load()['favicon'])" % SERVICE],
                             capture_output=True, text=True, env=dict(os.environ, DF_ANDROID_FAVICON="/x/icon.png"))
        self.assertEqual(out.stdout.strip(), "/x/icon.png", out.stderr)


# the configuration loader's, the pool config's and the hooks' tests (test_df_config.py) run with this file, which the repository's test runner starts
from test_df_config import HookTests, LoaderTests, PoolConfigTests, PreRunInTheRunnerTests  # noqa: E402,F401
from test_df_oidc import OidcTests  # noqa: E402,F401  (df_oidc.py's tests run with this file too)
from test_df_localauth import CliTests, FormTests, NoOidcAndOriginTests, StoreTests, TotpTests  # noqa: E402,F401  (df_localauth.py's tests run with this file too)

if __name__ == "__main__":
    unittest.main(verbosity=1)
