#!/usr/bin/env python3
"""Mutation check: does the test suite notice when the logic is wrong?

Plants one small bug at a time in a scratch copy of the package, runs the
suite, and reports which test caught it. A mutation nobody catches
(ESCAPED) is a missing property; one whose original text no longer exists
(STALE) means this list needs updating after a refactor.

    .venv/bin/python tools/mutate.py          # all mutations, ~5 min
    .venv/bin/python tools/mutate.py -k ramp  # only names containing "ramp"

The repo itself is never modified. Exit status is non-zero if anything
escaped or went stale.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = "firewalla_snmp_proxy"

# (name, file under the package, original text, mutated text)
MUTATIONS = [
    # counters.py
    ("counters: ignore statsSinceTs reset", "counters.py",
     "reset_by_ts = bool(since and prev_since and since > prev_since)", "reset_by_ts = False"),
    ("counters: ignore value drop", "counters.py", "reset_by_value = raw < last_raw", "reset_by_value = False"),
    ("counters: fold the new value", "counters.py", "            offset += last_raw\n", "            offset += raw\n"),
    ("counters: forget statsSinceTs", "counters.py",
     'entry["stats_since"] = since or prev_since', 'entry["stats_since"] = prev_since'),
    ("counters: negative raw passes", "counters.py", "raw = max(0, int(raw))", "raw = int(raw)"),
    ("counters: 31-bit Counter32", "counters.py", "return int(value) & MASK32", "return int(value) & 0x7FFFFFFF"),
    ("live: stale value folded at once", "counters.py",
     "if now - first_at < self.reset_grace or raw == first_raw:", "if False:"),
    ("live: frozen stale value believed", "counters.py",
     "< self.reset_grace or raw == first_raw:", "< self.reset_grace:"),
    ("live: older epoch believed", "counters.py",
     "behind = reset_by_value or bool(since and since < prev_since)", "behind = reset_by_value"),
    ("live: suspicion never cleared", "counters.py", "            self._suspect.pop(k, None)\n", ""),
    # live.py
    ("live: old speed kept on link down", "live.py", '        merged.pop("linkSpeed", None)\n', ""),
    ("live: poe added to any port", "live.py", 'if "poeStatus" in port and new', "if new"),
    ("live: bad counters accepted", "live.py",
     "all(_is_count(port.get(f)) for f in COUNTER_FIELDS)", "True"),
    # ramp.py
    ("live: idle does not advance the ramp", "ramp.py", "if seg.cur_at != now:", "if False:"),
    ("ramp: overshoots past the window", "ramp.py", "if frac >= 1.0:", "if frac >= 1.5:"),
    ("ramp: no zero-window guard", "ramp.py",
     "if window <= 0 or window > self.max_window:", "if window > self.max_window:"),
    ("ramp: keeps the old start value", "ramp.py",
     "seg.prev, seg.prev_at = seg.cur, seg.cur_at", "seg.prev_at = seg.cur_at"),
    ("ramp: no resync on decrease", "ramp.py", "if current < seg.cur:", "if False:"),
    ("ramp: smears long outages", "ramp.py",
     "window > self.max_window:", "window > self.max_window * 10:"),
    # poller.py
    ("backoff: no exponent", "poller.py",
     "delay = float(interval) * (2 ** min(MAX_BACKOFF_EXPONENT, max(0, strikes - 1)))", "delay = float(interval)"),
    ("backoff: unbounded exponent", "poller.py",
     "(2 ** min(MAX_BACKOFF_EXPONENT, max(0, strikes - 1)))", "(2 ** max(0, strikes - 1))"),
    ("timeticks: sysUpTime unwrapped", "model.py",
     "return int((up + drift) * 100) % TICKS_MODULUS", "return int((up + drift) * 100)"),
    ("timeticks: discontinuity unwrapped", "model.py",
     "return int(delta * 100) % TICKS_MODULUS", "return int(delta * 100)"),
    ("backoff: Retry-After uncapped", "poller.py",
     "return max(1.0, min(max_backoff, wait))", "return max(1.0, wait)"),
    ("backoff: short Retry-After beats the interval", "poller.py",
     "wait = max(float(exc.retry_after), float(interval))", "wait = float(exc.retry_after)"),
    ("backoff: ignores Retry-After", "poller.py", "if exc.retry_after is not None:", "if False:"),
    ("backoff: no 1 s floor", "poller.py", "    return max(1.0, min(max_backoff, delay))", "    return min(max_backoff, delay)"),
    ("live: every cycle is full", "poller.py",
     "return age >= self.interval - self.live_interval / 2.0", "return True"),
    ("live: no jitter slack", "poller.py",
     "self.interval - self.live_interval / 2.0", "self.interval + self.live_interval / 2.0"),
    ("live: dead endpoint keeps being called", "poller.py",
     ">= LIVE_MAX_FAILURES:", ">= 10 ** 9:"),
    ("live: empty not retried", "poller.py", "for attempt in range(LIVE_ATTEMPTS):", "for attempt in range(1):"),
    ("live: loop never observes", "poller.py",
     "                    self.observe()\n                    if self._strikes:", "                    if self._strikes:"),
    # msp_api.py
    ("guard: off", "msp_api.py", "unsafe = segments & FORBIDDEN_SEGMENTS", "unsafe = set()"),
    ("retry-after: negative allowed", "msp_api.py", "return max(0.0, float(value))", "return float(value)"),
    ("retry-after: naive date is local", "msp_api.py",
     "when = when.replace(tzinfo=datetime.timezone.utc)",
     "when = when.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))"),
    ("retry-after: past date negative", "msp_api.py", "    return max(0.0, delta)", "    return delta"),
    # reachability.py
    ("icmp: unknown counts as down", "reachability.py",
     "            # exactly as they were.\n            return\n", "            # exactly as they were.\n            pass\n"),
    ("icmp: up doesn't clear fails", "reachability.py",
     "            self._fails = 0\n            self._oks += 1", "            self._oks += 1"),
    ("icmp: one extra fail needed", "reachability.py",
     "if self._fails >= self.fail_threshold:", "if self._fails > self.fail_threshold:"),
    ("icmp: rtt kept when down", "reachability.py",
     "            self._fails += 1\n            self.rtt_ms = None", "            self._fails += 1"),
    # oid.py
    ("oid: getnext returns the probe", "oid.py",
     "idx = bisect.bisect_right(self._sorted, tuple(int(x) for x in oid))",
     "idx = bisect.bisect_left(self._sorted, tuple(int(x) for x in oid))"),
    ("oid: every prefix has descendants", "oid.py", "return self._sorted[idx][: len(key)] == key", "return True"),
    # mibs/__init__.py
    ("status: icmp down ignored", "mibs/__init__.py",
     "if self.reach is not None and self.reach.state is DOWN:\n            return POLL_ERROR",
     "if False:\n            return POLL_ERROR"),
    ("status: never-polled is ok", "mibs/__init__.py",
     "        if self.last_poll_ok is None:\n            return POLL_ERROR",
     "        if self.last_poll_ok is None:\n            return POLL_OK"),
    ("online: icmp up ignored", "mibs/__init__.py",
     "            if self.reach.state is UP:\n                return True\n", ""),
    # model.py
    ("ticks: discontinuity before boot", "model.py", "        if delta <= 0:\n            return 0", "        if delta < -1e18:\n            return 0"),
]


def run_suite(tree: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=tree, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=tree, env=env, capture_output=True, text=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-k", default="", help="only mutations whose name contains this")
    args = ap.parse_args()

    bad = 0
    with tempfile.TemporaryDirectory(prefix="mutate-") as scratch:
        tree = os.path.join(scratch, "repo")
        os.makedirs(tree)
        shutil.copytree(os.path.join(ROOT, PKG), os.path.join(tree, PKG),
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(os.path.join(ROOT, "tests"), os.path.join(tree, "tests"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(os.path.join(ROOT, "mibs"), os.path.join(tree, "mibs"))
        shutil.copy(os.path.join(ROOT, "pyproject.toml"), tree)

        # The scratch copy must be what the tests import, not the editable
        # install: a mutation that "nobody catches" because it never loaded
        # would look like a missing property.
        probe = subprocess.run(
            [sys.executable, "-c", "import %s, sys; print(%s.__file__)" % (PKG, PKG)],
            cwd=tree, env=dict(os.environ, PYTHONPATH=tree), capture_output=True, text=True)
        if not probe.stdout.strip().startswith(tree):
            print("scratch copy is not the one imported: %s" % probe.stdout.strip(), file=sys.stderr)
            return 2
        base = run_suite(tree)
        if base.returncode != 0:
            print("suite is red before any mutation:\n" + base.stdout[-2000:], file=sys.stderr)
            return 2

        for name, rel, old, new in MUTATIONS:
            if args.k not in name:
                continue
            path = os.path.join(tree, PKG, rel)
            with open(path, encoding="utf-8") as fh:
                orig = fh.read()
            if orig.count(old) != 1:
                print("%-40s STALE (original text found %d times)" % (name, orig.count(old)))
                bad += 1
                continue
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(orig.replace(old, new))
            try:
                res = run_suite(tree)
            finally:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(orig)
            if res.returncode == 0:
                print("%-40s ESCAPED" % name)
                bad += 1
            else:
                failed = [l.split("::")[-1].split(" ")[0] for l in res.stdout.splitlines()
                          if l.startswith("FAILED") or l.startswith("ERROR")]
                print("%-40s caught by %s" % (name, failed[0] if failed else "(collection error)"))
            sys.stdout.flush()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
