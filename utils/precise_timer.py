"""Precise sleep for replay / agent input, in pure Python (no compiler needed).

Recording timestamps come from time.perf_counter_ns() and never use this module.

Functions:
  init_realtime_thread()  1 ms system timer resolution and time-critical priority for this thread
  sleep_s(seconds)        precise sleep: a high-resolution waitable timer for the bulk (releases
  sleep_us(us)            the GIL, no CPU use), then a spin of at most SPIN_S for the last bit
  end_period(period)      undo the timer resolution request
"""
import sys
import threading
import time

if not sys.platform.startswith("win"):
    raise ImportError("precise_timer needs Windows")  # callers treat the timer as optional

import ctypes
from ctypes import wintypes

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_winmm = ctypes.WinDLL("winmm")

_k32.CreateWaitableTimerExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
_k32.CreateWaitableTimerExW.restype = wintypes.HANDLE
_k32.SetWaitableTimer.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong), wintypes.LONG, ctypes.c_void_p,
                                  ctypes.c_void_p, wintypes.BOOL]
_k32.SetWaitableTimer.restype = wintypes.BOOL
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_k32.WaitForSingleObject.restype = wintypes.DWORD
_k32.GetCurrentThread.restype = wintypes.HANDLE
_k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]

CREATE_WAITABLE_TIMER_HIGH_RESOLUTION = 0x00000002  # Windows 10 1803+
TIMER_ALL_ACCESS = 0x1F0003
INFINITE = 0xFFFFFFFF
THREAD_PRIORITY_TIME_CRITICAL = 15
SPIN_S = 0.001  # the high-resolution timer sometimes wakes a few hundred microseconds late; spin the last 1 ms

_local = threading.local()


def _timer():
    """One waitable timer per thread (a timer must not be shared by concurrent waits)."""
    h = getattr(_local, "timer", None)
    if h is None:
        h = _k32.CreateWaitableTimerExW(None, None, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS)
        if not h:  # older Windows: a normal timer, precise to the system timer resolution
            h = _k32.CreateWaitableTimerExW(None, None, 0, TIMER_ALL_ACCESS)
        _local.timer = h
    return h


def init_realtime_thread():
    _winmm.timeBeginPeriod(1)
    _k32.SetThreadPriority(_k32.GetCurrentThread(), THREAD_PRIORITY_TIME_CRITICAL)


def sleep_s(seconds: float):
    end = time.perf_counter() + seconds
    bulk = seconds - SPIN_S
    if bulk > 0:
        due = ctypes.c_longlong(-int(bulk * 1e7))  # negative = relative, in 100 ns units
        h = _timer()
        if h and _k32.SetWaitableTimer(h, ctypes.byref(due), 0, None, None, False):
            _k32.WaitForSingleObject(h, INFINITE)  # ctypes releases the GIL during the call
        else:
            time.sleep(bulk)
    while time.perf_counter() < end:
        pass


def sleep_us(us: int):
    sleep_s(us / 1e6)


def end_period(period: int):
    _winmm.timeEndPeriod(int(period))
