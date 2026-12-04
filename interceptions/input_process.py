"""Keyboard/mouse capture in its own process.

In one process the input loop shares the GIL with screen capture and encoding.
A capture call holds it for ~15-30 ms, and strokes that arrive meanwhile wait
in the driver and are stamped together when the loop gets the GIL back. In a
separate process the input loop (and its log writers) have a GIL of their own,
so t_ns is taken right after the driver wakes the loop.

Parent side (main.py):
    ip = InputProcess(stop_controller, interceptor_kwargs, heartbeat=hb, ...)
    ip.start(); start_guard(hb, ..., pid=ip.pid); ip.join(); ip.stats()
Child side: _child_main builds the Interceptor and runs it as before.

Stop in both directions: the parent's stop_event is forwarded to the child
("parent_stop"), and the child's first stop reason (F4 -> user_stop, queue
full...) is sent back to the parent's StopController. The child also stops if
the parent dies, and the input guard watches the child's pid.

With a start key the child sends ("started", (t_ns, wall_iso)) when it is
pressed; the parent calls on_record_start with it.
"""
import ctypes
import importlib
import multiprocessing as mp
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Optional

from utils.input_guard import Heartbeat, _pid_alive

_PRIORITY_CLASS = {"normal": 0x20, "above_normal": 0x8000, "high": 0x80}


def _set_priority(name: str):
    if not sys.platform.startswith("win") or name not in _PRIORITY_CLASS:
        return
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.SetPriorityClass(k32.GetCurrentProcess(), _PRIORITY_CLASS[name])
    except Exception as e:
        print(f"[input] could not set priority {name}: {e}")


def _empty_stats() -> Dict:
    w = {"written": 0, "io_error_count": 0, "flush_timeout_count": 0, "max_queue_depth": 0}
    return {"mouse_writer": dict(w), "keyboard_writer": dict(w)}


def _child_main(interceptor_kwargs, opts, stop_mp, msg_q, depth, parent_pid):
    for name in ("stdout", "stderr"):  # pythonw.exe child (see InputProcess): give prints somewhere to go
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w"))
    if opts.get("preload"):
        importlib.import_module(opts["preload"])  # tests: fake driver
    _set_priority(opts.get("priority", "high"))
    # Only the input loop, its two log writers and an optional replay thread
    # live here; a short switch interval lets the loop take the GIL quickly.
    sys.setswitchinterval(float(opts.get("switch_interval_s", 0.0005)))

    from interceptions.factory import make_interceptor
    from interceptions.logger import StopController

    ev = threading.Event()
    sc = StopController(ev)
    hb = Heartbeat.attach(opts["hb_name"]) if opts.get("hb_name") else None
    it = None
    try:
        it = make_interceptor(dict(interceptor_kwargs, stop_event=ev, stop_controller=sc, agent_data=queue.Queue()))
        it.heartbeat = hb
        it.debug_hang_after_s = float(opts.get("debug_hang_after_s", 0) or 0)
        it.on_record_start = lambda t_ns, wall: msg_q.put(("started", (t_ns, wall)))

        def bridge():
            reported = False
            while True:
                if stop_mp.is_set() and not ev.is_set():
                    sc.request_stop("parent_stop")
                if not ev.is_set() and parent_pid and not _pid_alive(parent_pid):
                    sc.request_stop("parent_died")
                if ev.is_set() and not reported:
                    msg_q.put(("stop", sc.snapshot()["stop_reason"]))
                    reported = True
                if it.mouse_queue is not None:
                    depth[0] = it.mouse_queue.qsize()
                    depth[1] = it.keyboard_queue.qsize()
                if reported and not it.thread.is_alive():
                    return
                time.sleep(0.05)

        it.start()
        threading.Thread(target=bridge, name="input_bridge", daemon=True).start()
        try:
            it.join()
        except KeyboardInterrupt:  # Ctrl+C reaches every process on the console
            sc.request_stop("keyboard_interrupt")
            it.join()
        msg_q.put(("result", {"stats": it.stats(), "stop": sc.snapshot()}))
    except Exception as e:
        sc.request_stop("input_process_error")
        msg_q.put(("result", {"stats": it.stats() if it is not None else _empty_stats(), "stop": sc.snapshot(),
                              "error": repr(e)}))
        print(f"[input] error: {e!r}")
    finally:
        if hb is not None:
            hb.close()
        msg_q.close()
        msg_q.join_thread()


