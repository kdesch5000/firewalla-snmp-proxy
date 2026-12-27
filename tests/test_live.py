"""Live counters: overlay, scheduling, failure handling and the reset guard.

No network; the MSP client is faked and the retry wait is zeroed.
"""

from __future__ import annotations

import asyncio
import copy
import time

import pytest

from firewalla_snmp_proxy import poller as poller_mod
from firewalla_snmp_proxy.agent import SwitchAgent
from firewalla_snmp_proxy.config import Config, ConfigError, load
from firewalla_snmp_proxy.counters import CounterStore
from firewalla_snmp_proxy.live import COUNTER_FIELDS, overlay_live
from firewalla_snmp_proxy.mibs import SwitchContext
from firewalla_snmp_proxy.model import Switch
from firewalla_snmp_proxy.msp_api import MspClient, MspError, MspNotJson, MspRateLimited
from firewalla_snmp_proxy.poller import LIVE_ATTEMPTS, LIVE_MAX_FAILURES, Poller
from firewalla_snmp_proxy.ramp import CounterRamp

from .conftest import load_fixture
from .test_e2e import COMMUNITY, _get, run_with_agent

MAC = "20:6D:31:00:00:01"
IF_HC_IN_OCTETS = "1.3.6.1.2.1.31.1.1.1.6.%d"
EMPTY = {"tx": 0, "rx": 0, "ports": [], "lagPorts": []}


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(poller_mod, "LIVE_RETRY_WAIT", 0)


def live_payload(add=0, raw=None):
    """What the endpoint returns: counters and link, no stp/settings/sfpInfo."""
    ports = []
    for p in (raw or load_fixture("switch_detail.json"))["ports"]:
        q = {k: v for k, v in p.items() if k not in ("stp", "settings", "sfpInfo")}
        q.update(tx=5, rx=7)
        for f in COUNTER_FIELDS:
            q[f] = p[f] + add
        ports.append(q)
    return {"tx": 5, "rx": 7, "ports": ports, "lagPorts": []}


