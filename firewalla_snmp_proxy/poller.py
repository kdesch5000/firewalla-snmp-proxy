"""Poll loop: refresh every proxied switch from the MSP API.

One ``/topology`` call covers all switches on a box, so the poller fetches it
once per cycle rather than per switch. Per-switch detail (serial, uptime,
firmware) comes from ``/switches/<mac>`` because the topology node omits it.

A failed poll never clears existing data. The agents keep serving the last good
values and ``fwProxyPollStatus`` flips to stale(2)/error(3), so an NMS can
distinguish "switch is idle" from "proxy has lost the API" -- which a blanked
counter set could not express.

**Rate limiting is handled as a first-class state, not as an error.** The MSP
API enforces a quota; once exceeded it returns HTTP 429 to every request.
Retrying on the normal interval then keeps the quota pinned indefinitely and
can extend the lockout, so a 429 puts the poller into exponential backoff and
it stops issuing requests entirely until the backoff expires. This matters
because the failure is silent from the NMS's point of view: counters simply
stop advancing, and every derived rate reads as a legitimate zero.
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from typing import Any, Dict, FrozenSet, Optional, Tuple

from .agent import SwitchAgent
from .counters import CounterStore
from .live import overlay_live
from .model import Switch
from .msp_api import MspClient, MspError, MspRateLimited
from .snapshot import TopologySnapshot

log = logging.getLogger(__name__)

#: Network names change rarely and cost an extra API call, so they are refreshed
#: on a slower cadence than switch statistics.
NETWORK_REFRESH_SECONDS = 900

#: Ceiling on rate-limit backoff. An hour is long enough to let a quota window
#: roll over, and short enough that recovery does not need an operator.
DEFAULT_MAX_BACKOFF = 3600.0

#: Backoff is multiplied by a random factor in this range. Without jitter,
#: several proxies sharing one MSP token would retry in lockstep and re-trip
#: the quota together the moment it resets.
JITTER = (0.8, 1.2)

#: Largest power of two the exponential backoff is allowed to reach. Any cap
#: is hit long before this; it exists only to keep the arithmetic finite.
MAX_BACKOFF_EXPONENT = 63

#: The live endpoint answers with no ports when cold; the data arrives a few
#: seconds after the first request wakes it.
LIVE_ATTEMPTS = 3
LIVE_RETRY_WAIT = 5.0

#: After this many failed cycles in a row, live is only retried on full polls,
#: so an endpoint that has gone away does not keep spending quota.
LIVE_MAX_FAILURES = 3


def rate_limit_delay(
    exc: MspRateLimited,
    interval: float,
    strikes: int,
    max_backoff: float,
) -> float:
    """Seconds to wait after a rate-limit response.

    Shared by the poll loop and by startup, which faces the same problem: the
    service hits the API before the poller exists, so without this a 429 at
    startup would exit non-zero and let systemd's Restart= crash-loop against
    the rate-limited API.

    The server's ``Retry-After`` wins when present -- it is the only party that
    knows when the quota actually resets -- but only to lengthen the wait,
    never to shorten it below the poll interval. A short hint (``0``, an
    HTTP-date already in the past through clock skew, a 503's few seconds)
    would otherwise make a rate-limited proxy poll *faster* than a healthy one,
    hammering the API the backoff exists to protect. Otherwise back off
    exponentially from the poll interval, jittered. Both paths are capped.
    """
    if exc.retry_after is not None:
        wait = max(float(exc.retry_after), float(interval))
        return max(1.0, min(max_backoff, wait))
    # The exponent is bounded: 2**63 already dwarfs any cap, and an unbounded
    # one overflows float after ~1000 strikes -- an OverflowError raised in
    # the poll loop's error handler would kill polling for good.
    delay = float(interval) * (2 ** min(MAX_BACKOFF_EXPONENT, max(0, strikes - 1)))
    delay *= random.uniform(*JITTER)
    return max(1.0, min(max_backoff, delay))


class Poller:
    """Drives periodic refresh of a set of :class:`SwitchAgent` objects."""

    def __init__(
        self,
        client: MspClient,
        gid: str,
        agents: Dict[str, SwitchAgent],
        counters: CounterStore,
        interval: int = 60,
        max_backoff: float = DEFAULT_MAX_BACKOFF,
        snapshot: Optional[TopologySnapshot] = None,
        live_interval: int = 0,
    ) -> None:
        self.client = client
        self.gid = gid
        self.agents = agents  # normalized MAC -> agent
        self.counters = counters
        self.interval = interval
        self.max_backoff = float(max_backoff)
        #: Written on every successful cycle so a later startup can serve the
        #: full port set without the API. See :mod:`.snapshot`.
        self.snapshot = snapshot
        #: 0 disables live counters; every cycle is then a full poll.
        self.live_interval = live_interval
        self._full_at: Optional[float] = None
        self._live_failures: Dict[str, int] = {}
        #: Ports refreshed from live this cycle, awaiting :meth:`observe`.
        self._observed: Dict[str, FrozenSet[int]] = {}
        #: Interrupts a retry wait, which runs in a worker thread.
        self._halt = threading.Event()
        self._networks: Dict[str, str] = {}
        self._networks_at: float = 0.0
        #: Stop is tracked by a plain flag plus a lazily-created Event. On
        #: Python 3.9 ``asyncio.Event()`` binds to the current loop at
        #: construction and raises when there isn't one, so building it in
        #: ``__init__`` would make a Poller constructible only from inside a
        #: running loop. The flag also makes ``stop()`` safe to call before
        #: ``run()`` has started -- the Event alone could not express that.
        self._stopped = False
        self._stop: Optional[asyncio.Event] = None
        #: Consecutive rate-limit responses; drives the exponential schedule.
        self._strikes = 0
        #: monotonic() deadline before which no request may be issued.
        self._backoff_until: float = 0.0

    # -- one cycle -------------------------------------------------------
    @property
    def tick(self) -> int:
        """Seconds between cycles."""
        return self.live_interval or self.interval

    def _full_due(self) -> bool:
        if not self.live_interval or self._full_at is None:
            return True
        # Half a tick of slack, so timer jitter cannot defer it a whole cycle.
        age = time.monotonic() - self._full_at
        return age >= self.interval - self.live_interval / 2.0

    def poll_once(self) -> bool:
        """Run one cycle: a full poll when due, otherwise live counters only."""
        self._observed = {}
        if self._full_due():
            if self._poll_full():
                return True
            if not self.live_interval or self._full_at is None:
                return False
            # Topology failed but a layout is known: live can still be fresh.
        return self._poll_live()

    def observe(self) -> None:
        """Hand this cycle's live readings to the counters and the ramp.

        Called on the event loop, not from the worker thread, because SNMP
        requests touch the same state there.
        """
        observed, self._observed = self._observed, {}
        for mac, ports in observed.items():
            self.agents[mac].ctx.observe(ports)

    # -- live counters ---------------------------------------------------
    def _with_live(
        self, mac: str, raw: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], str, Optional[MspRateLimited]]:
        """Overlay live counters on ``raw``; returns (payload, error, 429).

        Never raises: a full poll must still publish the topology it already
        paid for, so a rate limit is handed back for the caller to raise after.
        """
        limited: Optional[MspRateLimited] = None
        error = "no usable port data"
        try:
            for attempt in range(LIVE_ATTEMPTS):
                if attempt and self._halt.wait(LIVE_RETRY_WAIT):
                    break
                merged, ports = overlay_live(
                    raw, self.client.live_throughput(self.gid, mac)
                )
                if ports:
                    self._live_failures[mac] = 0
                    self._observed[mac] = ports
                    return merged, "", None
        except MspRateLimited as exc:
            limited, error = exc, str(exc)
        except MspError as exc:
            error = str(exc)
        failures = self._live_failures[mac] = self._live_failures.get(mac, 0) + 1
        # Once per outage at WARNING, not every cycle.
        log.log(
            logging.WARNING if failures == 1 else logging.DEBUG,
            "live counters failed for %s (%d in a row): %s", mac, failures, error,
        )
        return raw, "live: %s" % error, limited

    def _poll_live(self) -> bool:
        """Refresh counters only, on top of the last full payload."""
        fresh: Dict[str, Dict[str, object]] = {}
        limited: Optional[MspRateLimited] = None
        for mac, agent in self.agents.items():
            if self._live_failures.get(mac, 0) >= LIVE_MAX_FAILURES:
                continue
            old = agent.ctx.switch
            raw, error, limited = self._with_live(mac, old.raw)
            if error:
                agent.ctx.last_error = error
                if limited is not None:
                    break
                continue
            agent.ctx.switch = Switch(
                raw=raw,
                settings=old.settings,
                networks=old.networks,
                # The uptime in this payload is as old as the last full poll.
                polled_at=old.polled_at,
                name_override=agent.ctx.name_override,
            )
            self._published(agent)
            if agent.ctx.last_error.startswith("live:"):
                agent.ctx.last_error = ""
            fresh[mac] = {
                "raw": raw, "settings": old.settings, "networks": old.networks,
            }
        self.counters.save()
        if self.snapshot is not None and len(fresh) == len(self.agents):
            # Keeps the cache level with the counters; a partial save would
            # drop the other switches from it.
            self.snapshot.save(self.gid, fresh)
        if limited is not None:
            raise limited
        return bool(fresh)

    def _published(self, agent: SwitchAgent) -> None:
        agent.ctx.poll_count += 1
        agent.ctx.last_poll_ok = time.time()
        agent.ctx.api_latency_ms = int((self.client.last_latency or 0.0) * 1000)

    def _poll_full(self) -> bool:
        """Refresh everything. Returns True if at least one switch updated.

        :class:`MspRateLimited` is allowed to propagate from anywhere in here
        -- including the otherwise-optional network-name and per-switch-detail
        calls -- because the caller must see it to enter backoff. Every other
        MspError is still degraded locally so one bad sub-request cannot cost a
        whole cycle.
        """
        now = time.time()

        if now - self._networks_at > NETWORK_REFRESH_SECONDS:
            names = self.client.network_names(self.gid)
            if names:
                self._networks = names
                self._networks_at = now

        try:
            nodes = self.client.find_switches(self.gid)
        except MspRateLimited:
            raise
        except MspError as exc:
            self._mark_all_failed(str(exc))
            log.warning("topology poll failed: %s", exc)
            return False

        settings = self.client.switch_settings(self.gid)
        by_mac = {
            str(n.get("id") or n.get("mac") or "").upper(): n for n in nodes
        }

        updated = 0
        limited: Optional[MspRateLimited] = None
        fresh: Dict[str, Dict[str, object]] = {}
        for mac, agent in self.agents.items():
            node = by_mac.get(mac)
            if node is None:
                agent.ctx.last_error = "switch %s not present in MSP topology" % mac
                log.warning("%s is not in the topology response", mac)
                continue

            # Merge topology node with per-switch detail. Detail is authoritative
            # where they overlap, and is the only source of uptime and serial.
            merged = dict(node)
            detail_error = ""
            try:
                detail = self.client.switch_detail(self.gid, mac)
                if detail:
                    merged.update(detail)
            except MspRateLimited:
                raise
            except MspError as exc:
                # Detail is optional; topology alone still yields all port
                # counters, so degrade rather than fail the whole switch.
                log.warning("detail fetch failed for %s: %s", mac, exc)
                detail_error = "detail: %s" % exc

            # Overlaid before publishing, so older topology counters are never
            # visible between the two.
            live_error = ""
            if self.live_interval and limited is None:
                merged, live_error, limited = self._with_live(mac, merged)

            agent.ctx.switch = Switch(
                raw=merged,
                settings=settings,
                networks=self._networks,
                polled_at=time.time(),
                # Must be re-applied here: the Switch is rebuilt from scratch on
                # every poll, so an override applied only at startup would be
                # silently discarded by the first poll cycle.
                name_override=agent.ctx.name_override,
            )
            fresh[mac] = {
                "raw": merged,
                "settings": settings,
                "networks": self._networks,
            }
            self._published(agent)
            # Live data has arrived, so anything served from cache is now
            # superseded; the NMS should stop being told it is reading cache.
            agent.ctx.serving_cache = False
            agent.ctx.last_error = detail_error or live_error
            agent.refresh()
            updated += 1

        self.counters.save()
        if self.snapshot is not None and fresh:
            # Only ever written from a cycle that actually succeeded, so the
            # cache can never be poisoned with a partial or failed response.
            self.snapshot.save(self.gid, fresh)
        if updated:
            self._full_at = time.monotonic()
        if limited is not None:
            raise limited
        return updated > 0

    def _mark_all_failed(self, message: str) -> None:
        for agent in self.agents.values():
            agent.ctx.last_error = message

    # -- rate-limit backoff ----------------------------------------------
    def backoff_delay(self, exc: MspRateLimited) -> float:
        """Seconds to wait after a rate-limit response."""
        return rate_limit_delay(
            exc, self.interval, self._strikes, self.max_backoff
        )

    def _enter_backoff(self, exc: MspRateLimited) -> float:
        self._strikes += 1
        delay = self.backoff_delay(exc)
        self._backoff_until = time.monotonic() + delay
        source = "Retry-After" if exc.retry_after is not None else "strike %d" % self._strikes
        message = "MSP API rate limited (%s); not polling for %ds, resume ~%s" % (
            source, int(delay), time.strftime("%H:%M:%S", time.localtime(time.time() + delay)),
        )
        log.warning("%s -- %s", exc, message)
        self._mark_all_failed(message)
        return delay

    @property
    def in_backoff(self) -> bool:
        return time.monotonic() < self._backoff_until

    def _stop_event(self) -> asyncio.Event:
        """The stop Event, created on first use from inside the running loop.

        Call only from coroutine context; see ``_stopped`` in ``__init__`` for
        why this is not built eagerly.
        """
        if self._stop is None:
            self._stop = asyncio.Event()
            if self._stopped:
                self._stop.set()
        return self._stop

    # -- loop ------------------------------------------------------------
    async def run(self) -> None:
        stop = self._stop_event()
        while not self._stopped:
            if self.in_backoff:
                # Skip the cycle outright rather than calling and eating another
                # 429; the whole point of backing off is to stop the requests.
                wait = max(1.0, self._backoff_until - time.monotonic())
            else:
                started = time.monotonic()
                try:
                    # The MSP client is blocking stdlib HTTP; run it off the
                    # event loop so SNMP requests keep being answered during a
                    # slow or timing-out API call.
                    await asyncio.get_running_loop().run_in_executor(
                        None, self.poll_once
                    )
                    self.observe()
                    if self._strikes:
                        log.info(
                            "MSP API recovered after %d rate-limited cycle(s)",
                            self._strikes,
                        )
                    self._strikes = 0
                except MspRateLimited as exc:
                    self.observe()
                    wait = self._enter_backoff(exc)
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass
                    continue
                except Exception as exc:  # pragma: no cover - defensive
                    log.exception("unexpected poll error: %s", exc)
                    self._mark_all_failed(str(exc))
                elapsed = time.monotonic() - started
                wait = max(1.0, self.tick - elapsed)
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stopped = True
        self._halt.set()
        if self._stop is not None:
            self._stop.set()
        self.counters.save(force=True)
