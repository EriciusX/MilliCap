"""Picks the input backend: "interception" (driver; can also replay/inject) or "rawinput" (no driver, record only)."""
import sys
from typing import Dict, Optional

BACKENDS = ("interception", "rawinput")


def normalize_backend(name) -> str:
    name = str(name or "interception").strip().lower()
    if name not in BACKENDS:
        raise ValueError(f"input.backend must be one of {BACKENDS}, got {name!r}")
    return name


def interception_driver_available() -> bool:
    """True when the Interception driver is installed and loaded: one of its devices
    (interception00..19) can be opened. The Python package alone is not enough."""
    if not sys.platform.startswith("win"):
        return False
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    invalid = ctypes.c_void_p(-1).value
    for i in range(20):
        # Access 0: only asks whether the device exists; reads nothing and filters nothing.
        h = k32.CreateFileW(f"\\\\.\\interception{i:02d}", 0, 3, None, 3, 0, None)  # share r/w, OPEN_EXISTING
        if h and h != invalid:
            k32.CloseHandle(h)
            return True
    return False


def make_interceptor(kwargs: Dict):
    """kwargs are the Interceptor arguments plus an optional "backend"."""
    kwargs = dict(kwargs)
    backend = normalize_backend(kwargs.pop("backend", "interception"))
    if backend == "rawinput":
        from interceptions.rawinput import RawInputInterceptor

        return RawInputInterceptor(**kwargs)
    if sys.platform.startswith("win") and not interception_driver_available():
        raise RuntimeError("Interception driver not found (install it and restart Windows), "
                           "or set input.backend to rawinput")
    from interceptions.interceptor import Interceptor

    return Interceptor(**kwargs)


def key_name(name, default: str, what: str, allow_off: bool = False) -> Optional[str]:
    """Validated key name from params.yaml; "" / none / off turns the key off where allow_off."""
    name = str(name if name is not None else default).strip().lower()
    if name in ("", "none", "off", "false"):
        return None if allow_off else default
    try:
        from interception._keycodes import get_key_information

        get_key_information(name)
    except Exception:
        print(f"Unknown input.{what} '{name}', using {default}")
        return default
    return name
