#!/usr/bin/env bash
# Tests scripts/pool-schedule.py: the host-neutral model, the bulk/tail plan, the Simulator counts, the tail scheduler.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
export DF_IOS_UNIT_TARGET=${DF_IOS_UNIT_TARGET:-UnitTests}
POOL_SCHEDULE="$here/pool-schedule.py" python3 - <<'PY'
import importlib.util, json, os, random, tempfile, threading, time, unittest

spec = importlib.util.spec_from_file_location("ps", os.environ["POOL_SCHEDULE"])
ps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ps)


def synthetic(bases, speeds, assignment, runs=3, noise=0.0, seed=1):
    """Observations of tests (bases) on host|n groups (speeds), each group running only its own tests (assignment)."""
    rnd = random.Random(seed)
    out = []
    for r in range(runs):
        for g, tests in assignment.items():
            host, n = g.rsplit("|", 1)
            for t in tests:
                out.append([t, host, int(n), bases[t] / speeds[g] * (1 + rnd.uniform(-noise, noise)), f"run{r}"])
    return out


class Model(unittest.TestCase):
    def test_speeds_are_fair_when_each_mac_runs_different_tests(self):
        # the fast Mac runs only short tests, the slow one only long ones, a third overlaps both: the speeds still come out right
        bases = {"A/t1": 10, "A/t2": 20, "B/t3": 100, "B/t4": 200, "C/t5": 50}
        speeds = {"fast|4": 2.0, "slow|6": 0.5, "mid|6": 1.0}
        assignment = {"fast|4": ["A/t1", "A/t2", "C/t5"], "slow|6": ["B/t3", "B/t4", "C/t5"], "mid|6": ["A/t1", "B/t3"]}
        base, speed, runs = ps.fit(synthetic(bases, speeds, assignment, noise=0.05))
        ratio = lambda a, b: speed[a] / speed[b]
        self.assertAlmostEqual(ratio("fast|4", "slow|6"), 4.0, delta=0.4)
        self.assertAlmostEqual(ratio("mid|6", "slow|6"), 2.0, delta=0.2)
        self.assertAlmostEqual(base["B/t4"] / base["A/t1"], 20.0, delta=2.0)
        self.assertEqual(runs["fast|4"], 3)

    def test_a_test_that_waits_does_not_drag_a_speed(self):
        bases = {f"A/t{i}": 30 for i in range(7)}
        obs = synthetic(bases, {"x|4": 1.0, "y|4": 2.0}, {"x|4": list(bases), "y|4": list(bases)})
        obs = [o if not (o[0] == "A/t0" and o[1] == "y") else [o[0], o[1], o[2], 300.0, o[4]] for o in obs]  # one stuck test on y
        _, speed, _ = ps.fit(obs)
        self.assertAlmostEqual(speed["y|4"] / speed["x|4"], 2.0, delta=0.2)

    def test_speed_falls_back_to_the_nearest_count_then_the_configured_factor(self):
        speeds = {"m|4": 1.5, "m|8": 0.7}
        self.assertEqual(ps.speed_of(speeds, "m", 4), 1.5)
        self.assertEqual(ps.speed_of(speeds, "m", 7), 0.7)
        self.assertEqual(ps.speed_of(speeds, "other", 4, 1.2), 1.2)

    def test_observations_come_from_every_legs_log_and_the_newest_are_kept(self):
        log = "[m] pool 1: ✔ AUITests/testOne 12.5 s\npool 2: ✘ BUITests/testTwo 3.0 s\npool 2: ✔ BUITests/testTwo 4.0 s\nnoise\n"
        self.assertEqual(ps.observations_from_log(log, "h", 6), [("AUITests/testOne", "h", 6, 12.5), ("BUITests/testTwo", "h", 6, 4.0)])
        state = ps.load_state("/nonexistent")
        for r in range(10):
            ps.record(state, f"r{r}", [("A/t", "h", 6, float(r))])
        self.assertEqual([o[3] for o in state["observations"]], [4.0, 5.0, 6.0, 7.0, 8.0, 9.0])


class Plan(unittest.TestCase):
    def test_the_tail_is_the_shortest_fifth_and_every_test_runs_once(self):
        tests = {f"C/t{i}": float(s) for i, s in enumerate([100, 90, 80, 70, 60, 50, 40, 30, 20, 10, 10, 10])}
        shares, tail = ps.make_plan({}, {}, [("a", 2, 1.0), ("b", 1, 1.0)], tests)
        planned = [name for host in shares for sim in host for name, _ in sim]
        tail_names = [n for n, _ in tail]
        self.assertEqual(sorted(planned + tail_names), sorted(tests))
        self.assertLessEqual(sum(s for _, s in tail), 0.2 * sum(tests.values()))
        self.assertTrue(all(tests[t] <= min(tests[p] for p in planned) for t in tail_names))
        self.assertEqual(tail, sorted(tail, key=lambda x: -x[1]))

    def test_a_faster_mac_is_given_more_of_the_bulk(self):
        tests = {f"C/t{i}": 30.0 for i in range(40)}
        shares, _ = ps.make_plan({}, {"fast|2": 3.0, "slow|2": 1.0}, [("fast", 2, 1.0), ("slow", 2, 1.0)], tests, tail_share=0)
        count = [sum(len(sim) for sim in host) for host in shares]
        self.assertEqual(count, [30, 10])


