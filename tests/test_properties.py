"""Property-based tests (Hypothesis) of the proxy's decision logic.

The example tests elsewhere pin known inputs to known outputs. These state
what must hold for *every* input in a domain -- any sequence of counter
readings, any Retry-After header, any run of ping results, any OID tree --
and let Hypothesis search for a counterexample and shrink it to the smallest
one.

Tests marked ``xfail(strict=True)`` are open FINDINGS: properties the code
does not yet satisfy (see CHANGELOG "Open findings"). ``strict`` means the
suite goes red the moment one is fixed, so the marker is removed with the fix.
Each finding's ``raises=`` names the exact failure, so an unrelated error in
the same test still fails loudly.
"""

from __future__ import annotations

import copy
import datetime
import email.utils
import os
import tempfile
import time
from unittest import mock

import pytest
from hypothesis import HealthCheck, assume, example, given, settings, strategies as st
from pyasn1.type.error import ValueConstraintError

from firewalla_snmp_proxy import msp_api
from firewalla_snmp_proxy.counters import MASK32, MASK64, CounterStore, as_counter32, as_counter64
from firewalla_snmp_proxy.mibs import POLL_ERROR, POLL_OK, POLL_STALE, SwitchContext
from firewalla_snmp_proxy.model import Switch
from firewalla_snmp_proxy.msp_api import (FORBIDDEN_SEGMENTS, MspClient, MspError, MspRateLimited,
                                          parse_retry_after)
from firewalla_snmp_proxy.oid import OidTree
from firewalla_snmp_proxy.poller import JITTER, rate_limit_delay
from firewalla_snmp_proxy.ramp import CounterRamp
from firewalla_snmp_proxy.reachability import DOWN, UNKNOWN, UP, ReachabilityMonitor
from firewalla_snmp_proxy.tree_builder import build_tree

from .conftest import NETWORKS, load_fixture

SETTINGS = settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow])
SLOW = settings(SETTINGS, max_examples=40)

MAC, PORT, FIELD = "20:6D:31:00:00:01", 3, "rxBytes"
TICKS_MAX = 2**32 - 1           # TimeTicks / Gauge32 / Counter32 ceiling
DAY = 86400


# ---------------------------------------------------------------------------
# CounterStore: raw API readings -> monotonic published counter
# ---------------------------------------------------------------------------

readings = st.lists(
    st.tuples(st.integers(0, 2**62), st.one_of(st.none(), st.integers(0, 2**40))),
    min_size=1, max_size=60,
)


@SETTINGS
@given(rs=readings)
def test_the_published_counter_never_decreases(rs):
    """Any sequence of raw values and statsSinceTs, including resets, garbage
    drops and missing timestamps: what goes out over SNMP only ever rises."""
    store = CounterStore(None)
    out = [store.update(MAC, PORT, FIELD, raw, since) for raw, since in rs]
    assert out == sorted(out)


# A port's real life: traffic, counter resets (to 0) and proxy polls.
life = st.lists(
    st.one_of(
        st.tuples(st.just("traffic"), st.integers(0, 10**13)),
        st.tuples(st.just("reset"), st.just(0)),
        st.tuples(st.just("poll"), st.just(0)),
    ),
    max_size=80,
)


@SETTINGS
@given(events=life, ts_signal=st.booleans())
def test_every_observable_byte_is_counted_exactly_once(events, ts_signal):
    """Between two polls the published counter rises by exactly the traffic
    in between; across a reset, by exactly the traffic since the reset (bytes
    between the previous poll and the reset are never seen by anyone).

    ts_signal=True: the reset advanced statsSinceTs (the API's own signal).
    ts_signal=False: only the value dropped -- a reset followed by enough
    traffic to climb back over the old reading is undetectable by design, so
    those polls are not asserted on.
    """
    store = CounterStore(None)
    raw, since = 0, 1_700_000_000
    pub_prev = last_raw = None
    since_poll, since_reset = 0, None
    for kind, n in events:
        if kind == "traffic":
            raw += n
            since_poll += n
            if since_reset is not None:
                since_reset += n
        elif kind == "reset":
            raw = 0
            since += 1
            since_reset = 0
        else:
            pub = store.update(MAC, PORT, FIELD, raw, since if ts_signal else None)
            detectable = pub_prev is None or ts_signal or since_reset is None or raw < last_raw
            if pub_prev is not None and detectable:
                expected = since_reset if since_reset is not None else since_poll
                assert pub - pub_prev == expected
            pub_prev, last_raw = pub, raw
            since_poll, since_reset = 0, None


