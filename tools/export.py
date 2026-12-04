"""Export a recorded session as aligned steps: one line per frame with the raw input in its window.

MilliCap does not decide what an action is. This export only pairs every frame with the input that
belongs to it (see tools/align.py for the pairing rules) and writes the raw events unchanged, so you
can encode them however your model needs.

Output:
  <out>/steps.jsonl        one JSON object per step:
                             step, frame_id (global_frame_id), segment, segment_frame_id, is_new_frame,
                             t_frame_ns, win_start_ns, win_end_ns, run,
                             events: raw keyboard/mouse records as logged, plus
                                     t_ns  (event time, session clock) and
                                     dt_ns (time since win_start_ns, i.e. the sub-frame offset)
  <out>/export_meta.json   every setting used (offset and its source, window, grid, filters, ...)
  <out>/frames/<frame_id>.png   only with --images

`run` changes wherever steps were removed in between (unfocused time), so code that needs consecutive
frames can avoid spanning the gap. Frames are referenced by id by default; decode them from the session
videos (tools.session_io) or pass --images.

Usage:
  python -m tools.export --session recordings/osu/session_X --out exports/session_X
"""
import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.align import CALIBRATION_DIR, calibration_notes, check_calibration, find_calibration, iter_images, iter_steps, process_image  # noqa: E402
from tools.session_io import load_session  # noqa: E402

INTERNAL_KEYS = ("_t",)


def _keep(ev: Dict, devices: set, drop_key_repeat: bool) -> bool:
    if ev.get("type") not in devices:
        return False
    if drop_key_repeat and ev.get("type") == "keyboard" and ev.get("repeat"):
        return False
    return True


def _clean(ev: Dict, win_start: int) -> Dict:
    out = {k: v for k, v in ev.items() if k not in INTERNAL_KEYS}
    out["t_ns"] = int(ev["_t"])
    out["dt_ns"] = int(ev["_t"]) - int(win_start)
    return out


