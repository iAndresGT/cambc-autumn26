"""Fuel profiler (debug only). PROFILE = True logs the segments of a turn that burn the most fuel.

mark("name") closes the segment that started at the previous mark (or at begin()).
A segment during which the budget was refilled (the turn was suspended) is reported
as "EXHAUSTED in <name>".
"""
import cambc
from bots.common import log

PROFILE = False
HEAVY = 600_000

_last = None


def begin():
    global _last
    if PROFILE:
        _last = cambc.fuel_remaining()


def mark(name):
    global _last
    if not PROFILE:
        return
    now = cambc.fuel_remaining()
    if _last is not None:
        if now > _last:
            log("[PROF] EXHAUSTED in", name)
        elif _last - now >= HEAVY:
            log("[PROF] HEAVY", name, _last - now)
    _last = now