@SETTINGS
@given(rs=readings, cut=st.integers(0, 60))
def test_a_restart_after_a_save_changes_nothing(rs, cut):
    """Save, stop, start a fresh process from the file: the published values
    are exactly those of a process that never stopped."""
    cut = min(cut, len(rs))
    ref = CounterStore(None)
    expected = [ref.update(MAC, PORT, FIELD, raw, s) for raw, s in rs]
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "counters.json")
        first = CounterStore(path)
        got = [first.update(MAC, PORT, FIELD, raw, s) for raw, s in rs[:cut]]
        first.save(force=True)
        second = CounterStore(path)
        got += [second.update(MAC, PORT, FIELD, raw, s) for raw, s in rs[cut:]]
    assert got == expected


@SETTINGS
@given(rs=st.lists(st.integers(-2**40, 2**40), min_size=1, max_size=30))
def test_a_negative_raw_reading_counts_as_zero(rs):
    """Garbage from the API (a negative counter) never reaches SNMP: it is
    treated as 0, so the published value is that of the clamped sequence."""
    a, b = CounterStore(None), CounterStore(None)
    assert ([a.update(MAC, PORT, FIELD, r) for r in rs]
            == [b.update(MAC, PORT, FIELD, max(0, r)) for r in rs])


@SETTINGS
@given(v=st.integers(0, 2**80))
def test_32_and_64_bit_counters_are_views_of_one_value(v):
    """ifInOctets is ifHCInOctets mod 2^32, so both wrap exactly as a real
    agent's would and an NMS can mix them."""
    assert as_counter32(v) == as_counter64(v) & MASK32 == v % 2**32
    assert 0 <= as_counter64(v) <= MASK64


# ---------------------------------------------------------------------------
# CounterRamp: slow upstream refresh -> smooth counter at the NMS's cadence
# ---------------------------------------------------------------------------

def ramp_run(steps, max_window=2250.0):
    """steps: (counter increase, seconds until the next request)."""
    r = CounterRamp(max_window)
    cur, now, out = 0, 1_000_000.0, []
    for inc, dt in steps:
        cur += inc
        out.append((cur, r.value("k", cur, now)))
        now += dt
    return out


steps_any = st.lists(
    st.tuples(st.one_of(st.just(0), st.integers(0, 2**50), st.integers(0, 2**64)), st.floats(0, 3000)),
    min_size=1, max_size=60,
)


@SETTINGS
@example(steps=[(0, 900.0), (2**60 - 1, 899.99), (0, 0.02)])
@given(steps=steps_any)
def test_the_ramp_never_decreases_and_never_overtakes_the_truth(steps):
    """Any jump up to 2^64 in one window: the ramped counter is non-decreasing
    and never above the latest real reading (it only redistributes bytes in
    time). Includes deltas past 2^53, where the delta * fraction product is
    a float -- it still never rounds past the delta (checked 2026-11-19)."""
    out = ramp_run(steps)
    served = [s for _, s in out]
    assert served == sorted(served)
    assert all(s <= c for c, s in out)