class Counts(unittest.TestCase):
    def state_with(self, speeds_by_n, host="m", runs=3):
        state = ps.load_state("/nonexistent")
        for r in range(runs):
            for n, v in speeds_by_n.items():
                for t in range(5):
                    state["observations"].append([f"A/t{t}", host, n, 30 / v, f"{host}{n}r{r}"])
                    state["observations"].append([f"A/t{t}", "ref", 4, 30.0, f"ref{r}"])
        return state

    def test_the_count_with_the_most_throughput_wins_once_measured_in_enough_runs(self):
        # 6 Simulators at 1.0 each (6.0) beat 8 at 0.7 (5.6)
        state = self.state_with({6: 1.0, 8: 0.7})
        state["runs"] = 1
        self.assertEqual(ps.choose_counts(state, [("m", 8), ("ref", 4)])["m"], 6)
        # measured in fewer runs: not trusted yet, the current best stays
        state = self.state_with({6: 1.0, 8: 0.7}, runs=2)
        state["runs"] = 1
        self.assertEqual(ps.choose_counts(state, [("m", 8), ("ref", 4)])["m"], 8)

    def test_every_third_run_one_mac_in_turn_explores_a_neighbour_within_its_limit(self):
        state = ps.load_state("/nonexistent")
        hosts = [("a", 6), ("b", 4)]
        seen = []
        for r in range(12):
            state["runs"] = r
            seen.append(ps.choose_counts(state, hosts))
        explored = [(r, h, c[h]) for r, c in enumerate(seen) for h, conf in hosts if c[h] != conf]
        self.assertEqual([(r, h) for r, h, _ in explored], [(2, "a"), (5, "b"), (8, "a"), (11, "b")])
        self.assertEqual({c for _, h, c in explored if h == "a"}, {5, 7})  # both directions, in turn
        self.assertTrue(all(c <= conf + 2 for (_, h, c), conf in zip(explored, [6, 4, 6, 4])))


class FakeSim(threading.Thread):
    """A Simulator in tail mode as pool-test.sh runs it: outcome lines in the leg's log, idle-<k>, health-<k>, offline markers."""

    def __init__(self, d, log, k, planned=(), stuck_batches=(), down_at_start=False, fail=(), recover_after=0.2, slow=(), silent_batches=()):
        super().__init__(daemon=True)
        self.silent_batches = set(silent_batches)  # units (0: the planned share) that end without running a test, like a dead xcodebuild
        self.d, self.log, self.k, self.planned = d, log, k, list(planned)
        self.stuck_batches, self.down_at_start, self.fail, self.recover_after = set(stuck_batches), down_at_start, set(fail), recover_after
        self.slow = set(slow)  # tests that fail after 60 s, the way an XCTest wait timeout does
        self.ran = []

    def write(self, name, text):
        with open(os.path.join(self.d, name + ".tmp"), "w") as f:
            f.write(text)
        os.replace(os.path.join(self.d, name + ".tmp"), os.path.join(self.d, name))

    def out(self, test):
        with open(self.log, "a") as f:
            f.write(f"pool {self.k + 1}: {'✘' if test in self.fail else '✔'} {test} {60.0 if test in self.slow else 1.0} s\n")
        self.ran.append(test)

    def unit(self, tests, stuck):
        offline = os.path.join(self.d, f"offline-{self.k}-{self.offlined + 1}")
        if stuck:  # hangs until the coordinator takes the unit back
            while not os.path.exists(offline):
                if os.path.exists(os.path.join(self.d, "done")):
                    return False
                time.sleep(0.01)
            self.offlined += 1
            return False
        for t in tests:
            time.sleep(0.01)
            self.out(t)
        return True

    def recover(self, why):
        self.write(f"health-{self.k}", f"down {why}")
        time.sleep(self.recover_after)
        self.write(f"health-{self.k}", "up")

    def run(self):
        self.offlined, k = 0, 0
        if self.down_at_start:
            self.recover("did not boot")
        else:
            self.write(f"health-{self.k}", "up")
            if self.planned:
                with open(self.log, "a") as f:
                    f.write(f"pool {self.k + 1}: {len(self.planned)} tests, about 10 s\n")
                if 0 in self.silent_batches:
                    pass
                elif not self.unit(self.planned, 0 in self.stuck_batches):
                    self.recover("timed out")
        self.write(f"idle-{self.k}", str(k))
        while True:
            path = os.path.join(self.d, f"batch-{self.k}-{k + 1}.txt")
            if os.path.exists(path):
                k += 1
                with open(path) as f:
                    tests = f.read().split()
                if k in self.silent_batches:
                    pass
                elif not self.unit(tests, k in self.stuck_batches):
                    self.recover("timed out")
                self.write(f"idle-{self.k}", str(k))
            elif os.path.exists(os.path.join(self.d, "done")):
                return
            else:
                time.sleep(0.01)


