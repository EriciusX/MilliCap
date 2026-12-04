"""Automatic checks for a recorded session (L0) and its export (L1).

L0 (raw layer):  timestamps monotonic, frame interval distribution, duplicate /
                 gap / drop ratios, video frame count == jsonl lines == manifest,
                 key down/up pairing, mouse event spacing (detects GIL batching),
                 input/frame coverage, QPC vs UTC drift.
L1 (export):     checks a tools.export output against the raw events with independent
                 code: windows are contiguous, every exported event lies in its window,
                 and no event inside the exported windows is lost or duplicated.

Usage:
  python -m tools.validate_session --session recordings/session_X
  python -m tools.validate_session --session recordings/session_X --export exports/session_X
Writes <session>/validation_report.json; exit code 1 if any check fails.
"""
import argparse
import bisect
import json
import sys
from pathlib import Path
from typing import Dict, List

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.session_io import KEY_UP_FLAG, load_session  # noqa: E402


class Report:
    def __init__(self):
        self.checks: List[Dict] = []
        self.info: Dict = {}

    def add(self, name, ok, value=None, threshold=None, level="fail", note=None):
        status = "pass" if ok else level
        self.checks.append({"name": name, "status": status, "value": value, "threshold": threshold, "note": note})

    @property
    def failed(self):
        return any(c["status"] == "fail" for c in self.checks)


def _pct(a, q):
    return float(np.percentile(a, q)) if len(a) else None


# --------------------------------------------------------------------- L0
def check_frames(session, rep: Report, args):
    frames = session["frames"]
    rep.info["frames"] = len(frames)
    if not frames:
        rep.add("frames_present", False, 0)
        return
    t = np.array([f["_t_capture"] for f in frames], dtype=np.int64)
    d = np.diff(t) / 1e6
    rep.add("frame_time_monotonic", bool(np.all(d > 0)), int(np.sum(d <= 0)), 0)

    gids = [f.get("global_frame_id") for f in frames]
    contiguous = all(b == a + 1 for a, b in zip(gids, gids[1:]))
    rep.add("global_frame_id_contiguous", contiguous)

    fps = float(session["meta"].get("fps") or args.fps)
    period_ms = 1000.0 / fps
    # With screen.write_duplicates: false, ticks without a new image are not stored; the next
    # frame says how many (dup_ticks_before). Those ticks are expected, not late frames.
    dup_ticks = np.array([int(f.get("dup_ticks_before") or 0) for f in frames[1:]], dtype=np.float64)
    d = d - dup_ticks * period_ms
    if len(d):
        rep.info["frame_interval_ms"] = {"p50": _pct(d, 50), "p95": _pct(d, 95), "p99": _pct(d, 99),
                                         "max": float(d.max()), "nominal": period_ms}
        p99 = _pct(d, 99)
        rep.add("frame_interval_p99", p99 < args.max_interval_factor * period_ms, round(p99, 3),
                f"< {args.max_interval_factor} x {period_ms:.1f} ms", level="warn")

    dup_stored = sum(1 for f in frames if f.get("is_new_frame") is False)
    dup_skipped = sum(int(f.get("dup_ticks_before") or 0) for f in frames)
    dup = dup_stored + dup_skipped
    dup_ratio = dup / (len(frames) + dup_skipped)
    rep.info["duplicate_frames"] = dup_stored
    rep.info["duplicate_ticks_skipped"] = dup_skipped
    rep.add("duplicate_ratio", dup_ratio <= args.max_dup_ratio, round(dup_ratio, 5), args.max_dup_ratio, level="warn")

    gaps = sum(int(f.get("gap_ticks_before") or 0) for f in frames)
    dropped = sum(int(f.get("dropped_before") or 0) for f in frames)
    rep.info["gap_ticks"] = gaps
    rep.info["dropped_frames"] = dropped
    rep.add("gap_ratio", gaps / (len(frames) + gaps) <= args.max_gap_ratio,
            round(gaps / (len(frames) + gaps), 5), args.max_gap_ratio, level="warn")
    rep.add("no_dropped_frames", dropped == 0, dropped, 0, level="warn")

    has_present = sum(1 for f in frames if f.get("present_qpc_ns"))
    rep.info["frames_with_present_time"] = has_present
    if has_present:
        lag = np.array([(f["_t_capture"] - f["present_qpc_ns"]) / 1e6 for f in frames if f.get("present_qpc_ns")])
        rep.info["capture_minus_present_ms"] = {"p50": _pct(lag, 50), "p99": _pct(lag, 99),
                                                "min": float(lag.min()), "max": float(lag.max())}
        # A WGC frame time is the composition time, which can lead the frame's
        # arrival by up to one refresh; DXGI present times never lead capture.
        min_lag = -20.0 if session["meta"].get("capture_backend") == "wgc" else -0.5
        rep.add("present_before_capture", bool(np.all(lag >= min_lag)), float(lag.min()), f">= {min_lag} ms")


