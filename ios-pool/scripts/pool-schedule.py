#!/usr/bin/env python3
"""Plans and schedules a pool-dispatch.sh run over several Macs: a host-neutral model of the UI tests' durations, the Simulator count
of each Mac learned from the real runs, the bulk of the tests planned up front and the rest handed out as the Simulators free up.

The model: a test takes  base(test) / speed(host, simulators)  seconds. Every passed test of every host is an observation
("pool N: ✔ Class/test 12.3 s" in a leg's log); base lengths and speeds are fitted together (alternating medians, so a few tests
that wait rather than compute do not drag a speed), and the median speed is 1. Different tests on different Macs compare fairly:
each test is measured against its own base length, and each Mac at each Simulator count gets its own speed.

The plan: the shortest tests making up about a fifth of the predicted work (IOS_POOL_TAIL_SHARE, default 0.2) are the tail; the
rest is planned longest first onto the Simulator that would finish it earliest (one xcodebuild run each). The tail is a shared queue:
a Simulator that finished its planned share gets the next batch, longest first, sized so the Simulators end together (a share of
what is left in proportion to its speed, at least a few times the start-up cost of an xcodebuild run); a long tail test is held back
from a Simulator when another one, about to be free, would finish it clearly sooner.

The Simulator count of each Mac: the count with the highest throughput (count x speed, base seconds of work per second) among those
measured in at least MIN_RUNS runs; every IOS_POOL_EXPLORE_EVERY-th run (default 3; 0 = never) one Mac, in turn, runs one Simulator
more or fewer than its best, so the counts keep following the Macs' load. A Mac never goes above its configured count + 2.

The memory guard (the service's README "Memory guard"): each Mac's pool service withholds Simulators while that Mac is short of RAM
(its /v1/health "memory": {"withheld": k}; this Mac's own in IOS_POOL_GUARD_FILE). `counts` gives such a Mac k Simulators fewer (at
least one), so the withheld ones are not booted for the run; `serve` asks again before it hands out each tail batch, and a Mac whose
guard withholds more than at the plan gives batches only to its first Simulators that are up (at least one): the others finish what
they run and get nothing more. When the pressure is gone they get batches again, and the next run's counts boot them again.

  Environment: DF_IOS_UNIT_TARGET (required, exit 2 without it): the unit test target, planned as the one item <target>/all.

  pool-schedule.py counts <state.json> <target>|<configured simulators> ...           prints the count of each host, one per line
  pool-schedule.py plan <state.json> <out-dir> <test-dir> <seed.json> <learned.json> <target>|<simulators>|<speed> ... [-- Class ...]
      writes <out-dir>/plan-<i>.txt ("<sim> <Class/test> <seconds>") per host and <out-dir>/tail.txt; IOS_POOL_SKIP leaves tests out
  pool-schedule.py serve <state.json> <out-dir> <i>|<target>|<simulators>|<tail-dir or https> ...
      the tail scheduler while the legs run (local legs through files in their tail directory, https legs through the pool service)
  pool-schedule.py learn <state.json> <run-id> <target>|<simulators>|<leg-log> ...      records a run's observations
"""
import json
import os
import re
import ssl
import statistics
import sys
import time
import urllib.request

PASSED = re.compile(r"pool ([0-9]+): ✔ (\w+)/(\w+) ([0-9.]+) s\s*$")
REMOTE_RUN = re.compile(r"pool-remote: run ([0-9a-f]{12}) started on")
# the client's last line ("pool-remote: run <id> passed (exit 0)", or "... cancelled on"): printed after its final log fetch, so the
# leg's log is complete only then (the service's status says "done" earlier, while the last outcomes are still on their way)
REMOTE_END = re.compile(r"pool-remote: run ([0-9a-f]{12}) (?!started on)")
DEFAULT_TEST_SECONDS = 15.0
# The unit tests as one item (pool-dispatch.sh IOS_POOL_UNIT=1, the service's "unit": true): the whole unit test target, one xcodebuild
# run that reports a single line at its end (log-follow.py --suite), planned like a long UI test so the pool places and governs it
UNIT_CLASS = os.environ.get("DF_IOS_UNIT_TARGET") or ""  # the unit test target (DF_IOS_UNIT_TARGET): no default, main() refuses to run without it
UNIT_TEST = UNIT_CLASS + "/all"
UNIT_PRIOR_SECONDS = 300.0   # until the model has measured it (about 250 s alone on a build Mac)
UNIT_TIMEOUT_FACTOR = 3.0    # it reports only when it ends, so its watchdog waits for the whole run, with room for a loaded Mac
OVERHEAD = float(os.environ.get("IOS_POOL_OVERHEAD", "12"))  # seconds an xcodebuild test-without-building run costs before its first test
TAIL_SHARE = float(os.environ.get("IOS_POOL_TAIL_SHARE", "0.2"))
EXPLORE_EVERY = int(os.environ.get("IOS_POOL_EXPLORE_EVERY", "3"))
MIN_RUNS = 3          # runs at a count before its throughput is trusted
KEEP_PER_GROUP = 6    # newest observations kept per test, host and count: the model follows the Macs as their load changes
MAX_OBSERVATIONS = 6000


# --- state -------------------------------------------------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state.setdefault("observations", [])  # [test, host, simulators, seconds, run]
    state.setdefault("hosts", {})          # host -> {"best": n, "dir": +1|-1}
    state.setdefault("runs", 0)
    return state


