"""Time the Mac slept (lid closed), so that idle times leave it out.

macOS has two clocks since boot: CLOCK_MONOTONIC_RAW goes on during sleep, CLOCK_UPTIME_RAW
stops. Their difference is the time slept since boot. When it grows between two daemon ticks,
the Mac slept for that long: the daemon saves the interval in sleeps.json (a stall of the
daemon is no sleep, since the uptime clock goes on). At start, the kernel's last sleep and wake
time (kern.sleeptime, kern.waketime) add a sleep from before the daemon ran.
"""
import json
import os
import re
import subprocess
import time

from agent_hover import states

SLEEPS_FILE = states.HOME / "sleeps.json"  # [[start, end], ...] wall times, oldest first
KEEP_S = 7 * 86400
MIN_S = 2.0  # a smaller growth between two ticks is no sleep


def slept_since_boot():
    """Seconds the Mac slept since boot, or None where the two clocks do not exist (not macOS)."""
    try:
        return time.clock_gettime(time.CLOCK_MONOTONIC_RAW) - time.clock_gettime(time.CLOCK_UPTIME_RAW)
    except (AttributeError, OSError):
        return None


def kernel_last_sleep():
    """(sleep, wake) wall times of the last sleep from the kernel, or None."""
    try:
        out = subprocess.run(["sysctl", "-n", "kern.sleeptime", "kern.waketime"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    secs = [int(s) for s in re.findall(r"\bsec = (\d+)", out)]  # \b: not the "usec" values
    if len(secs) == 2 and 0 < secs[0] < secs[1]:
        return float(secs[0]), float(secs[1])
    return None


class Sleeps:
    """The sleep intervals of the last KEEP_S. Every change is saved."""

    def __init__(self, path=None):
        self.path = path or SLEEPS_FILE
        self.last = None  # slept_since_boot() at the last tick (memory only)
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = []
        self.items = sorted((float(a), float(b)) for a, b in (x for x in data if isinstance(x, list) and len(x) == 2)
                            if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a < b)

    def add(self, start, end, now=None):
        """Add one interval; overlapping ones merge; old ones go."""
        now = time.time() if now is None else now
        merged = []
        for a, b in sorted(self.items + [(start, end)]):
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        merged = [(a, b) for a, b in merged if b > now - KEEP_S]
        if merged != self.items:
            self.items = merged
            self.save()

    def observe(self, wall, slept=None):
        """A daemon tick: if the sleep counter grew, the Mac slept that long just before wall.
        Returns the (start, end) found, or None."""
        slept = slept_since_boot() if slept is None else slept
        if slept is None:
            return None
        found = None
        if self.last is not None and slept - self.last > MIN_S:
            found = (wall - (slept - self.last), wall)
            self.add(*found, now=wall)
        self.last = slept
        return found

    def asleep(self, t0, t1):
        """Seconds of sleep between the wall times t0 and t1."""
        return sum(max(0.0, min(b, t1) - max(a, t0)) for a, b in self.items) if t1 > t0 else 0.0

    def save(self):
        states.ensure_dir(self.path.parent)
        tmp = self.path.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps([[round(a, 3), round(b, 3)] for a, b in self.items]))
        os.replace(tmp, self.path)