class Manager(unittest.TestCase):
    def setUp(self):
        self.saved = (ps.MIN_TIMEOUT, ps.OVERHEAD, ps.SETTLE_SECONDS)
        ps.MIN_TIMEOUT, ps.OVERHEAD, ps.SETTLE_SECONDS = 0.3, 0.05, 0.1

    def tearDown(self):
        ps.MIN_TIMEOUT, ps.OVERHEAD, ps.SETTLE_SECONDS = self.saved

    def run_legs(self, specs, queue, deadline=20, guard=None):
        """specs: [(n, speed, plan, {k: FakeSim kwargs})], guard: {leg index: withheld()}; returns (given, verdict, sims, logs)"""
        out = tempfile.mkdtemp()
        legs, sims = [], []
        for index, (n, speed, plan, kw) in enumerate(specs):
            d = os.path.join(out, f"tail-{index}")
            os.makedirs(d)
            log = os.path.join(out, f"leg-{index}.log")
            open(log, "w").close()
            legs.append(ps.Leg(index, f"host{index}", n, d, speed, log, plan))
            if guard and index in guard:
                legs[-1].withheld_now = guard[index]
            for k in range(n):
                sims.append(FakeSim(d, log, k, planned=plan[k], **kw.get(k, {})))
        for sim in sims:
            sim.start()
        ended = os.path.join(out, "legs-ended")

        def watch():
            for sim in sims:
                sim.join(deadline)
            open(ended, "w").close()
        threading.Thread(target=watch, daemon=True).start()
        base = {t: 1.0 for t, _ in queue}
        base.update({t: 1.0 for _, _, plan, _ in specs for unit in plan for t in unit})
        given = ps.serve(legs, queue, tick=0.02, deadline=time.time() + deadline, base=base, legs_ended=ended, out_dir=out)
        with open(os.path.join(out, "verdict.json")) as f:
            return given, json.load(f), sims, legs

    def test_the_tail_is_handed_out_once_and_the_run_ends_when_nothing_is_left(self):
        queue = [(f"C/t{i}", float(5 + i)) for i in range(25)]
        given, verdict, sims, _ = self.run_legs([(2, 1.0, [[], []], {}), (3, 2.0, [[], [], []], {})], queue)
        self.assertEqual(sorted(t for s in sims for t in s.ran), sorted(n for n, _ in queue))
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (25, [], []))
        self.assertGreater(len({(l, k) for l, k, _ in given}), 1)

    def test_a_stuck_simulator_is_taken_out_its_tests_run_elsewhere_and_it_comes_back(self):
        queue = [(f"C/t{i}", 1.0) for i in range(12)]
        # Simulator 1 of the first leg hangs on its first batch; it recovers and gets work again
        given, verdict, sims, legs = self.run_legs([(2, 1.0, [[], []], {0: {"stuck_batches": {1}}})], queue)
        self.assertEqual((verdict["passed"], verdict["not_run"], verdict["taken_back"]), (12, [], 1))
        self.assertTrue(os.path.exists(os.path.join(legs[0].where, "offline-0-1")))
        batches_of_stuck = [b for l, k, b in given if (l, k) == (0, 0)]
        self.assertGreaterEqual(len(batches_of_stuck), 1)
        self.assertEqual(sorted(t for s in sims for t in s.ran), sorted(n for n, _ in queue))  # each test passed once

    def test_a_simulator_that_did_not_boot_has_its_planned_share_run_by_the_others(self):
        plan = [["P/a", "P/b"], ["P/c"]]
        given, verdict, sims, _ = self.run_legs([(2, 1.0, plan, {0: {"down_at_start": True, "recover_after": 5}})], [("T/x", 1.0)])
        self.assertEqual((verdict["passed"], verdict["not_run"]), (4, []))
        self.assertIn("P/a", sims[1].ran)

    def test_a_stuck_planned_share_is_taken_back_too(self):
        plan = [["P/a", "P/b"], ["P/c"]]
        given, verdict, sims, _ = self.run_legs([(2, 1.0, plan, {0: {"stuck_batches": {0}}})], [("T/x", 1.0)])
        self.assertEqual((verdict["passed"], verdict["taken_back"]), (4, 1))

    def test_a_real_failure_stays_a_failure_and_ends_the_run(self):
        queue = [(f"C/t{i}", 1.0) for i in range(6)]
        given, verdict, sims, _ = self.run_legs([(2, 1.0, [[], []], {0: {"fail": {"C/t1", "C/t2"}}, 1: {"fail": {"C/t1", "C/t2"}}})], queue)
        self.assertEqual(sorted(verdict["failed"]), ["C/t1", "C/t2"])
        self.assertEqual(verdict["taken_back"], 0)

    def test_a_timed_out_test_goes_back_in_the_queue_and_passes_on_another_simulator(self):
        # Simulator 1 of the first Mac is sick: its test times out; Simulator 2 runs it and it passes; the sick one is tainted
        slow = {"fail": {"C/t1"}, "slow": {"C/t1"}}
        given, verdict, sims, legs = self.run_legs([(2, 1.0, [["C/t1"], []], {0: slow})], [("C/t2", 1.0)])
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (2, [], []))
        self.assertEqual(verdict["requeued"], ["C/t1"])
        self.assertIn("C/t1", sims[1].ran)
        self.assertEqual(verdict["tainted"], ["[host0] Simulator 1 after a timeout (C/t1 passed on another Simulator)"])
        self.assertIn(0, legs[0].tainted)

    def test_a_test_that_fails_on_two_simulators_is_a_real_failure(self):
        both = {"fail": {"C/t1"}, "slow": {"C/t1"}}
        given, verdict, sims, _ = self.run_legs([(2, 1.0, [["C/t1"], []], {0: both, 1: both})], [("C/t2", 1.0)])
        self.assertEqual(verdict["failed"], ["C/t1"])
        self.assertEqual(verdict["passed"], 1)
        self.assertEqual(sims[0].ran.count("C/t1") + sims[1].ran.count("C/t1"), 2)  # once per Simulator, never a third run

    def test_a_requeued_test_never_runs_on_the_simulator_it_failed_on(self):
        queue = [(f"C/q{i}", 1.0) for i in range(6)]
        given, verdict, sims, _ = self.run_legs([(2, 1.0, [["C/t1"], []], {0: {"fail": {"C/t1"}}})], queue)
        self.assertEqual((verdict["passed"], verdict["failed"]), (7, []))
        self.assertEqual(sims[0].ran.count("C/t1"), 1)
        self.assertEqual(verdict["tainted"], [])  # a fast failure is requeued but is no timeout: nothing tainted

    def test_a_unit_that_ran_nothing_goes_to_another_simulator_which_alone_gets_the_rest(self):
        # iOS #228-#231: one Simulator's xcodebuild ended at once for every unit (an empty "FAILED:"), its tests were lost as NOT RUN
        queue = [(f"C/q{i}", 1.0) for i in range(6)]
        given, verdict, sims, legs = self.run_legs([(2, 1.0, [["P/a", "P/b"], ["P/c"]], {0: {"silent_batches": {0}}})], queue)
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (9, [], []))
        self.assertEqual(sims[0].ran, [])
        self.assertIn("P/a", sims[1].ran)
        self.assertEqual(verdict["tainted"], ["[host0] Simulator 1 after a unit that ran none of its 2 tests"])
        self.assertEqual([b for l, k, b in given if (l, k) == (0, 0)], [])  # no batch for it after that

    def test_a_tail_batch_that_ran_nothing_is_run_again_elsewhere(self):
        queue = [(f"C/q{i}", 1.0) for i in range(8)]
        given, verdict, sims, legs = self.run_legs([(3, 1.0, [[], [], []], {0: {"silent_batches": {1}}})], queue)
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (8, [], []))
        self.assertEqual(sorted(t for s in sims for t in s.ran), sorted(n for n, _ in queue))
        self.assertIn(0, legs[0].tainted)

    def test_lost_tests_with_no_other_simulator_stay_not_run(self):
        given, verdict, sims, _ = self.run_legs([(1, 1.0, [["P/a"]], {0: {"silent_batches": {0}}})], [])
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (0, [], ["P/a"]))

    def test_a_single_simulator_has_no_other_to_retry_on(self):
        given, verdict, sims, _ = self.run_legs([(1, 1.0, [["C/t1"]], {0: {"fail": {"C/t1"}}})], [])
        self.assertEqual(verdict["failed"], ["C/t1"])

    def test_a_simulator_with_two_timeouts_is_tainted_and_gets_no_more_batches(self):
        slow = {"fail": {"C/a", "C/b"}, "slow": {"C/a", "C/b"}}
        queue = [(f"C/t{i}", 1.0) for i in range(10)]
        given, verdict, sims, legs = self.run_legs([(2, 1.0, [["C/a", "C/b"], []], {0: slow})], queue)
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (12, [], []))
        self.assertEqual(verdict["tainted"], ["[host0] Simulator 1 after 2 timeouts"])
        self.assertEqual([b for l, k, b in given if (l, k) == (0, 0)], [])
        self.assertEqual(sims[0].ran, ["C/a", "C/b"])

    def test_two_tainted_simulators_of_a_mac_taint_the_mac(self):
        slow = lambda *tests: {"fail": set(tests), "slow": set(tests)}
        specs = [(3, 1.0, [["C/a", "C/b"], ["C/c", "C/d"], []], {0: slow("C/a", "C/b"), 1: slow("C/c", "C/d")}),
                 (2, 1.0, [[], []], {})]
        given, verdict, sims, legs = self.run_legs(specs, [])
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (4, [], []))
        self.assertIn("[host0] host (2 Simulators tainted)", verdict["tainted"])
        self.assertEqual(legs[0].tainted, {0, 1, 2})
        self.assertEqual([b for l, k, b in given if l == 0 and k == 2], [])  # the third Simulator got nothing once the Mac was tainted

    def test_the_last_simulator_is_never_tainted(self):
        slow = {"fail": {"C/a", "C/b"}, "slow": {"C/a", "C/b"}}
        given, verdict, sims, legs = self.run_legs([(1, 1.0, [["C/a", "C/b"]], {0: slow})], [("C/t", 1.0)])
        self.assertEqual(verdict["tainted"], [])
        self.assertEqual(verdict["passed"], 1)

    def test_the_watchdog_is_one_and_a_half_times_the_longest_test_with_a_floor(self):
        leg = ps.Leg(0, "h", 1, tempfile.mkdtemp(), 2.0, "/none")
        expected = lambda t, l: {"a": 100.0, "b": 300.0}[t] / l.speed
        ps.MIN_TIMEOUT = 120
        self.assertEqual(ps.unit_timeout(["a", "b"], leg, expected), 225.0)
        self.assertEqual(ps.unit_timeout(["a"], leg, expected), 120)

    def test_the_unit_tests_watchdog_waits_for_their_whole_run(self):
        # they report one line at their end: the limit is a multiple of the whole run, not of a test
        leg = ps.Leg(0, "h", 1, tempfile.mkdtemp(), 1.0, "/none")
        expected = lambda t, l: {ps.UNIT_TEST: 250.0, "a": 30.0}[t] / l.speed
        ps.MIN_TIMEOUT = 120
        self.assertEqual(ps.unit_timeout([ps.UNIT_TEST, "a"], leg, expected), ps.UNIT_TIMEOUT_FACTOR * 250.0)
        self.assertEqual(ps.unit_timeout(["a"], leg, expected), 120)

    def test_the_unit_tests_are_one_item_with_a_prior_until_measured(self):
        self.assertEqual(ps.test_names("/none", ps.UNIT_CLASS), ["all"])
        self.assertEqual(ps.prior(ps.UNIT_TEST, {}, {}, {}), ps.UNIT_PRIOR_SECONDS)
        self.assertEqual(ps.prior(ps.UNIT_TEST, {}, {ps.UNIT_TEST: 240.0}, {}), 240.0)
        # the longest item: planned up front on a Simulator of its own, never in the tail
        tests = dict({f"A/t{i}": 20.0 for i in range(10)}, **{ps.UNIT_TEST: ps.UNIT_PRIOR_SECONDS})
        shares, tail = ps.make_plan({}, {}, [("a", 3, 1.0)], tests)
        self.assertNotIn(ps.UNIT_TEST, [n for n, _ in tail])
        holder = [share for share in shares[0] if ps.UNIT_TEST in [n for n, _ in share]]
        self.assertEqual(len(holder), 1)
        self.assertEqual([n for n, _ in holder[0]], [ps.UNIT_TEST])

    def test_a_remote_leg_ends_only_after_its_clients_last_line(self):
        # the service says "done" before the client fetched the rest of the log: the last ✔ must still count (iOS #42: NOT RUN for a passed test)
        saved = ps.remote
        ps.remote = lambda url, method, p, body=None: {"status": "done", "tail": {}}
        try:
            log = os.path.join(tempfile.mkdtemp(), "leg.log")
            with open(log, "w") as f:
                f.write("pool-remote: run c7f04abc962a started on https://w:1\n")
            leg = ps.Leg(0, "https://w:1", 1, "https://w:1", 1.0, log, [["S/last"]])
            outcomes = {}
            leg.refresh(outcomes, time.time())
            leg.refresh(outcomes, time.time())
            self.assertFalse(leg.ended)
            with open(log, "a") as f:
                f.write("pool 1: ✔ S/last 10.4 s\npool-remote: run c7f04abc962a passed (exit 0)\n")
            leg.refresh(outcomes, time.time())
            self.assertTrue(leg.ended)
            self.assertEqual(ps.verdict({"S/last"}, outcomes), (["S/last"], [], []))
        finally:
            ps.remote = saved

    def test_a_worker_that_refuses_the_run_has_its_planned_share_run_by_the_others(self):
        # iOS #60-#62: a worker refused the run (fetch-failed) and printed no end line; its planned tests waited for the 24 min limit
        out = tempfile.mkdtemp()
        d = os.path.join(out, "tail-0")
        os.makedirs(d)
        log0, log1 = os.path.join(out, "leg-0.log"), os.path.join(out, "leg-1.log")
        open(log0, "w").close()
        with open(log1, "w") as f:
            f.write('pool-remote: the service refused the run (HTTP 502): {"error": "fetch-failed", "detail": ""}\n')
        with open(os.path.join(out, "leg-1.status"), "w") as f:
            f.write("75\n")
        local = ps.Leg(0, "local", 2, d, 1.0, log0, [["L/a"], ["L/b"]])
        refused = ps.Leg(1, "https://w:1", 2, "https://w:1", 1.0, log1, [["R/a", "R/b"], ["R/c", ps.UNIT_TEST]])
        sims = [FakeSim(d, log0, k, planned=[["L/a"], ["L/b"]][k]) for k in range(2)]
        for sim in sims:
            sim.start()
        ended = os.path.join(out, "legs-ended")

        def watch():
            for sim in sims:
                sim.join(20)
            open(ended, "w").close()
        threading.Thread(target=watch, daemon=True).start()
        base = {t: 1.0 for t in ("L/a", "L/b", "R/a", "R/b", "R/c", ps.UNIT_TEST)}
        started = time.time()
        given = ps.serve([local, refused], [], tick=0.02, deadline=time.time() + 20, base=base, legs_ended=ended, out_dir=out)
        with open(os.path.join(out, "verdict.json")) as f:
            verdict = json.load(f)
        self.assertLess(time.time() - started, 15, "the run waited for its limit")
        self.assertEqual((verdict["passed"], verdict["not_run"]), (6, []))
        ran = sorted(t for s in sims for t in s.ran)
        self.assertEqual(ran, sorted(["L/a", "L/b", "R/a", "R/b", "R/c", ps.UNIT_TEST]))
        self.assertTrue(all(l == 0 for l, _, _ in given))

    def test_a_leg_whose_process_exited_has_ended_after_its_last_lines(self):
        out = tempfile.mkdtemp()
        log = os.path.join(out, "leg-0.log")
        with open(log, "w") as f:
            f.write("pool 1: ✔ S/a 3.0 s\n")
        open(os.path.join(out, "leg-0.status"), "w").close()
        leg = ps.Leg(0, "local", 1, tempfile.mkdtemp(), 1.0, log, [["S/a", "S/b"]])
        outcomes = {}
        leg.refresh(outcomes, time.time())
        self.assertTrue(leg.ended)
        self.assertEqual(leg.unit[0], ["S/b"])  # its pass counted before it ended
        self.assertIn("S/a", outcomes)

    def test_a_stale_up_does_not_undo_a_take_out(self):
        leg = ps.Leg(0, "h", 1, tempfile.mkdtemp(), 1.0, "/none")
        leg.health[0] = "out"
        leg._set_health(0, "up")
        self.assertEqual(leg.health[0], "out")
        leg._set_health(0, "down timed out")
        leg._set_health(0, "up")
        self.assertEqual(leg.health[0], "up")

    def test_the_verdict_needs_a_pass_somewhere(self):
        outcomes = {"a": [(0, 0, "✘"), (1, 0, "✔")], "b": [(0, 1, "✘")]}
        self.assertEqual(ps.verdict({"a", "b", "c"}, outcomes), (["a"], ["b"], ["c"]))

    def test_batches_shrink_as_the_queue_empties_and_never_go_below_a_few_startups(self):
        ps.OVERHEAD = 12
        leg = ps.Leg(0, "h", 4, tempfile.mkdtemp(), 1.0, "/none")
        queue = [(f"C/t{i}", 20.0) for i in range(20)]
        big = ps.next_batch(queue, [leg], leg, 0, time.time())
        small = ps.next_batch(queue[:4], [leg], leg, 0, time.time())
        self.assertGreater(len(big), len(small))
        self.assertGreaterEqual(20.0 * len(small), 3 * ps.OVERHEAD)

    def test_a_long_test_is_held_back_for_a_much_faster_simulator_about_to_be_free(self):
        ps.OVERHEAD = 12
        slow = ps.Leg(0, "slow", 1, tempfile.mkdtemp(), 0.5, "/none")
        fast = ps.Leg(1, "fast", 1, tempfile.mkdtemp(), 3.0, "/none")
        now = time.time()
        slow.completed, fast.completed, fast.assigned = [0], [0], [1]
        fast.busy_until = [now + 5]
        queue = [("C/long", 120.0), ("C/short", 10.0)]
        self.assertEqual(ps.next_batch(queue, [slow, fast], slow, 0, now), [])
        fast.busy_until = [now - 1]  # overdue: its prediction failed, nothing is held for it
        self.assertTrue(ps.next_batch(queue, [slow, fast], slow, 0, now))