def export(args) -> Path:
    session = load_session(args.session)
    devices = {d.strip() for d in args.devices.split(",") if d.strip()}
    unknown = devices - {"keyboard", "mouse"}
    if unknown:
        raise SystemExit(f"--devices: unknown {sorted(unknown)} (use keyboard, mouse)")

    if len(session["frames"]) < 2:
        raise SystemExit(f"{session['dir']}: {len(session['frames'])} frame(s) recorded, nothing to export "
                         "(see frames_written in session_summary.json)")
    # calibration_status: matched / chosen (given by path) / no_report / no_match / skipped / manual_offset
    warnings, calibration, status = [], None, "manual_offset"
    if str(args.offset_ms) == "auto":
        if args.calibration in ("", "auto"):
            calibration, warnings = find_calibration(session)
            if calibration:
                calibration, status = str(calibration), "matched"
            else:
                status = "no_match" if any(CALIBRATION_DIR.glob("calibration_report*.json")) else "no_report"
        elif args.calibration.lower() != "none":
            calibration, status = args.calibration, "chosen"
            warnings = check_calibration(json.loads(Path(calibration).read_text(encoding="utf-8")), session)
        else:
            status = "skipped"
        for w in warnings:
            print(f"[WARN] calibration: {w}")
    notes = calibration_notes(json.loads(Path(calibration).read_text(encoding="utf-8")), session) if calibration else []
    steps = iter_steps(session, window=args.window, offset_ms=args.offset_ms, calibration=calibration,
                       grid_fps=args.grid_fps, time_source=args.time_source, skip_unfocused=args.skip_unfocused,
                       focus_margin_ms=args.focus_margin_ms, drop_duplicates=args.drop_duplicates,
                       stride=args.stride)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows: List[Dict] = []
    offset_ms = offset_source = None
    last_gid = None
    n_events = 0
    tmp = out / "steps.jsonl.partial"  # replaces steps.jsonl only on success, so a failed run keeps the old export
    with tmp.open("w", encoding="utf-8") as f:
        for k, st in enumerate(steps):
            fr = st["frame"]
            gid = int(fr.get("global_frame_id", -1))
            events = [_clean(e, st["win_start_ns"]) for e in st["events"] if _keep(e, devices, args.drop_key_repeat)]
            n_events += len(events)
            row = {
                "step": k,
                "frame_id": gid,
                "segment": fr.get("_seg", ""),
                "segment_frame_id": int(fr.get("segment_frame_id", -1)),
                "is_new_frame": fr.get("is_new_frame") is not False and gid != last_gid,
                "t_frame_ns": int(st["t_frame_ns"]),
                "win_start_ns": int(st["win_start_ns"]),
                "win_end_ns": int(st["win_end_ns"]),
                "run": int(st["run"]),
                "events": events,
            }
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            rows.append(row)
            last_gid = gid
            offset_ms, offset_source = st["offset_ms"], st["offset_source"]
    if not rows:
        tmp.unlink(missing_ok=True)
        if args.skip_unfocused:
            raise SystemExit("no steps to export: the recorded window was never in front (input/focus_log.jsonl), "
                             "so --skip-unfocused removed every step. Use --no-skip-unfocused to keep them.")
        raise SystemExit("no steps to export (empty session, or everything filtered out)")

    tmp.replace(out / "steps.jsonl")

    n_images = 0
    if args.images:
        size = tuple(int(v) for v in args.size.lower().split("x")) if args.size else None
        crop = tuple(int(v) for v in args.crop.split(",")) if args.crop else None
        frames_dir = out / "frames"
        frames_dir.mkdir(exist_ok=True)
        import cv2

        for gid, img in iter_images(session, {r["frame_id"] for r in rows}):
            cv2.imwrite(str(frames_dir / f"{gid:06d}.png"), process_image(img, crop, size))
            n_images += 1

    meta = {
        "session_id": session["meta"].get("session_id"),
        "session_dir": str(session["dir"]),
        "steps": len(rows),
        "events": n_events,
        "images": n_images,
        "window": args.window,
        "offset_ms": offset_ms,
        "offset_source": offset_source,
        "calibration": calibration,
        "calibration_status": status,
        "calibration_warnings": warnings,
        "calibration_notes": notes,
        "display_refresh_hz": session["meta"].get("display_refresh_hz"),
        "time_source": args.time_source,
        "grid_fps": args.grid_fps,
        "skip_unfocused": bool(args.skip_unfocused),
        "focus_margin_ms": args.focus_margin_ms,
        "drop_duplicates": bool(args.drop_duplicates),
        "stride": args.stride,
        "devices": sorted(devices),
        "drop_key_repeat": bool(args.drop_key_repeat),
        "crop": args.crop or None,
        "size": args.size if args.images else None,
        "image_order": "BGR" if args.images else None,
        "time_unit": "ns (QPC, same clock as session_meta.session_t0_ns)",
    }
    (out / "export_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"offset {offset_ms:+.2f} ms ({offset_source})")
    print(f"wrote {out / 'steps.jsonl'} ({len(rows)} steps, {n_events} events" +
          (f", {n_images} images)" if args.images else ")"))
    return out


def build_parser():
    p = argparse.ArgumentParser(description="Export a session as frames aligned with their raw input events.")
    p.add_argument("--session", required=True, help="recorded or packed session folder")
    p.add_argument("--out", required=True, help="output folder")
    g = p.add_argument_group("alignment")
    g.add_argument("--window", choices=["next", "prev"], default="next",
                   help="next: frame i gets the input until frame i+1 (default); prev: the input since frame i-1")
    g.add_argument("--offset-ms", default="auto",
                   help="latency offset; 'auto' (default) uses the calibration report (see --calibration), else one "
                        "refresh period + input path from the session's refresh rate; a number overrides; 0 disables")
    g.add_argument("--calibration", default="auto",
                   help="calibration_report.json from tools.calibration; 'auto' (default) picks the newest report in "
                        "calibration/ measured at this recording's refresh rate and capture backend; 'none' skips it")
    g.add_argument("--time-source", choices=["present", "capture"], default="present")
    g.add_argument("--grid-fps", default="auto",
                   help="fixed time grid at this rate; 0 = one step per stored frame; 'auto' = session fps when the "
                        "session stored only new frames (screen.write_duplicates: false), else 0")
    f = p.add_argument_group("filters")
    f.add_argument("--skip-unfocused", action=argparse.BooleanOptionalAction, default=True,
                   help="leave out steps while the recorded window was not in front (default on)")
    f.add_argument("--focus-margin-ms", type=float, default=100.0)
    f.add_argument("--drop-duplicates", action="store_true", help="skip frames whose picture did not change")
    f.add_argument("--stride", type=int, default=1, help="keep every k-th frame")
    f.add_argument("--devices", default="keyboard,mouse", help="which events to keep: keyboard, mouse or both")
    f.add_argument("--drop-key-repeat", action="store_true", help="leave out OS auto-repeat key-downs")
    i = p.add_argument_group("images")
    i.add_argument("--images", action="store_true", help="also write frames/<frame_id>.png")
    i.add_argument("--crop", default="", help="x,y,w,h in recorded pixels")
    i.add_argument("--size", default="", help="WxH after crop; empty keeps the size")
    return p


def main():
    export(build_parser().parse_args())


if __name__ == "__main__":
    main()