def save_state(path, state):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, sort_keys=True)
    os.replace(tmp, path)


def group(host, n):
    return f"{host}|{n}"


# --- the model -----------------------------------------------------------------------------------------------------------------
def fit(observations, iterations=25):
    """(base, speed, runs): base seconds per test, speed per 'host|n', and the distinct runs behind each 'host|n'."""
    by_test, by_group, runs = {}, {}, {}
    for test, host, n, seconds, run in observations:
        if seconds <= 0:
            continue
        g = group(host, n)
        by_test.setdefault(test, []).append((g, seconds))
        by_group.setdefault(g, []).append((test, seconds))
        runs.setdefault(g, set()).add(run)
    speed = {g: 1.0 for g in by_group}
    base = {t: statistics.median(s for _, s in obs) for t, obs in by_test.items()}
    for _ in range(iterations):
        speed = {g: statistics.median(base[t] / s for t, s in obs) for g, obs in by_group.items()}
        base = {t: statistics.median(s * speed[g] for g, s in obs) for t, obs in by_test.items()}
    if speed:
        m = statistics.median(speed.values())
        speed = {g: v / m for g, v in speed.items()}
        base = {t: v / m for t, v in base.items()}
    return base, speed, {g: len(r) for g, r in runs.items()}


def speed_of(speeds, host, n, configured=1.0):
    """The fitted speed of a host at n Simulators; else at its nearest measured count; else the configured factor."""
    if group(host, n) in speeds:
        return speeds[group(host, n)]
    measured = [(abs(int(g.rsplit("|", 1)[1]) - n), v) for g, v in speeds.items() if g.rsplit("|", 1)[0] == host]
    return min(measured)[1] if measured else configured


def prior(test, seed, learned, class_counts):
    """A test the model has not seen: its learned or seeded duration, else its class' share, else a default."""
    if test == UNIT_TEST and not any(isinstance(source.get(test), (int, float)) for source in (learned, seed)):
        return UNIT_PRIOR_SECONDS
    for source in (learned, seed):
        if isinstance(source.get(test), (int, float)) and source[test] > 0:
            return float(source[test])
    cls = test.split("/")[0]
    for source in (learned, seed):
        if isinstance(source.get(cls), (int, float)) and source[cls] > 0:
            return float(source[cls]) / max(class_counts.get(cls, 1), 1)
    return DEFAULT_TEST_SECONDS


def record(state, run, observations):
    """Adds a run's observations, keeping the newest KEEP_PER_GROUP per test, host and count."""
    state["observations"].extend([t, h, n, s, run] for t, h, n, s in observations)
    kept, seen = [], {}
    for obs in reversed(state["observations"]):
        key = (obs[0], obs[1], obs[2])
        seen[key] = seen.get(key, 0) + 1
        if seen[key] <= KEEP_PER_GROUP:
            kept.append(obs)
    state["observations"] = list(reversed(kept))[-MAX_OBSERVATIONS:]


def observations_from_log(text, host, n):
    out = []
    for line in text.splitlines():
        m = PASSED.search(line)
        if m:
            out.append((f"{m.group(2)}/{m.group(3)}", host, n, float(m.group(4))))
    return out


# --- the memory guard ---------------------------------------------------------------------------------------------------------
GUARD_MAX_AGE = 60.0   # a guard state older than this: its service is not running, nothing is withheld
GUARD_EVERY = 5.0      # how often a host's guard is asked again (https: one /v1/health call)
_guard_cache = {}


def host_overloaded(target):
    """Whether a host is in its load cooldown now (the service's README "Load cooldown"; memory_guard.py LoadGuard)."""
    guard_withheld(target)
    return _guard_cache[target][2]


def guard_withheld(target, now=None):
    """How many Simulators the memory guard of a host withholds now: this Mac's from IOS_POOL_GUARD_FILE (written by its pool service),
    an https host's from its /v1/health, 0 for an ssh host or when nothing (fresh) is known."""
    now = now if now is not None else time.time()
    cached = _guard_cache.get(target)
    if cached and now - cached[0] < GUARD_EVERY:
        return cached[1]
    data = None
    if target == "local":
        path = os.environ.get("IOS_POOL_GUARD_FILE", "")
        if path:
            data = load_json(path)
            if not isinstance(data, dict) or time.time() - float(data.get("updated", 0) or 0) > GUARD_MAX_AGE:
                data = None
    elif target.startswith("https://"):
        data = (remote(target, "GET", "/v1/health") or {}).get("memory")
    try:
        withheld = max(0, int((data or {}).get("withheld", 0)))
    except (TypeError, ValueError):
        withheld = 0
    load = (data or {}).get("load")
    _guard_cache[target] = (now, withheld, isinstance(load, dict) and load.get("cooling") is True)
    return withheld


def write_local_size(chosen):
    """This Mac's count for the run, before its memory guard (the pool the guard withholds from), into IOS_POOL_LOCAL_SIZE_FILE when
    set: the pool service shows and guards the Simulators the dispatcher boots, also above the configured count."""
    path = os.environ.get("IOS_POOL_LOCAL_SIZE_FILE", "")
    if not path or "local" not in chosen:
        return
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"size": int(chosen["local"]), "updated": time.time()}, f)
        os.replace(tmp, path)
    except OSError as error:
        print(f"dispatch: could not record this Mac's Simulator count: {error}", file=sys.stderr)