class MemoryGuard(Manager):
    """The memory guard of the pool services, as the dispatcher applies it: fewer Simulators at the plan, no new batches for the
    withheld ones before each hand-out, at least one always working, back in rotation when the pressure is gone."""

    def setUp(self):
        super().setUp()
        ps._guard_cache.clear()

    def test_counts_leave_out_what_each_guard_withholds_but_never_the_last_simulator(self):
        state = ps.load_state("/nonexistent")
        chosen = ps.apply_guard(state, {"local": 4, "https://w:1": 3, "m@ssh": 2}, withheld_of=lambda t: {"local": 1, "https://w:1": 5}.get(t, 0))
        self.assertEqual(chosen, {"local": 3, "https://w:1": 1, "m@ssh": 2})
        self.assertEqual(state["guard"], {"local": 1, "https://w:1": 2})

    def test_this_macs_count_before_its_guard_goes_to_the_pool_service(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "local-size.json")
        saved = os.environ.get("IOS_POOL_LOCAL_SIZE_FILE")
        try:
            os.environ.pop("IOS_POOL_LOCAL_SIZE_FILE", None)
            ps.write_local_size({"local": 8})  # not asked for: nothing written
            self.assertEqual(os.listdir(d), [])
            os.environ["IOS_POOL_LOCAL_SIZE_FILE"] = path
            ps.write_local_size({"https://w:1": 3})  # no local leg: nothing written
            self.assertEqual(os.listdir(d), [])
            ps.write_local_size({"local": 8, "https://w:1": 3})  # above its configured 6: learned from the runs
            with open(path) as f:
                self.assertEqual(json.load(f)["size"], 8)
            self.assertEqual(os.listdir(d), ["local-size.json"])
        finally:
            if saved is None:
                os.environ.pop("IOS_POOL_LOCAL_SIZE_FILE", None)
            else:
                os.environ["IOS_POOL_LOCAL_SIZE_FILE"] = saved

    def test_the_guard_of_this_mac_and_of_a_worker(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "memory-guard.json")
        with open(path, "w") as f:
            json.dump({"withheld": 2, "updated": time.time()}, f)
        saved = os.environ.get("IOS_POOL_GUARD_FILE"), ps.remote
        os.environ["IOS_POOL_GUARD_FILE"] = path
        ps.remote = lambda url, method, p, body=None: {"ok": True, "memory": {"withheld": 1}} if p == "/v1/health" else None
        try:
            self.assertEqual(ps.guard_withheld("local"), 2)
            self.assertEqual(ps.guard_withheld("https://w:1"), 1)
            self.assertEqual(ps.guard_withheld("m@ssh"), 0)
            with open(path, "w") as f:
                json.dump({"withheld": 2, "updated": time.time() - 3600}, f)  # its service is not running
            ps._guard_cache.clear()
            self.assertEqual(ps.guard_withheld("local"), 0)
            ps.remote = lambda *a, **k: None  # an old worker without a guard, or no answer
            self.assertEqual(ps.guard_withheld("https://w:1"), 0)
        finally:
            ps.remote = saved[1]
            if saved[0] is None:
                os.environ.pop("IOS_POOL_GUARD_FILE", None)
            else:
                os.environ["IOS_POOL_GUARD_FILE"] = saved[0]

    def test_the_guard_is_asked_before_each_batch_and_one_simulator_keeps_working(self):
        calls = []

        def guard():
            calls.append(1)
            return 9  # everything withheld: the floor of one
        queue = [(f"C/t{i}", 1.0) for i in range(15)]
        given, verdict, sims, _ = self.run_legs([(3, 1.0, [[], [], []], {})], queue, guard={0: guard})
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (15, [], []))
        self.assertEqual({k for _, k, _ in given}, {0})
        self.assertEqual((sims[1].ran, sims[2].ran), ([], []))
        self.assertGreaterEqual(len(calls), len(given))

    def test_a_planned_share_runs_on_and_the_simulator_gets_tests_again_when_the_pressure_is_gone(self):
        state = {"withheld": 1}
        queue = [(f"C/t{i}", 1.0) for i in range(30)]
        plan = [["P/a"], ["P/b", "P/c"]]  # Simulator 2 is busy with its planned share when the pressure comes
        sims_ref = []

        def guard():
            if sims_ref and len(sims_ref[0].ran) >= 12:
                state["withheld"] = 0  # the pressure is gone
            return state["withheld"]

        out = self.run_legs_with([(2, 1.0, plan, {})], queue, {0: guard}, sims_ref)
        given, verdict, sims, _ = out
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (33, [], []))
        self.assertIn("P/c", sims[1].ran)                       # its running unit was never taken from it
        first_to_2 = min((i for i, (_, k, _) in enumerate(given) if k == 1), default=None)
        self.assertIsNotNone(first_to_2, "the held-back Simulator got batches again")
        self.assertTrue(any(k == 0 for _, k, _ in given[:first_to_2]))

    def with_overload(self, overloaded, specs, queue):
        """run_legs with {leg index: overloaded()}."""
        original = ps.Leg.__init__

        def init(leg, index, *args, **kw):
            original(leg, index, *args, **kw)
            leg.overloaded_now = overloaded.get(index, lambda: False)
        ps.Leg.__init__ = init
        try:
            return self.run_legs(specs, queue)
        finally:
            ps.Leg.__init__ = original

    def test_an_overloaded_mac_gets_no_batches_but_finishes_its_planned_share(self):
        queue = [(f"C/t{i}", 1.0) for i in range(12)]
        given, verdict, sims, _ = self.with_overload({0: lambda: True}, [(1, 1.0, [["P/a", "P/b"]], {}), (1, 1.0, [[]], {})], queue)
        self.assertEqual((verdict["passed"], verdict["failed"], verdict["not_run"]), (14, [], []))
        self.assertEqual({leg for leg, _, _ in given}, {1})
        self.assertEqual(sorted(sims[0].ran), ["P/a", "P/b"])

    def test_with_every_mac_overloaded_the_run_still_ends(self):
        queue = [(f"C/t{i}", 1.0) for i in range(6)]
        _, verdict, _, _ = self.with_overload({0: lambda: True, 1: lambda: True}, [(1, 1.0, [[]], {}), (1, 1.0, [[]], {})], queue)
        self.assertEqual((verdict["passed"], verdict["not_run"]), (6, []))

    def test_the_load_cooldown_is_read_from_the_same_health_answer(self):
        saved = ps.remote
        answers = {"https://hot:1": {"memory": {"withheld": 0, "load": {"cooling": True}}}, "https://old:1": {"memory": {"withheld": 1}}}
        ps.remote = lambda url, method, path, body=None: answers.get(url)
        try:
            self.assertEqual([ps.host_overloaded(t) for t in ("https://hot:1", "https://old:1", "https://gone:1", "m@ssh")], [True, False, False, False])
            self.assertEqual(ps.guard_withheld("https://old:1"), 1)
        finally:
            ps.remote = saved

    def run_legs_with(self, specs, queue, guard, sims_ref):
        original = FakeSim.__init__

        def remember(sim, *a, **kw):
            original(sim, *a, **kw)
            sims_ref.append(sim)
        FakeSim.__init__ = remember
        try:
            return self.run_legs(specs, queue, guard=guard)
        finally:
            FakeSim.__init__ = original