@SETTINGS
@given(rate=st.integers(0, 2_500_000_000 // 8), phase=st.floats(1, 299), windows=st.integers(3, 12))
def test_a_steady_rate_reads_steady_at_a_faster_nms_cadence(rate, phase, windows):
    """900 s MSP refresh, 300 s NMS poll: after the first window every NMS
    delta is the true 300 s of traffic (+-1 byte of truncation), not the raw
    sawtooth of 0, 0, 3x."""
    r = CounterRamp(2.5 * 900)
    deltas, prev = [], None
    for k in range(windows * 3):
        t = phase + 300.0 * k
        upstream = rate * 900 * int(t // 900)      # what the last MSP poll returned
        v = r.value("k", upstream, t)
        if prev is not None and k >= 6:
            deltas.append(v - prev)
        prev = v
    assert all(abs(d - rate * 300) <= 1 for d in deltas)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the ramp's fraction comes from time.time(), the wall clock. If "
    "the clock steps back mid-window (NTP step, manual date set, VM resume), "
    "the fraction shrinks and the served counter goes DOWN, which an NMS "
    "reads as a Counter64 wrap. A 1 s step back at 30 Mbps = 3.75 MB "
    "'backwards'. time.monotonic() cannot step back."))
@SETTINGS
@example(back=1.0)
@given(back=st.floats(0.001, 900))
def test_a_wall_clock_step_back_never_makes_the_ramp_decrease(back):
    r = CounterRamp(2250.0)
    with mock.patch("firewalla_snmp_proxy.ramp.time.time") as clock:
        clock.return_value = 1_000_000.0
        r.value("k", 0)
        clock.return_value = 1_000_900.0
        r.value("k", 3_375_000_000)             # 30 Mbps for 900 s
        clock.return_value = 1_001_350.0          # half-way through the next window
        before = r.value("k", 3_375_000_000)
        clock.return_value = 1_001_350.0 - back   # NTP steps the clock back
        after = r.value("k", 3_375_000_000)
    assert after >= before, (before, after)


@SETTINGS
@given(seq=st.lists(st.integers(0, 2**64), min_size=2, max_size=30), dt=st.floats(1, 600))
def test_a_decreasing_input_resyncs_to_it_at_once(seq, dt):
    """CounterStore makes a decrease impossible; if one arrives anyway the
    ramp serves the new value immediately instead of interpolating to it."""
    r, now = CounterRamp(2250.0), 0.0
    prev = None
    for v in seq:
        out = r.value("k", v, now)
        if prev is not None and v < prev:
            assert out == v
        prev, now = v, now + dt


@SETTINGS
@given(gap=st.floats(2250.01, 10 * DAY), inc=st.integers(1, 2**40))
def test_after_a_long_outage_the_ramp_serves_the_real_value(gap, inc):
    """A window longer than max_window (e.g. a multi-hour lockout) is not
    smeared across an equally long ramp: the real value is served at once."""
    r = CounterRamp(2250.0)
    r.value("k", 1000, 0.0)
    assert r.value("k", 1000 + inc, gap) == 1000 + inc


# ---------------------------------------------------------------------------
# Rate-limit backoff
# ---------------------------------------------------------------------------

intervals = st.floats(1, 86400)
caps = st.floats(1, 86400)
retry_afters = st.one_of(st.none(), st.floats(0, 10**9))


@SETTINGS
@example(interval=1.0, strikes=1, cap=3600.0, ra=None)    # 0.8 jitter on a 1 s interval
@example(interval=1.0, strikes=0, cap=0.5, ra=None)       # cap below the floor
@given(interval=st.floats(0, 86400), strikes=st.integers(0, 1000), cap=st.floats(0, 86400), ra=retry_afters)
def test_backoff_is_always_between_1s_and_the_cap(interval, strikes, cap, ra):
    """Never under 1 s (so a zero or tiny interval or cap can't spin the
    loop) and never over the cap when the cap is at least 1 s."""
    d = rate_limit_delay(MspRateLimited("429", ra), interval, strikes, cap)
    assert 1.0 <= d <= max(1.0, cap)


@pytest.mark.xfail(strict=True, raises=OverflowError, reason=(
    "FINDING: without Retry-After the delay is interval * 2**(strikes-1) as a "
    "float, which overflows after ~1000 consecutive 429s. The OverflowError "
    "is raised inside Poller.run()'s except-block, so the poll task dies and "
    "the proxy never polls again, even after the API recovers. Needs ~42 "
    "days of unbroken 429s with no Retry-After header (each wait is capped "
    "at an hour)."))
@SETTINGS
@given(interval=st.floats(60, 3600), strikes=st.integers(1100, 10**6), cap=caps)
def test_backoff_survives_any_number_of_strikes(interval, strikes, cap):
    d = rate_limit_delay(MspRateLimited("429", None), interval, strikes, cap)
    assert 1.0 <= d <= max(1.0, cap)


@SETTINGS
@given(interval=intervals, strikes=st.integers(1, 30), cap=caps,
       j1=st.floats(*JITTER), j2=st.floats(*JITTER))
def test_without_retry_after_each_strike_waits_longer_until_the_cap(interval, strikes, cap, j1, j2):
    """Doubling beats the worst jitter pair (0.8 x 2 > 1.2), so the schedule
    is strictly increasing whatever the random draws, until the cap."""
    exc = MspRateLimited("429", None)
    with mock.patch("firewalla_snmp_proxy.poller.random.uniform", side_effect=[j1, j2]):
        a = rate_limit_delay(exc, interval, strikes, cap)
        b = rate_limit_delay(exc, interval, strikes + 1, cap)
    assert b > a or a == b == max(1.0, min(cap, a))


@SETTINGS
@example(interval=900, ra=0.0, strikes=1)
@given(interval=st.integers(60, 3600), ra=st.floats(0, 3600), strikes=st.integers(1, 50))
def test_a_rate_limited_proxy_never_polls_faster_than_a_healthy_one(interval, ra, strikes):
    """Fixed (was finding #2): a short Retry-After -- 0, a past HTTP-date, a
    503's few seconds -- used to be obeyed with a 1 s floor, so a rate-limited
    proxy polled faster than a healthy one. The interval is now the floor."""
    d = rate_limit_delay(MspRateLimited("429", ra), interval, strikes, 3600.0)
    assert d >= min(interval, 3600.0)


@SETTINGS
@given(interval=st.floats(1, 3600), ra=st.floats(3600, 10**6), strikes=st.integers(0, 50), cap=st.floats(1, 86400))
def test_a_retry_after_longer_than_the_interval_is_obeyed_up_to_the_cap(interval, ra, strikes, cap):
    """The server knows when its quota resets: a Retry-After at least as long
    as the poll interval is used as-is (no jitter, no exponent), capped."""
    d = rate_limit_delay(MspRateLimited("429", ra), interval, strikes, cap)
    assert d == max(1.0, min(cap, ra))


@SETTINGS
@given(n=st.integers(0, 10**9))
def test_retry_after_delta_seconds_round_trip(n):
    assert parse_retry_after(str(n)) == n
    assert parse_retry_after("  %d " % n) == n


@SETTINGS
@given(ahead=st.integers(0, 30 * DAY), zone=st.sampled_from(["GMT", "+0000", "-0000"]))
def test_retry_after_http_date_is_seconds_from_now(ahead, zone):
    """'-0000' parses to a naive datetime; it is still GMT, not local time."""
    when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=ahead)
    header = email.utils.format_datetime(when, usegmt=True)[:-3] + zone
    got = parse_retry_after(header)
    assert got == pytest.approx(ahead, abs=2)