class Client:
    """``live`` is a list of answers (exceptions are raised); the last repeats."""

    def __init__(self, *live):
        self.live = list(live)
        self.calls = []
        self.topology_error = None
        self.last_latency = 0.01

    def network_names(self, gid):
        return {}

    def find_switches(self, gid):
        self.calls.append("topology")
        if self.topology_error:
            raise self.topology_error
        return [load_fixture("switch_detail.json")]

    def switch_settings(self, gid):
        return load_fixture("switch_settings.json")

    def switch_detail(self, gid, mac):
        return {}

    def live_throughput(self, gid, mac):
        self.calls.append("live")
        answer = self.live.pop(0) if len(self.live) > 1 else self.live[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def make(client, live_interval=300, interval=1800, store=None, ramp=None, snapshot=None):
    store = store or CounterStore(None, reset_grace=900 if live_interval else 0)
    ctx = SwitchContext(
        switch=Switch(raw=load_fixture("switch_detail.json"), settings={}, networks={},
                      polled_at=time.time()),
        counters=store, ramp=ramp,
    )
    agent = SwitchAgent(ctx, "127.0.0.1", 0, "public")
    return Poller(client, "gid", {MAC: agent}, store, interval,
                  live_interval=live_interval, snapshot=snapshot), ctx


def rx(ctx, port=1):
    p = ctx._port(port)
    return ctx.c64(port, "rxBytes"), p.raw["rxBytes"]


BASE = load_fixture("switch_detail.json")["ports"][0]["rxBytes"]


# -- overlay --------------------------------------------------------------
def test_overlay_updates_counters_and_keeps_everything_else(switch_raw):
    before = copy.deepcopy(switch_raw)
    out, seen = overlay_live(switch_raw, live_payload(1000))
    assert switch_raw == before  # input untouched
    assert seen == {int(p["port"]) for p in before["ports"]}
    for old, new in zip(before["ports"], out["ports"]):
        assert all(new[f] == old[f] + 1000 for f in COUNTER_FIELDS)
        assert {k: old[k] for k in ("stp", "settings", "sfpInfo") if k in old} == \
               {k: new[k] for k in ("stp", "settings", "sfpInfo") if k in new}
        assert "rx" not in new and "tx" not in new


@pytest.mark.parametrize("bad", [EMPTY, {}, None, [], {"ports": None}, {"ports": ["x", {}]}])
def test_unusable_answers_change_nothing(switch_raw, bad):
    out, seen = overlay_live(switch_raw, bad)
    assert out == switch_raw and not seen


@pytest.mark.parametrize("value", [None, -1, "12", 1.5, True])
def test_a_port_with_one_bad_counter_is_skipped_whole(switch_raw, value):
    live = live_payload(1000)
    live["ports"][0]["txErrorFrames"] = value
    out, seen = overlay_live(switch_raw, live)
    assert out["ports"][0] == switch_raw["ports"][0]
    assert 1 not in seen and 2 in seen


def test_ports_never_appear_vanish_or_change_shape(switch_raw):
    """Observium deletes the history of a port that leaves ifTable."""
    live = live_payload()
    live["ports"][0]["port"] = "99"
    for p in live["ports"]:
        p["poeStatus"] = "searching"
    out, _ = overlay_live(switch_raw, live)

    def sig(raw):
        return SwitchContext(Switch(raw=raw, settings={}, networks={}, polled_at=0),
                             CounterStore(None)).port_signature()
    assert sig(out) == sig(switch_raw)


def test_link_down_drops_the_old_speed(switch_raw):
    live = live_payload()
    live["ports"][0]["linkUp"] = False
    del live["ports"][0]["linkSpeed"]
    port = overlay_live(switch_raw, live)[0]["ports"][0]
    assert port["linkUp"] is False and "linkSpeed" not in port


# -- scheduling -----------------------------------------------------------
def test_live_is_off_by_default():
    client = Client(live_payload())
    p, _ = make(client, live_interval=0)
    p.poll_once(), p.poll_once()
    assert client.calls == ["topology", "topology"]
    assert p.tick == 1800


def test_topology_stays_on_the_slow_cadence(monkeypatch):
    client = Client(live_payload())
    p, _ = make(client)
    clock = [10_000.0]
    monkeypatch.setattr(poller_mod.time, "monotonic", lambda: clock[0])
    for _ in range(12):  # one hour
        p.poll_once()
        clock[0] += 300.4  # a real loop always runs slightly late
    assert p.tick == 300
    assert client.calls.count("topology") == 2
    assert client.calls.count("live") == 12


def test_full_poll_publishes_live_counters_over_topology():
    p, ctx = make(Client(live_payload(5000)))
    assert p.poll_once()
    assert ctx._port(1).raw["rxBytes"] == BASE + 5000
    assert ctx.switch.settings and ctx.last_error == ""


def test_live_cycle_keeps_uptime_anchored_to_the_full_poll():
    p, ctx = make(Client(live_payload(1), live_payload(2)))
    p.poll_once()
    at = ctx.switch.polled_at
    p.poll_once()
    assert ctx._port(1).raw["rxBytes"] == BASE + 2
    assert ctx.switch.polled_at == at


# -- failures -------------------------------------------------------------
def test_empty_answer_is_retried():
    client = Client(EMPTY, live_payload(5))
    p, ctx = make(client)
    p.poll_once()
    assert client.calls == ["topology", "live", "live"]
    assert ctx._port(1).raw["rxBytes"] == BASE + 5


def test_dead_endpoint_falls_back_to_topology_and_stops_spending_quota():
    client = Client(MspNotJson("no such endpoint"))
    p, ctx = make(client)
    assert p.poll_once()  # the full poll still succeeds
    assert ctx.last_error.startswith("live:")
    for _ in range(10):
        p.poll_once()
    assert client.calls.count("live") == LIVE_MAX_FAILURES
    p._full_at -= 1800
    client.live = [live_payload(9)]
    p.poll_once()  # retried on the next full poll, and recovers
    assert ctx.last_error == "" and ctx._port(1).raw["rxBytes"] == BASE + 9
    before = client.calls.count("live")
    p.poll_once()
    assert client.calls.count("live") == before + 1


def test_always_empty_is_bounded():
    client = Client(EMPTY)
    p, ctx = make(client)
    p.poll_once()
    assert client.calls.count("live") == LIVE_ATTEMPTS
    assert "live:" in ctx.last_error


def test_failed_live_cycle_does_not_claim_a_fresh_poll():
    p, ctx = make(Client(live_payload(), MspError("x")))
    p.poll_once()
    ctx.last_poll_ok -= 100
    p.poll_once()
    assert ctx.seconds_since_poll() >= 100


def test_topology_failure_does_not_stop_live():
    client = Client(live_payload(1), live_payload(2))
    p, ctx = make(client)
    p.poll_once()
    p._full_at -= 1800
    client.topology_error = MspError("boom")
    assert p.poll_once()
    assert ctx._port(1).raw["rxBytes"] == BASE + 2
    assert "boom" in ctx.last_error  # still visible to the operator


def test_rate_limit_on_live_still_publishes_topology_then_backs_off():
    p, ctx = make(Client(MspRateLimited("429", 3600)))
    ctx.serving_cache = True
    with pytest.raises(MspRateLimited):
        p.poll_once()
    assert ctx.serving_cache is False and ctx.poll_count == 1


def test_detail_error_clears_after_a_good_cycle():
    client = Client(live_payload())
    p, ctx = make(client, live_interval=0)
    good = client.switch_detail

    def bad(gid, mac):
        raise MspError("x")
    client.switch_detail = bad
    p.poll_once()
    assert ctx.last_error.startswith("detail:")
    client.switch_detail = good
    p.poll_once()
    assert ctx.last_error == ""


# -- live is ahead of topology: must never look like a reset ---------------
def test_older_topology_is_held_not_counted_as_a_reset():
    client = Client(live_payload(50_000), MspError("gone"))
    p, ctx = make(client)
    p.poll_once(), p.observe()
    assert rx(ctx)[0] == BASE + 50_000
    p._full_at -= 1800
    p.poll_once(), p.observe()  # live fails; topology is behind
    served, raw = rx(ctx)
    assert raw == BASE and served == BASE + 50_000


def test_restart_on_older_topology_invents_no_traffic(tmp_path):
    path = str(tmp_path / "c.json")
    p, ctx = make(Client(live_payload(50_000)), store=CounterStore(path, reset_grace=900))
    p.poll_once(), p.observe(), p.stop()
    # New process: built from /topology, which is behind, before any live call.
    p2, ctx2 = make(Client(live_payload(60_000)), store=CounterStore(path, reset_grace=900))
    assert rx(ctx2)[0] == BASE + 50_000
    p2.poll_once(), p2.observe()
    assert rx(ctx2)[0] == BASE + 60_000


def test_guard_accepts_a_real_reset_once_it_persists_and_moves(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("firewalla_snmp_proxy.counters.time.monotonic", lambda: clock[0])
    s = CounterStore(None, reset_grace=900)

    def up(raw, since=100):
        return s.update(MAC, 1, "rxBytes", raw, since)
    assert up(1000) == 1000
    assert up(10) == 1000
    clock[0] = 5000
    assert up(10) == 1000  # old, but has not moved: a stale copy
    assert up(30) == 1030  # moved: a reset, and all its bytes count
    assert up(40) == 1040


def test_guard_never_delays_a_timestamped_reset_and_ignores_the_older_epoch():
    s = CounterStore(None, reset_grace=900)
    assert s.update(MAC, 1, "rxBytes", 1000, 100) == 1000
    assert s.update(MAC, 1, "rxBytes", 5, 200) == 1005
    # Topology still serving the pre-reset epoch: higher value, older stamp.
    assert s.update(MAC, 1, "rxBytes", 1100, 100) == 1005
    assert s.update(MAC, 1, "rxBytes", 8, 200) == 1008


def test_guard_suspicion_is_dropped_when_the_source_catches_up(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("firewalla_snmp_proxy.counters.time.monotonic", lambda: clock[0])
    s = CounterStore(None, reset_grace=900)
    for t, raw, want in ((0, 1000, 1000), (1, 900, 1000), (2, 1100, 1100),
                         (2000, 1050, 1100), (2001, 1060, 1100)):
        clock[0] = t
        assert s.update(MAC, 1, "rxBytes", raw, 1) == want


# -- ramp -----------------------------------------------------------------
def test_burst_after_idle_is_not_smeared_over_the_idle_time():
    r = CounterRamp(4500)
    for t in range(0, 3600, 300):
        r.observe("k", 0, t)
    r.observe("k", 3000, 3600)
    assert r.value("k", 3000, 3750) == 1500
    assert r.value("k", 3000, 3900) == 3000


@pytest.mark.parametrize("phase", [0, 1, 150, 299])
def test_steady_traffic_reads_steady_whatever_the_nms_phase(phase):
    """300 s live against a 300 s NMS, with fetch jitter, must not beat."""
    r, rate, cur, served = CounterRamp(4500), 1000, 0, []
    for i in range(20):
        t = 300 * i + (i * 7) % 5
        cur = rate * t
        r.observe("k", cur, t)
        ask = 300 * i + max(phase, 5)
        served.append(r.value("k", cur, ask))
    rates = [(b - a) / 300 for a, b in zip(served[2:], served[3:])]
    assert all(abs(x - rate) < rate * 0.05 for x in rates), rates


# -- config and client -----------------------------------------------------
@pytest.mark.parametrize("live,ok", [(0, True), (59, False), (60, True), (900, True), (901, False), (-5, False)])
def test_live_interval_bounds(live, ok):
    cfg = Config(domain="d", token="t", poll_interval=900, live_interval=live)
    if ok:
        cfg.validate()
    else:
        with pytest.raises(ConfigError):
            cfg.validate()


def test_live_interval_loads_and_enables_the_guard(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text("live_interval: 300\n")
    assert load(str(f)).live_interval == 300 and load(str(f)).reset_grace == 900
    f.write_text("poll_interval: 900\n")
    assert load(str(f)).live_interval == 0 and load(str(f)).reset_grace == 0


def test_client_calls_the_live_path(monkeypatch):
    seen = []
    monkeypatch.setattr(MspClient, "get", lambda self, path, params=None: seen.append(path) or EMPTY)
    assert MspClient("d", "t").live_throughput("g", MAC) == EMPTY
    assert seen == ["v2/boxes/g/switches/%s/live-throughput" % MAC]


# -- end to end -------------------------------------------------------------
def test_live_counters_reach_an_snmp_client_through_the_real_loop():
    p, ctx = make(Client(live_payload(1), live_payload(777)), live_interval=1, interval=3600)

    async def drive():
        task = asyncio.create_task(p.run())
        await asyncio.sleep(1.6)
        p.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(drive())
    # Recorded by the loop at fetch time, before any NMS asked.
    key = CounterStore.key(MAC, 1, "rxBytes")
    assert p.counters._state[key]["last_raw"] == BASE + 777
    err, status, binds = run_with_agent(
        ctx, lambda h, port: _get(h, port, COMMUNITY, IF_HC_IN_OCTETS % 1))
    assert err is None and not status
    assert int(binds[0][1]) == BASE + 777
