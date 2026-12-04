import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from utils.qpc import clock_pair


class RecorderWatchdog:
    def __init__(
        self,
        status_dir: str,
        stop_controller,
        heartbeat_interval_s: float = 5.0,
        min_free_disk_gb: float = 50.0,
        enabled: bool = True,
        stats_provider: Optional[Callable[[], dict]] = None,
        writer_alive_provider: Optional[Callable[[], bool]] = None,
        disk_path: Optional[str] = None,
        clock_sync_path: Optional[str] = None,
    ):
        self.status_dir = Path(status_dir)
        self.status_dir.mkdir(parents=True, exist_ok=True)
        self.heartbeat_path = self.status_dir / "heartbeat.json"
        self.stop_controller = stop_controller
        self.heartbeat_interval_s = max(0.5, float(heartbeat_interval_s))
        self.min_free_disk_gb = max(0.0, float(min_free_disk_gb))
        self.enabled = bool(enabled)
        self.stats_provider = stats_provider or (lambda: {})
        self.writer_alive_provider = writer_alive_provider or (lambda: True)
        self.disk_path = Path(disk_path) if disk_path else self.status_dir
        self.clock_sync_path = Path(clock_sync_path) if clock_sync_path else None

        self._heartbeat_failures = 0
        self.max_heartbeat_failures = 30
        self._stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="recorder_watchdog")
        self._started = False

    def start(self):
        if self.enabled and not self._started:
            self.thread.start()
            self._started = True

    def stop(self):
        self._stop_event.set()

    def join(self):
        if self._started and self.thread.is_alive():
            self.thread.join()

    def _free_disk_gb(self) -> float:
        usage = shutil.disk_usage(self.disk_path)
        return float(usage.free) / (1024.0 ** 3)

    def _write_heartbeat(self, payload: dict):
        tmp_path = self.heartbeat_path.with_suffix(".json.writing")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        # On Windows the replace fails (WinError 5) while another process, such as the GUI
        # polling the file, has the old heartbeat.json open; that is over in a moment.
        for attempt in range(8):
            try:
                tmp_path.replace(self.heartbeat_path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _run(self):
        while not self._stop_event.is_set() and not self.stop_controller.stop_event.is_set():
            free_disk_gb = self._free_disk_gb()
            stats = self.stats_provider()
            writer_alive = bool(self.writer_alive_provider())
            payload = {
                "heartbeat_wall_time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
                "free_disk_gb": free_disk_gb,
                "writer_alive": writer_alive,
                **stats,
            }
            if os.environ.get("MILLICAP_STATS_STDOUT"):
                # The desktop app reads live stats from here instead of opening heartbeat.json,
                # whose atomic replace fails on Windows while another process has it open.
                print("[stats] " + json.dumps(payload, ensure_ascii=False, default=str), flush=True)
            try:
                if self.clock_sync_path is not None:
                    with self.clock_sync_path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(clock_pair()) + "\n")
            except Exception as exc:  # clock_sync.jsonl is recorded data
                self.stop_controller.request_stop(f"watchdog_heartbeat_io_error:{exc}")
                break
            try:
                self._write_heartbeat(payload)
                self._heartbeat_failures = 0
            except Exception as exc:
                # The heartbeat file is only a status display. A reader holding it open must not end a
                # recording; stop only if it keeps failing (e.g. the disk is really gone).
                self._heartbeat_failures += 1
                if self._heartbeat_failures == 1:
                    print(f"[watchdog] could not write heartbeat.json ({exc}); recording continues")
                if self._heartbeat_failures >= self.max_heartbeat_failures:
                    self.stop_controller.request_stop(f"watchdog_heartbeat_io_error:{exc}")
                    break

            if self.min_free_disk_gb > 0 and free_disk_gb < self.min_free_disk_gb:
                self.stop_controller.request_stop("low_disk_space")
                break
            if not writer_alive:
                self.stop_controller.request_stop("screen_writer_dead")
                break

            self._stop_event.wait(self.heartbeat_interval_s)
