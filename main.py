import json
import re
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from queue import Queue
from typing import Optional

import yaml

from interceptions.input_process import InputProcess
from interceptions.focus_log import FocusLogger, available as focus_available
from interceptions.factory import key_name, make_interceptor, normalize_backend
from interceptions.logger import StopController
from screens.screen import Screen
from utils.display_info import monitor_refresh_hz, window_refresh_hz
from utils.input_guard import Heartbeat, start_guard
from utils.qpc import clock_pair, qpc_freq
from utils.watchdog import RecorderWatchdog


def read_params(path: str = "params.yaml"):
    with open(path, "r", encoding="utf-8") as f:
        params = yaml.safe_load(f)
    return params if isinstance(params, dict) else {}


def _watch_stop_file(path: Path, stop_controller):
    """The GUI stops a recording by creating this file (it cannot press F4 for the user)."""

    def run():
        while not stop_controller.stop_event.wait(0.1):
            if path.exists():
                stop_controller.request_stop("user_stop")
                return

    threading.Thread(target=run, name="stop_file_watch", daemon=True).start()


def _reason_to_exit_code(stop_reason: str) -> int:
    if not stop_reason:
        return 0
    if stop_reason == "timing_late":
        return 2
    if "queue_full" in stop_reason:
        return 3
    if "io_error" in stop_reason:
        return 4
    if stop_reason in ("user_stop", "normal_exit"):
        return 0
    return 1


