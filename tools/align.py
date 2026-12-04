"""Frame/input alignment: the part of dataset building that does not depend on how you encode actions.

A recording is a list of frames and a list of raw input events on one clock (QPC ns). Training data
needs, for every frame, the time window whose input belongs to it. That pairing is easy to get
subtly wrong, so it lives here:

  window "next"   frame i gets the input in [T_i, T_{i+1})   "what was done after seeing frame i"
                  (behaviour cloning x_i -> a_i, world models (x_i, a_i) -> x_{i+1})
  window "prev"   frame i gets the input in [T_{i-1}, T_i)
  offset          T_i is shifted by a fixed latency offset: measured by tools.calibration, or
                  estimated from the display refresh rate stored in session_meta
  grid_fps        optional fixed time grid (repeats the newest frame while no new one arrived)
  skip_unfocused  leaves out frames while the recorded window was not in front

How the raw events of a window become an action (key states, mouse bins, timestamps, ...) is up
to you. tools/export.py writes these steps to steps.jsonl.

    from tools.align import iter_steps
    for step in iter_steps("recordings/cs2/session_X"):
        step["frame"]          # frame record (segment, segment_frame_id, global_frame_id, ...)
        step["t_frame_ns"]     # frame time
        step["win_start_ns"], step["win_end_ns"]
        step["events"]         # raw mouse/keyboard events in [win_start, win_end), sorted, each with "_t" (ns)
"""
import bisect
import json
import sys
from pathlib import Path
from typing import Dict, Iterator, List, Optional

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.session_io import UnfocusedMask, frame_time_ns, load_session  # noqa: E402
from utils.display_info import auto_offset_ms  # noqa: E402


def resolve_offset_ms(session: Dict, offset_ms="auto", calibration: Optional[str] = None) -> tuple:
    """(offset_ms, source). A calibration report wins over the refresh-rate estimate;
    an explicit number wins over both."""
    if str(offset_ms) != "auto":
        return float(offset_ms), "manual"
    if calibration == "auto":
        calibration = find_calibration(session)[0]
    if calibration:
        rec = json.loads(Path(calibration).read_text(encoding="utf-8")).get("recommended_offset_ms")
        if rec is None:
            raise SystemExit(f"{calibration} has no recommended_offset_ms (not an analyze_calibration report?)")
        return float(rec), "calibration"
    est = auto_offset_ms(session["meta"])
    if est is None:
        return 0.0, "none (no display_refresh_hz in session_meta)"
    return est, "refresh_rate"


def content_fps(session: Dict, idle_gap_s: float = 0.1) -> Optional[float]:
    """Rate of new pictures while the picture was changing, or None.

    A game presents at a steady rate, so new frames come back to back; a menu or a desktop app only
    redraws on change, so it alternates bursts with long pauses. Pauses longer than idle_gap_s are left
    out, so an app that is mostly idle but redraws at full rate in bursts is not taken for a slow game."""
    t0 = session["t0"]
    times = sorted(frame_time_ns(f, t0, "capture") for f in session["frames"] if f.get("is_new_frame") is not False)
    gaps = [(b - a) / 1e9 for a, b in zip(times, times[1:]) if b > a]
    active = [g for g in gaps if g < idle_gap_s]
    if len(active) < 20 or sum(active) < 1.0:
        return None
    return len(active) / sum(active)


def session_setup(session: Dict) -> Dict:
    """The display/capture conditions a recording was made under (what a calibration depends on)."""
    m = session["meta"]
    fps = content_fps(session)
    return {"display_refresh_hz": m.get("display_refresh_hz"), "capture_backend": m.get("capture_backend"),
            "capture_fps": m.get("fps"), "content_fps": round(fps, 1) if fps else None,
            "session_id": m.get("session_id"), "start_wall_time": m.get("start_wall_time")}


CALIBRATION_DIR = Path(__file__).resolve().parents[1] / "calibration"


def setup_mismatch(cal: Dict, cur: Dict) -> List[str]:
    """Differences that make a calibration invalid for a recording (refresh rate, capture backend)."""
    out = []
    a, b = cal.get("display_refresh_hz"), cur.get("display_refresh_hz")
    if a and b and abs(float(a) - float(b)) > 1.0:
        out.append(f"refresh rate differs: calibration {float(a):g} Hz, this recording {float(b):g} Hz; recalibrate")
    a, b = cal.get("capture_backend"), cur.get("capture_backend")
    if a and b and a != b:
        out.append(f"capture backend differs: calibration {a}, this recording {b}; recalibrate")
    return out


