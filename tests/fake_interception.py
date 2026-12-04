"""Fake Interception driver for the offline input-safety tests.

Importing this module installs fake `interception` and `utils.precise_timer`
modules into sys.modules, so interceptions/interceptor.py runs without the
driver. The input-process tests import it in the spawned child (preload);
there the context is fed by a script from the IFACE_FAKE environment variable
(json) and writes a report on destroy:

  {"kb_id": 0, "ms_id": 11, "mouse_n": 2000, "mouse_hz": 1000,
   "f4_after_s": null, "f3_after_s": null, "report": "<path>.json"}
"""
import json
import os
import queue
import sys
import threading
import time
import types


class KeyStroke:
    def __init__(self, code, flags):
        self.code, self.flags = code, flags


class MouseStroke:
    def __init__(self, flags, button_flags, button_data, x, y):
        self.flags, self.button_flags, self.button_data, self.x, self.y = flags, button_flags, button_data, x, y


F3_SCAN = 61
F4_SCAN = 62


class FakeDevice:
    def __init__(self, ctx, q):
        self.ctx, self.q = ctx, q

    def receive(self):
        s = self.q.get_nowait()
        self.ctx.received += 1
        return s


class FakeContext:
    instances = []

    kb_id, ms_id = 1, 11

    def __init__(self):
        self.script = json.loads(os.environ["IFACE_FAKE"]) if os.environ.get("IFACE_FAKE") else None
        if self.script:
            FakeContext.kb_id = int(self.script.get("kb_id", FakeContext.kb_id))
            FakeContext.ms_id = int(self.script.get("ms_id", FakeContext.ms_id))
        self.kb_q, self.ms_q = queue.Queue(), queue.Queue()
        self.kb_id, self.ms_id = FakeContext.kb_id, FakeContext.ms_id
        self.devices = {self.kb_id: FakeDevice(self, self.kb_q), self.ms_id: FakeDevice(self, self.ms_q)}
        self.sent, self.received = [], 0
        self.filtered = False
        self.destroyed_at = None
        self._feeder_stop = threading.Event()
        self._arrived = threading.Event()  # wakes await_input like the driver's event
        FakeContext.instances.append(self)

    is_keyboard = is_mouse = None

    def set_filter(self, pred, flag):
        self.filtered = True
        if self.script:
            threading.Thread(target=self._feed, name="fake_feeder", daemon=True).start()

    def _feed(self):
        s = self.script
        self.kb_q.put(KeyStroke(30, 0))
        period = 1.0 / float(s.get("mouse_hz", 1000))
        f4_at = s.get("f4_after_s")
        f3_at = s.get("f3_after_s")
        t0 = time.perf_counter()
        for i in range(int(s.get("mouse_n", 0))):
            if self._feeder_stop.is_set():
                return
            target = t0 + i * period
            while time.perf_counter() < target:
                time.sleep(0.0002)
            self.ms_q.put(MouseStroke(0, 0, 0, 1, -1))
            self._arrived.set()
            if f3_at is not None and time.perf_counter() - t0 >= f3_at:
                self.kb_q.put(KeyStroke(F3_SCAN, 0))
                self.kb_q.put(KeyStroke(F3_SCAN, 1))
                self._arrived.set()
                f3_at = None
            if f4_at is not None and time.perf_counter() - t0 >= f4_at:
                self.kb_q.put(KeyStroke(F4_SCAN, 0))
                self._arrived.set()
                f4_at = None

    def await_input(self, timeout_ms):
        # Like WaitForMultipleObjects on manual-reset events: the lowest device
        # with pending input wins until its stroke is received.
        for _ in range(2):
            if not self.kb_q.empty():
                return self.kb_id
            if not self.ms_q.empty():
                return self.ms_id
            if not self.script:
                time.sleep(timeout_ms / 1000)
                return None
            self._arrived.clear()
            if not (self.kb_q.empty() and self.ms_q.empty()):
                continue
            self._arrived.wait(timeout_ms / 1000)
        return None

    def send(self, dev, stroke):
        if self.destroyed_at is not None:
            raise RuntimeError("send after destroy")
        self.sent.append(stroke)

    def destroy(self):
        self.destroyed_at = time.perf_counter()
        self.filtered = False
        self._feeder_stop.set()
        if self.script and self.script.get("report"):
            with open(self.script["report"], "w", encoding="utf-8") as f:
                json.dump({"received": self.received, "sent": len(self.sent), "destroyed": True}, f)


def install_fakes():
    pkg = types.ModuleType("interception")
    pkg.Interception = FakeContext
    kc = types.ModuleType("interception._keycodes")
    # Real scan codes; home is an E0 (extended) key that shares its code with numpad 7.
    keys = {"f3": (F3_SCAN, False), "f4": (F4_SCAN, False), "f9": (67, False), "home": (71, True)}
    kc.get_key_information = lambda name: types.SimpleNamespace(
        scan_code=keys.get(name, (30, False))[0], is_extended=keys.get(name, (30, False))[1])
    const = types.ModuleType("interception.constants")
    const.FilterKeyFlag = types.SimpleNamespace(FILTER_KEY_ALL=0xFFFF)
    const.FilterMouseButtonFlag = types.SimpleNamespace(FILTER_MOUSE_ALL=0xFFFF)
    strokes = types.ModuleType("interception.strokes")
    strokes.KeyStroke, strokes.MouseStroke = KeyStroke, MouseStroke
    for name, mod in (("interception", pkg), ("interception._keycodes", kc), ("interception.constants", const),
                      ("interception.strokes", strokes)):
        sys.modules[name] = mod
    pt = types.ModuleType("utils.precise_timer")
    pt.init_realtime_thread = lambda: None
    pt.sleep_s = time.sleep
    pt.end_period = lambda p: None
    import utils

    utils.precise_timer = pt
    sys.modules["utils.precise_timer"] = pt


install_fakes()
