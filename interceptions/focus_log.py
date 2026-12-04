"""Which window had the focus while recording: input/focus_log.jsonl.

One line when the recording starts and one each time the recorded window gains or
loses the foreground:  {"seq": 0, "t_ns": ..., "focused": true}
t_ns is on the same QPC timeline as frames and input. Other windows' titles are not
recorded (they can be private); only whether the recorded window was in front.

Used at export time to leave out the frames where the keyboard and mouse were
talking to some other window.
"""
import json
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

GA_ROOT = 2
EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
RECHECK_S = 0.5  # events can be missed; compare with GetForegroundWindow this often as well


class Win32Foreground:
    """Foreground-change notifications through SetWinEventHook, on a thread with a message loop."""

    def __init__(self, target_hwnd: int):
        self.target = int(target_hwnd)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._cb: Optional[Callable[[bool], None]] = None

    def _root(self, hwnd) -> int:
        import ctypes

        root = ctypes.windll.user32.GetAncestor(ctypes.c_void_p(hwnd), GA_ROOT) if hwnd else 0
        return int(root or hwnd or 0)

    def is_target_in_front(self) -> bool:
        import ctypes

        fg = ctypes.windll.user32.GetForegroundWindow()
        return bool(fg) and self._root(int(fg)) == self._root(self.target)

    def start(self, callback: Callable[[bool], None]):
        self._cb = callback
        self._thread = threading.Thread(target=self._run, name="focus_hook", daemon=True)
        self._thread.start()

    def _run(self):
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        WINEVENTPROC = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.LONG,
                                          wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
        u32.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, WINEVENTPROC,
                                        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        u32.SetWinEventHook.restype = ctypes.c_void_p
        u32.UnhookWinEvent.argtypes = [ctypes.c_void_p]
        u32.PeekMessageW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT, wintypes.UINT]

        def on_event(_hook, _event, hwnd, *_rest):
            self._cb(bool(hwnd) and self._root(int(hwnd)) == self._root(self.target))

        proc = WINEVENTPROC(on_event)  # keep a reference while hooked
        hook = u32.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, None, proc, 0, 0,
                                   WINEVENT_OUTOFCONTEXT)
        msg = wintypes.MSG()
        try:
            while not self._stop.is_set():
                u32.MsgWaitForMultipleObjects(0, None, False, int(RECHECK_S * 1000), 0x04FF)
                while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    u32.DispatchMessageW(ctypes.byref(msg))
                try:
                    self._cb(self.is_target_in_front())  # recheck; only a change is written
                except Exception:
                    pass
        finally:
            if hook:
                u32.UnhookWinEvent(hook)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class FocusLogger:
    def __init__(self, target_hwnd, path, source=None, clock=time.perf_counter_ns):
        self.path = Path(path)
        self.clock = clock
        self.source = source if source is not None else Win32Foreground(int(target_hwnd))
        self._lock = threading.Lock()
        self._state: Optional[bool] = None
        self._seq = 0
        self._f = None
        self.changes = 0

    def _write(self, focused: bool):
        with self._lock:
            if focused == self._state or self._f is None:
                return
            t_ns = int(self.clock())
            self._f.write(json.dumps({"seq": self._seq, "t_ns": t_ns, "focused": bool(focused)}) + "\n")
            self._f.flush()
            if self._state is not None:
                self.changes += 1
            self._state = focused
            self._seq += 1
        # Shown in the app's log: input while the window is not in front is left out of exports by default.
        print("[focus] recorded window is in front" if focused else
              "[focus] WARNING: recorded window is NOT in front; switch to it (this time is skipped at export)",
              flush=True)

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = self.path.open("a", encoding="utf-8")
        try:
            self._write(self.source.is_target_in_front())
        except Exception:
            self._write(True)
        self.source.start(self._write)

    def stop(self):
        try:
            self.source.stop()
        finally:
            with self._lock:
                if self._f is not None:
                    self._f.close()
                    self._f = None


def available() -> bool:
    return sys.platform.startswith("win")
