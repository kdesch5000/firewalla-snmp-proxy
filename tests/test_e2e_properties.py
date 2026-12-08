"""End-to-end checks of the findings and invariants in test_properties.py.

Same rules as test_e2e.py: a real UDP socket and a real SNMP manager, or the
real asyncio poll loop against a fake MSP client. No Firewalla API access.
"""

from __future__ import annotations

import asyncio
import copy
import os
import tempfile
import time

import pytest

from firewalla_snmp_proxy.agent import SwitchAgent
from firewalla_snmp_proxy.counters import CounterStore
from firewalla_snmp_proxy.mibs import SwitchContext
from firewalla_snmp_proxy.model import Switch
from firewalla_snmp_proxy.msp_api import MspRateLimited
from firewalla_snmp_proxy.poller import Poller

from .conftest import NETWORKS, load_fixture
from .test_e2e import COMMUNITY, _get, run_with_agent

SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
IF_HC_IN_OCTETS = "1.3.6.1.2.1.31.1.1.1.6.%d"


def make_ctx(uptime=None, counters=None):
    raw = copy.deepcopy(load_fixture("switch_detail.json"))
    if uptime is not None:
        raw["systemStatus"]["uptime"] = uptime
    sw = Switch(raw=raw, settings=load_fixture("switch_settings.json"), networks=NETWORKS,
                polled_at=time.time())
    ctx = SwitchContext(switch=sw, counters=counters or CounterStore(None), proxy_version="t")
    ctx.poll_count, ctx.last_poll_ok = 1, time.time()
    return ctx


def test_sysuptime_over_the_wire_at_496_days():
    err, status, binds = run_with_agent(
        make_ctx(uptime=496 * 86400), lambda h, p: _get(h, p, COMMUNITY, SYS_UPTIME))
    assert err is None and not status
    assert int(binds[0][1]) == pytest.approx(496 * 86400 * 100, abs=500)


def test_sysuptime_over_the_wire_past_497_days():
    """Fixed (was finding #1): wraps mod 2^32 like a real agent."""
    err, status, binds = run_with_agent(
        make_ctx(uptime=500 * 86400), lambda h, p: _get(h, p, COMMUNITY, SYS_UPTIME))
    assert err is None and not status, (err, status)
    # Same tolerance as the 496-day test: sysUpTime advances with the wall
    # clock between building the context and the GET.
    assert int(binds[0][1]) == pytest.approx((500 * 86400 * 100) % 2**32, abs=500)


class FakeClient:
    """Stands in for MspClient: every topology call is rate limited."""

    def __init__(self, retry_after):
        self.retry_after = retry_after
        self.calls = 0
        self.last_latency = 0.0

    def network_names(self, gid):
        self.calls += 1
        raise MspRateLimited("HTTP 429", self.retry_after)

    find_switches = switch_settings = network_names


async def _run_poller_for(poller, seconds):
    task = asyncio.create_task(poller.run())
    await asyncio.sleep(seconds)
    poller.stop()
    await asyncio.wait_for(task, timeout=5)


def test_rate_limited_poll_loop_waits_for_retry_after():
    """Retry-After: 3600 -> exactly one request, then silence."""
    client = FakeClient(retry_after=3600.0)
    poller = Poller(client, "gid", {}, CounterStore(None), interval=900)
    asyncio.run(_run_poller_for(poller, 2.5))
    assert client.calls == 1
    assert poller.in_backoff


def test_rate_limited_poll_loop_never_beats_its_normal_interval():
    """Fixed (was finding #2): with 'Retry-After: 0' the real poll loop used
    to retry every second; now it waits at least its normal interval."""
    client = FakeClient(retry_after=0.0)
    poller = Poller(client, "gid", {}, CounterStore(None), interval=900)
    asyncio.run(_run_poller_for(poller, 3.5))
    assert client.calls == 1, "%d requests in 3.5 s" % client.calls


def test_counters_over_the_wire_survive_a_reset_and_a_restart():
    """Poll -> reset on the switch -> poll -> proxy restart -> poll: the
    ifHCInOctets an NMS reads rises by exactly the traffic it should."""
    port = 3
    base = load_fixture("switch_detail.json")
    since = int(time.time()) - 86400

    def payload(rx, since_ts):
        raw = copy.deepcopy(base)
        raw["ports"][port - 1]["rxBytes"] = rx
        raw["ports"][port - 1]["statsSinceTs"] = since_ts
        return raw

    def read(ctx):
        _, _, binds = run_with_agent(ctx, lambda h, p: _get(h, p, COMMUNITY, IF_HC_IN_OCTETS % port))
        return int(binds[0][1])

    def at(store, raw):
        ctx = make_ctx(counters=store)
        ctx.switch = Switch(raw=raw, settings=ctx.switch.settings, networks=NETWORKS,
                            polled_at=time.time())
        return read(ctx)

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "counters.json")
        store = CounterStore(path)
        a = at(store, payload(10_000_000, since))
        b = at(store, payload(10_500_000, since))               # +500 kB
        c = at(store, payload(200_000, since + 3600))           # reset, then +200 kB
        store.save(force=True)
        d2 = at(CounterStore(path), payload(1_200_000, since + 3600))   # restart, +1 MB
    assert (b - a, c - b, d2 - c) == (500_000, 200_000, 1_000_000)