@SETTINGS
@example(value="-5")
@example(value="nan")
@example(value="Thu, 01 Jan 1970 00:00:00 GMT")
@given(value=st.one_of(st.none(), st.text(max_size=40)))
def test_retry_after_parsing_never_raises(value):
    """Whatever the header holds, the answer is None (use our own schedule)
    or a non-negative number of seconds; it never takes the poll loop down."""
    got = parse_retry_after(value)
    assert got is None or got >= 0


# ---------------------------------------------------------------------------
# MSP client: read-only guard
# ---------------------------------------------------------------------------

safe_segment = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_:", min_size=1, max_size=12).filter(
    lambda s: s.lower() not in FORBIDDEN_SEGMENTS)
paths = st.lists(safe_segment, min_size=0, max_size=4)


def _guarded(path):
    """True if MspClient.get refused path before touching the network."""
    client = MspClient("box.example.test", "tok")
    with mock.patch.object(msp_api.urllib.request, "urlopen", side_effect=AssertionError("network")) as net:
        try:
            client.get(path)
        except MspError:
            return not net.called
        except AssertionError:
            return False
    return False


@SETTINGS
@given(before=paths, after=paths, bad=st.sampled_from(sorted(FORBIDDEN_SEGMENTS)))
def test_a_mutating_endpoint_is_refused_before_any_request(before, after, bad):
    assert _guarded("/".join(["v2"] + before + [bad] + after))


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING (defence in depth): the read-only guard compares path segments "
    "case-sensitively and before percent-decoding, so 'Reset-Stats' or "
    "'reset%2Dstats' pass it. Whether the MSP server would route those to "
    "the real endpoint is untested (Express routes are case-insensitive by "
    "default), and the client only sends GET, so this is the second line of "
    "defence, not the first."))
