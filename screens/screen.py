import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import win32gui

from screens.region_select import crop_rect, select_region
from screens.screen_recorder import screenshot_ex
from screens.video_segment_writer import make_segment_writer
from screens.wgc_source import WgcSource, window_frame_bounds
from utils.qpc import qpc_ticks_to_ns


def _set_dpi_awareness():
    # Window rects must be in physical pixels to match what DXGI captures.
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def get_window_rect(hwnd, capture_area: str = "client") -> Tuple[int, int, int, int]:
    if capture_area == "window":
        return window_frame_bounds(hwnd)
    left, top, right, bottom = win32gui.GetClientRect(hwnd)
    x0, y0 = win32gui.ClientToScreen(hwnd, (left, top))
    x1, y1 = win32gui.ClientToScreen(hwnd, (right, bottom))
    return x0, y0, x1, y1


def enum_windows_callback(hwnd, windows):
    if win32gui.IsWindowVisible(hwnd):
        window_title = win32gui.GetWindowText(hwnd).strip()
        rect = win32gui.GetWindowRect(hwnd)
        if win32gui.IsIconic(hwnd):
            # A minimized window reports a ~160x28 rect; judge it by its restored size instead.
            rect = win32gui.GetWindowPlacement(hwnd)[4]
        width = rect[2] - rect[0]
        height = rect[3] - rect[1]
        if window_title and width > 50 and height > 50 and not any(
            keyword in window_title.lower() for keyword in ["nvidia geforce overlay"]
        ):
            windows.append((hwnd, window_title))


def get_window_by_user_choice(title_match: Optional[str] = None):
    windows = []
    win32gui.EnumWindows(enum_windows_callback, windows)
    if title_match:
        needle = title_match.lower()
        for hwnd, title in windows:
            if needle in title.lower():
                return hwnd, title
        print(f"No window title contains '{title_match}'.")
        return None
    print("Available Windows:")
    for idx, (_, window) in enumerate(windows):
        print(f"[{idx}] {window}")
    choice = int(input("Select a window by index: "))
    return windows[choice] if 0 <= choice < len(windows) else None


