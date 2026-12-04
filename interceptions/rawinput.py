"""Keyboard/mouse recording through the Windows Raw Input API (no driver).

RawInputInterceptor is a drop-in for interceptions.interceptor.Interceptor when
only recording is needed (input.backend: rawinput). It listens passively through
a hidden message-only window (RIDEV_INPUTSINK, so it also receives input while
another window has focus). Nothing is intercepted or forwarded: input reaches the
game exactly as before, no driver and no administrator rights are needed, and a
stuck recorder cannot freeze the keyboard or mouse.

The log records are the same as the Interception backend's: Raw Input uses the
same bit layouts (button flags, key break/E0/E1 flags, scan codes, relative
mouse deltas). Differences:
  - the start and stop keys are also seen by the game (they cannot be swallowed),
    but they are never logged;
  - no replay / agent injection (sim_input and replay need Interception);
  - the fake shift keystrokes Windows adds around Insert/Home/arrows (VKey 0xFF)
    are not logged.
"""
import ctypes
import sys
import time
from ctypes import wintypes
from typing import List, Optional, Tuple

from interceptions import interceptor as _interceptor_mod
from interceptions import native_input
from interceptions.interceptor import Interceptor

RIM_TYPEMOUSE = 0
RIM_TYPEKEYBOARD = 1
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
WM_INPUT = 0x00FF
WM_CLOSE = 0x0010
HWND_MESSAGE = -3
PM_REMOVE = 0x0001
QS_ALLINPUT = 0x04FF
VK_FAKE = 0xFF


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD), ("hDevice", ctypes.c_void_p),
                ("wParam", ctypes.c_size_t)]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [("usFlags", wintypes.USHORT), ("_pad", wintypes.USHORT), ("usButtonFlags", wintypes.USHORT),
                ("usButtonData", wintypes.USHORT), ("ulRawButtons", wintypes.ULONG),
                ("lLastX", wintypes.LONG), ("lLastY", wintypes.LONG), ("ulExtraInformation", wintypes.ULONG)]


class RAWKEYBOARD(ctypes.Structure):
    _fields_ = [("MakeCode", wintypes.USHORT), ("Flags", wintypes.USHORT), ("Reserved", wintypes.USHORT),
                ("VKey", wintypes.USHORT), ("Message", wintypes.UINT), ("ExtraInformation", wintypes.ULONG)]


class _RAWDATA(ctypes.Union):
    _fields_ = [("mouse", RAWMOUSE), ("keyboard", RAWKEYBOARD)]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("data", _RAWDATA)]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT), ("dwFlags", wintypes.DWORD),
                ("hwndTarget", ctypes.c_void_p)]


# Events handed from a source to the recorder:
#   ("key", t_ns, scan_code, flags)
#   ("mouse", t_ns, dx, dy, flags, button_flags, button_data)
Event = Tuple


def decode_raw_input(raw: RAWINPUT, t_ns: int) -> Optional[Event]:
    """One RAWINPUT record -> an event tuple, or None for records that are not logged."""
    if raw.header.dwType == RIM_TYPEMOUSE:
        m = raw.data.mouse
        return ("mouse", t_ns, int(m.lLastX), int(m.lLastY), int(m.usFlags), int(m.usButtonFlags),
                int(m.usButtonData))
    if raw.header.dwType == RIM_TYPEKEYBOARD:
        k = raw.data.keyboard
        if k.VKey == VK_FAKE or k.MakeCode == 0:  # escape sequences / fake shifts, not real keys
            return None
        return ("key", t_ns, int(k.MakeCode), int(k.Flags))
    return None


