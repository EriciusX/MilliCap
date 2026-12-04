"""Refresh rate of the monitor a window is on (Windows), for latency compensation.

In windowed mode the compositor (DWM) shows a flip on the next refresh, so the
frame time is later than the content by about one refresh period. Export uses
this to derive a default --offset-ms (tools/align.py).
"""
from typing import List, Optional, Tuple

# Measured by the calibration tool (tools/calibration): the input path is stamped
# ~1.15 ms before the application sees the stroke (re-injection + event polling).
INPUT_FORWARD_MS = 1.15


def _monitor_hz(hmonitor) -> Optional[float]:
    try:
        import win32api
        import win32con

        device = win32api.GetMonitorInfo(hmonitor)["Device"]
        hz = float(win32api.EnumDisplaySettings(device, win32con.ENUM_CURRENT_SETTINGS).DisplayFrequency)
        return hz if hz > 1 else None  # 0 or 1 means "hardware default"
    except Exception:
        return None


def window_refresh_hz(hwnd) -> Optional[float]:
    try:
        import win32api
        import win32con

        return _monitor_hz(win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST))
    except Exception:
        return None


def list_monitors() -> List[Tuple[int, Tuple[int, int, int, int], bool]]:
    """[(index, (x0, y0, x1, y1), is_primary)] of the connected monitors. index counts from 1 in
    EnumDisplayMonitors order, the same numbering windows-capture uses for monitor_index."""
    try:
        import win32api

        out = []
        for i, (hmon, _dc, _rect) in enumerate(win32api.EnumDisplayMonitors(), 1):
            info = win32api.GetMonitorInfo(hmon)
            out.append((i, tuple(int(v) for v in info["Monitor"]), bool(info.get("Flags", 0) & 1)))
        return out
    except Exception:
        return []


def monitor_rect(index) -> Optional[Tuple[int, int, int, int]]:
    return next((rect for i, rect, _ in list_monitors() if i == int(index)), None)


def monitor_refresh_hz(index) -> Optional[float]:
    try:
        import win32api

        for i, (hmon, _dc, _rect) in enumerate(win32api.EnumDisplayMonitors(), 1):
            if i == int(index):
                return _monitor_hz(hmon)
    except Exception:
        pass
    return None


def auto_offset_ms(meta: dict) -> Optional[float]:
    """Negative shift for the action windows: one refresh period plus the input forward path.
    None when the session does not record a refresh rate (then no offset is applied)."""
    hz = meta.get("display_refresh_hz")
    if not hz or meta.get("capture_backend") not in ("wgc", None):
        return None
    return -(1000.0 / float(hz) + INPUT_FORWARD_MS)