class Screen:
    def __init__(
        self,
        stop_event: threading.Event,
        stop_controller,
        session_t0_abs: float,
        save: bool = False,
        save_dir: str = "./recordings/session/segments/",
        fps: float = 5,
        img_type: str = "JPEG",
        img_quality: int = 100,
        write_queue_size: int = 64,
        flush_timeout_s: float = 10.0,
        stats_interval_s: float = 5.0,
        segment_seconds: float = 300.0,
        container: str = "mp4",
        codec: str = "mp4v",
        strict_mode: bool = True,
        recording_cfg: Optional[Dict] = None,
        window_title: Optional[str] = None,
        capture_area: str = "client",
        window_poll_s: float = 1.0,
        stale_warn_s: float = 2.0,
        capture_backend: str = "wgc",
        cursor_capture: bool = True,
        wgc_min_interval_ms: int = 1,
        crop=None,
        select_region: bool = False,
        write_duplicates: bool = True,
    ):
        _set_dpi_awareness()
        # "wgc" (default): Windows Graphics Capture on a native thread, keeps the
        # GIL free for the input loop. "d3dshot": legacy desktop duplication.
        self.capture_backend = "d3dshot" if str(capture_backend).lower() == "d3dshot" else "wgc"
        self.cursor_capture = bool(cursor_capture)
        self.wgc_min_interval_ms = int(wgc_min_interval_ms)
        self.d3d = None
        self.wgc: Optional[WgcSource] = None
        if self.capture_backend == "d3dshot":
            try:
                import d3dshot
            except ImportError as exc:
                raise RuntimeError("screen.backend: d3dshot needs the vendored package: pip install ./libs/D3DShot") from exc

            self.d3d = d3dshot.create(capture_output="pil")
        self.stop_event = stop_event
        self.stop_controller = stop_controller
        self.session_t0_abs = float(session_t0_abs)
        self.session_t0_ns = int(round(self.session_t0_abs * 1e9))
        self.save = save
        self.segments_dir = Path(save_dir)
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self.interval_s = 1.0 / max(0.1, float(fps))
        self.interval_ns = int(round(1e9 / max(0.1, float(fps))))
        self.fps = max(0.1, float(fps))
        self.img_type = img_type
        self.img_quality = int(img_quality)
        self.flush_timeout_s = max(0.1, float(flush_timeout_s))
        self.stats_interval_s = max(0.5, float(stats_interval_s))
        self.segment_seconds = max(1.0, float(segment_seconds))
        self.container = container
        self.codec = codec
        self.strict_mode = bool(strict_mode)
        self.window_title_match = window_title
        self.capture_area = capture_area if capture_area in ("client", "window") else "client"
        self.window_poll_ns = int(max(0.1, float(window_poll_s)) * 1e9)
        self.stale_warn_ns = int(max(0.1, float(stale_warn_s)) * 1e9)
        self.hwnd = None
        self.monitor = None  # index (from 1) when a whole monitor is recorded instead of a window
        self.region = None
        self.client_rect = None  # the whole captured area; region is `crop` inside it
        self.crop = tuple(int(v) for v in crop) if crop else None  # (x, y, w, h) relative to client_rect
        self.select_region = bool(select_region)
        # False: ticks without a new image are not encoded; the next written frame
        # carries how many there were (dup_ticks_before), so a still screen stays
        # distinguishable from missed ticks (gap_ticks_before).
        self.write_duplicates = bool(write_duplicates)
        self.window_title = None
        self.window_rect = None

        cfg = dict(recording_cfg or {})
        cfg.setdefault("segment_seconds", self.segment_seconds)
        cfg.setdefault("container", self.container)
        cfg.setdefault("codec", self.codec)
        cfg.setdefault("strict_mode", self.strict_mode)
        self.video_writer = make_segment_writer(str(self.segments_dir), self.fps, cfg)

        self.write_queue = queue.Queue(maxsize=max(1, int(write_queue_size)))
        self.capture_thread = threading.Thread(target=self._capture_loop, name="screen_capture")
        self.writer_thread = threading.Thread(target=self._writer_loop, name="screen_writer")
        self.thread = self.capture_thread
        self._capture_started = False
        self._writer_started = False

        self._stats = {
            "frame_captured": 0,
            "frame_written": 0,
            "frame_new": 0,
            "frame_duplicate": 0,
            "dup_ticks_skipped": 0,
            "gap_ticks_total": 0,
            "dropped_queue_full": 0,
            "access_lost_count": 0,
            "capture_error_count": 0,
            "stale_max_ms": 0.0,
            "window_changes": 0,
            "max_screen_queue_depth": 0,
            "max_lateness_ms": None,
            "avg_write_ms": 0.0,
            "max_write_ms": 0.0,
            "screen_io_error_count": 0,
            "screen_flush_timeout_count": 0,
            "screen_queue_full_count": 0,
            "timing_late_count": 0,
            "screen_capture_error_count": 0,
            "screen_last_error": None,
            "segments_written": 0,
            "current_segment_id": None,
        }

    def _update_queue_depth(self):
        try:
            qd = self.write_queue.qsize()
        except Exception:
            qd = 0
        if qd > self._stats["max_screen_queue_depth"]:
            self._stats["max_screen_queue_depth"] = qd
        return qd

    def set_output_dir(self, segments_dir) -> None:
        """Point the writer at a new folder (the session folder was renamed before recording)."""
        self.segments_dir = Path(segments_dir)
        self.video_writer.segments_dir = self.segments_dir

    def init_window(self, hwnd=None, monitor=None) -> bool:
        if monitor:
            return self._init_monitor(int(monitor))
        if hwnd:  # chosen in the GUI
            hwnd = int(hwnd)
            selected_window = (hwnd, win32gui.GetWindowText(hwnd)) if win32gui.IsWindow(hwnd) else None
        else:
            selected_window = get_window_by_user_choice(self.window_title_match)
        if not selected_window:
            self.stop_controller.request_stop("screen_region_unset")
            return False
        hwnd, window_title = selected_window
        print(f"Selected window: {window_title}\n")
        self.hwnd = hwnd
        self.client_rect = get_window_rect(hwnd, self.capture_area)
        self.region = crop_rect(self.client_rect, self.crop)
        self.window_title = window_title
        self.window_rect = self.region
        if self.capture_backend == "wgc":
            self.wgc = WgcSource(hwnd, cursor_capture=self.cursor_capture,
                                 min_update_interval_ms=self.wgc_min_interval_ms,
                                 on_closed=lambda: self.stop_controller.request_stop("window_closed"))
            self.wgc.set_region(self.region)
        if self.select_region:
            self._choose_crop()
        return True

    def _init_monitor(self, index) -> bool:
        from utils.display_info import monitor_rect

        rect = monitor_rect(index)
        if rect is None:
            print(f"[screen] monitor {index} not found")
            self.stop_controller.request_stop("screen_region_unset")
            return False
        print(f"Selected screen: monitor {index} {rect}\n")
        self.monitor = index
        self.client_rect = rect
        self.region = crop_rect(rect, self.crop)
        self.window_title = f"Screen {index}"
        self.window_rect = self.region
        if self.capture_backend == "wgc":
            self.wgc = WgcSource(None, cursor_capture=self.cursor_capture, monitor_index=index,
                                 min_update_interval_ms=self.wgc_min_interval_ms,
                                 on_closed=lambda: self.stop_controller.request_stop("window_closed"))
            self.wgc.set_region(self.region)
        if self.select_region:
            self._choose_crop()
        return True

    def _choose_crop(self):
        """Show one frame of the whole captured area and let the user drag a box."""
        full = self.client_rect
        self.region = full
        if self.wgc is not None:
            self.wgc.set_region(full)
            self.wgc.start()
        img = None
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline and img is None:
            frame, _ = self._grab()
            if frame is not None:
                img = frame if hasattr(frame, "shape") else np.asarray(frame)[:, :, ::-1]  # PIL RGB -> BGR
            else:
                time.sleep(0.05)
        if img is None:
            print("[screen] could not grab a preview frame; recording the whole window")
            self.crop = None
        else:
            try:
                self.crop = select_region(img, self.crop)
            except Exception as e:
                print(f"[screen] region selection failed ({e}); recording the whole window")
                self.crop = None
        self.region = crop_rect(full, self.crop)
        self.window_rect = self.region
        if self.wgc is not None:
            self.wgc.set_region(self.region)
        if self.crop:
            print(f"[screen] recording area x={self.crop[0]} y={self.crop[1]} w={self.crop[2]} h={self.crop[3]}")
            print(f"[screen] to reuse it, set in params.yaml:  screen.crop: {list(self.crop)}")
        else:
            print("[screen] recording the whole window")

    def _grab(self):
        if self.wgc is not None:
            return self.wgc.screenshot_ex(self.region)
        return screenshot_ex(d3d=self.d3d, region=self.region)

    def start(self):
        if self.wgc is not None and self.wgc._control is None:
            self.wgc.start()
        if not self._writer_started:
            self.writer_thread.start()
            self._writer_started = True
        if not self._capture_started:
            self.capture_thread.start()
            self._capture_started = True

    def join(self):
        if self._capture_started and self.capture_thread.is_alive():
            self.capture_thread.join()
        if self._writer_started and self.writer_thread.is_alive():
            self.writer_thread.join()

    def _rel(self, t_ns: int) -> float:
        return (t_ns - self.session_t0_ns) / 1e9

    def _poll_window(self):
        if self.hwnd is None:
            return
        try:
            if win32gui.IsIconic(self.hwnd):
                return
            full = get_window_rect(self.hwnd, self.capture_area)
        except Exception:
            return
        base = self.client_rect or self.region
        if full != base and full[2] > full[0] and full[3] > full[1]:
            rect = crop_rect(full, self.crop)
            print(f"[screen] window rect changed {base} -> {full}")
            self.client_rect = full
            self.region = rect
            self.window_rect = rect
            self._stats["window_changes"] += 1
            if self.wgc is not None:
                try:
                    self.wgc.set_region(rect)
                except Exception:
                    pass

    def _expected_size(self):
        return (int(self.region[2] - self.region[0]), int(self.region[3] - self.region[1]))

    @staticmethod
    def _image_size(img):
        if hasattr(img, "shape"):
            return (int(img.shape[1]), int(img.shape[0]))
        return tuple(img.size)

    def _capture_loop(self):
        try:
            self._capture_loop_inner()
        finally:
            if self.wgc is not None:
                self.wgc.stop()

    def _capture_loop_inner(self):
        if self.region is None:
            self.stop_controller.request_stop("screen_region_unset")
            return

        print(f"Starting ScreenShot ({self.capture_backend})...")
        perf_ns = time.perf_counter_ns
        sleep_s = time.sleep

        # Warm up until DXGI hands out a first image, then start the tick grid.
        # The grid starts here (not at session t0, which is taken before the
        # window is chosen), so there is no catch-up burst at start.
        warm_deadline = perf_ns() + 5_000_000_000
        while not self.stop_event.is_set():
            img, info = self._grab()
            if img is not None:
                break
            if perf_ns() > warm_deadline:
                self._stats["screen_capture_error_count"] += 1
                self._stats["screen_last_error"] = f"no first frame: {info.get('status')} {info.get('error')}"
                self.stop_controller.request_stop("screen_capture_error")
                return
            sleep_s(0.005)

        offset = self.wgc.clock_offset_ns if self.wgc is not None else None
        if offset is not None:
            self._stats["wgc_clock_offset_ms"] = offset / 1e6
            if abs(offset) > 1_000_000_000:
                # Frame times would not be on the perf_counter_ns() timeline.
                self._stats["screen_last_error"] = f"WGC frame time is {offset / 1e6:.1f} ms off QPC"
                self.stop_controller.request_stop("clock_domain_mismatch")
                return

        frame_id = 0
        tick = 0
        pending_gap = 0
        pending_dropped = 0
        pending_dup = 0
        grid_t0_ns = perf_ns()
        last_new_ns = grid_t0_ns
        stale_warned = False
        # The warm-up grab above already took the first image, so the source reports it as "not new"
        # from now on. Store it anyway: otherwise a window that never changes (an idle app, a paused
        # game) records no frame at all.
        force_first = True
        last_window_poll = grid_t0_ns
        last_stats_log = time.perf_counter()

        while not self.stop_event.is_set():
            target_ns = grid_t0_ns + tick * self.interval_ns
            now_ns = perf_ns()
            if now_ns < target_ns:
                sleep_s((target_ns - now_ns) / 1e9)
            elif now_ns - target_ns >= self.interval_ns:
                # Missed whole ticks: skip them and record the gap instead of
                # bursting duplicate frames to catch up.
                missed = (now_ns - target_ns) // self.interval_ns
                tick += int(missed)
                pending_gap += int(missed)
                self._stats["gap_ticks_total"] += int(missed)
                target_ns = grid_t0_ns + tick * self.interval_ns

            if perf_ns() - last_window_poll >= self.window_poll_ns:
                self._poll_window()
                last_window_poll = perf_ns()

            t_start_ns = perf_ns()
            img, info = self._grab()
            t_end_ns = perf_ns()
            capture_wall_time = datetime.now().isoformat(timespec="microseconds")

            status = info.get("status")
            if status == "access_lost":
                self._stats["access_lost_count"] += 1
            elif status == "error":
                self._stats["capture_error_count"] += 1
                self._stats["screen_last_error"] = info.get("error")

            size_ok = img is not None and self._image_size(img) == self._expected_size()
            if not size_ok:
                # No usable image for this tick (no frame yet, or the previous
                # image has the old size after a resize). Count it as a gap.
                tick += 1
                pending_gap += 1
                self._stats["gap_ticks_total"] += 1
                continue

            is_new = bool(info.get("is_new_frame"))
            if force_first:
                is_new, force_first = True, False
            if is_new:
                last_new_ns = t_end_ns
                stale_warned = False
                self._stats["frame_new"] += 1
            else:
                self._stats["frame_duplicate"] += 1
                stale_ns = t_end_ns - last_new_ns
                self._stats["stale_max_ms"] = max(self._stats["stale_max_ms"], stale_ns / 1e6)
                if stale_ns > self.stale_warn_ns and not stale_warned:
                    print(f"[screen] WARNING: no new frame for {stale_ns / 1e9:.1f}s (status={status})")
                    stale_warned = True
                if not self.write_duplicates:
                    tick += 1
                    pending_dup += 1
                    self._stats["dup_ticks_skipped"] += 1
                    continue

            if "present_ns" in info:
                present_ns = int(info.get("present_ns") or 0) or None
            else:
                present_qpc = int(info.get("last_present_qpc") or 0)
                present_ns = qpc_ticks_to_ns(present_qpc) if present_qpc > 0 else None
            lateness_ms = max(0.0, (t_start_ns - target_ns) / 1e6)
            max_late = self._stats["max_lateness_ms"]
            if max_late is None or lateness_ms > max_late:
                self._stats["max_lateness_ms"] = lateness_ms

            item = {
                "global_frame_id": frame_id,
                "tick_index": tick,
                "t_scheduled_ns": target_ns,
                "t_capture_start_ns": t_start_ns,
                "t_capture_end_ns": t_end_ns,
                "present_qpc_ns": present_ns if is_new else None,
                "is_new_frame": is_new,
                "capture_status": status,
                "accumulated_frames": int(info.get("accumulated_frames") or 0),
                "gap_ticks_before": pending_gap,
                "dup_ticks_before": pending_dup,
                "dropped_before": pending_dropped,
                "lateness_ms": lateness_ms,
                "code_time_ms": (t_end_ns - t_start_ns) / 1e6,
                "region": list(self.region),
                # Legacy float fields (seconds since session t0), kept for old tools.
                "scheduled_ts_rel": self._rel(target_ns),
                "capture_start_ts_rel": self._rel(t_start_ns),
                "capture_end_ts_rel": self._rel(t_end_ns),
                "capture_wall_time": capture_wall_time,
                "screen_queue_depth": self._update_queue_depth() + 1,
                "image": img,
            }

            try:
                self.write_queue.put_nowait(item)
                pending_gap = 0
                pending_dropped = 0
                pending_dup = 0
            except queue.Full:
                self._stats["screen_queue_full_count"] += 1
                if self.strict_mode:
                    self.stop_controller.request_stop("screen_queue_full")
                    break
                self._stats["dropped_queue_full"] += 1
                pending_dropped += 1
                tick += 1
                continue

            self._stats["frame_captured"] += 1
            frame_id += 1
            tick += 1

            now = time.perf_counter()
            if (now - last_stats_log) >= self.stats_interval_s:
                print(
                    "[screen] captured=%d written=%d dup=%d gaps=%d max_q=%d"
                    % (
                        self._stats["frame_captured"],
                        self._stats["frame_written"],
                        self._stats["frame_duplicate"],
                        self._stats["gap_ticks_total"],
                        self._stats["max_screen_queue_depth"],
                    )
                )
                last_stats_log = now

    def _writer_loop(self):
        stop_seen_at: Optional[float] = None
        try:
            while True:
                self._update_queue_depth()
                if self.stop_event.is_set():
                    if stop_seen_at is None:
                        stop_seen_at = time.perf_counter()
                    if self.write_queue.empty():
                        break
                    if (time.perf_counter() - stop_seen_at) > self.flush_timeout_s:
                        self._stats["screen_flush_timeout_count"] += 1
                        self.stop_controller.append_reason("screen_flush_timeout")
                        break

                try:
                    item = self.write_queue.get(timeout=0.05)
                except queue.Empty:
                    item = None
                if item is None:
                    continue

                try:
                    self.video_writer.write(item)
                    writer_stats = self.video_writer.stats()
                    self._stats["frame_written"] = writer_stats["frames_written"]
                    self._stats["avg_write_ms"] = writer_stats["avg_write_ms"]
                    self._stats["max_write_ms"] = writer_stats["max_write_ms"]
                    self._stats["segments_written"] = writer_stats["segments_written"]
                    self._stats["current_segment_id"] = writer_stats["current_segment_id"]
                except Exception as e:
                    self._stats["screen_io_error_count"] += 1
                    self._stats["screen_last_error"] = str(e)
                    self.stop_controller.request_stop("screen_io_error")
                    print(f"[screen] writer exception: {e}")
                    break
        except Exception as e:
            self._stats["screen_io_error_count"] += 1
            self._stats["screen_last_error"] = str(e)
            self.stop_controller.request_stop("screen_io_error")
            print(f"[screen] writer outer exception: {e}")
        finally:
            try:
                self.video_writer.close()
                writer_stats = self.video_writer.stats()
                self._stats["segments_written"] = writer_stats["segments_written"]
                self._stats["current_segment_id"] = writer_stats["current_segment_id"]
            except Exception as e:
                self._stats["screen_io_error_count"] += 1
                self._stats["screen_last_error"] = str(e)
                self.stop_controller.request_stop("screen_io_error")

    def stats(self) -> Dict[str, object]:
        out = dict(self._stats)
        out["hard_late_ms"] = None
        out["interval_ms"] = self.interval_s * 1000.0
        out["fps"] = self.fps
        out["capture_scheduler"] = "fixed_tick_skip"
        out["capture_backend"] = self.capture_backend
        out["write_duplicates"] = self.write_duplicates
        out["capture_area"] = self.capture_area
        out["timing_watchdog_enabled"] = False
        out.update(self.video_writer.stats())
        return out