def check_segments(session, rep: Report, args):
    from tools.session_io import iter_video_frames

    unfinished = [s["stem"] for s in session["segments"] if s.get("unfinished")]
    rep.add("no_unfinished_segments", not unfinished, unfinished, level="warn",
            note="an unfinished segment means the recorder did not exit cleanly")
    for seg in session["segments"]:
        n_lines = len(seg["frames"])
        man = seg.get("manifest")
        if man is not None:
            rep.add(f"{seg['stem']}:manifest_count", man.get("frame_count") == n_lines,
                    {"manifest": man.get("frame_count"), "jsonl": n_lines})
        if seg["video_path"] is None:
            rep.add(f"{seg['stem']}:video_exists", False)
            continue
        if args.skip_decode:
            continue
        n_video = sum(1 for _ in iter_video_frames(seg["video_path"]))
        level = "warn" if seg.get("unfinished") else "fail"
        rep.add(f"{seg['stem']}:decoded_count", n_video == n_lines, {"video": n_video, "jsonl": n_lines}, level=level)
        if args.verify_hash and man and man.get("video_sha256"):
            from screens.video_segment_writer import _sha256

            rep.add(f"{seg['stem']}:sha256", _sha256(seg["video_path"]) == man["video_sha256"])


def check_events(session, rep: Report, args):
    events = session["events"]
    rep.info["events"] = len(events)
    if not events:
        rep.add("events_present", False, 0, level="warn")
        return
    # Monotonic in capture order: sort by seq and check time never goes back.
    if all("seq" in e for e in events):
        by_seq = sorted(events, key=lambda e: int(e["seq"]))
        seqs = [int(e["seq"]) for e in by_seq]
        rep.add("event_seq_unique", len(set(seqs)) == len(seqs))
        back = sum(1 for a, b in zip(by_seq, by_seq[1:]) if b["_t"] < a["_t"])
        rep.add("event_time_monotonic_in_seq", back == 0, back, 0)

    # Key pairing.
    down = {}
    up_without_down = 0
    repeats = 0
    for e in events:
        if e["type"] != "keyboard":
            continue
        code = (int(e.get("scan_code", 0)), int(e.get("flags", 0)) & 0x2)
        is_up = int(e.get("flags", 0)) & KEY_UP_FLAG
        if is_up:
            if not down.get(code):
                up_without_down += 1
            down[code] = False
        else:
            if down.get(code):
                repeats += 1
            down[code] = True
    still_down = [c for c, v in down.items() if v]
    rep.info["key_autorepeat_downs"] = repeats
    rep.add("key_up_has_down", up_without_down <= 1, up_without_down, "<= 1", level="warn",
            note="one is normal if a key was held when recording started")
    rep.add("keys_released_at_end", not still_down, still_down, level="warn")

    # Mouse spacing: with a 1000 Hz mouse, moves in a continuous motion should be
    # ~1 ms apart. Many ~0 gaps mean events were stamped in batches (GIL / loop delay).
    mt = np.array([e["_t"] for e in events if e["type"] == "mouse" and int(e.get("button_flags", 0)) == 0],
                  dtype=np.int64)
    if len(mt) > 10:
        gaps_us = np.diff(mt) / 1e3
        nominal_us = 1e6 / args.mouse_hz
        moving = gaps_us[gaps_us < 20 * nominal_us]
        if len(moving):
            bunched = float(np.mean(moving < 0.2 * nominal_us))
            near = float(np.mean(np.abs(moving - nominal_us) < 0.25 * nominal_us))
            hist, edges = np.histogram(moving, bins=[0, 0.2 * nominal_us, 0.5 * nominal_us, 0.75 * nominal_us,
                                                     1.25 * nominal_us, 2 * nominal_us, 5 * nominal_us,
                                                     20 * nominal_us])
            rep.info["mouse_move_spacing"] = {
                "nominal_us": nominal_us, "near_nominal_ratio": near, "bunched_ratio": bunched,
                "p50_us": _pct(moving, 50), "p99_us": _pct(moving, 99),
                "histogram_us": {f"{edges[i]:.0f}-{edges[i + 1]:.0f}": int(hist[i]) for i in range(len(hist))},
            }
            rep.add("mouse_not_bunched", bunched <= args.max_bunched_ratio, round(bunched, 4),
                    args.max_bunched_ratio, level="warn",
                    note="high values mean input timestamps are delayed and batched")

    frames = session["frames"]
    if frames:
        f0, f1 = frames[0]["_t_capture"], frames[-1]["_t_capture"]
        inside = sum(1 for e in events if f0 <= e["_t"] <= f1)
        rep.info["events_within_frame_span"] = inside
        rep.add("events_overlap_frames", inside > 0, inside, "> 0")