class InputProcess:
    """Runs interceptions.interceptor.Interceptor in a spawned child process."""

    def __init__(self, stop_controller, interceptor_kwargs: Dict, heartbeat: Optional[Heartbeat] = None,
                 debug_hang_after_s: float = 0.0, priority: str = "high", switch_interval_s: float = 0.0005,
                 exit_timeout_s: float = 40.0, preload: Optional[str] = None, on_record_start=None):
        self.stop_controller = stop_controller
        self.on_record_start = on_record_start  # callback(t_ns, wall_iso), from the bridge thread
        self.exit_timeout_s = float(exit_timeout_s)
        ctx = mp.get_context("spawn")
        if os.name == "nt" and not ctypes.windll.kernel32.GetConsoleWindow():
            # Started from the desktop app: no console to share, and a console python.exe child
            # would open an empty terminal window. pythonw.exe runs it without one.
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            if pythonw.exists():
                ctx.set_executable(str(pythonw))
        self._stop_mp = ctx.Event()
        self._msgs = ctx.Queue()
        self._depth = ctx.Array("q", 2, lock=False)
        opts = {
            "hb_name": heartbeat.name if heartbeat is not None else None,
            "debug_hang_after_s": debug_hang_after_s,
            "priority": priority,
            "switch_interval_s": switch_interval_s,
            "preload": preload,
        }
        self.proc = ctx.Process(target=_child_main, name="input_capture",
                                args=(interceptor_kwargs, opts, self._stop_mp, self._msgs, self._depth, os.getpid()))
        self._result = None
        self._bridge = threading.Thread(target=self._run_bridge, name="input_process_bridge")
        self._started = False

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid

    def start(self):
        if self._started:
            return
        self.proc.start()
        self._started = True
        self._bridge.start()

    def _handle(self, msg):
        kind, payload = msg
        if kind == "stop" and payload and payload != "parent_stop":
            self.stop_controller.request_stop(payload)
        elif kind == "started" and self.on_record_start is not None:
            self.on_record_start(*payload)
        elif kind == "result":
            self._result = payload

    def _run_bridge(self):
        stop_seen_at = None
        while True:
            try:
                self._handle(self._msgs.get(timeout=0.05))
                continue
            except queue.Empty:
                pass
            if self.stop_controller.stop_event.is_set():
                self._stop_mp.set()
                if stop_seen_at is None:
                    stop_seen_at = time.perf_counter()
            if not self.proc.is_alive():
                break
            if stop_seen_at is not None and time.perf_counter() - stop_seen_at > self.exit_timeout_s:
                # Ending the process closes its Interception handles, so input comes back.
                print("[input] input process did not exit in time; terminating it")
                self.stop_controller.append_reason("input_process_exit_timeout")
                self.proc.terminate()
        self.proc.join()
        while self._result is None:  # result sent just before exit
            try:
                self._handle(self._msgs.get(timeout=0.5))
            except queue.Empty:
                break
        if self._result is None:
            self.stop_controller.request_stop(f"input_process_died:{self.proc.exitcode}")
        else:
            snap = self.stop_controller.snapshot()
            for r in self._result.get("stop", {}).get("stop_reasons", []):
                if r not in snap["stop_reasons"] and r != "parent_stop":
                    self.stop_controller.append_reason(r)
        self._stop_mp.set()

    def join(self):
        if self._started:
            self._bridge.join()

    def is_alive(self) -> bool:
        return self._started and self.proc.is_alive()

    @property
    def exitcode(self):
        return self.proc.exitcode

    def mouse_queue_depth(self) -> int:
        return int(self._depth[0])

    def keyboard_queue_depth(self) -> int:
        return int(self._depth[1])

    def stats(self) -> Dict:
        if self._result and self._result.get("stats"):
            out = dict(self._result["stats"])
        else:
            out = _empty_stats()
        out["input_process"] = {"pid": self.proc.pid, "exitcode": self.proc.exitcode,
                                "error": (self._result or {}).get("error")}
        return out