class Win32RawInputSource:
    """Hidden message-only window that receives WM_INPUT. Create, poll and close on one thread."""

    def __init__(self):
        self.hwnd = None
        self._events: List[Event] = []
        self._wndproc = None
        self._class_name = f"IfaceRawInput{id(self):x}"
        self._buf = ctypes.create_string_buffer(ctypes.sizeof(RAWINPUT) + 64)

    def open(self):
        u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
        # The Win32 layouts the structures above must match (x64: header 24, mouse 24, keyboard 16).
        if (ctypes.sizeof(RAWINPUTHEADER) != 8 + 2 * ctypes.sizeof(ctypes.c_void_p)
                or ctypes.sizeof(RAWMOUSE) != 24 or ctypes.sizeof(RAWKEYBOARD) != 16):
            raise OSError("RAWINPUT structure layout does not match Windows")
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t)

        u32.DefWindowProcW.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
        u32.DefWindowProcW.restype = LRESULT
        u32.GetRawInputData.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p,
                                        ctypes.POINTER(wintypes.UINT), wintypes.UINT]
        u32.GetRawInputData.restype = wintypes.UINT
        u32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
        u32.RegisterRawInputDevices.restype = wintypes.BOOL
        u32.PeekMessageW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        u32.DispatchMessageW.argtypes = [ctypes.c_void_p]
        u32.MsgWaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
                                                  wintypes.DWORD]
        u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        u32.CreateWindowExW.restype = ctypes.c_void_p
        k32.GetModuleHandleW.restype = ctypes.c_void_p

        header_size = ctypes.sizeof(RAWINPUTHEADER)
        buf, events = self._buf, self._events

        def proc(hwnd, msg, wparam, lparam):
            if msg == WM_INPUT:
                t_ns = time.perf_counter_ns()  # stamp first: this is the "input happened" time
                size = wintypes.UINT(len(buf))
                if u32.GetRawInputData(lparam, RID_INPUT, buf, ctypes.byref(size), header_size) != 0xFFFFFFFF:
                    ev = decode_raw_input(RAWINPUT.from_buffer_copy(buf), t_ns)
                    if ev is not None:
                        events.append(ev)
            return u32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = WNDPROC(proc)  # keep a reference for the lifetime of the window

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
                        ("hCursor", ctypes.c_void_p), ("hbrBackground", ctypes.c_void_p),
                        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

        hinst = k32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._wndproc, hinst, self._class_name
        u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        if not u32.RegisterClassW(ctypes.byref(wc)):
            raise OSError(f"RegisterClassW failed ({ctypes.get_last_error()})")
        self.hwnd = u32.CreateWindowExW(0, self._class_name, "millicap_rawinput", 0, 0, 0, 0, 0, HWND_MESSAGE, None,
                                        hinst, None)
        if not self.hwnd:
            raise OSError("CreateWindowExW (message-only window) failed")
        devices = (RAWINPUTDEVICE * 2)(RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, self.hwnd),   # mouse
                                       RAWINPUTDEVICE(0x01, 0x06, RIDEV_INPUTSINK, self.hwnd))   # keyboard
        if not u32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(RAWINPUTDEVICE)):
            raise OSError("RegisterRawInputDevices failed")

    def poll(self, timeout_ms: int = 50) -> List[Event]:
        """Waits up to timeout_ms for messages, dispatches them and returns the events they produced."""
        u32 = ctypes.windll.user32
        msg = wintypes.MSG()
        if u32.MsgWaitForMultipleObjects(0, None, False, int(timeout_ms), QS_ALLINPUT) == 0xFFFFFFFF:
            time.sleep(timeout_ms / 1000.0)
        while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            u32.DispatchMessageW(ctypes.byref(msg))
        out, self._events[:] = list(self._events), []
        return out

    def close(self):
        u32 = ctypes.windll.user32
        try:
            if self.hwnd:
                devices = (RAWINPUTDEVICE * 2)(RAWINPUTDEVICE(0x01, 0x02, 0x1, None),   # RIDEV_REMOVE
                                               RAWINPUTDEVICE(0x01, 0x06, 0x1, None))
                u32.RegisterRawInputDevices(devices, 2, ctypes.sizeof(RAWINPUTDEVICE))
                u32.DestroyWindow(ctypes.c_void_p(self.hwnd))
                u32.UnregisterClassW(self._class_name, ctypes.windll.kernel32.GetModuleHandleW(None))
        except Exception:
            pass
        self.hwnd = None


