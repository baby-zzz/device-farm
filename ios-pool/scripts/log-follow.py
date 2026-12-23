#!/usr/bin/env python3
"""Follows a growing log file and prints its complete lines as they appear, each with a prefix, until DONEFILE exists (then drains the rest).
  log-follow.py FILE PREFIX DONEFILE [--tests | --suite NAME | --grep REGEX]
--tests   prints one line per finished XCTest from an xcodebuild log:  "<prefix>✔ Class/test 12.3 s" or "<prefix>✘ Class/test 12.3 s"
--suite   one line for the whole xcodebuild run, the way --tests reports a test: "<prefix>✔ NAME 251.0 s" at "** TEST [EXECUTE ]SUCCEEDED **"
          (test-without-building says EXECUTE), "<prefix>✘ NAME ..." at "** TEST [EXECUTE ]FAILED **" (the unit tests: Swift Testing prints no XCTest
          lines, and the pool counts the whole target as one test, <unit target>/all), timed from the follower's start
--grep    prints only the lines matching REGEX
Used by pool-test.sh (a line per test as each Simulator finishes it) and pool-dispatch.sh (the legs' lines, prefixed with the Mac)."""
import os
import re
import sys
import time

TEST = re.compile(r"Test Case '-\[(?:[\w.]+\.)?(\w+) (\w+)\]' (passed|failed) \(([\d.]+) seconds\)")
SUITE_END = re.compile(r"^\*\* TEST (?:EXECUTE )?(SUCCEEDED|FAILED) \*\*")
STARTED = time.time()


def render(line, mode, pattern):
    if mode == "suite":
        m = SUITE_END.search(line)
        return f"{'✔' if m.group(1) == 'SUCCEEDED' else '✘'} {pattern} {time.time() - STARTED:.1f} s" if m else None
    if mode == "tests":
        m = TEST.search(line)
        return f"{'✔' if m.group(3) == 'passed' else '✘'} {m.group(1)}/{m.group(2)} {float(m.group(4)):.1f} s" if m else None
    if mode == "grep":
        return line if pattern.search(line) else None
    return line


def main(argv):
    if len(argv) < 4:
        print(__doc__, file=sys.stderr)
        return 2
    path, prefix, done = argv[1:4]
    mode, pattern = "plain", None
    if "--tests" in argv[4:]:
        mode = "tests"
    elif "--suite" in argv[4:]:
        mode, pattern = "suite", argv[argv.index("--suite") + 1]
    elif "--grep" in argv[4:]:
        mode, pattern = "grep", re.compile(argv[argv.index("--grep") + 1])
    offset, pending = 0, b""
    finished = False
    while True:
        finished = os.path.exists(done)  # read once more after seeing it: the last lines are written before the file is
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                chunk = f.read()
        except OSError:
            chunk = b""
        if chunk:
            offset += len(chunk)
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for raw in lines:
                out = render(raw.decode("utf-8", "replace").rstrip("\r"), mode, pattern)
                if out is not None:
                    print(prefix + out, flush=True)
        elif finished:
            if pending:
                out = render(pending.decode("utf-8", "replace"), mode, pattern)
                if out is not None:
                    print(prefix + out, flush=True)
            return 0
        if not chunk:
            time.sleep(float(os.environ.get("DF_IOS_FOLLOW_POLL") or os.environ.get("BZ_FOLLOW_POLL", "2")))  # COMPAT(legacy)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
