import json
import os
import queue
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple, Union

from interception import Interception
from interception._keycodes import get_key_information
from interception.constants import FilterKeyFlag, FilterMouseButtonFlag
from interception.strokes import KeyStroke, MouseStroke

from interceptions import native_input
from interceptions.logger import JsonlWriterThread, StopController

try:  # optional C++ helper for replay timing; built per Python version, so recording must not need it
    from utils import precise_timer
except ImportError:
    precise_timer = None

def _precise_sleep_releases_gil() -> bool:
    """Old precise_timer builds busy-wait while holding the GIL, which would
    freeze the input loop (and with it the whole machine's input) during replay."""
    counter = [0]
    done = threading.Event()

    def spin():
        while not done.is_set():
            counter[0] += 1

    t = threading.Thread(target=spin, daemon=True)
    t.start()
    time.sleep(0.01)
    before = counter[0]
    try:
        precise_timer.sleep_s(0.03)
    finally:
        after = counter[0]
        done.set()
        t.join(timeout=1.0)
    return after - before > 1000


def _raise_input_thread_priority() -> bool:
    """Run the calling thread at THREAD_PRIORITY_TIME_CRITICAL (Windows only).
    The input loop blocks in the driver wait almost all the time, so this costs nothing,
    but on wake-up it then preempts the log writers and other HIGH-class threads instead
    of queueing behind them (the source of multi-ms tails under load)."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.GetCurrentThread.restype = ctypes.c_void_p
        k32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        return bool(k32.SetThreadPriority(k32.GetCurrentThread(), 15))  # THREAD_PRIORITY_TIME_CRITICAL
    except Exception as e:
        print(f"[interceptor] could not raise input thread priority: {e}")
        return False


def read_logs_to_dict(logs_path):
    agent_data = []
    for log_file in os.listdir(logs_path):
        if log_file.endswith(".jsonl"):
            with open(os.path.join(logs_path, log_file), "r", encoding="utf-8") as file:
                for line in file:
                    if not line.strip():
                        continue
                    log_data = json.loads(line)
                    if log_data.get("type") not in ("mouse", "keyboard"):
                        continue
                    agent_data.append(log_data)

    if not agent_data:
        return []

    # Prefer the QPC timeline (t_ns) when present; older logs only have the
    # ISO timestamp. Ties keep capture order via seq.
    if all("t_ns" in d for d in agent_data):
        agent_data.sort(key=lambda x: (int(x["t_ns"]), int(x.get("seq", 0))))
        base_ns = int(agent_data[0]["t_ns"])
        runtime_of = lambda d: (int(d["t_ns"]) - base_ns) / 1e9
    else:
        agent_data.sort(key=lambda x: datetime.fromisoformat(x["timestamp"]))
        base_timestamp = datetime.fromisoformat(agent_data[0]["timestamp"])
        runtime_of = lambda d: (datetime.fromisoformat(d["timestamp"]) - base_timestamp).total_seconds()

    agent_data_dict = []
    for data in agent_data:
        event_type = data["type"]
        runtime = runtime_of(data)

        if event_type == "mouse":
            stroke = MouseStroke(
                data.get("flags", 0),
                data.get("button_flags", 0),
                data.get("button_data", 0),
                data.get("x", 0),
                data.get("y", 0),
            )
            device = "mouse"
        else:
            stroke = KeyStroke(data.get("scan_code", 0), data.get("flags", 0))
            device = "keyboard"

        agent_data_dict.append({"runtime": runtime, "stroke": stroke, "device": device})

    return agent_data_dict


class Interceptor:
    def __init__(
        self,
        stop_event,
        agent_data,
        log: bool = True,
        log_path: str = "./logs/",
        inactivity_timeout: int = 0,
        sim_input: bool = True,
        replay_source: str = "json",
        stop_controller: Optional[StopController] = None,
        session_t0_abs: Optional[float] = None,
        session_t0_ns: Optional[int] = None,
        replay_log_path: Optional[str] = None,
        session_start_wall: Optional[datetime] = None,
        mouse_log_queue_size: int = 5000,
        keyboard_log_queue_size: int = 5000,
        flush_timeout_s: float = 10.0,
        flush_interval_s: float = 0.5,
        mouse_log_name: str = "mouse_log.jsonl",
        keyboard_log_name: str = "keyboard_log.jsonl",
        stop_key: str = "f4",
        drop_key_repeat: bool = False,
        start_key: Optional[str] = None,
        native_loop="off",
    ):
        self.stop_event = stop_event
        self.stop_key = str(stop_key or "f4").lower()
        # With a start key the loop starts armed: input is forwarded but not logged until
        # the key is pressed, and session_t0 becomes that key press. The key itself is
        # never logged (and, with Interception, never reaches the game).
        self.start_key = str(start_key).lower() if start_key else None
        self.recording = self.start_key is None
        self.on_record_start = None  # callback(t_ns, wall_iso), called once from the input loop
        self._start_down = False
        self.stop_controller = stop_controller or StopController(stop_event)
        self.screen_ref = None

        self.agent_data = agent_data
        self.sim_input = bool(sim_input)
        self.inactivity_timeout = inactivity_timeout
        self.log = bool(log)
        self.log_enabled = self.log
        self.log_path = log_path
        self.session_t0_abs = float(session_t0_abs if session_t0_abs is not None else time.perf_counter())
        self.session_t0_ns = int(session_t0_ns) if session_t0_ns is not None else int(round(self.session_t0_abs * 1e9))
        # JSON replay reads a past session's input dir; defaults to this session's.
        self.replay_log_path = replay_log_path or None
        self.stroke_t_ns = time.perf_counter_ns()
        self._event_seq = 0
        self.session_start_wall = session_start_wall or datetime.now()

        self.replay_source = (replay_source or "json").lower()

        self.current_time = time.perf_counter()
        self.last_sample_time = time.perf_counter()
        self.last_input_time = time.perf_counter()
        self.agent_active = False
        self.agent_thread = None
        self.device = None
        self.mouse_device_id = None
        self.keyboard_device_id = None
        self.stroke = None

        self.device_detection_start_time = time.perf_counter()
        self.device_timeout = 10.0
        self._device_warned = False

        # Holding a key makes the OS send key-down again and again. Repeats are logged
        # with "repeat": true (labels are built from key state, so they change nothing);
        # drop_key_repeat=True leaves them out of the log altogether.
        self.drop_key_repeat = bool(drop_key_repeat)
        self._keys_down = set()
        # input.native_loop: run wait/stamp/forward on the native thread of interceptions/bin/millicap_input.dll
        # (auto = when the DLL is there). None means the Python loop below.
        self._native = None
        self.native_mode = self._choose_native(native_loop)
        self.context = self._make_context()
        # Filters are installed in run(), right before the loop that forwards
        # input starts, so input is never captured without being forwarded.

        # Dead-man switch (utils/input_guard.py), set by main.py.
        self.heartbeat = None
        self.debug_hang_after_s = 0.0

        self.thread = threading.Thread(target=self.run, name="interceptor_main")
        self._thread_started = False

        self.mouse_queue = None
        self.keyboard_queue = None
        self.mouse_writer = None
        self.keyboard_writer = None
        self._writers_started = False

        self._stats = {
            "mouse_enqueued": 0,
            "keyboard_enqueued": 0,
            "mouse_queue_full_count": 0,
            "keyboard_queue_full_count": 0,
            "input_error_count": 0,
            "key_repeats": 0,
            "input_loop": "native" if self.native_mode else "python",
        }

        if self.log_enabled:
            mouse_log_path = os.path.join(self.log_path, mouse_log_name)
            keyboard_log_path = os.path.join(self.log_path, keyboard_log_name)
            self.mouse_queue = queue.Queue(maxsize=max(1, int(mouse_log_queue_size)))
            self.keyboard_queue = queue.Queue(maxsize=max(1, int(keyboard_log_queue_size)))
            self.mouse_writer = JsonlWriterThread(
                name="mouse",
                in_queue=self.mouse_queue,
                path=mouse_log_path,
                stop_event=self.stop_event,
                flush_interval_s=flush_interval_s,
                flush_timeout_s=flush_timeout_s,
                stop_controller=self.stop_controller,
                formatter=self._format_mouse_record,
            )
            self.keyboard_writer = JsonlWriterThread(
                name="keyboard",
                in_queue=self.keyboard_queue,
                path=keyboard_log_path,
                stop_event=self.stop_event,
                flush_interval_s=flush_interval_s,
                flush_timeout_s=flush_timeout_s,
                stop_controller=self.stop_controller,
                formatter=self._format_keyboard_record,
            )

    def _choose_native(self, native_loop) -> Optional[str]:
        mode = native_input.normalize_mode(native_loop)
        if mode == "off":
            return None
        if mode == "fake":  # tests: same native decision/forward code, strokes injected by the test
            self._native = native_input.load()
            if self._native is None:
                raise RuntimeError("native_loop='fake' needs the native library")
            return "fake"
        if not sys.platform.startswith("win"):
            return None
        if getattr(Interception, "__module__", "").split(".")[0] != "interception":
            return None  # a test double of the driver: keep the Python loop that drives it
        self._native = native_input.load()
        if self._native is None:
            if mode == "on":
                print("[interceptor] input.native_loop is on but millicap_input.dll could not be loaded; "
                      "using the Python input loop")
            return None
        return "interception"

    def _make_context(self):
        if self.native_mode:
            return native_input.NativeContext(self._native)
        return Interception()

    def _is_key_repeat(self, code: int, flags: int) -> bool:
        """True for a key-down of a key that is already down (auto-repeat)."""
        flags = int(flags)
        key = (int(code), flags & 0x6)  # scan code + E0/E1 prefix
        if flags & 0x1:  # key up
            self._keys_down.discard(key)
            return False
        if key in self._keys_down:
            return True
        self._keys_down.add(key)
        return False

    def _init_context(self):
        self.context.set_filter(self.context.is_keyboard, FilterKeyFlag.FILTER_KEY_ALL)
        self.context.set_filter(self.context.is_mouse, FilterMouseButtonFlag.FILTER_MOUSE_ALL)

    def start(self):
        if self.log_enabled and not self._writers_started:
            self.mouse_writer.start()
            self.keyboard_writer.start()
            self._writers_started = True
        if not self._thread_started:
            self.thread.start()
            self._thread_started = True

    def join(self):
        if self._thread_started and self.thread.is_alive():
            self.thread.join()
        if self.log_enabled and self._writers_started:
            self.mouse_writer.join()
            self.keyboard_writer.join()

    def _format_mouse_record(self, rec) -> Dict:
        t_ns, seq, x, y, flags, button_flags, button_data = rec
        ts_rel = (t_ns - self.session_t0_ns) / 1e9
        event_wall = self.session_start_wall + timedelta(seconds=float(ts_rel))
        return {
            "type": "mouse",
            "t_ns": int(t_ns),
            "seq": int(seq),
            "timestamp": event_wall.isoformat(timespec="microseconds"),
            "ts_rel": float(ts_rel),
            "x": int(x),
            "y": int(y),
            "flags": int(flags),
            "button_flags": int(button_flags),
            "button_data": int(button_data),
        }

    def _format_keyboard_record(self, rec) -> Dict:
        t_ns, seq, scan_code, flags, repeat = rec
        ts_rel = (t_ns - self.session_t0_ns) / 1e9
        event_wall = self.session_start_wall + timedelta(seconds=float(ts_rel))
        return {
            "type": "keyboard",
            "t_ns": int(t_ns),
            "seq": int(seq),
            "timestamp": event_wall.isoformat(timespec="microseconds"),
            "ts_rel": float(ts_rel),
            "scan_code": int(scan_code),
            "flags": int(flags),
            "repeat": bool(repeat),
        }

    def _enqueue_log(self, stroke, t_ns: int):
        if isinstance(stroke, MouseStroke):
            self.log_mouse(t_ns, stroke.x, stroke.y, stroke.flags, stroke.button_flags, stroke.button_data)
        elif isinstance(stroke, KeyStroke):
            self.log_key(t_ns, stroke.code, stroke.flags)

    def log_mouse(self, t_ns: int, x: int, y: int, flags: int, button_flags: int, button_data: int):
        if not self.log_enabled or not self.recording:
            return
        seq = self._event_seq
        self._event_seq += 1
        try:
            self.mouse_queue.put_nowait((int(t_ns), seq, int(x), int(y), int(flags), int(button_flags),
                                         int(button_data)))
            self._stats["mouse_enqueued"] += 1
        except queue.Full:
            self._stats["mouse_queue_full_count"] += 1
            self.stop_controller.request_stop("mouse_queue_full")

    def log_key(self, t_ns: int, code: int, flags: int):
        if not self.log_enabled or not self.recording:
            return
        repeat = self._is_key_repeat(code, flags)
        if repeat:
            self._stats["key_repeats"] += 1
            if self.drop_key_repeat:
                return
        seq = self._event_seq
        self._event_seq += 1
        try:
            self.keyboard_queue.put_nowait((int(t_ns), seq, int(code), int(flags), repeat))
            self._stats["keyboard_enqueued"] += 1
        except queue.Full:
            self._stats["keyboard_queue_full_count"] += 1
            self.stop_controller.request_stop("keyboard_queue_full")

    @staticmethod
    def _key_info(name: Optional[str]):
        """(scan code, E0) of a key name; Home/End/Insert/Page keys share scan codes with the numpad."""
        if not name:
            return None
        info = get_key_information(name)
        return int(info.scan_code), bool(getattr(info, "is_extended", False))

    @staticmethod
    def _is_key(key, code: int, flags: int) -> bool:
        return key is not None and int(code) == key[0] and bool(int(flags) & 0x2) == key[1]

    def _begin_recording(self, t_ns: int):
        """The start key went down: from here on input is logged, relative to this press."""
        self.session_t0_ns = int(t_ns)
        self.session_t0_abs = t_ns / 1e9
        self.session_start_wall = datetime.now()
        self._keys_down.clear()
        self.last_input_time = time.perf_counter()
        self.recording = True
        print(f"{self.start_key.upper()} key detected, recording started")
        if self.on_record_start is not None:
            self.on_record_start(int(t_ns), self.session_start_wall.isoformat(timespec="microseconds"))

    def _hotkey(self, start_key, stop_key, code: int, flags: int, t_ns: int) -> Optional[str]:
        """Start/stop key handling shared by both backends.

        Returns "stop", "swallow" (a start key stroke: not logged, not forwarded),
        "release" (a start key-up whose key-down came before the filter: forward it
        so Windows does not keep the key down, but do not log it) or None.
        """
        down = not int(flags) & 0x1
        if down and self._is_key(stop_key, code, flags) and (self.recording or not self._is_key(start_key, code, flags)):
            return "stop"
        if not self._is_key(start_key, code, flags):
            return None
        if down:
            if not self._start_down:  # first key-down, not an auto-repeat
                self._start_down = True
                if not self.recording:
                    self._begin_recording(t_ns)
            return "swallow"
        if self._start_down:
            self._start_down = False
            return "swallow"
        return "release"

    def receive_input(self):
        self.device = self.context.await_input(1)
        # Stamp as early as possible after the driver wakes us up.
        self.stroke_t_ns = time.perf_counter_ns()
        if self.mouse_device_id is None and self.keyboard_device_id is None:
            # Nothing at all from either device: the driver is not delivering
            # input to us, so stop rather than hold the filter for nothing.
            if time.perf_counter() - self.device_detection_start_time >= self.device_timeout:
                # Still receive (and forward) a stroke that is already pending.
                if self.stop_controller.request_stop("device_detection_timeout"):
                    print("No keyboard or mouse input detected. Exiting...")
        elif (self.mouse_device_id is None or self.keyboard_device_id is None) and not self._device_warned:
            # One device works; the other is simply unused so far. Keep recording.
            if time.perf_counter() - self.device_detection_start_time >= self.device_timeout:
                missing = "mouse" if self.mouse_device_id is None else "keyboard"
                print(f"[interceptor] no {missing} input yet; it is detected on its first use")
                self._device_warned = True

        # Device 0 is the first keyboard, so test for None, not falsiness. Skipping
        # it would leave its manual-reset event signalled: every later wait returns
        # 0 again and all keyboard and mouse input stays captured but never forwarded.
        if self.device is None:
            self.stroke = None
            return

        self.stroke = self.context.devices[self.device].receive()
        if self.mouse_device_id is None and isinstance(self.stroke, MouseStroke):
            self.mouse_device_id = self.device
            self.device_detection_start_time = time.perf_counter()
        elif self.keyboard_device_id is None and isinstance(self.stroke, KeyStroke):
            self.keyboard_device_id = self.device
            self.device_detection_start_time = time.perf_counter()

    def detect_inactivity(self):
        if not self.agent_active:
            print("\nStart Agent simulate input...")
            print("-------------------------------")
            self.agent_active = True
            if self.agent_thread is None or not self.agent_thread.is_alive():
                self.agent_thread = threading.Thread(target=self.repeated_simulate_input_thread, name="agent_replay")
                self.agent_thread.start()

    def block_and_simulate_input(self):
        # Every received stroke must be forwarded, even when a stop was just
        # requested: dropping one (e.g. a key-up) leaves a key stuck in Windows.
        try:
            self.last_input_time = time.perf_counter()
            if self.agent_active:
                print("-------------------------------")
                print("Terminate Agent...\n")
                self.agent_active = False
                self.agent_thread = None

            if not self.sim_input:
                # Recording without re-injection would swallow the input.
                self.context.send(self.device, self.stroke)
                return

            if isinstance(self.stroke, KeyStroke):
                simulated_kb_stroke = KeyStroke(self.stroke.code, self.stroke.flags)
                self.context.send(self.keyboard_device_id, simulated_kb_stroke)

            if isinstance(self.stroke, MouseStroke):
                simulated_mouse_stroke = MouseStroke(
                    self.stroke.flags,
                    self.stroke.button_flags,
                    self.stroke.button_data,
                    self.stroke.x,
                    self.stroke.y,
                )
                self.context.send(self.mouse_device_id, simulated_mouse_stroke)
        except Exception as e:
            print(f"Simulate Input failed: {e}")
            if self.device is not None and self.stroke is not None:
                self.context.send(self.device, self.stroke)
        finally:
            # Log only after forwarding: the timestamp was taken on wake-up, and enqueueing first
            # woke the log writer threads, whose GIL use then delayed the send (and the game).
            if self.recording:
                self._enqueue_log(self.stroke, self.stroke_t_ns)

    def repeated_simulate_input_thread(self):
        sleep_s = time.sleep
        realtime_inited = False
        try:
            if precise_timer is not None and not _precise_sleep_releases_gil():
                print("[interceptor] precise_timer holds the GIL while sleeping (old build); "
                      "using time.sleep for replay. Rebuild utils/precise_timer to fix.")
            elif precise_timer is not None:
                try:
                    precise_timer.init_realtime_thread()
                    sleep_s = precise_timer.sleep_s
                    realtime_inited = True
                except Exception as e:
                    print(f"[interceptor] precise_timer init failed for sim thread: {e}")

            agent_data_list = read_logs_to_dict(self.replay_log_path or self.log_path)

            self.agent_data = queue.Queue()
            for item in agent_data_list:
                self.agent_data.put(item)

            mouse_d = self.mouse_device_id
            kb_d = self.keyboard_device_id
            stop_evt = self.stop_event.is_set
            empty_q = self.agent_data.empty
            get_q = self.agent_data.get
            perf_counter = time.perf_counter

            if empty_q():
                return

            def send(data):
                dev = mouse_d if data["device"] == "mouse" else kb_d
                if dev is not None:  # that device has not been seen yet
                    self.context.send(dev, data["stroke"])

            data = get_q()
            start_s = perf_counter()
            send(data)

            while self.agent_active and not stop_evt():
                if empty_q():
                    print("repeated_simulate_input_thread: agent_data queue is empty")
                    break

                data = get_q()
                # Sleep in short slices so a user takeover or a stop ends the
                # replay quickly (the input loop joins this thread on exit).
                while self.agent_active and not stop_evt():
                    delay = data["runtime"] - (perf_counter() - start_s)
                    if delay <= 0:
                        break
                    sleep_s(min(delay, 0.05))
                if not self.agent_active or stop_evt():
                    break

                send(data)
        except Exception as e:
            print(f"Error in repeated simulation thread: {e}")
            self.last_input_time = time.perf_counter()
            self.agent_active = False
        finally:
            print("Repeated simulation thread cleanup...")
            if realtime_inited:
                try:
                    precise_timer.end_period(1)
                except Exception:
                    pass
            self.last_input_time = time.perf_counter()
            self.agent_active = False

    def _on_native_event(self, ev) -> bool:
        """One record from the native ring. Returns True when the stop key ended the loop."""
        t_ns, kind, dev, a, b, c, d, e, _info = ev
        if kind == native_input.KEY or kind == native_input.MOUSE:
            if kind == native_input.MOUSE:
                if self.mouse_device_id is None:
                    self.mouse_device_id = dev
                    self.device_detection_start_time = time.perf_counter()
            elif self.keyboard_device_id is None:
                self.keyboard_device_id = dev
                self.device_detection_start_time = time.perf_counter()
            self.last_input_time = time.perf_counter()
            if self.agent_active:  # the user took over: end the replay
                print("-------------------------------")
                print("Terminate Agent...\n")
                self.agent_active = False
                self.agent_thread = None
            if self.recording:
                if kind == native_input.MOUSE:
                    self.log_mouse(t_ns, a, b, c, d, e)
                else:
                    self.log_key(t_ns, a, b)
        elif kind == native_input.START:
            if not self.recording:
                self._begin_recording(t_ns)
        elif kind == native_input.STOP:
            print(f"{self.stop_key.upper()} key detected, exiting...")
            self.stop_controller.request_stop("user_stop")
            return True
        elif kind == native_input.ERROR:
            self._stats["input_error_count"] += 1
            self.stop_controller.request_stop("interceptor_error")
            print(f"[interceptor] native input loop error: {self._native.last_error()}")
            return True
        return False

    def _run_native(self):
        """The native thread waits, stamps, handles F3/F4 and forwards; this thread logs."""
        nat = self._native
        hb = self.heartbeat
        print(f"Starting Intervenor (native input loop, {nat.path.name})...")
        if self.start_key:
            print(f"Press *{self.start_key.upper()}* to start recording")
        print(f"Press *{self.stop_key.upper()}* to quit thread\n")
        started = False
        try:
            start = nat.start_fake if self.native_mode == "fake" else nat.start_interception
            # The native thread installs the filter, then writes the guard's heartbeat itself:
            # a stalled Python thread can delay logging but not the keyboard and mouse.
            rc = start(self._key_info(self.start_key), self._key_info(self.stop_key), self.sim_input,
                       hb.name if hb is not None else None)
            if rc != 0:
                raise RuntimeError(f"native input loop did not start ({rc}): {nat.last_error()}")
            started = True
            self._stats["input_thread_time_critical"] = nat.stats().get("priority_ok", False)
            last_check = 0.0
            done = False
            while not done and not self.stop_event.is_set():
                now = time.perf_counter()
                if self.inactivity_timeout != 0 and now - self.last_input_time > self.inactivity_timeout:
                    self.detect_inactivity()
                    self.last_input_time = now
                if self.mouse_device_id is None and self.keyboard_device_id is None \
                        and now - self.device_detection_start_time >= self.device_timeout:
                    if self.stop_controller.request_stop("device_detection_timeout"):
                        print("No keyboard or mouse input detected. Exiting...")
                    break
                events = nat.read(timeout_ms=20)
                for ev in events:
                    if self._on_native_event(ev):
                        done = True
                        break
                if now - last_check > 0.25:
                    last_check = now
                    if nat.stats().get("dropped", 0) > 0:
                        self.stop_controller.request_stop("native_ring_full")
                if not events and not nat.running() and not done:
                    self._stats["input_error_count"] += 1
                    self.stop_controller.request_stop("interceptor_error")
                    print(f"[interceptor] native input loop ended unexpectedly: {nat.last_error()}")
                    break
        except Exception as e:
            self._stats["input_error_count"] += 1
            self.stop_controller.request_stop("interceptor_error")
            print(f"Error during interceptor: {e}")
        finally:
            self.agent_active = False
            if started:
                nat.stop()  # removes the filter and forwards anything still queued
                while True:  # log what was stamped before the stop
                    rest = nat.read(timeout_ms=0)
                    if not rest:
                        break
                    for ev in rest:
                        if ev[1] in (native_input.KEY, native_input.MOUSE):
                            self._on_native_event(ev)
                self._stats["native"] = nat.stats()
                # The thread sets its priority once it runs; read right after start it can still be false.
                self._stats["input_thread_time_critical"] = self._stats["native"].get("priority_ok", False)
            elif hb is not None:
                hb.set_state(2)
            try:
                if self.agent_thread and self.agent_thread.is_alive():
                    self.agent_thread.join(timeout=2.0)
            except Exception:
                pass

    def run(self):
        if self.native_mode and self.debug_hang_after_s > 0:
            print("[interceptor] debug_hang_after_s tests the Python input loop; not using the native loop")
            self.native_mode = None
            self._stats["input_loop"] = "python"
            self.context = Interception()
        if self.native_mode:
            return self._run_native()
        self._stats["input_thread_time_critical"] = _raise_input_thread_priority()
        print("Starting Intervenor...")
        if self.start_key:
            print(f"Press *{self.start_key.upper()}* to start recording")
        print(f"Press *{self.stop_key.upper()}* to quit thread\n")
        hb = self.heartbeat
        try:
            stop_key = self._key_info(self.stop_key)
            start_key = self._key_info(self.start_key)
            hang_at = time.perf_counter() + self.debug_hang_after_s if self.debug_hang_after_s > 0 else None
            self._init_context()
            if hb is not None:
                hb.set_state(1)  # STATE_ACTIVE: the guard now expects heartbeats
            while not self.stop_event.is_set():
                if hb is not None:
                    hb.beat()
                if hang_at is not None and time.perf_counter() > hang_at:
                    print("[interceptor] DEBUG: simulating a hung input loop; the input guard should end the process")
                    while True:
                        time.sleep(1)
                self.current_time = time.perf_counter()
                time_elapsed = self.current_time - self.last_input_time
                if self.inactivity_timeout != 0 and time_elapsed > self.inactivity_timeout:
                    self.detect_inactivity()
                    self.last_input_time = self.current_time

                self.receive_input()
                if self.device is None or self.stroke is None:
                    continue

                if isinstance(self.stroke, KeyStroke):
                    hot = self._hotkey(start_key, stop_key, self.stroke.code, self.stroke.flags, self.stroke_t_ns)
                    if hot == "stop":
                        print(f"{self.stop_key.upper()} key detected, exiting...")
                        self.stop_controller.request_stop("user_stop")
                        break
                    if hot == "swallow":
                        continue
                    if hot == "release":
                        self.context.send(self.device, self.stroke)
                        continue

                # Forward first; the while condition handles a pending stop.
                self.block_and_simulate_input()
        except Exception as e:
            self._stats["input_error_count"] += 1
            self.stop_controller.request_stop("interceptor_error")
            print(f"Error during interceptor: {e}")
        finally:
            # Release the keyboard/mouse first; never wait on the replay
            # thread while the filter is still installed.
            self.agent_active = False
            try:
                self.context.destroy()
            except Exception:
                pass
            if hb is not None:
                hb.set_state(2)  # STATE_STOPPED
            try:
                if self.agent_thread and self.agent_thread.is_alive():
                    self.agent_thread.join(timeout=2.0)
            except Exception:
                pass

    def stats(self):
        out = dict(self._stats)
        if self.log_enabled:
            out.update(
                {
                    "mouse_writer": self.mouse_writer.stats(),
                    "keyboard_writer": self.keyboard_writer.stats(),
                }
            )
        else:
            out.update(
                {
                    "mouse_writer": {"written": 0, "io_error_count": 0, "flush_timeout_count": 0, "max_queue_depth": 0},
                    "keyboard_writer": {
                        "written": 0,
                        "io_error_count": 0,
                        "flush_timeout_count": 0,
                        "max_queue_depth": 0,
                    },
                }
            )
        return out


if __name__ == "__main__":
    stop_event = threading.Event()
    agent_data = queue.Queue()
    interceptor = Interceptor(stop_event, agent_data, log=True, inactivity_timeout=0, sim_input=True)
    interceptor.start()
    interceptor.join()