def _write_session_summary(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _write_yaml(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)


def _slug(text: str, limit: int = 48) -> str:
    """Folder-safe tag: runs of anything but ASCII letters/digits become one '-', cut at a word
    end. ASCII only: OpenCV and some tools on Windows cannot open paths with other characters."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-")
    if len(slug) > limit:
        slug = slug[:limit]
        slug = slug[: slug.rfind("-")] if "-" in slug else slug
    return slug


def process_name(hwnd) -> str:
    """Executable of the window's process ("osu!.exe"), or "" when it cannot be read."""
    try:
        import psutil
        import win32process

        _, pid = win32process.GetWindowThreadProcessId(int(hwnd))
        return psutil.Process(pid).name()
    except Exception:
        return ""


def game_folder(exe: str) -> str:
    """Folder for all recordings of one program: the executable's name as a lowercase slug
    ("osu!.exe" -> "osu", "cs2.exe" -> "cs2")."""
    stem = exe[:-4] if exe.lower().endswith(".exe") else exe
    return _slug(stem).lower()


def _move_to_game(session_dir: Path, game: str) -> Path:
    """Move the (still empty) session folder into <data_root>/<game>/."""
    if not game:
        return session_dir
    target = session_dir.parent / game / session_dir.name
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        session_dir.rename(target)
    except OSError as exc:
        print(f"keeping {session_dir} outside the {game} folder: {exc}", flush=True)
        return session_dir
    return target


class _TeeLog:
    """Copies everything the recorder prints into <session>/recorder.log (live "[stats]" lines left out),
    so a failure can still be read after the window or terminal is gone."""

    def __init__(self, stream, path: Path):
        self.stream = stream
        self.file = path.open("a", encoding="utf-8", errors="replace")
        self._buf = ""

    def write(self, text):
        n = self.stream.write(text)
        if self.file is not None:
            self._buf += text
            *lines, self._buf = self._buf.split("\n")
            for line in lines:
                if not line.startswith("[stats] "):
                    self.file.write(f"{datetime.now().isoformat(timespec='milliseconds')}  {line}\n")
            self.file.flush()
        return n

    def flush(self):
        self.stream.flush()

    def close(self):
        if self.file is not None:
            if self._buf and not self._buf.startswith("[stats] "):
                self.file.write(self._buf + "\n")
            self.file.close()
            self.file = None

    def __getattr__(self, name):
        return getattr(self.stream, name)


_LOG: Optional[_TeeLog] = None
_ERR: Optional[_TeeLog] = None


def _start_log(session_dir: Path):
    """stdout and stderr (tracebacks, also from threads) both go to recorder.log."""
    global _LOG, _ERR
    try:
        _LOG = _TeeLog(sys.stdout, session_dir / "recorder.log")
        _ERR = _TeeLog(sys.stderr, session_dir / "recorder.log")
        sys.stdout, sys.stderr = _LOG, _ERR
    except OSError as exc:
        print(f"recorder.log disabled: {exc}", flush=True)


def _stop_log():
    global _LOG, _ERR
    for tee, name in ((_LOG, "stdout"), (_ERR, "stderr")):
        if tee is not None:
            setattr(sys, name, tee.stream)
            tee.close()
    _LOG = _ERR = None


def _is_calibration_window(hwnd) -> bool:
    try:
        import win32gui

        return "MilliCap Calibration" in win32gui.GetWindowText(int(hwnd))
    except Exception:
        return False


def run(params: dict, stop_file: Optional[str] = None) -> int:
    path_cfg = params.get("path", {})
    screen_cfg = params.get("screen", {})
    recording_cfg = params.get("recording", {})
    input_cfg = params.get("input", params.get("interceptor", {}))
    watchdog_cfg = params.get("watchdog", {})

    data_root = Path(path_cfg.get("data_root", path_cfg.get("shot_path", "./recordings/")))
    start_wall_dt = datetime.now()
    session_id = start_wall_dt.strftime("session_%Y%m%d_%H%M%S")
    session_dir = data_root / session_id
    segments_dir = session_dir / "segments"
    input_dir = session_dir / "input"
    status_dir = session_dir / "status"
    for p in (segments_dir, input_dir, status_dir):
        p.mkdir(parents=True, exist_ok=True)

    fps = float(screen_cfg.get("fps", 20))
    write_queue_size = int(screen_cfg.get("queue_size", screen_cfg.get("write_queue_size", 256)))
    screen_flush_timeout_s = float(screen_cfg.get("flush_timeout_s", 10))
    screen_stats_interval_s = float(screen_cfg.get("stats_interval_s", 5))

    segment_seconds = float(recording_cfg.get("segment_seconds", 300))
    container = recording_cfg.get("container", "mp4")
    codec = recording_cfg.get("codec", "mp4v")
    strict_mode = bool(recording_cfg.get("strict_mode", True))

    sim_input = bool(input_cfg.get("sim_input", True))
    log_enabled = bool(input_cfg.get("log", True))
    mouse_log_queue_size = int(input_cfg.get("mouse_queue_size", input_cfg.get("mouse_log_queue_size", 5000)))
    keyboard_log_queue_size = int(
        input_cfg.get("keyboard_queue_size", input_cfg.get("keyboard_log_queue_size", 5000))
    )
    log_flush_timeout_s = float(input_cfg.get("flush_timeout_s", 30))
    log_flush_interval_s = float(input_cfg.get("flush_interval_s", 0.5))
    mouse_log_name = input_cfg.get("mouse_log_name", "mouse_log.jsonl")
    keyboard_log_name = input_cfg.get("keyboard_log_name", "keyboard_log.jsonl")
    inactivity_timeout = float(input_cfg.get("inactivity_timeout", 0))
    separate_input = bool(input_cfg.get("separate_process", True))

    replay_source = input_cfg.get("replay_source", "json")
    replay_log_path = input_cfg.get("replay_log_path") or None

    stop_event = threading.Event()
    stop_controller = StopController(stop_event)
    # One clock for everything: QPC nanoseconds (perf_counter_ns). With a start key this is
    # replaced by the moment the key went down (stamped by the input loop, same clock).
    session_t0_ns = time.perf_counter_ns()
    session_t0_abs = session_t0_ns / 1e9
    clock_anchor = clock_pair()
    start_wall_time = start_wall_dt.isoformat(timespec="microseconds")

    screen = Screen(
        stop_event=stop_event,
        stop_controller=stop_controller,
        session_t0_abs=session_t0_abs,
        save=False,
        save_dir=str(segments_dir),
        fps=fps,
        write_queue_size=write_queue_size,
        flush_timeout_s=screen_flush_timeout_s,
        stats_interval_s=screen_stats_interval_s,
        segment_seconds=segment_seconds,
        container=container,
        codec=codec,
        strict_mode=strict_mode,
        recording_cfg=recording_cfg,
        window_title=screen_cfg.get("window_title") or None,
        capture_area=screen_cfg.get("capture_area", "client"),
        window_poll_s=float(screen_cfg.get("window_poll_s", 1.0)),
        stale_warn_s=float(screen_cfg.get("stale_warn_s", 2.0)),
        capture_backend=screen_cfg.get("backend", "wgc"),
        cursor_capture=bool(screen_cfg.get("cursor_capture", True)),
        wgc_min_interval_ms=int(screen_cfg.get("wgc_min_interval_ms", 1)),
        crop=screen_cfg.get("crop") or None,
        select_region=bool(screen_cfg.get("select_region", False)),
        write_duplicates=bool(screen_cfg.get("write_duplicates", True)),
    )
    if not screen.init_window(screen_cfg.get("window_hwnd") or None, monitor=screen_cfg.get("monitor") or None):
        shutil.rmtree(session_dir, ignore_errors=True)  # nothing was written yet
        snapshot = stop_controller.snapshot()
        stop_reason = snapshot["stop_reason"] or "screen_region_unset"
        return _reason_to_exit_code(stop_reason)
    # Nothing is written before this point, so the folder can still be moved.
    exe = process_name(screen.hwnd) if screen.hwnd else ""
    if screen.monitor:
        exe = "screen"  # whole-monitor recordings go to <data_root>/screen/
    game = game_folder(exe) if bool(path_cfg.get("group_by_game", True)) else ""
    if game and screen.hwnd and _is_calibration_window(screen.hwnd):
        game = "calibration"  # the calibration app runs in python(w).exe; keep its recordings apart
    session_dir = _move_to_game(session_dir, game)
    segments_dir, input_dir, status_dir = session_dir / "segments", session_dir / "input", session_dir / "status"
    screen.set_output_dir(segments_dir)
    print(f"Session: {session_dir}", flush=True)
    _start_log(session_dir)

    interceptor_kwargs = dict(
        session_t0_abs=session_t0_abs,
        session_t0_ns=session_t0_ns,
        replay_log_path=replay_log_path,
        session_start_wall=start_wall_dt,
        log=log_enabled,
        log_path=str(input_dir),
        inactivity_timeout=inactivity_timeout,
        sim_input=sim_input,
        replay_source=replay_source,
        mouse_log_queue_size=mouse_log_queue_size,
        keyboard_log_queue_size=keyboard_log_queue_size,
        flush_timeout_s=log_flush_timeout_s,
        flush_interval_s=log_flush_interval_s,
        mouse_log_name=mouse_log_name,
        keyboard_log_name=keyboard_log_name,
    )
    stop_key = key_name(input_cfg.get("stop_key"), "f4", "stop_key")
    start_key = key_name(input_cfg.get("start_key"), "f3", "start_key", allow_off=True)
    interceptor_kwargs["stop_key"] = stop_key
    interceptor_kwargs["start_key"] = start_key
    interceptor_kwargs["backend"] = normalize_backend(input_cfg.get("backend", "interception"))
    interceptor_kwargs["drop_key_repeat"] = bool(input_cfg.get("drop_key_repeat", False))
    interceptor_kwargs["native_loop"] = str(input_cfg.get("native_loop", "off"))
    print(f"Input backend: {interceptor_kwargs['backend']}", flush=True)
    print(f"Stop key: {stop_key.upper()}", flush=True)
    if start_key:
        print(f"Start key: {start_key.upper()}", flush=True)
    debug_hang_after_s = float(input_cfg.get("debug_hang_after_s", 0) or 0)

    # Dead-man switch: a separate process ends the input capture if its loop
    # stops beating, so a hang can never leave the machine without keyboard/mouse.
    heartbeat = Heartbeat.create() if bool(input_cfg.get("guard_enabled", True)) else None
    guard_proc = None

    record_started = threading.Event()
    record_start = {}

    def on_record_start(t_ns, wall_iso):
        record_start.update(t_ns=int(t_ns), wall=wall_iso)
        record_started.set()

    if separate_input:
        # Own process, own GIL: screen capture cannot delay input timestamps.
        interceptor = InputProcess(
            stop_controller,
            interceptor_kwargs,
            heartbeat=heartbeat,
            debug_hang_after_s=debug_hang_after_s,
            priority=str(input_cfg.get("process_priority", "high")),
            exit_timeout_s=log_flush_timeout_s + 10,
            on_record_start=on_record_start,
        )
        mouse_depth = interceptor.mouse_queue_depth
        keyboard_depth = interceptor.keyboard_queue_depth
    else:
        interceptor = make_interceptor(dict(interceptor_kwargs, stop_event=stop_event,
                                            stop_controller=stop_controller, agent_data=Queue()))
        interceptor.heartbeat = heartbeat
        interceptor.debug_hang_after_s = debug_hang_after_s
        interceptor.on_record_start = on_record_start
        mouse_depth = lambda: interceptor.mouse_queue.qsize() if interceptor.mouse_queue is not None else 0
        keyboard_depth = lambda: interceptor.keyboard_queue.qsize() if interceptor.keyboard_queue is not None else 0

    fps_samples = []  # (perf_counter, frames captured) over the last ~3 s

    def recent_fps(now, captured):
        fps_samples.append((now, captured))
        while len(fps_samples) > 2 and now - fps_samples[0][0] > 3.0:
            fps_samples.pop(0)
        t0, c0 = fps_samples[0]
        return (captured - c0) / (now - t0) if now - t0 > 0.2 else 0.0

    def heartbeat_stats():
        screen_stats = screen.stats()
        now = time.perf_counter()
        duration_s = max(0.001, now - session_t0_abs)
        return {
            "recent_fps": recent_fps(now, screen_stats.get("frame_captured", 0)),
            "screen_queue_depth": screen.write_queue.qsize(),
            "frames_captured": screen_stats.get("frame_captured", 0),
            "frames_written": screen_stats.get("frame_written", 0),
            "current_segment": screen_stats.get("current_segment_id"),
            "actual_fps": screen_stats.get("frame_captured", 0) / duration_s,
            "mouse_queue_depth": mouse_depth(),
            "keyboard_queue_depth": keyboard_depth(),
            "last_error": screen_stats.get("screen_last_error"),
        }

    watchdog = RecorderWatchdog(
        status_dir=str(status_dir),
        stop_controller=stop_controller,
        heartbeat_interval_s=float(watchdog_cfg.get("heartbeat_interval_s", 5)),
        min_free_disk_gb=float(watchdog_cfg.get("min_free_disk_gb", 50)),
        enabled=bool(watchdog_cfg.get("enabled", True)),
        stats_provider=heartbeat_stats,
        writer_alive_provider=lambda: (not screen._writer_started) or screen.writer_thread.is_alive(),
        disk_path=str(session_dir),
        clock_sync_path=str(session_dir / "clock_sync.jsonl"),
    )

    if stop_file:
        _watch_stop_file(Path(stop_file), stop_controller)
    interceptor.start()
    if heartbeat is not None:
        guard_proc = start_guard(heartbeat, float(input_cfg.get("guard_timeout_ms", 1500)),
                                 log_path=str(status_dir / "input_guard.log"),
                                 pid=interceptor.pid if separate_input else None)

    started = start_key is None
    if not started:
        # Armed: the window is chosen and input flows normally, but nothing is recorded
        # until the start key is pressed (the stop key or the GUI's stop cancels).
        print(f"Ready: press {start_key.upper()} to start recording, {stop_key.upper()} to cancel", flush=True)
        while not stop_event.is_set():
            if record_started.wait(0.05):
                started = True
                break
        if started:
            session_t0_ns = record_start["t_ns"]
            start_wall_dt = datetime.fromisoformat(record_start["wall"])
            session_t0_abs = session_t0_ns / 1e9
            clock_anchor = clock_pair()
            start_wall_time = start_wall_dt.isoformat(timespec="microseconds")
            screen.session_t0_abs = session_t0_abs
            screen.session_t0_ns = session_t0_ns

    focus_logger = None
    if started:
        window_rect = screen.window_rect
        session_meta = {
            "session_id": session_id,
            "start_wall_time": start_wall_time,
            "timebase": "qpc_ns",
            "session_t0_ns": session_t0_ns,
            "qpc_freq": qpc_freq(),
            "clock_anchor": clock_anchor,
            "capture_area": screen.capture_area,
            "capture_backend": screen.capture_backend,
            "crop": list(screen.crop) if screen.crop else None,
            "client_rect": list(screen.client_rect) if screen.client_rect else None,
            "display_refresh_hz": (monitor_refresh_hz(screen.monitor) if screen.monitor
                                   else window_refresh_hz(screen.hwnd)),
            "monitor": screen.monitor,
            "input_backend": normalize_backend(input_cfg.get("backend", "interception")),
            "start_key": start_key,
            "writer_backend": screen.video_writer.backend,
            "writer_encoder": screen.video_writer._encoder_info(),
            "replay_source": replay_source,
            "replay_log_path": replay_log_path,
            "input_capture": "process" if separate_input else "thread",
            "fps": fps,
            "write_duplicates": screen.write_duplicates,
            "segment_seconds": segment_seconds,
            "recording_mode": recording_cfg.get("mode", "video_segments"),
            "container": container,
            "codec": codec,
            "strict_mode": strict_mode,
            "window_title": screen.window_title,
            "process_name": exe or None,
            "game": game or None,
            "window_rect": list(window_rect) if window_rect else None,
            "screen_width": int(window_rect[2] - window_rect[0]) if window_rect else None,
            "screen_height": int(window_rect[3] - window_rect[1]) if window_rect else None,
        }
        _write_yaml(session_dir / "session_meta.yaml", session_meta)
        print("Recording started", flush=True)
        screen.start()
        watchdog.start()
        if focus_available() and bool(input_cfg.get("focus_log", True)) and screen.hwnd:
            try:
                focus_logger = FocusLogger(screen.hwnd, input_dir / "focus_log.jsonl")
                focus_logger.start()
            except Exception as exc:  # optional extra; never stop a recording for it
                print(f"focus log disabled: {exc}", flush=True)
                focus_logger = None

    try:
        interceptor.join()
    finally:
        stop_event.set()
        if focus_logger is not None:
            focus_logger.stop()
        if started:
            watchdog.stop()
        screen.join()
        interceptor.join()
        if started:
            watchdog.join()
        if guard_proc is not None:
            try:
                guard_proc.wait(timeout=2)
            except Exception:
                guard_proc.kill()
        if heartbeat is not None:
            heartbeat.close()

    stop_snapshot = stop_controller.snapshot()
    stop_reason = stop_snapshot["stop_reason"] or "normal_exit"
    if not started:
        if stop_reason == "user_stop":
            # Cancelled before the start key: nothing was recorded, leave no empty session behind.
            _stop_log()
            shutil.rmtree(session_dir, ignore_errors=True)
            print("Recording cancelled before start", flush=True)
            return 0
        print(f"Stopped before recording started: {stop_reason}", flush=True)
    stop_reasons = stop_snapshot["stop_reasons"]
    if not stop_reasons:
        stop_reasons = [stop_reason]

    screen_stats = screen.stats()
    interceptor_stats = interceptor.stats()
    end_wall_time = datetime.now().isoformat(timespec="microseconds")
    duration_s = max(0.0, time.perf_counter() - session_t0_abs)

    summary = {
        "stop_reason": stop_reason,
        "stop_reasons": stop_reasons,
        "session_id": session_id,
        "session_dir": str(session_dir),
        "capture_scheduler": screen_stats.get("capture_scheduler", "fixed_tick"),
        "watchdog_enabled": bool(watchdog_cfg.get("enabled", True)),
        "fps": screen_stats.get("fps"),
        "interval_ms": screen_stats.get("interval_ms"),
        "duration_s": duration_s,
        "start_wall_time": start_wall_time,
        "record_started": started,
        "end_wall_time": end_wall_time,
        "frames_captured": screen_stats.get("frame_captured", 0),
        "frames_written": screen_stats.get("frame_written", 0),
        "segments_written": screen_stats.get("segments_written", 0),
        "frames_new": screen_stats.get("frame_new", 0),
        "frames_duplicate": screen_stats.get("frame_duplicate", 0),
        "dup_ticks_skipped": screen_stats.get("dup_ticks_skipped", 0),
        "gap_ticks_total": screen_stats.get("gap_ticks_total", 0),
        "dropped_queue_full": screen_stats.get("dropped_queue_full", 0),
        "access_lost_count": screen_stats.get("access_lost_count", 0),
        "stale_max_ms": screen_stats.get("stale_max_ms", 0.0),
        "window_changes": screen_stats.get("window_changes", 0),
        "max_screen_queue_depth": screen_stats.get("max_screen_queue_depth", 0),
        "max_lateness_ms": screen_stats.get("max_lateness_ms"),
        "avg_screen_write_ms": screen_stats.get("avg_write_ms", 0.0),
        "max_screen_write_ms": screen_stats.get("max_write_ms", 0.0),
        "mouse_events": interceptor_stats.get("mouse_writer", {}).get("written", 0),
        "keyboard_events": interceptor_stats.get("keyboard_writer", {}).get("written", 0),
        "max_mouse_queue_depth": interceptor_stats.get("mouse_writer", {}).get("max_queue_depth", 0),
        "max_keyboard_queue_depth": interceptor_stats.get("keyboard_writer", {}).get("max_queue_depth", 0),
        "screen_last_error": screen_stats.get("screen_last_error"),
        "input_capture": "process" if separate_input else "thread",
        "input_process": interceptor_stats.get("input_process"),
        "input_loop": interceptor_stats.get("input_loop"),
        "input_thread_time_critical": interceptor_stats.get("input_thread_time_critical"),
        "native_input": interceptor_stats.get("native"),
        "actual_fps_avg": screen_stats.get("frame_captured", 0) / duration_s if duration_s > 0 else 0.0,
        "io_errors": {
            "screen": screen_stats.get("screen_io_error_count", 0),
            "screen_last_error": screen_stats.get("screen_last_error"),
            "mouse": interceptor_stats.get("mouse_writer", {}).get("io_error_count", 0),
            "keyboard": interceptor_stats.get("keyboard_writer", {}).get("io_error_count", 0),
        },
    }
    summary_path = session_dir / "session_summary.json"
    _write_session_summary(summary_path, summary)
    print(f"Summary written to: {summary_path}")

    return _reason_to_exit_code(stop_reason)


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Record a window with keyboard/mouse input.")
    ap.add_argument("--params", default="params.yaml", help="settings file (the GUI passes its own copy)")
    ap.add_argument("--stop-file", default=None, help="stop the recording when this file appears")
    args = ap.parse_args()
    params = read_params(args.params)
    input_cfg = params.get("input", params.get("interceptor", {})) or {}
    if not bool(input_cfg.get("separate_process", True)):
        # Input loop runs as a thread here: let it take the GIL back quickly.
        sys.setswitchinterval(0.0005)
    return run(params, stop_file=args.stop_file)


if __name__ == "__main__":
    try:
        code = main()
        raise SystemExit(code)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as e:
        import traceback

        print(f"Error during main: {e}")
        traceback.print_exc(file=sys.stdout)  # also lands in recorder.log
        sys.stdout.flush()
        raise SystemExit(1)
    finally:
        _stop_log()