@SETTINGS
@example(bad="reset-stats", variant="upper")
@given(bad=st.sampled_from(sorted(FORBIDDEN_SEGMENTS)), variant=st.sampled_from(["upper", "title", "pct"]))
def test_the_guard_refuses_any_spelling_of_a_mutating_endpoint(bad, variant):
    spelled = {"upper": bad.upper(), "title": bad.title(),
               "pct": "".join("%%%02X" % ord(c) if c == "-" else c for c in bad)}[variant]
    assume(spelled != bad)
    assert _guarded("v2/ports/1/" + spelled)


@SETTINGS
@given(segs=st.lists(safe_segment, min_size=1, max_size=5))
def test_read_only_paths_are_not_refused(segs):
    client = MspClient("box.example.test", "tok")
    with mock.patch.object(msp_api.urllib.request, "urlopen", side_effect=OSError("offline")) as net:
        with pytest.raises(MspError, match="cannot reach"):
            client.get("/".join(segs))
    assert net.called


# ---------------------------------------------------------------------------
# ICMP reachability debounce
# ---------------------------------------------------------------------------

@SETTINGS
@given(fail=st.integers(1, 6), rec=st.integers(1, 6),
       obs=st.lists(st.sampled_from([UP, DOWN, UNKNOWN]), max_size=80))
def test_debounce_matches_its_spec(fail, rec, obs):
    """Spec: UNKNOWN is evidence of nothing (skipped entirely). The state
    becomes DOWN after `fail` consecutive known DOWNs and UP after `rec`
    consecutive known UPs; otherwise it keeps its previous value, which
    starts as UNKNOWN."""
    m = ReachabilityMonitor("switch.test", fail_threshold=fail, recover_threshold=rec)
    known, state = [], UNKNOWN
    for o in obs:
        m.feed(o, 1.5 if o is UP else None)
        if o is UNKNOWN:
            assert m.state is state
            continue
        known.append(o)
        run = len(known) - next((i + 1 for i in range(len(known) - 1, -1, -1) if known[i] is not o), 0)
        if o is DOWN and run >= fail:
            state = DOWN
        if o is UP and run >= rec:
            state = UP
        assert m.state is state
        assert (m.rtt_ms is None) == (o is DOWN)


# ---------------------------------------------------------------------------
# OID tree: GET / GETNEXT ordering
# ---------------------------------------------------------------------------

oid = st.lists(st.integers(0, 6), min_size=1, max_size=6).map(tuple)
oid_sets = st.lists(oid, unique=True, max_size=40)


def make_tree(oids):
    t = OidTree()
    for o in oids:
        t.set(o, (lambda o=o: o))
    return t.freeze()


@SETTINGS
@given(oids=oid_sets, probe=st.lists(st.integers(0, 7), max_size=7).map(tuple))
def test_getnext_is_the_least_oid_strictly_after_the_probe(oids, probe):
    got = make_tree(oids).get_next(probe)
    want = min((o for o in oids if o > probe), default=None)
    assert (got[0] if got else None) == want
    if got:
        assert got[1] == want            # the value belongs to that OID


@SETTINGS
@given(oids=oid_sets)
def test_a_walk_visits_every_oid_exactly_once_in_order(oids):
    t, seen, cur = make_tree(oids), [], ()
    while (nxt := t.get_next(cur)) is not None:
        seen.append(nxt[0])
        cur = nxt[0]
        assert len(seen) <= len(oids)
    assert seen == sorted(oids)


@SETTINGS
@given(oids=oid_sets, prefix=st.lists(st.integers(0, 6), min_size=1, max_size=4).map(tuple))
def test_has_descendants_means_some_oid_starts_with_the_prefix(oids, prefix):
    assert make_tree(oids).has_descendants(prefix) == any(o[:len(prefix)] == prefix for o in oids)


# ---------------------------------------------------------------------------
# The whole tree serves valid SNMP values for any switch state
# ---------------------------------------------------------------------------

