"""ctypes wrapper for native/millicap_input.c (interceptions/bin/millicap_input.dll).

The DLL runs the time-critical part of input capture on a native thread: wait for the
driver (or WM_INPUT), stamp with QPC, decide start/stop keys, forward, and push the event
into a lock-free ring. Python only drains the ring and writes the logs, so the GIL, the
log writers and the garbage collector can no longer delay timestamps or forwarding.
The DLL does not use the Python C API, so the same file works for every Python version.

    nat = load()                      # None if the DLL is missing or does not match
    nat.start_interception(start_key, stop_key, sim_input, hb_name)
    for ev in nat.read(timeout_ms=20): ...   # NiEvent tuples
    nat.stop()
"""
import ctypes
import os
import sys
from pathlib import Path
from typing import List, Optional, Tuple

ABI_VERSION = 1

KEY, MOUSE, START, STOP, ERROR = 1, 2, 3, 4, 5
BACKENDS = {0: "none", 1: "interception", 2: "rawinput", 3: "fake"}
_STAT_NAMES = ("pushed", "dropped", "read_errors", "send_errors", "priority_ok", "max_ring_depth",
               "drained_on_stop", "backend", "running")


class NiEvent(ctypes.Structure):
    _fields_ = [("t_ns", ctypes.c_int64), ("kind", ctypes.c_int32), ("device", ctypes.c_int32),
                ("a", ctypes.c_int32), ("b", ctypes.c_int32), ("c", ctypes.c_int32), ("d", ctypes.c_int32),
                ("e", ctypes.c_int32), ("info", ctypes.c_int32)]


def default_path() -> Path:
    env = os.environ.get("IFACE_NATIVE_LIB")
    if env:
        return Path(env)
    here = Path(__file__).resolve().parent / "bin"
    return here / ("millicap_input.dll" if sys.platform.startswith("win") else "libmillicap_input.so")


class NativeInput:
    def __init__(self, lib: ctypes.CDLL, path: Path):
        self.lib, self.path = lib, path
        i, i64, wstr = ctypes.c_int, ctypes.c_int64, ctypes.c_wchar_p
        sig = {
            "ni_version": ([], i), "ni_event_size": ([], i), "ni_now_ns": ([], i64), "ni_running": ([], i),
            "ni_backend": ([], i), "ni_last_error": ([ctypes.c_char_p, i], i),
            "ni_start_interception": ([i, i, i, i, i, wstr, i], i), "ni_start_rawinput": ([i], i),
            "ni_start_fake": ([i, i, i, i, i, wstr, i], i),
            "ni_read": ([ctypes.POINTER(NiEvent), i, i], i), "ni_send": ([i] * 7, i), "ni_stop": ([], i),
            "ni_stats": ([ctypes.POINTER(i64), i], i), "ni_fake_inject": ([i] * 7, i),
            "ni_fake_sent_count": ([], i), "ni_fake_sent": ([i, ctypes.POINTER(ctypes.c_int32)], i),
        }
        for name, (args, res) in sig.items():
            f = getattr(lib, name)
            f.argtypes, f.restype = args, res
        self._buf = (NiEvent * 4096)()

    # --- lifecycle -------------------------------------------------------------------
    @staticmethod
    def _key(info) -> Tuple[int, int]:
        return (int(info[0]), int(bool(info[1]))) if info else (0, 0)

    def start_interception(self, start_key, stop_key, sim_input: bool, hb_name: Optional[str] = None,
                           capacity_log2: int = 18) -> int:
        (ss, se), (ts, te) = self._key(start_key), self._key(stop_key)
        return self.lib.ni_start_interception(ss, se, ts, te, int(bool(sim_input)), hb_name, capacity_log2)

    def start_fake(self, start_key, stop_key, sim_input: bool, hb_name: Optional[str] = None,
                   capacity_log2: int = 18) -> int:
        (ss, se), (ts, te) = self._key(start_key), self._key(stop_key)
        return self.lib.ni_start_fake(ss, se, ts, te, int(bool(sim_input)), hb_name, capacity_log2)

    def start_rawinput(self, capacity_log2: int = 18) -> int:
        return self.lib.ni_start_rawinput(capacity_log2)

    def stop(self) -> None:
        self.lib.ni_stop()

    def running(self) -> bool:
        return bool(self.lib.ni_running())

    def last_error(self) -> str:
        buf = ctypes.create_string_buffer(256)
        self.lib.ni_last_error(buf, 256)
        return buf.value.decode("utf-8", "replace")

    # --- data ------------------------------------------------------------------------
    def read(self, timeout_ms: int = 20, max_events: int = 4096) -> List[tuple]:
        """(t_ns, kind, device, a, b, c, d, e, info) tuples; waits up to timeout_ms when none are pending."""
        n = self.lib.ni_read(self._buf, min(max_events, len(self._buf)), int(timeout_ms))
        b = self._buf
        return [(b[k].t_ns, b[k].kind, b[k].device, b[k].a, b[k].b, b[k].c, b[k].d, b[k].e, b[k].info)
                for k in range(n)]

    def send(self, device: int, kind: int, a: int = 0, b: int = 0, c: int = 0, d: int = 0, e: int = 0) -> bool:
        return bool(self.lib.ni_send(int(device), int(kind), int(a), int(b), int(c), int(d), int(e)))

    def stats(self) -> dict:
        out = (ctypes.c_int64 * len(_STAT_NAMES))()
        n = self.lib.ni_stats(out, len(_STAT_NAMES))
        d = {name: int(out[k]) for k, name in enumerate(_STAT_NAMES[:n])}
        d["backend"] = BACKENDS.get(d.get("backend", 0), "unknown")
        d["priority_ok"] = bool(d.get("priority_ok", 0))
        d["running"] = bool(d.get("running", 0))
        return d

    def now_ns(self) -> int:
        return int(self.lib.ni_now_ns())

    # --- tests -----------------------------------------------------------------------
    def fake_inject(self, device, kind, a=0, b=0, c=0, d=0, e=0) -> bool:
        return bool(self.lib.ni_fake_inject(device, kind, a, b, c, d, e))

    def fake_sent(self) -> List[tuple]:
        """(device, kind, a, b, c, d, e) for every stroke the fake backend forwarded."""
        out, res = (ctypes.c_int32 * 6)(), []
        for k in range(self.lib.ni_fake_sent_count()):
            dev = self.lib.ni_fake_sent(k, out)
            res.append((dev,) + tuple(int(v) for v in out))
        return res


