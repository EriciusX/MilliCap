"""Global hotkey for the desktop app (Windows RegisterHotKey), so recording can be started from the game.

The key is taken by Windows for this app while it is registered: other programs do not see it.
"""
import ctypes
import sys
import threading
from ctypes import wintypes

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_NOREPEAT = 0x4000

# Key names as in params.yaml (input.start_key) -> virtual-key codes.
VK = {**{f"f{i}": 0x6F + i for i in range(1, 13)}, "scrolllock": 0x91, "insert": 0x2D, "home": 0x24,
      "end": 0x23, "pageup": 0x21, "pagedown": 0x22}


class GlobalHotkey:
    """Calls on_press (from its own thread) each time the key goes down; close() unregisters it."""

    def __init__(self, key: str, on_press):
        self.key, self.on_press = key, on_press
        self.ok = None  # True once registered, False if Windows refused (key taken by another program)
        self._tid = None
        self._ready = threading.Event()
        if sys.platform.startswith("win") and key in VK:
            threading.Thread(target=self._run, name=f"hotkey_{key}", daemon=True).start()
            self._ready.wait(2.0)
        else:
            self.ok = False

    def _run(self):
        u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
        self._tid = k32.GetCurrentThreadId()
        self.ok = bool(u32.RegisterHotKey(None, 1, MOD_NOREPEAT, VK[self.key]))
        self._ready.set()
        if not self.ok:
            return
        msg = wintypes.MSG()
        try:
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    self.on_press()
        finally:
            u32.UnregisterHotKey(None, 1)

    def close(self):
        if self._tid is not None:
            ctypes.windll.user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            self._tid = None