class CommandLine(unittest.TestCase):
    def test_plan_writes_a_plan_per_host_and_the_tail(self):
        d = tempfile.mkdtemp()
        tests = os.path.join(d, "tests")
        os.makedirs(tests)
        for c, n in (("AUITests", 6), ("BUITests", 4)):
            open(os.path.join(tests, f"{c}.swift"), "w").write("\n".join(f"func test{i}() {{}}" for i in range(n)))
        out = os.path.join(d, "out")
        os.environ["IOS_POOL_SKIP"] = "BUITests/test0"
        try:
            self.assertEqual(ps.main(["x", "plan", os.path.join(d, "model.json"), out, tests, "/none.json", "/none.json", "local|2|1", "https://w:1|3|1.5", "--"]), 0)
        finally:
            del os.environ["IOS_POOL_SKIP"]
        lines = [l.split() for i in (0, 1) for l in open(os.path.join(out, f"plan-{i}.txt"))]
        tail = [l.split()[0] for l in open(os.path.join(out, "tail.txt"))]
        names = sorted([l[1] for l in lines] + tail)
        self.assertEqual(len(names), 9)
        self.assertNotIn("BUITests/test0", names)
        self.assertTrue(all(0 <= int(l[0]) < 3 for l in lines))

    def test_plan_takes_the_unit_tests_as_a_class(self):
        d = tempfile.mkdtemp()
        tests = os.path.join(d, "tests")
        os.makedirs(tests)
        with open(os.path.join(tests, "AUITests.swift"), "w") as f:
            f.write("".join(f"func test{i}() {{}}\n" for i in range(4)))
        out = os.path.join(d, "out")
        self.assertEqual(ps.main(["x", "plan", os.path.join(d, "model.json"), out, tests, "/none.json", "/none.json", "local|2|1", "--",
                                  "AUITests", ps.UNIT_CLASS]), 0)
        planned = [l.split()[1] for l in open(os.path.join(out, "plan-0.txt"))] + [l.split()[0] for l in open(os.path.join(out, "tail.txt"))]
        self.assertEqual(sorted(planned), sorted([f"AUITests/test{i}" for i in range(4)] + [ps.UNIT_TEST]))


unittest.main(argv=["pool-schedule"], verbosity=1, exit=True)
PY
