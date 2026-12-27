"""Overlay of the ``live-throughput`` endpoint onto a switch payload.

``/topology`` serves port counters from a cache that only moves every ~5 min.
``/switches/<mac>/live-throughput`` (MSP 2.13+) carries the same cumulative
counters, fresh within seconds, but nothing about STP, VLANs or SFPs. So the
topology payload stays the base and this module replaces only the fields the
live endpoint owns.

Two quirks of the endpoint shape the code:

* It answers HTTP 200 with ``ports: []`` when nobody has asked for a while, and
  occasionally mid-stream. Empty means "ask again", never "no ports".
* It is undocumented, so a port is taken only if every counter it carries is a
  plausible number. A half-parsed port would mix two points in time.
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, Tuple

COUNTER_FIELDS = tuple(
    d + k
    for d in ("rx", "tx")
    for k in (
        "Bytes", "UnicastFrames", "MulticastFrames", "BroadcastFrames",
        "DiscardFrames", "ErrorFrames",
    )
)


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _usable(port: Any) -> bool:
    return (
        isinstance(port, dict)
        and isinstance(port.get("linkUp"), bool)
        and all(_is_count(port.get(f)) for f in COUNTER_FIELDS)
    )


def overlay_live(
    raw: Dict[str, Any], live: Any
) -> Tuple[Dict[str, Any], FrozenSet[int]]:
    """Return ``(new payload, port numbers refreshed)``; ``raw`` is untouched.

    Ports are never added or removed, and ``poeStatus`` is only updated on a
    port that already has one: both decide which OIDs exist, and an NMS deletes
    the history of a port that vanishes.
    """
    ports = live.get("ports") if isinstance(live, dict) else None
    fresh = {
        str(p["port"]): p
        for p in (ports if isinstance(ports, list) else [])
        if _usable(p) and "port" in p
    }
    out, seen = [], set()
    for port in raw.get("ports") or []:
        new = fresh.get(str(port.get("port")))
        if new is None:
            out.append(port)
            continue
        merged = dict(port)
        for f in COUNTER_FIELDS + ("linkUp", "statsSinceTs"):
            if f in new:
                merged[f] = new[f]
        # The API omits linkSpeed while a link is down; so must the merge, or a
        # dead port keeps advertising its old speed.
        merged.pop("linkSpeed", None)
        if new.get("linkSpeed"):
            merged["linkSpeed"] = new["linkSpeed"]
        if "poeStatus" in port and new.get("poeStatus"):
            merged["poeStatus"] = new["poeStatus"]
        out.append(merged)
        seen.add(int(port["port"]))
    return dict(raw, ports=out), frozenset(seen)