def check_focus(session, rep: Report):
    spans = session.get("unfocused") or []
    frames = session["frames"]
    if not spans or not frames:
        return
    lo, hi = frames[0]["_t_capture"], frames[-1]["_t_capture"]
    total = max(1, hi - lo)
    out = sum(max(0, min(e, hi) - max(s, lo)) for s, e in spans)
    share = out / total
    rep.info["unfocused"] = {"spans": len(spans), "seconds": round(out / 1e9, 2), "share": round(share, 4)}
    rep.add("unfocused_share", share <= 0.02, round(share, 4), 0.02, level="warn",
            note="frames while the recorded window was not in front are skipped on export")


def check_clock(session, rep: Report):
    cs = session["clock_sync"]
    if len(cs) < 3:
        return
    q = np.array([c["qpc_ns"] for c in cs], dtype=np.float64)
    u = np.array([c["utc_ns"] for c in cs], dtype=np.float64)
    slope = np.polyfit(q - q[0], u - u[0], 1)[0]
    ppm = (slope - 1.0) * 1e6
    resid = (u - u[0]) - slope * (q - q[0])
    rep.info["utc_vs_qpc"] = {"drift_ppm": ppm, "drift_ms_per_hour": ppm * 3.6,
                              "max_step_ms": float(np.max(np.abs(np.diff(resid))) / 1e6) if len(resid) > 1 else 0}