def find_calibration(session: Dict, cal_dir=None):
    """(report path or None, warnings): the newest report in calibration/ measured under the same
    refresh rate and capture backend as this recording. None falls back to the refresh-rate estimate."""
    cal_dir = Path(cal_dir) if cal_dir else CALIBRATION_DIR
    reports = sorted(cal_dir.glob("calibration_report*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not reports:
        return None, [f"no calibration report in {cal_dir}; offset estimated from the refresh rate. "
                      "Calibrate once (desktop app: Sessions > Calibrate)"]
    cur = session_setup(session)
    for p in reports:
        try:
            rep = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if rep.get("recommended_offset_ms") is None or not rep.get("setup"):
            continue
        if not setup_mismatch(rep["setup"], cur):
            return p, check_calibration(rep, session)
    return None, [f"no calibration report in {cal_dir} matches this recording "
                  f"({cur.get('display_refresh_hz')} Hz, {cur.get('capture_backend')}); offset estimated from the "
                  "refresh rate. Recalibrate under this setup"]


def check_calibration(report: Dict, session: Dict) -> List[str]:
    """Warnings when a calibration report was measured under other conditions than this recording.
    Only a reminder: the export still uses the report."""
    cal = report.get("setup") or {}
    if not cal:
        return ["calibration report has no 'setup' (made before setup recording); cannot check that it matches"]
    return setup_mismatch(cal, session_setup(session))


def calibration_notes(report: Dict, session: Dict) -> List[str]:
    """Informational only (kept in export_meta.json, not printed). A source that presents below the
    refresh rate without vsync waits 0..1 refresh period for composition, an uncapped calibration window
    does not; with vsync the wait differs again, so this is a possible bias of up to half a period, not a
    measured one. Only detectable when the recording is faster than the game."""
    cal = report.get("setup") or {}
    cur = session_setup(session)
    hz, game, cap, app = cur.get("display_refresh_hz"), cur.get("content_fps"), cur.get("capture_fps"), cal.get("calib_app_fps")
    if hz and game and cap and game < 0.9 * float(cap) and game < 0.9 * float(hz) and (app is None or app >= 0.9 * float(hz)):
        return [f"new frames came at ~{game:.0f} fps while the picture changed (refresh {float(hz):g} Hz); the calibration "
                f"window was uncapped, so the offset may be off by up to ~{500 / float(hz):.1f} ms. "
                f"calib_app --max-fps {game:.0f} measures this case directly"]
    return []


def select_frames(frames: List[Dict], drop_duplicates: bool, stride: int) -> List[Dict]:
    sel = [f for f in frames if not (drop_duplicates and f.get("is_new_frame") is False)]
    return sel[:: max(1, stride)]


def frame_times(frames: List[Dict], t0: int, time_source: str) -> List[int]:
    """Strictly increasing time of each frame (see build_pairs)."""
    # A frame uses its present time only if that time moved forward. A duplicate has none, and
    # WGC sometimes hands the same composition over twice (same present time, both marked new):
    # such frames show content that was already there, so they fall back to their capture time.
    times, fallback, last_present = [], [], None
    for f in frames:
        p = int(f.get("present_qpc_ns") or 0) if time_source == "present" else 0
        if p and (last_present is None or p > last_present):
            times.append(p)
            fallback.append(False)
            last_present = p
        else:
            times.append(frame_time_ns(f, t0, "capture"))
            fallback.append(True)
    # A fallback capture time can be later than the next frame's present time: WGC hands a frame
    # over a little after it was composed, so the duplicate was grabbed before the new content
    # arrived. Pull such times back to just before the next frame; real present times are never
    # moved, and any other disorder still fails below.
    for i in range(len(times) - 2, -1, -1):
        if times[i] >= times[i + 1] and time_source == "present" and fallback[i]:
            times[i] = times[i + 1] - 1
    for a, b in zip(times, times[1:]):
        if b <= a:
            raise ValueError(f"frame times not increasing ({a} -> {b}); check the session with validate_session")
    return times


def build_pairs(frames: List[Dict], t0: int, window: str, offset_ns: int, time_source: str,
                grid_fps: float = 0.0):
    """Returns list of (frame, t_frame, win_start, win_end). grid_fps > 0: one pair per grid step."""
    times = frame_times(frames, t0, time_source)
    if grid_fps and grid_fps > 0:
        return _grid_pairs(frames, times, window, offset_ns, int(round(1e9 / grid_fps)))
    pairs = []
    if window == "next":
        for i in range(len(frames) - 1):
            pairs.append((frames[i], times[i], times[i] + offset_ns, times[i + 1] + offset_ns))
    elif window == "prev":
        for i in range(1, len(frames)):
            pairs.append((frames[i], times[i], times[i - 1] + offset_ns, times[i] + offset_ns))
    else:
        raise ValueError(window)
    return pairs


def _grid_pairs(frames: List[Dict], times: List[int], window: str, offset_ns: int, period_ns: int):
    """Fixed-rate pairs. The frame of step k is the newest one at or before the step start, so it
    never shows the result of the step's actions; while no new frame arrived it is repeated."""
    import bisect

    if window not in ("next", "prev"):
        raise ValueError(window)
    pairs, g0, k = [], times[0], 0
    while True:
        g = g0 + k * period_ns
        if window == "next":
            if g + period_ns > times[-1]:
                break
            ws, we = g, g + period_ns
        else:
            if g > times[-1]:
                break
            if k == 0:
                k += 1
                continue
            ws, we = g - period_ns, g
        j = bisect.bisect_right(times, g) - 1
        pairs.append((frames[j], times[j], ws + offset_ns, we + offset_ns))
        k += 1
    return pairs


def resolve_grid_fps(value, session: Dict) -> float:
    if str(value) != "auto":
        return float(value)
    meta = session["meta"]
    if meta.get("write_duplicates") is False:
        return float(meta.get("fps") or 20.0)
    return 0.0


def drop_unfocused(pairs, session: Dict, margin_ms: float):
    """Removes the pairs whose frame or action window touches time when the recorded window was not in
    front (the keyboard and mouse were then talking to another window).
    Returns (pairs, n_dropped, runs): runs[i] changes wherever frames were removed in between, so
    consumers that need consecutive frames (clips) can avoid spanning the gap."""
    mask = UnfocusedMask(session.get("unfocused") or [], int(round(margin_ms * 1e6)))
    if not mask:
        return pairs, 0, [0] * len(pairs)
    kept, runs, run, last = [], [], 0, -1
    for i, p in enumerate(pairs):
        if mask.hits(min(p[1], p[2]), max(p[1], p[3])):
            continue
        if last >= 0 and i != last + 1:
            run += 1
        kept.append(p)
        runs.append(run)
        last = i
    return kept, len(pairs) - len(kept), runs


def iter_images(session: Dict, wanted_ids: set):
    """Yield (global_frame_id, BGR image) for wanted frames, decoding segments in order."""
    import cv2

    for seg in session["segments"]:
        frames = seg["frames"]
        if not frames or seg["video_path"] is None:
            continue
        if not any(f.get("global_frame_id") in wanted_ids for f in frames):
            continue
        cap = cv2.VideoCapture(str(seg["video_path"]))
        try:
            for idx, fr in enumerate(frames):
                gid = fr.get("global_frame_id")
                if gid in wanted_ids:
                    ok, img = cap.read()
                    if not ok:
                        raise RuntimeError(f"{seg['video_path']}: video ends at frame {idx}, jsonl has {len(frames)}")
                    yield gid, img[: int(fr["height"]), : int(fr["width"])]
                else:
                    if not cap.grab():
                        raise RuntimeError(f"{seg['video_path']}: video ends at frame {idx}, jsonl has {len(frames)}")
        finally:
            cap.release()


def process_image(img, crop, size):
    import cv2

    if crop:
        x, y, w, h = crop
        img = img[y : y + h, x : x + w]
    if size:
        img = cv2.resize(img, size, interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(img, dtype=np.uint8)


def iter_steps(session, window: str = "next", offset_ms="auto", calibration: Optional[str] = None,
               grid_fps="auto", time_source: str = "present", skip_unfocused: bool = True,
               focus_margin_ms: float = 100.0, drop_duplicates: bool = False, stride: int = 1) -> Iterator[Dict]:
    """Yields one dict per training step: the frame, its time, its input window and the raw events in it.
    `session` is a session folder (recorded or packed) or a dict from tools.session_io.load_session."""
    if not isinstance(session, dict):
        session = load_session(session)
    frames = select_frames(session["frames"], drop_duplicates, stride)
    if len(frames) < 2:
        raise ValueError(f"session has {len(frames)} usable frame(s), need at least 2 "
                         "(no video recorded? check session_summary.json frames_written)")
    off_ms, off_src = resolve_offset_ms(session, offset_ms, calibration)
    fps = resolve_grid_fps(grid_fps, session)
    pairs = build_pairs(frames, session["t0"], window, int(round(off_ms * 1e6)), time_source, fps)
    runs = [0] * len(pairs)
    if skip_unfocused:
        pairs, _n, runs = drop_unfocused(pairs, session, focus_margin_ms)
    events = session["events"]
    times = [e["_t"] for e in events]
    for (fr, t_frame, ws, we), run in zip(pairs, runs):
        lo, hi = bisect.bisect_left(times, ws), bisect.bisect_left(times, we)
        yield {"frame": fr, "t_frame_ns": t_frame, "win_start_ns": ws, "win_end_ns": we,
               "events": events[lo:hi], "run": run, "offset_ms": off_ms, "offset_source": off_src}