class RawInputInterceptor(Interceptor):
    """Same interface, log format and stop-key behaviour as Interceptor; recording only."""

    def __init__(self, *args, source=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._source = source

    def _choose_native(self, native_loop):
        # The Interception native path does not apply; Raw Input picks its source in run().
        self._raw_native_mode = native_input.normalize_mode(native_loop)
        return None

    def _default_source(self):
        """Native thread stamping WM_INPUT (millicap_input.dll) when available, else the ctypes window."""
        if self._raw_native_mode in ("off", "fake") or not sys.platform.startswith("win"):
            return Win32RawInputSource()
        nat = native_input.load()
        return native_input.NativeRawInputSource(nat) if nat is not None else Win32RawInputSource()

    def _make_context(self):
        return None  # no driver

    def _init_context(self):
        pass

    def run(self):
        # Same as the Interception loop: the thread waits in MsgWaitForMultipleObjects almost all the time,
        # and on WM_INPUT it should preempt the log writers before taking the timestamp.
        self._stats["input_thread_time_critical"] = _interceptor_mod._raise_input_thread_priority()
        print("Starting Raw Input recorder (passive, no driver)...")
        if self.start_key:
            print(f"Press *{self.start_key.upper()}* to start recording (the game also receives this key)")
        print(f"Press *{self.stop_key.upper()}* to quit thread (the game also receives this key)\n")
        hb = self.heartbeat
        src = self._source or self._default_source()
        try:
            stop_key = self._key_info(self.stop_key)
            start_key = self._key_info(self.start_key)
            hang_at = time.perf_counter() + self.debug_hang_after_s if self.debug_hang_after_s > 0 else None
            try:
                src.open()
            except OSError as e:
                if not isinstance(src, native_input.NativeRawInputSource):
                    raise
                print(f"[rawinput] {e}; using the Python Raw Input loop")
                src = Win32RawInputSource()
                src.open()
            if isinstance(src, native_input.NativeRawInputSource):
                self._stats["input_loop"] = "native"
                self._stats["input_thread_time_critical"] = src.nat.stats().get("priority_ok", False)
            if hb is not None:
                hb.set_state(1)
            stopped = False
            while not stopped and not self.stop_event.is_set():
                if hb is not None:
                    hb.beat()
                if hang_at is not None and time.perf_counter() > hang_at:
                    print("[rawinput] DEBUG: simulating a hung input loop; the input guard should end the process")
                    while True:
                        time.sleep(1)
                for ev in src.poll(50):
                    if ev[0] == "mouse":
                        self.log_mouse(ev[1], ev[2], ev[3], ev[4], ev[5], ev[6])
                    else:
                        _, t_ns, code, flags = ev
                        hot = self._hotkey(start_key, stop_key, code, flags, t_ns)
                        if hot == "stop":
                            print(f"{self.stop_key.upper()} key detected, exiting...")
                            self.stop_controller.request_stop("user_stop")
                            stopped = True
                            break
                        if hot is None:
                            self.log_key(t_ns, code, flags)
        except Exception as e:
            self._stats["input_error_count"] += 1
            self.stop_controller.request_stop("interceptor_error")
            print(f"Error during raw input recording: {e}")
        finally:
            try:
                src.close()
            except Exception:
                pass
            if isinstance(src, native_input.NativeRawInputSource):
                hot_keys = [self._key_info(self.start_key), self._key_info(self.stop_key)]
                for ev in src.poll(0):  # stamped before the stop
                    if ev[0] == "mouse":
                        self.log_mouse(ev[1], ev[2], ev[3], ev[4], ev[5], ev[6])
                    elif not any(self._is_key(k, ev[2], ev[3]) for k in hot_keys):
                        self.log_key(ev[1], ev[2], ev[3])
                self._stats["native"] = src.nat.stats()
            if hb is not None:
                hb.set_state(2)


def available() -> bool:
    return sys.platform.startswith("win")