# --------------------------------------------------------------------- L1
def check_export(session, export_dir: str, rep: Report):
    """Checks a tools.export output against the raw events, re-deriving the facts independently:
    windows are contiguous, every exported event lies in its window, and inside the exported windows
    every raw event that passes the export filters appears exactly once (nothing lost or duplicated)."""
    d = Path(export_dir)
    meta = json.loads((d / "export_meta.json").read_text(encoding="utf-8"))
    rows = [json.loads(l) for l in (d / "steps.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    devices = set(meta.get("devices") or ["keyboard", "mouse"])
    drop_repeat = bool(meta.get("drop_key_repeat"))
    consecutive_expected = meta.get("stride", 1) == 1 and not meta.get("drop_duplicates")

    def key(ev, t):
        return (int(t), ev.get("type"), int(ev.get("seq", -1)))

    gaps = outside = bad_dt = 0
    exported = []
    prev = None
    for r in rows:
        s, e = int(r["win_start_ns"]), int(r["win_end_ns"])
        if prev is not None and consecutive_expected and r["run"] == prev["run"] and s != int(prev["win_end_ns"]):
            gaps += 1
        prev = r
        for ev in r["events"]:
            t = int(ev["t_ns"])
            if not (s <= t < e):
                outside += 1
            if int(ev.get("dt_ns", -1)) != t - s:
                bad_dt += 1
            exported.append(key(ev, t))

    starts = [int(r["win_start_ns"]) for r in rows]
    ends = [int(r["win_end_ns"]) for r in rows]
    expected = []
    for ev in session["events"]:
        if ev.get("type") not in devices or (drop_repeat and ev.get("type") == "keyboard" and ev.get("repeat")):
            continue
        t = int(ev["_t"])
        i = bisect.bisect_right(starts, t) - 1
        # windows can repeat or overlap only on a grid that repeats frames; count every window that holds t
        while i >= 0 and starts[i] <= t:
            if t < ends[i]:
                expected.append(key(ev, t))
            i -= 1
    exported.sort()
    expected.sort()
    missing = len(expected) - len(exported) if len(expected) > len(exported) else 0
    conserved = exported == expected
    rep.info["l1"] = {"steps": len(rows), "events_exported": len(exported), "events_expected": len(expected),
                      "gaps": gaps, "outside": outside, "bad_dt": bad_dt}
    rep.add("l1_windows_contiguous", gaps == 0, gaps, 0)
    rep.add("l1_events_in_window", outside == 0, outside, 0)
    rep.add("l1_dt_consistent", bad_dt == 0, bad_dt, 0)
    rep.add("l1_events_conserved", conserved,
            {"exported": len(exported), "expected": len(expected), "missing": missing}, 0)


def validate(args) -> Report:
    session = load_session(args.session)
    rep = Report()
    rep.info["session"] = str(session["dir"])
    if not getattr(args, "export_only", False):
        check_frames(session, rep, args)
        check_segments(session, rep, args)
        check_events(session, rep, args)
        check_clock(session, rep)
        check_focus(session, rep)
    if args.export:
        rep.info["export"] = args.export
        check_export(session, args.export, rep)
    return rep


def build_parser():
    p = argparse.ArgumentParser(description="Validate a recorded session (L0) and a tools.export output (L1).")
    p.add_argument("--session", required=True)
    p.add_argument("--export", default=None, help="tools.export output folder to check (L1)")
    p.add_argument("--out", default=None, help="report path (default <session>/validation_report.json)")
    p.add_argument("--fps", type=float, default=20.0, help="used when session_meta has no fps")
    p.add_argument("--mouse-hz", type=float, default=1000.0)
    p.add_argument("--max-interval-factor", type=float, default=1.5)
    p.add_argument("--max-dup-ratio", type=float, default=0.01)
    p.add_argument("--max-gap-ratio", type=float, default=0.01)
    p.add_argument("--max-bunched-ratio", type=float, default=0.05)
    p.add_argument("--skip-decode", action="store_true", help="do not decode videos to count frames")
    p.add_argument("--verify-hash", action="store_true")
    p.add_argument("--export-only", action="store_true",
                   help="only the L1 checks of --export; report goes to <export>/export_check.json")
    return p


def main():
    args = build_parser().parse_args()
    rep = validate(args)
    if args.export_only and not args.export:
        raise SystemExit("--export-only needs --export")
    default = Path(args.export) / "export_check.json" if args.export_only else Path(args.session) / "validation_report.json"
    out = Path(args.out) if args.out else default
    result = {"ok": not rep.failed, "checks": rep.checks, "info": rep.info}
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    for c in rep.checks:
        mark = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}[c["status"]]
        print(f"[{mark}] {c['name']}: {c['value']}" + (f" (threshold {c['threshold']})" if c["threshold"] is not None else ""))
    print(f"report: {out}")
    sys.exit(1 if rep.failed else 0)


if __name__ == "__main__":
    main()