def switch_ctx(mutate):
    raw = copy.deepcopy(load_fixture("switch_detail.json"))
    mutate(raw)
    # Polled just now: sysUpTime = uptime + wall-clock time since the poll.
    sw = Switch(raw=raw, settings=load_fixture("switch_settings.json"), networks=NETWORKS,
                polled_at=time.time())
    ctx = SwitchContext(switch=sw, counters=CounterStore(None), proxy_version="t")
    ctx.poll_count, ctx.last_poll_ok = 1, sw.polled_at
    return ctx


def serve_all(ctx):
    tree = build_tree(ctx)
    for o in tree.oids:
        assert tree.get(o) is not None, o


counters_st = st.integers(0, 2**64 - 1)


@SLOW
@given(uptime=st.integers(0, TICKS_MAX // 100 - DAY), counter=counters_st,
       since_back=st.integers(0, 400 * DAY))
def test_every_oid_serves_a_valid_value_for_any_counters(uptime, counter, since_back):
    """Any 64-bit counter and any statsSinceTs, with uptime under 497 days:
    every OID in the tree encodes (no pyasn1 range error = no genErr)."""
    def mutate(raw):
        raw["systemStatus"]["uptime"] = uptime
        for p in raw["ports"]:
            for k in ("rxBytes", "txBytes", "rxUnicastFrames", "txBroadcastFrames"):
                p[k] = counter
            p["statsSinceTs"] = int(time.time() - since_back)
    serve_all(switch_ctx(mutate))


@pytest.mark.xfail(strict=True, raises=ValueConstraintError, reason=(
    "FINDING: sysUpTime (and entPhySensorValueTimeStamp and "
    "ifCounterDiscontinuityTime) are built as int(uptime * 100) with no "
    "wrap. TimeTicks is 32-bit, so once the switch has been up 497.1 days "
    "pyasn1 refuses the value and the agent drops the request: the manager "
    "times out, which an NMS polling over loopback reads as device DOWN. A "
    "real agent wraps it mod 2^32."))
@SLOW
@example(uptime=TICKS_MAX // 100 + 1)
@given(uptime=st.integers(0, 5 * 365 * DAY))
def test_every_oid_serves_a_valid_value_at_any_uptime(uptime):
    serve_all(switch_ctx(lambda raw: raw["systemStatus"].__setitem__("uptime", uptime)))


@SETTINGS
@given(age=st.floats(0, 10 * DAY), stale_after=st.floats(300, 3 * DAY), icmp=st.sampled_from([UP, DOWN, UNKNOWN, "off"]),
       never=st.booleans())
def test_poll_status_matches_its_spec(age, stale_after, icmp, never):
    """error(3) if ICMP confirms the switch is DOWN or no poll ever worked;
    otherwise stale(2) past stale_after; otherwise ok(1)."""
    ctx = switch_ctx(lambda raw: None)
    ctx.stale_after = stale_after
    assume(abs(age - stale_after) > 1e-3)     # float rounding at the boundary
    ctx.last_poll_ok = None if never else 1_790_000_000.0
    if icmp != "off":
        ctx.reach = ReachabilityMonitor("switch.test")
        ctx.reach.state = icmp
    with mock.patch("firewalla_snmp_proxy.mibs.time.time", return_value=1_790_000_000.0 + age):
        got = ctx.poll_status()
    if icmp is DOWN or never:
        assert got == POLL_ERROR
    elif age > stale_after:
        assert got == POLL_STALE
    else:
        assert got == POLL_OK


@SETTINGS
@given(icmp=st.sampled_from([UP, DOWN, UNKNOWN, "off"]), api=st.booleans())
def test_switch_online_prefers_a_confirmed_icmp_verdict(icmp, api):
    """ICMP UP/DOWN is live evidence and wins; with ICMP off or undebounced
    the API's own `online` field is all there is."""
    ctx = switch_ctx(lambda raw: raw.__setitem__("online", api))
    if icmp != "off":
        ctx.reach = ReachabilityMonitor("switch.test")
        ctx.reach.state = icmp
    want = icmp if icmp in (UP, DOWN) else api
    assert ctx.switch_online() is bool(want)