def apply_guard(state, chosen, withheld_of=guard_withheld):
    """The counts after the memory guard: each host's count minus what its guard withholds (at least 1); what was withheld at the plan
    is kept in the state for serve."""
    guard = {}
    for target, n in chosen.items():
        w = withheld_of(target)
        if w:
            guard[target] = min(w, n - 1)
            chosen[target] = max(1, n - w)
    state["guard"] = guard
    return chosen


# --- Simulator counts ----------------------------------------------------------------------------------------------------------
def best_count(host, configured, speeds, runs, current):
    """The measured count (in MIN_RUNS runs or more) with the highest throughput; ties go to fewer Simulators."""
    measured = [(n * speeds[group(host, n)], -n) for n in range(1, configured + 3) if runs.get(group(host, n), 0) >= MIN_RUNS]
    return -max(measured)[1] if measured else current


def choose_counts(state, hosts):
    """hosts: [(target, configured)]. Returns {target: n} for this run (an exploring Mac one off its best) and updates the state."""
    _, speeds, runs = fit(state["observations"])
    run_index = state["runs"]
    explore = EXPLORE_EVERY > 0 and hosts and run_index % EXPLORE_EVERY == EXPLORE_EVERY - 1
    explorer = hosts[(run_index // EXPLORE_EVERY) % len(hosts)][0] if explore else None
    chosen = {}
    for target, configured in hosts:
        h = state["hosts"].setdefault(target, {"best": configured, "dir": -1})
        h["best"] = min(best_count(target, configured, speeds, runs, h.get("best", configured)), configured + 2)
        n = h["best"]
        if target == explorer:
            # the neighbour measured in fewer runs first (the other one is known); the direction alternates otherwise
            options = [m for m in (n - 1, n + 1) if 1 <= m <= configured + 2]
            if options:
                options.sort(key=lambda m: (runs.get(group(target, m), 0), 0 if (m - n) == h.get("dir", -1) else 1))
                n = options[0]
                h["dir"] = -h.get("dir", -1)
        chosen[target] = n
    state["pending"] = chosen
    return chosen


# --- the plan --------------------------------------------------------------------------------------------------------------------
def test_names(test_dir, cls):
    if cls == UNIT_CLASS:
        return [UNIT_TEST.split("/")[1]]
    try:
        with open(os.path.join(test_dir, cls + ".swift"), encoding="utf-8") as f:
            return re.findall(r"func (test\w+)\(", f.read())
    except OSError:
        return []


def make_plan(base, speeds, hosts, tests, tail_share=TAIL_SHARE):
    """hosts: [(target, n, configured speed)]; tests: {name: base seconds}. Returns (shares per host: [[(name, predicted s)]...],
    tail: [(name, base)]) - the tail the shortest tests making up about tail_share of the work."""
    items = sorted(tests.items(), key=lambda x: -x[1])
    total = sum(s for _, s in items)
    tail, tail_work = [], 0.0
    if len(items) > 1 and tail_share > 0:
        for name, s in reversed(items):
            if tail_work + s > total * tail_share:
                break
            tail.append((name, s))
            tail_work += s
    in_tail = {n for n, _ in tail}
    sims = []  # (host index, sim index, speed)
    for i, (target, n, configured) in enumerate(hosts):
        v = speed_of(speeds, target, n, configured)
        sims += [(i, k, v) for k in range(n)]
    shares = [[[] for _ in range(n)] for _, n, _ in hosts]
    finish = [0.0] * len(sims)
    for name, s in items:
        if name in in_tail:
            continue
        best = min(range(len(sims)), key=lambda j: finish[j] + s / sims[j][2])
        i, k, v = sims[best]
        shares[i][k].append((name, s / v))
        finish[best] += s / v
    return shares, sorted(tail, key=lambda x: -x[1])


# --- the run manager: the tail queue, the watchdog, Simulators taken out and back ---------------------------------------------
OUTCOME = re.compile(r"pool ([0-9]+): ([✔✘]) (\w+/\w+) ([0-9.]+) s\s*$")
PLANNED_START = re.compile(r"pool ([0-9]+): [0-9]+ tests, about [0-9]+ s\s*$")
# A failed test that took at least this long (seconds) timed out: XCTest's waits (a Simulator or app that does not answer) end after about
# 60 s, a real assertion fails in a few seconds. It is requeued like every first failure, and counts towards tainting its Simulator.
TIMEOUT_SECONDS = float(os.environ.get("IOS_POOL_TIMEOUT_SECONDS", "45"))
TAINT_TIMEOUTS = int(os.environ.get("IOS_POOL_TAINT_TIMEOUTS", "2"))   # timeouts after which a Simulator gets no more tests in the run
REQUEUE_HOLD = float(os.environ.get("IOS_POOL_REQUEUE_HOLD", "60"))    # seconds a requeued test waits for another Mac before another Simulator of the same Mac may take it
DONE_GRACE = float(os.environ.get("IOS_POOL_DONE_GRACE", "4"))         # seconds the queue and every unit must stay empty before a remote leg is told "done" (its log lags)
MIN_TIMEOUT = float(os.environ.get("IOS_POOL_MIN_TIMEOUT", "120"))  # floor of a unit's watchdog: a model that still underestimates
# A finished unit whose tests left no outcome line on its Simulator did not run them (xcodebuild ended first: the app did not install or
# launch, the runner died). A remote leg's log lags its idle mark, so the unit waits this long for late lines before its tests count as lost.
SETTLE_SECONDS = float(os.environ.get("IOS_POOL_SETTLE_SECONDS", "10"))


class Leg:
    """One host's Simulators as the run manager sees them: what each runs, its progress, its health, and how to reach it."""

    def __init__(self, index, target, n, where, speed, leg_log, plan=None):
        self.index, self.target, self.n, self.where, self.speed, self.leg_log = index, target, n, where, speed, leg_log
        self.assigned = [0] * n        # batches handed to each Simulator
        self.completed = [None] * n    # batches each Simulator took (None: still on its planned share)
        self.busy_until = [0.0] * n    # predicted end of the batch it runs
        self.health = ["up"] * n       # up | down <reason> (the Simulator's own word) | out (taken out by the watchdog, not yet down)
        self.offlined = [0] * n        # offline-<i>-<n> markers sent
        self.unit = [list(t) for t in (plan or [[] for _ in range(n)])]  # the tests of the unit each Simulator runs
        self.unit_started = [None] * n  # when its unit started (planned: its "pool N: k tests" line; batch: when handed out)
        self.last_progress = [None] * n
        self.settling = [None] * n      # when its finished unit was first seen with tests that have no outcome line yet
        self.done_sent = False
        self.run_id = None
        self.ended = False
        self.offset = 0                 # how far the leg's log was read
        self.guard_planned = 0          # Simulators the memory guard withheld when the counts were made (already left out of n)
        self.withheld_now = lambda: guard_withheld(self.target)
        self.overloaded_now = lambda: host_overloaded(self.target)
        self.overloaded = False         # its host is in its load cooldown and gets no batches (for the log)
        self.held = set()               # Simulators held back by the memory guard now (for the log)
        self.tainted = set()            # Simulators that timed out in this run: no more tests (pool-schedule.py serve)
        self.events = []                # (test, simulator, mark, seconds) of the log lines read since serve last looked

    @property
    def label(self):
        return re.split(r"[:/|]", self.target.replace("https://", ""))[0]

    @property
    def remote(self):
        return self.where.startswith("https://")

    def refresh(self, outcomes, now):
        """Reads the Simulators' state and the leg's new log lines (outcomes: test -> [(leg, sim, mark)]). A leg whose process exited
        (the dispatcher's leg-<i>.status) has ended whatever its log says: a worker that refused the run (a failed fetch, busy, unreachable)
        prints no end line, and its planned share must go back to the queue for the others instead of the run waiting for its limit."""
        exited = self.leg_log.endswith(".log") and os.path.exists(self.leg_log[: -len(".log")] + ".status")
        if self.remote:
            self._refresh_remote()
        else:
            for k in range(self.n):
                for name, setter in ((f"idle-{k}", self._set_idle), (f"health-{k}", self._set_health)):
                    try:
                        with open(os.path.join(self.where, name), encoding="utf-8") as f:
                            setter(k, f.read().strip())
                    except (OSError, ValueError):
                        pass
            self.ended = os.path.exists(os.path.join(self.where, "ended"))
        try:
            with open(self.leg_log, encoding="utf-8", errors="replace") as f:
                f.seek(self.offset)
                text = f.read()
        except OSError:
            self.ended = self.ended or exited
            return
        complete = text[: text.rfind("\n") + 1]
        self.offset += len(complete.encode("utf-8"))
        for line in complete.splitlines():
            m = OUTCOME.search(line)
            if m and int(m.group(1)) <= self.n:
                k = int(m.group(1)) - 1
                outcomes.setdefault(m.group(3), []).append((self.index, k, m.group(2)))
                self.events.append((m.group(3), k, m.group(2), float(m.group(4))))
                self.last_progress[k] = now
                if m.group(2) == "✔" and m.group(3) in self.unit[k]:
                    self.unit[k].remove(m.group(3))
                continue
            m = PLANNED_START.search(line)
            if m and int(m.group(1)) <= self.n and self.unit_started[int(m.group(1)) - 1] is None:
                self.unit_started[int(m.group(1)) - 1] = now
            if not self.run_id:
                m = REMOTE_RUN.search(line)
                if m:
                    self.run_id = m.group(1)
                    continue
            if self.remote and REMOTE_END.search(line):
                self.ended = True
        if exited:  # after the log: its last lines (written before the status) still count
            self.ended = True

    def _set_idle(self, k, text):
        self.completed[k] = int(text or 0)

    def _set_health(self, k, text):
        if text.startswith("down"):
            self.health[k] = text
        elif text == "up" and self.health[k] != "out":  # taken out: "up" counts only after the Simulator said "down" (a stale "up" before it saw the marker)
            self.health[k] = "up"

    def _refresh_remote(self):
        if not self.run_id:
            return
        status = remote(self.where, "GET", f"/v1/runs/{self.run_id}")
        if not status:
            return
        # a finished run does not end the leg here: its client still fetches the rest of the log (REMOTE_END in refresh ends it)
        tail = status.get("tail") or {}
        for k, done in tail.get("idle", {}).items():
            if int(k) < self.n:
                self._set_idle(int(k), str(done))
        for k, text in tail.get("health", {}).items():
            if int(k) < self.n:
                self._set_health(int(k), text)

    def usable(self, k):
        return self.health[k] == "up" and not self.ended and k not in self.tainted

    def permitted(self, k):
        """The memory guard, before a batch is handed to Simulator k: fewer than `allowed` Simulators of this leg that are up rank before
        it (at least one always gets work). allowed = n minus what the guard withholds beyond what it withheld at the plan."""
        try:
            extra = max(0, int(self.withheld_now()) - self.guard_planned)
        except Exception:  # an unreadable guard withholds nothing
            extra = 0
        allowed = max(1, self.n - extra)
        ok = sum(1 for j in range(k) if self.usable(j)) < allowed
        if not ok and k not in self.held:
            self.held.add(k)
            print(f"run: {self.target} Simulator {k + 1}: memory pressure: no new tests ({allowed} of {self.n} get tests)", flush=True)
        elif ok and k in self.held:
            self.held.discard(k)
            print(f"run: {self.target} Simulator {k + 1}: memory pressure lower: gets tests again", flush=True)
        return ok

    def cools_down(self, legs):
        """The load cooldown, before a batch is handed to this leg: an overloaded host gets none while a host that is not could take it (with
        none left it does, so the run ends)."""
        def overloaded(leg):
            try:
                return bool(leg.overloaded_now())
            except Exception:  # an unreadable guard holds nothing back
                return False
        held = overloaded(self) and any(any(leg.usable(j) for j in range(leg.n)) and not overloaded(leg) for leg in legs if leg is not self)
        if held != self.overloaded:
            self.overloaded = held
            print(f"run: {self.target}: " + ("overloaded: cooldown, no new tests" if held else "load cooldown over: gets tests again"), flush=True)
        return held

    def idle(self, k):
        return self.usable(k) and self.completed[k] is not None and self.completed[k] == self.assigned[k]

    def give(self, k, tests, now):
        batch = self.assigned[k] + 1
        if self.remote:
            if not self.run_id or remote(self.where, "POST", f"/v1/runs/{self.run_id}/tail", {"sim": k, "batch": batch, "tests": tests}) is None:
                return False
        else:
            path = os.path.join(self.where, f"batch-{k}-{batch}.txt")
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                f.write("\n".join(tests) + "\n")
            os.replace(path + ".tmp", path)
        self.assigned[k] = batch
        self.unit[k] = list(tests)
        self.unit_started[k] = now
        self.last_progress[k] = None
        return True

    def take_out(self, k):
        """The watchdog's verdict: stop the Simulator's unit and keep it out until its health check passes."""
        self.offlined[k] += 1
        if self.remote:
            if not self.run_id or remote(self.where, "POST", f"/v1/runs/{self.run_id}/tail", {"offline": k}) is None:
                return False
        else:
            open(os.path.join(self.where, f"offline-{k}-{self.offlined[k]}"), "w").close()
        self.health[k] = "out"
        return True

    def finish(self):
        if self.done_sent:
            return True
        if self.remote:
            if self.ended or (self.run_id and remote(self.where, "POST", f"/v1/runs/{self.run_id}/tail", {"done": True}) is not None):
                self.done_sent = True
        else:
            open(os.path.join(self.where, "done"), "w").close()
            self.done_sent = True
        return self.done_sent


def remote(url, method, path, body=None):
    """A call to a worker's pool service with the coordinator's key (DF_IOS_POOL_KEY_FILE) and pinned certificate (DF_IOS_POOL_CACERT)."""
    try:
        # the legacy name is only for a direct call: pool-dispatch.sh maps it already
        key_file = os.environ.get("DF_IOS_POOL_KEY_FILE") or os.environ.get("BZ_POOL_KEY_FILE") or os.path.expanduser("~/.config/device-farm/ios-pool.key")  # COMPAT(legacy)
        with open(key_file, encoding="utf-8") as f:
            key = f.read().strip()
    except OSError:
        return None
    cafile = os.environ.get("DF_IOS_POOL_CACERT") or os.environ.get("BZ_POOL_CACERT") or None  # COMPAT(legacy): legacy name
    context = ssl.create_default_context(cafile=cafile) if cafile else ssl._create_unverified_context()
    req = urllib.request.Request(url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15, context=context if url.startswith("https") else None) as r:
            return json.loads(r.read() or b"{}")
    except Exception:  # an unreachable or refusing worker: the manager tries again next tick
        return None


def next_batch(queue, legs, leg, k, now):
    """The tests for Simulator k of leg, or [] to hold it back this tick."""
    remaining = sum(s for _, s in queue)
    capacity = sum(l.speed * sum(1 for j in range(l.n) if l.usable(j)) for l in legs) or 1.0
    want = max(remaining * leg.speed / capacity, 3 * OVERHEAD * leg.speed)
    first_name, first_base = queue[0]
    mine = OVERHEAD + first_base / leg.speed
    # another Simulator in the tail, free soon, that would finish the longest remaining test clearly sooner gets it instead
    for other in legs:
        for j in range(other.n):
            if (other is leg and j == k) or not other.usable(j) or other.completed[j] is None or other.idle(j) or other.busy_until[j] < now:
                continue
            theirs = other.busy_until[j] - now + OVERHEAD + first_base / other.speed
            if theirs < mine - max(10.0, 0.2 * mine) and len(queue) > 1:
                return []
    batch, work = [], 0.0
    for name, s in queue:  # longest first, until the batch is worth its xcodebuild start
        batch.append(name)
        work += s
        if work >= want:
            break
    return batch


def unit_timeout(tests, leg, expected):
    """The watchdog's limit for the next test of a unit: 1.5 x its longest test (the larger of the model's prediction on this Simulator
    and the longest time that test was ever recorded), never under MIN_TIMEOUT; UNIT_TIMEOUT_FACTOR x the unit tests' run when the unit
    holds them (they report only at their end)."""
    longest = max((expected(t, leg) for t in tests), default=0.0)
    if UNIT_TEST in tests:  # no line until the whole target ran: the watchdog waits for all of it
        return max(UNIT_TIMEOUT_FACTOR * expected(UNIT_TEST, leg), 1.5 * longest, MIN_TIMEOUT)
    return max(1.5 * longest, MIN_TIMEOUT)


def verdict(expected_tests, outcomes):
    """Every test must have passed somewhere: (passed, failed: a ✘ and no ✔ anywhere, not run)."""
    passed = sorted(t for t in expected_tests if any(m == "✔" for _, _, m in outcomes.get(t, [])))
    failed = sorted(t for t in expected_tests if t not in passed and outcomes.get(t))
    not_run = sorted(t for t in expected_tests if not outcomes.get(t))
    return passed, failed, not_run


def serve(legs, queue, tick=0.5, deadline=None, base=None, longest_seen=None, legs_ended=None, out_dir=None):
    """Runs the run: hands the tail out, watches every Simulator's unit (taken out after 1.5 x its longest test without a finished test,
    its unfinished tests back to the front of the queue), gives recovered Simulators work again, tells the legs the tail is over only
    when nothing is left anywhere, and writes verdict.json when the legs ended (legs_ended: a file the dispatcher creates)."""
    base = base or {}
    longest_seen = longest_seen or {}
    queue = sorted(queue, key=lambda x: -x[1])
    expected_tests = {name for name, _ in queue} | {t for leg in legs for unit in leg.unit for t in unit}
    outcomes, given, taken_back = {}, [], []
    failed_on = {}        # test -> {(leg index, simulator)} it failed on
    timeout_on = {}       # test -> {(leg index, simulator)} it timed out on
    timeouts = {}         # (leg index, simulator) -> timeouts so far
    requeued = {}         # test -> when it was put back after a failure (once per test: a second failure is a real one)
    tainted, tainted_hosts = [], set()   # lines for the summary; legs whose whole Mac is tainted
    quiet_since = None

    def expected(test, leg):
        return max(base.get(test, DEFAULT_TEST_SECONDS) / leg.speed, longest_seen.get(test, 0.0))

    def requeue(tests):
        nonlocal queue
        back = [(t, base.get(t, DEFAULT_TEST_SECONDS)) for t in tests if not any(m == "✔" for _, _, m in outcomes.get(t, []))]
        queue = sorted(queue + [b for b in back if b[0] not in {q[0] for q in queue}], key=lambda x: -x[1])
        return [t for t, _ in back]

    def passed_somewhere(test):
        return any(m == "✔" for _, _, m in outcomes.get(test, []))

    def other_usable(leg, k):
        return any(l.usable(j) for l in legs for j in range(l.n) if not (l is leg and j == k))

    def taint(leg, k, why):
        """No more tests for this Simulator in this run, its unstarted tests back in the queue; never the last Simulator that can still run."""
        if k in leg.tainted or not other_usable(leg, k):
            return False
        leg.tainted.add(k)
        line = f"[{leg.label}] Simulator {k + 1} {why}"
        tainted.append(line)
        print(f"taint: {line}", flush=True)
        if leg.unit[k] and not leg.ended and leg.take_out(k):
            back = requeue(leg.unit[k])
            leg.unit[k] = []
            taken_back.append((leg.index, k, back))
            if back:
                print(f"run: {leg.target} Simulator {k + 1}: tainted: {len(back)} unfinished tests back in the queue", flush=True)
        if len(leg.tainted) >= 2 and leg.index not in tainted_hosts and any(l.usable(j) for l in legs if l is not leg for j in range(l.n)):
            tainted_hosts.add(leg.index)
            tainted.append(f"[{leg.label}] host ({len(leg.tainted)} Simulators tainted)")
            print(f"taint: host {leg.label} ({len(leg.tainted)} Simulators tainted): no more tests for it", flush=True)
            for j in range(leg.n):
                if j in leg.tainted:
                    continue
                leg.tainted.add(j)
                if leg.unit[j] and not leg.ended and leg.take_out(j):
                    back = requeue(leg.unit[j])
                    leg.unit[j] = []
                    taken_back.append((leg.index, j, back))
        return True

    def handle_events(now):
        """A first failure goes back in the queue for another Simulator; timeouts count against their Simulator (taint)."""
        for leg in legs:
            events, leg.events = leg.events, []
            for test, k, mark, seconds in events:
                if test == UNIT_TEST:
                    continue  # the unit tests are never run again: a flaky one must show
                here = (leg.index, k)
                if mark == "✔":
                    for (li, sk) in sorted(timeout_on.get(test, ())):
                        if (li, sk) != here and sk not in legs[li].tainted:
                            taint(legs[li], sk, f"after a timeout ({test} passed on another Simulator)")
                    continue
                failed_on.setdefault(test, set()).add(here)
                timed_out = seconds >= TIMEOUT_SECONDS
                if timed_out:
                    timeout_on.setdefault(test, set()).add(here)
                    timeouts[here] = timeouts.get(here, 0) + 1
                if test not in requeued and not passed_somewhere(test):
                    requeued[test] = now
                    if test not in {q[0] for q in queue}:
                        queue.append((test, base.get(test, DEFAULT_TEST_SECONDS)))
                        queue.sort(key=lambda x: -x[1])
                    print(f"requeue: {test} {'timed out' if timed_out else 'failed'} on [{leg.label}] Simulator {k + 1} after {seconds:.0f} s: "
                          f"to another Simulator", flush=True)
                if timed_out and timeouts[here] >= TAINT_TIMEOUTS and k not in leg.tainted:
                    taint(leg, k, f"after {timeouts[here]} timeouts")

    def eligible(test, leg, k, now):
        """May Simulator k of leg run this test? Never one it failed on; the same Mac only after REQUEUE_HOLD when another Mac can still take it."""
        failed = failed_on.get(test)
        if not failed:
            return True
        if (leg.index, k) in failed:
            return False
        if any(li == leg.index for li, _ in failed) and now - requeued.get(test, 0) < REQUEUE_HOLD:
            return not any(l.index != leg.index and any(l.usable(j) and (l.index, j) not in failed for j in range(l.n)) for l in legs)
        return True

    def ran_here(test, leg, k):
        return any(li == leg.index and sk == k for li, sk, _ in outcomes.get(test, ()))

    def runnable_somewhere(test):
        return any(not l.ended and (l.index, j) not in failed_on.get(test, ()) and j not in l.tainted for l in legs for j in range(l.n))

    while True:
        now = time.time()
        for leg in legs:
            leg.refresh(outcomes, now)
        handle_events(now)
        for leg in legs:
            for k in range(leg.n):
                if not leg.unit[k]:
                    continue
                if leg.completed[k] is not None and leg.completed[k] == leg.assigned[k]:
                    # the unit finished (its failures are outcomes of their own); a test with no outcome line from this Simulator did not run
                    lost = [t for t in leg.unit[k] if t != UNIT_TEST and not ran_here(t, leg, k)]
                    if lost and (leg.settling[k] is None or now - leg.settling[k] < SETTLE_SECONDS):
                        leg.settling[k] = leg.settling[k] or now  # its log may still be on the way
                        continue
                    leg.settling[k] = None
                    leg.unit[k] = []
                    if lost:
                        ran_nothing = leg.last_progress[k] is None
                        for t in lost:
                            failed_on.setdefault(t, set()).add((leg.index, k))  # never on this Simulator again
                        back = requeue(lost)
                        print(f"run: {leg.target} Simulator {k + 1}: its unit ended without running {len(lost)} tests: back in the queue",
                              flush=True)
                        if ran_nothing:
                            taint(leg, k, f"after a unit that ran none of its {len(lost)} tests")
                    continue
                if leg.ended or leg.health[k].startswith("down"):
                    back = requeue(leg.unit[k])
                    leg.unit[k] = []
                    why = ("its leg ended" + ("" if leg.run_id or not leg.remote else " before its run started (refused or unreachable)")) \
                        if leg.ended else f"it is down ({leg.health[k][5:]})"
                    if back:
                        print(f"run: {leg.target} Simulator {k + 1}: {why}: {len(back)} unfinished tests back in the queue", flush=True)
                    continue
                if leg.health[k] != "up" or leg.unit_started[k] is None:
                    continue
                since = leg.last_progress[k] or leg.unit_started[k]
                limit = unit_timeout(leg.unit[k], leg, expected) + (0 if leg.last_progress[k] else OVERHEAD)
                if now - since > limit and leg.take_out(k):
                    back = requeue(leg.unit[k])
                    leg.unit[k] = []
                    taken_back.append((leg.index, k, back))
                    print(f"run: {leg.target} Simulator {k + 1}: no test finished in {int(now - since)} s (limit {int(limit)} s): taken out of "
                          f"the pool until its health check passes; {len(back)} tests back in the queue", flush=True)
        for item in [q for q in queue if q[0] in failed_on and not runnable_somewhere(q[0])]:
            queue.remove(item)  # a requeued test with no other Simulator left to run it stays failed
            print(f"requeue: {item[0]}: no other Simulator left to run it: it stays failed", flush=True)
        for leg in legs:
            for k in range(leg.n):
                mine = [q for q in queue if eligible(q[0], leg, k, now)] if queue else []
                if not mine or leg.unit[k] or not leg.idle(k) or leg.cools_down(legs) or not leg.permitted(k):  # unit: still settling
                    continue
                batch = next_batch(mine, legs, leg, k, now)
                if batch and leg.give(k, batch, now):
                    work = sum(s for name, s in queue if name in batch)
                    leg.busy_until[k] = now + OVERHEAD + work / leg.speed
                    queue = [q for q in queue if q[0] not in batch]
                    given.append((leg.index, k, batch))
                    print(f"tail: {len(batch)} tests to {leg.target} Simulator {k + 1}: {' '.join(batch)}", flush=True)
        in_flight = any(leg.unit[k] and (not leg.ended or leg.settling[k] is not None) for leg in legs for k in range(leg.n))
        if not queue and not in_flight:
            quiet_since = quiet_since or now
            if now - quiet_since >= (DONE_GRACE if any(leg.remote for leg in legs) else 0):
                for leg in legs:
                    leg.finish()
        else:
            quiet_since = None
        all_ended = all(leg.ended for leg in legs) or (legs_ended and os.path.exists(legs_ended))
        if all_ended or (deadline and now > deadline):
            for leg in legs:  # the last lines of the logs
                leg.refresh(outcomes, time.time())
            passed, failed, not_run = verdict(expected_tests, outcomes)
            if out_dir:
                with open(os.path.join(out_dir, "verdict.json"), "w", encoding="utf-8") as f:
                    json.dump({"passed": len(passed), "failed": failed, "not_run": not_run, "taken_back": len(taken_back),
                           "tainted": tainted, "requeued": sorted(requeued)}, f)
            if tainted:
                print("run: tainted in this run: " + "; ".join(tainted), flush=True)
            if queue:
                print(f"run: every leg ended with {len(queue)} tests never handed out", flush=True)
            return given
        time.sleep(tick)


# --- command line ---------------------------------------------------------------------------------------------------------------
def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def main(argv):
    command = argv[1] if len(argv) > 1 else ""
    if not UNIT_CLASS:
        print("pool-schedule.py: DF_IOS_UNIT_TARGET is not set (the service config key unit_target or the project file)", file=sys.stderr)
        return 2
    if command == "counts" and len(argv) >= 4:
        state = load_state(argv[2])
        hosts = [(spec.rsplit("|", 1)[0], int(spec.rsplit("|", 1)[1])) for spec in argv[3:]]
        chosen = choose_counts(state, hosts)
        before = dict(chosen)
        apply_guard(state, chosen)
        for target, n in chosen.items():
            if n != before[target]:
                print(f"dispatch: {target}: {n} Simulators instead of {before[target]}: its memory guard withholds "
                      f"{before[target] - n} (the host is short of RAM)", file=sys.stderr)
        save_state(argv[2], state)
        write_local_size(before)
        for target, _ in hosts:
            print(chosen[target])
        return 0
    if command == "plan" and len(argv) >= 8:
        state_path, out_dir, test_dir, seed_path, learned_path = argv[2:7]
        rest = argv[7:]
        classes = rest[rest.index("--") + 1:] if "--" in rest else []
        specs = rest[: rest.index("--")] if "--" in rest else rest
        hosts = []
        for spec in specs:
            target, n, configured = spec.rsplit("|", 2)
            hosts.append((target, int(n), float(configured)))
        state = load_state(state_path)
        base, speeds, _ = fit(state["observations"])
        if not classes:
            classes = sorted(f[: -len(".swift")] for f in os.listdir(test_dir) if f.endswith("UITests.swift"))
        skip = set(os.environ.get("IOS_POOL_SKIP", "").split())
        seed, learned = load_json(seed_path), load_json(learned_path)
        counts = {c: len(test_names(test_dir, c)) for c in classes}
        tests = {}
        for c in classes:
            for t in test_names(test_dir, c):
                name = f"{c}/{t}"
                if name not in skip:
                    tests[name] = base.get(name) or prior(name, seed, learned, counts)
        shares, tail = make_plan(base, speeds, hosts, tests)
        os.makedirs(out_dir, exist_ok=True)
        for i, host_shares in enumerate(shares):
            with open(os.path.join(out_dir, f"plan-{i}.txt"), "w", encoding="utf-8") as f:
                for k, share in enumerate(host_shares):
                    for name, seconds in share:
                        f.write(f"{k} {name} {round(seconds)}\n")
        with open(os.path.join(out_dir, "tail.txt"), "w", encoding="utf-8") as f:
            for name, s in tail:
                f.write(f"{name} {round(s, 1)}\n")
        for i, (target, n, configured) in enumerate(hosts):
            v = speed_of(speeds, target, n, configured)
            print(f"{i} {round(v, 3)}")
        return 0
    if command == "serve" and len(argv) >= 5:
        state = load_state(argv[2])
        base, speeds, _ = fit(state["observations"])
        longest_seen = {}
        for test, _, _, seconds, _ in state["observations"]:
            longest_seen[test] = max(longest_seen.get(test, 0.0), seconds)
        out_dir = argv[3]
        queue = []
        with open(os.path.join(out_dir, "tail.txt"), encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    queue.append((parts[0], float(parts[1])))
                    base.setdefault(parts[0], float(parts[1]))
        legs = []
        for spec in argv[4:]:
            index, target, n, where, configured = spec.split("|", 4)
            plan = [[] for _ in range(int(n))]
            try:
                with open(os.path.join(out_dir, f"plan-{index}.txt"), encoding="utf-8") as f:
                    for line in f:
                        parts = line.split()
                        if len(parts) == 3 and int(parts[0]) < int(n):
                            plan[int(parts[0])].append(parts[1])
                            base.setdefault(parts[1], float(parts[2]))
            except OSError:
                pass
            legs.append(Leg(int(index), target, int(n), where, speed_of(speeds, target, int(n), float(configured)),
                            os.path.join(out_dir, f"leg-{index}.log"), plan))
            legs[-1].guard_planned = int(state.get("guard", {}).get(target, 0))
        serve(legs, queue, base=base, longest_seen=longest_seen, legs_ended=os.path.join(out_dir, "legs-ended"), out_dir=out_dir)
        return 0
    if command == "learn" and len(argv) >= 4:
        state = load_state(argv[2])
        run = argv[3]
        found = []
        for spec in argv[4:]:
            target, n, log = spec.rsplit("|", 2)
            try:
                with open(log, encoding="utf-8", errors="replace") as f:
                    found += observations_from_log(f.read(), target, int(n))
            except OSError:
                continue
        record(state, run, found)
        state["runs"] = state.get("runs", 0) + 1
        state.pop("pending", None)
        save_state(argv[2], state)
        _, speeds, runs = fit(state["observations"])
        for g in sorted(speeds):
            print(f"model: {g.replace('|', ' with ')} Simulators: speed {speeds[g]:.2f} ({runs[g]} runs)")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
