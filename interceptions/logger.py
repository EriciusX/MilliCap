import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from interception.strokes import KeyStroke, MouseStroke


def log_event(file_path, event_data):
    directory = os.path.dirname(file_path)
    if directory and not os.path.exists(directory):
        os.makedirs(directory)

    with open(file_path, "a", encoding="utf-8") as file:
        json.dump(event_data, file, ensure_ascii=False)
        file.write("\n")


def log_input_event(stroke, timestamp, log_path):
    """Legacy-compatible sync logger helper."""
    if isinstance(stroke, KeyStroke):
        event_data = {
            "type": "keyboard",
            "timestamp": timestamp,
            "scan_code": stroke.code,
            "flags": stroke.flags,
        }
        log_event(os.path.join(log_path, "keyboard_log.jsonl"), event_data)

    if isinstance(stroke, MouseStroke):
        event_data = {
            "type": "mouse",
            "timestamp": timestamp,
            "x": stroke.x,
            "y": stroke.y,
            "flags": stroke.flags,
            "button_flags": stroke.button_flags,
            "button_data": stroke.button_data,
        }
        log_event(os.path.join(log_path, "mouse_log.jsonl"), event_data)


class StopController:
    """Thread-safe stop gate with first-cause tracking."""

    def __init__(self, stop_event: threading.Event):
        self.stop_event = stop_event
        self._lock = threading.Lock()
        self.stop_reason: Optional[str] = None
        self.stop_reasons: List[str] = []

    def request_stop(self, reason: str) -> bool:
        if not reason:
            reason = "unknown"
        with self._lock:
            first = self.stop_reason is None
            if first:
                self.stop_reason = reason
            self.stop_reasons.append(reason)
            self.stop_event.set()
            return first

    def append_reason(self, reason: str) -> None:
        if not reason:
            return
        with self._lock:
            self.stop_reasons.append(reason)

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            return {
                "stop_reason": self.stop_reason,
                "stop_reasons": list(self.stop_reasons),
            }


class JsonlWriterThread:
    """Dedicated JSONL writer with strict stop+drain semantics."""

    def __init__(
        self,
        name: str,
        in_queue: "queue.Queue",
        path: str,
        stop_event: threading.Event,
        flush_interval_s: float,
        flush_timeout_s: float,
        stop_controller: StopController,
        formatter: Optional[Callable] = None,
    ):
        self.name = name
        self.in_queue = in_queue
        self.path = Path(path)
        self.stop_event = stop_event
        self.flush_interval_s = max(0.01, float(flush_interval_s))
        self.flush_timeout_s = max(0.1, float(flush_timeout_s))
        self.stop_controller = stop_controller
        self.formatter = formatter
        self.thread = threading.Thread(target=self.run, name=f"{name}_jsonl_writer")
        self._started = False
        self._stats = {
            "written": 0,
            "io_error_count": 0,
            "flush_timeout_count": 0,
            "max_queue_depth": 0,
        }

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.thread.start()
        self._started = True

    def join(self):
        if self._started and self.thread.is_alive():
            self.thread.join()

    def _update_qdepth(self):
        try:
            qd = self.in_queue.qsize()
        except Exception:
            qd = 0
        if qd > self._stats["max_queue_depth"]:
            self._stats["max_queue_depth"] = qd

    def run(self):
        stop_seen_at: Optional[float] = None
        last_flush = time.perf_counter()

        try:
            with self.path.open("a", encoding="utf-8") as f:
                while True:
                    self._update_qdepth()

                    if self.stop_event.is_set():
                        if stop_seen_at is None:
                            stop_seen_at = time.perf_counter()
                        if self.in_queue.empty():
                            break
                        if (time.perf_counter() - stop_seen_at) > self.flush_timeout_s:
                            self._stats["flush_timeout_count"] += 1
                            self.stop_controller.append_reason(f"{self.name}_flush_timeout")
                            break

                    try:
                        item = self.in_queue.get(timeout=0.05)
                    except queue.Empty:
                        item = None

                    if item is not None:
                        try:
                            out_item = self.formatter(item) if self.formatter is not None else item
                            f.write(json.dumps(out_item, ensure_ascii=False))
                            f.write("\n")
                            self._stats["written"] += 1
                        except Exception:
                            self._stats["io_error_count"] += 1
                            self.stop_controller.request_stop(f"{self.name}_io_error")
                            break

                    now = time.perf_counter()
                    if (now - last_flush) >= self.flush_interval_s:
                        f.flush()
                        last_flush = now

                f.flush()
        except Exception:
            self._stats["io_error_count"] += 1
            self.stop_controller.request_stop(f"{self.name}_io_error")

    def stats(self) -> Dict[str, int]:
        return dict(self._stats)
