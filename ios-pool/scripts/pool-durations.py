#!/usr/bin/env python3
"""Duration-aware split of the UI test classes over the pool's Simulators (pool-test.sh).

  pool-durations.py plan <size> <seed.json> <learned.json> <test-dir> <Class>...
      prints "<share> <class> <estimated seconds>" lines: longest class first onto the lightest share (LPT). The estimate of a
      class is what the last runs measured (learned.json), else the committed seed (ui-class-durations.json), else its number
      of tests times DEFAULT_TEST_SECONDS.
  DF_IOS_UI_TARGET (required by `learn`, exit 2 without it): the UI test target whose cases it reads.
  IOS_POOL_SPEEDS (comma list, one factor per worker, default 1) makes a faster worker take proportionally more.
  pool-durations.py learn <learned.json> <log>...
      reads "Test Case '-[<UI target>.Class test]' passed|failed (N seconds)" from xcodebuild logs and averages each
      class' total into learned.json (half old, half new), so the split follows the tests as they change.
"""
import json
import os
import re
import sys

DEFAULT_TEST_SECONDS = 15.0
UI_TARGET = os.environ.get("DF_IOS_UI_TARGET") or ""  # no default: a project's own name; `learn` refuses to run without it
CASE = re.compile(r"Test Case '-\[" + re.escape(UI_TARGET) + r"\.(\w+) \w+\]' (?:passed|failed) \(([0-9.]+) seconds\)")


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def count_tests(test_dir, name):
    try:
        with open(os.path.join(test_dir, name + ".swift"), encoding="utf-8") as f:
            return len(re.findall(r"func test", f.read()))
    except OSError:
        return 1


def estimate(name, seed, learned, test_dir):
    for source in (learned, seed):
        if isinstance(source.get(name), (int, float)) and source[name] > 0:
            return float(source[name])
    return count_tests(test_dir, name) * DEFAULT_TEST_SECONDS


def test_names(test_dir, name):
    try:
        with open(os.path.join(test_dir, name + ".swift"), encoding="utf-8") as f:
            return re.findall(r"func (test\w+)\(", f.read())
    except OSError:
        return []


def plan(size, seed, learned, test_dir, classes, skip=(), speeds=None):
    """Individual tests, not classes, are what is split: UI tests are independent (each launches the app afresh), and a long
    class (IPCameraUITests alone is 325 s) would otherwise be the floor however many Simulators there are. A test's estimate
    is its own recorded duration, else its class' estimate shared out evenly, else DEFAULT_TEST_SECONDS."""
    items = []
    for c in classes:
        names = [n for n in test_names(test_dir, c) if f"{c}/{n}" not in skip]
        if not names:
            if f"{c}" not in skip:
                items.append((c, estimate(c, seed, learned, test_dir)))
            continue
        per_class = estimate(c, seed, learned, test_dir) / max(len(test_names(test_dir, c)), 1)
        for n in names:
            own = learned.get(f"{c}/{n}")
            items.append((f"{c}/{n}", float(own) if isinstance(own, (int, float)) and own > 0 else per_class))
    shares = [[] for _ in range(size)]
    loads = [0.0] * size
    speeds = list(speeds or []) + [1.0] * size
    # the worker that would finish this test earliest: a faster Simulator (a faster Mac) takes more
    for name, seconds in sorted(items, key=lambda x: -x[1]):
        best = min(range(size), key=lambda i: (loads[i] + seconds) / speeds[i])
        shares[best].append((name, seconds))
        loads[best] += seconds
    return shares


CASE_TEST = re.compile(r"Test Case '-\[" + re.escape(UI_TARGET) + r"\.(\w+) (\w+)\]' passed \(([0-9.]+) seconds\)")


def learn(learned_path, logs):
    totals = {}
    tests = {}
    for log in logs:
        try:
            with open(log, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = CASE.search(line)
                    if m:
                        totals[m.group(1)] = totals.get(m.group(1), 0.0) + float(m.group(2))
                    t = CASE_TEST.search(line)
                    if t:
                        tests[f"{t.group(1)}/{t.group(2)}"] = float(t.group(3))
        except OSError:
            pass
    learned = load(learned_path)
    totals.update(tests)  # a test's own time (passed tests only: a failing one's time is a timeout, not its length)
    for name, seconds in totals.items():
        learned[name] = round(seconds if name not in learned else (learned[name] + seconds) / 2, 1)
    if totals:
        os.makedirs(os.path.dirname(os.path.abspath(learned_path)), exist_ok=True)
        with open(learned_path, "w", encoding="utf-8") as f:
            json.dump(learned, f, indent=2, sort_keys=True)
    return totals


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "plan" and len(sys.argv) >= 7:
        size, seed_path, learned_path, test_dir, *classes = sys.argv[2:]
        skip = set(os.environ.get("IOS_POOL_SKIP", "").split())
        speeds = [float(x) for x in os.environ.get("IOS_POOL_SPEEDS", "").split(",") if x.strip()]
        for index, share in enumerate(plan(int(size), load(seed_path), load(learned_path), test_dir, classes, skip, speeds)):
            for name, seconds in share:
                print(index, name, round(seconds))
    elif command == "learn" and len(sys.argv) >= 3:
        if not UI_TARGET:
            print("pool-durations.py: DF_IOS_UI_TARGET is not set (the service config key ui_target or the project file)", file=sys.stderr)
            sys.exit(2)
        learn(sys.argv[2], sys.argv[3:])
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
