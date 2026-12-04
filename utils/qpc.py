"""Single-clock helpers.

Every timestamp in a recording is QPC nanoseconds as returned by
time.perf_counter_ns(). On Windows CPython implements perf_counter with
QueryPerformanceCounter, so DXGI QPC values (e.g. LastPresentTime) can be
converted onto the same timeline with qpc_ticks_to_ns().
"""
import sys
import time
from datetime import datetime, timezone

_QPC_FREQ = None


def qpc_freq() -> int:
    global _QPC_FREQ
    if _QPC_FREQ is None:
        if sys.platform.startswith("win"):
            import ctypes

            freq = ctypes.c_int64()
            ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(freq))
            _QPC_FREQ = int(freq.value)
        else:
            _QPC_FREQ = 1_000_000_000
    return _QPC_FREQ


def qpc_ticks_to_ns(ticks: int) -> int:
    ticks = int(ticks)
    freq = qpc_freq()
    return (ticks // freq) * 1_000_000_000 + (ticks % freq) * 1_000_000_000 // freq


def now_ns() -> int:
    return time.perf_counter_ns()


def clock_pair() -> dict:
    """(qpc_ns, utc_ns) sampled back to back, used to map QPC onto wall time."""
    t0 = time.perf_counter_ns()
    utc_ns = time.time_ns()
    t1 = time.perf_counter_ns()
    return {
        "qpc_ns": (t0 + t1) // 2,
        "utc_ns": utc_ns,
        "utc_iso": datetime.fromtimestamp(utc_ns / 1e9, tz=timezone.utc).isoformat(timespec="microseconds"),
        "sample_uncertainty_ns": t1 - t0,
    }
