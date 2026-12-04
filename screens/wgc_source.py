import ctypes
import threading
import time
from ctypes import wintypes
from typing import Callable, Optional, Tuple

import numpy as np

DWMWA_EXTENDED_FRAME_BOUNDS = 9


def window_frame_bounds(hwnd) -> Tuple[int, int, int, int]:
    """Screen rect of what WGC captures for a window (the DWM frame, without the
    invisible resize borders that GetWindowRect includes)."""
    rect = wintypes.RECT()
    hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
    )
    if hr != 0:
        r = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom
    return rect.left, rect.top, rect.right, rect.bottom


def _default_capture_factory(**kwargs):
    from windows_capture import WindowsCapture

    return WindowsCapture(**kwargs)


class WgcSource:
    """Windows Graphics Capture of one window (or one whole monitor), delivered on a native thread.

    D3DShot copied and converted the whole desktop in Python on every tick and
    held the GIL for ~18 ms, which delayed the input thread's timestamps. Here
    the native thread hands over each composed frame and the callback only
    copies the requested region into a preallocated buffer (numpy copies of
    plain arrays release the GIL). The capture loop then takes the latest frame
    with screenshot_ex(), which has the same contract as D3DShot's.

    Frames are BGRA uint8 arrays. present_ns is the frame's SystemRelativeTime,
    the same QPC clock as time.perf_counter_ns().
    """

    def __init__(self, hwnd, cursor_capture: bool = True, min_update_interval_ms: int = 1,
                 on_closed: Optional[Callable[[], None]] = None,
                 capture_factory: Callable = _default_capture_factory,
                 frame_bounds: Callable = window_frame_bounds, monitor_index: Optional[int] = None):
        # monitor_index (from 1): capture that whole monitor instead of a window; hwnd is then None.
        self.monitor_index = int(monitor_index) if monitor_index else None
        self.hwnd = None if self.monitor_index else int(hwnd)
        if self.monitor_index:
            from utils.display_info import monitor_rect

            frame_bounds = lambda _hwnd: monitor_rect(self.monitor_index)  # noqa: E731
        self.cursor_capture = bool(cursor_capture)
        self.min_update_interval_ms = max(1, int(min_update_interval_ms))
        self._on_closed_cb = on_closed
        self._capture_factory = capture_factory
        self._frame_bounds = frame_bounds

        self._lock = threading.Lock()
        self._crop = None  # (y0, y1, x0, x1) in frame pixels; None = whole frame
        self._front = None
        self._back = None
        self._front_seq = 0
        self._front_present_ns = 0
        self._seq = 0
        self._taken_seq = 0
        self._stopping = False
        self._capture = None
        self._control = None

        self.clock_offset_ns: Optional[int] = None  # arrival - present of the first frame
        self.closed = False
        self.last_error: Optional[str] = None

    def set_region(self, region):
        """region: screen rect (x0, y0, x1, y1) to keep, e.g. the client area."""
        fx0, fy0, _, _ = self._frame_bounds(self.hwnd)
        x0, y0, x1, y1 = region
        crop = (int(y0 - fy0), int(y1 - fy0), int(x0 - fx0), int(x1 - fx0))
        with self._lock:
            self._crop = crop

    def start(self):
        capture = self._capture_factory(
            cursor_capture=self.cursor_capture,
            draw_border=None,
            minimum_update_interval=self.min_update_interval_ms,
            **({"monitor_index": self.monitor_index} if self.monitor_index else {"window_hwnd": self.hwnd}),
        )

        @capture.event
        def on_frame_arrived(frame, capture_control):
            self._on_frame(frame, capture_control)

        @capture.event
        def on_closed():
            self.closed = True
            if self._on_closed_cb is not None and not self._stopping:
                self._on_closed_cb()

        self._capture = capture
        self._control = capture.start_free_threaded()

    def stop(self):
        self._stopping = True
        control = self._control
        if control is not None:
            try:
                control.stop()
            except Exception:
                pass

    def _on_frame(self, frame, capture_control):
        if self._stopping:
            capture_control.stop()
            return
        arrival_ns = time.perf_counter_ns()
        try:
            present_ns = int(frame.timespan) * 100
            if self.clock_offset_ns is None:
                self.clock_offset_ns = arrival_ns - present_ns
            fb = frame.frame_buffer
            crop = self._crop
            if crop is not None:
                y0, y1, x0, x1 = crop
                h, w = fb.shape[0], fb.shape[1]
                fb = fb[max(0, y0):min(h, y1), max(0, x0):min(w, x1)]
            back = self._back
            if back is None or back.shape != fb.shape:
                back = np.empty(fb.shape, dtype=np.uint8)
            np.copyto(back, fb)
            self._seq += 1
            with self._lock:
                self._back = self._front
                self._front = back
                self._front_seq = self._seq
                self._front_present_ns = present_ns
        except Exception as e:
            self.last_error = str(e)

    def screenshot_ex(self, region=None):
        """Latest frame as (image, info); the image is a copy the caller owns.

        info["is_new_frame"] is False when nothing new was composed since the
        previous call (the previous content is returned again)."""
        with self._lock:
            if self._front is None:
                return None, {"status": "no_update", "is_new_frame": False, "present_ns": 0,
                              "accumulated_frames": 0, "error": self.last_error}
            img = self._front.copy()
            seq = self._front_seq
            present_ns = self._front_present_ns
        accumulated = seq - self._taken_seq
        # New only if the composition time moved: WGC can deliver the same composition twice.
        is_new = accumulated > 0 and present_ns > getattr(self, "_taken_present_ns", 0)
        self._taken_seq = seq
        if is_new:
            self._taken_present_ns = present_ns
        return img, {"status": "ok" if is_new else "no_update", "is_new_frame": is_new,
                     "present_ns": present_ns, "accumulated_frames": accumulated, "error": self.last_error}