class NativeContext:
    """Stands in for interception.Interception while the native loop owns the driver:
    the replay thread keeps calling context.send(device, stroke)."""

    def __init__(self, nat: NativeInput):
        self.nat = nat

    def send(self, device, stroke):
        if hasattr(stroke, "code"):
            return self.nat.send(device, KEY, stroke.code, stroke.flags)
        return self.nat.send(device, MOUSE, stroke.x, stroke.y, stroke.flags, stroke.button_flags, stroke.button_data)

    def destroy(self):
        self.nat.stop()


class NativeRawInputSource:
    """Same open/poll/close interface as rawinput.Win32RawInputSource, stamped on a native thread."""

    def __init__(self, nat: NativeInput):
        self.nat = nat

    def open(self):
        if self.nat.start_rawinput() != 0:
            raise OSError(f"native Raw Input failed: {self.nat.last_error()}")

    def poll(self, timeout_ms: int = 50):
        out = []
        for t_ns, kind, _dev, a, b, c, d, e, _info in self.nat.read(timeout_ms):
            if kind == MOUSE:
                out.append(("mouse", t_ns, a, b, c, d, e))
            elif kind == KEY:
                out.append(("key", t_ns, a, b))
        return out

    def close(self):
        self.nat.stop()


_cached = {}


def load(path: Optional[Path] = None) -> Optional[NativeInput]:
    """The loaded DLL, or None (missing, wrong architecture or ABI version)."""
    path = Path(path) if path else default_path()
    key = str(path)
    if key in _cached:
        return _cached[key]
    nat = None
    try:
        if path.exists():
            lib = ctypes.CDLL(str(path))
            cand = NativeInput(lib, path)
            if cand.lib.ni_version() == ABI_VERSION and cand.lib.ni_event_size() == ctypes.sizeof(NiEvent):
                nat = cand
            else:
                print(f"[native_input] {path.name}: ABI mismatch, using the Python input loop")
    except OSError as e:
        print(f"[native_input] cannot load {path}: {e}; using the Python input loop")
    _cached[key] = nat
    return nat


def normalize_mode(value) -> str:
    """input.native_loop: auto (default) | on | off; "fake" is for tests."""
    v = str(value if value is not None else "auto").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return "on"
    if v in ("0", "false", "no", "off", "none"):
        return "off"
    if v in ("auto", "fake"):
        return v
    raise ValueError(f"input.native_loop must be auto, on or off, got {value!r}")
