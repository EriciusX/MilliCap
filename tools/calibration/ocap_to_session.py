"""Convert an ocap (OWA / D2E recorder) recording of the calibration app into a MilliCap-style
session folder, so analyze_calibration.py measures both recorders with the same code.

ocap writes <name>.mcap (JSON messages) + <name>.mkv. Its times are wall-clock time.time_ns():
  screen    ScreenCaptured.utc_ns = time when the frame passed the pipeline probe; media_ref.pts_ns
            = GStreamer pts of the frame in the .mkv
  keyboard  KeyboardEvent {event_type: press|release, vk}; time = MCAP log_time (time.time_ns()
            when the pynput callback queued it)
  mouse     MouseEvent {event_type: click, button, pressed}; time = MCAP log_time
The calibration app logs QPC <-> precise-UTC pairs ("clock" rows); a linear fit maps ocap's
times onto the app's QPC timeline. ocap itself is not modified.

Frame time (--frame-time):
  utc  ScreenCaptured.utc_ns, what a user of the recorded data sees (default)
  pts  pts_ns + min(utc_ns - pts_ns): the pipeline's own capture clock, shifted onto UTC by its
       earliest observed offset (best case for ocap; the fixed part of the shift is not
       identifiable, only the jitter is)

Usage (run with MilliCap's Python; needs `mcap`, opencv, numpy, PyYAML):
  python -m tools.calibration.ocap_to_session --mcap rec/calib.mcap --calib-log calib_log.jsonl \
      --out recordings/ocap_calib_1
  python -m tools.calibration.analyze_calibration --session recordings/ocap_calib_1 \
      --calib-log calib_log.jsonl --time-source capture --max-negative-latency-ms 20
"""
import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.session_io import (BTN_LEFT_DOWN, BTN_LEFT_UP, BTN_MIDDLE_DOWN, BTN_RIGHT_DOWN,  # noqa: E402
                              BTN_RIGHT_UP, KEY_UP_FLAG)

BTN_MIDDLE_UP = 0x020
VK_ESCAPE = 0x1B
ESC_SCAN = 1  # analyze_calibration ignores this scan code (ESC quits the app)
BUTTONS = {"left": (BTN_LEFT_DOWN, BTN_LEFT_UP), "right": (BTN_RIGHT_DOWN, BTN_RIGHT_UP),
           "middle": (BTN_MIDDLE_DOWN, BTN_MIDDLE_UP)}


def read_mcap(path):
    """{topic: [(log_time_ns, message dict)]} for the topics the calibration needs."""
    from mcap.reader import make_reader

    out = {"screen": [], "keyboard": [], "mouse": []}
    with open(path, "rb") as f:
        reader = make_reader(f)
        for _schema, channel, message in reader.iter_messages(topics=list(out)):
            if channel.message_encoding != "json":
                raise SystemExit(f"unexpected message encoding {channel.message_encoding!r} on {channel.topic}")
            out[channel.topic].append((int(message.log_time), json.loads(message.data)))
    for v in out.values():
        v.sort(key=lambda r: r[0])
    return out


def fit_clock(calib_log):
    """Least-squares qpc = a * utc + b from the app's clock rows. Returns (fn, info)."""
    q, u, srcs = [], [], set()
    with open(calib_log, "r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("kind") == "clock":
                q.append((r["qpc_before_ns"] + r["qpc_after_ns"]) / 2)
                u.append(r["utc_ns"])
                srcs.add(r.get("utc_source"))
    if len(q) < 2:
        raise SystemExit("calib log has no clock rows: record it with the current calib_app.py")
    q = np.asarray(q, dtype=np.float64)
    u = np.asarray(u, dtype=np.float64)
    u0, q0 = u[0], q[0]
    a, b = np.polyfit(u - u0, q - q0, 1)
    resid = (q - q0) - (a * (u - u0) + b)
    info = {"pairs": int(len(q)), "slope": float(a), "residual_std_ms": float(resid.std() / 1e6),
            "residual_max_abs_ms": float(np.abs(resid).max() / 1e6), "utc_source": sorted(s for s in srcs if s)}

    def to_qpc(utc_ns):
        return int(round(q0 + b + a * (float(utc_ns) - u0)))

    return to_qpc, info


def video_frame_times_ms(video_path):
    """Decode order timestamps (ms) of every frame, as OpenCV reports them."""
    import cv2

    cap = cv2.VideoCapture(str(video_path))
    out = []
    try:
        while True:
            ok = cap.grab()
            if not ok:
                break
            out.append(float(cap.get(cv2.CAP_PROP_POS_MSEC)))
    finally:
        cap.release()
    return out


def match_frames(video_ms, screen, tol_ms):
    """For each decoded frame, the index of the screen event with the same pts (or None).
    OpenCV times may start at 0 while pts starts elsewhere, so the constant shift is estimated
    from the first frames (decode order == event order there) and then matched by nearest pts."""
    pts = np.asarray([m["media_ref"]["pts_ns"] / 1e6 for _t, m in screen], dtype=np.float64)
    n0 = min(len(video_ms), len(pts), 30)
    if n0 == 0:
        return [None] * len(video_ms), None
    shift = float(np.median(pts[:n0] - np.asarray(video_ms[:n0])))
    order = np.argsort(pts)
    sp = pts[order]
    out, used = [], set()
    for v in video_ms:
        x = v + shift
        i = int(np.searchsorted(sp, x))
        best = None
        for k in (i - 1, i):
            if 0 <= k < len(sp) and abs(sp[k] - x) <= tol_ms and (best is None or abs(sp[k] - x) < abs(sp[best] - x)):
                best = k
        if best is None or int(order[best]) in used:
            out.append(None)
        else:
            used.add(int(order[best]))
            out.append(int(order[best]))
    return out, shift


def convert(args):
    mcap_path = Path(args.mcap)
    video = Path(args.video) if args.video else mcap_path.with_suffix(".mkv")
    if not video.exists():
        raise SystemExit(f"video not found: {video}")
    msgs = read_mcap(mcap_path)
    screen = msgs["screen"]
    if not screen:
        raise SystemExit("no screen messages in the MCAP")
    to_qpc, clock_info = fit_clock(args.calib_log)

    # Frame times on the UTC axis, then onto QPC.
    utc = np.asarray([m["utc_ns"] for _t, m in screen], dtype=np.float64)
    pts = np.asarray([m["media_ref"]["pts_ns"] for _t, m in screen], dtype=np.float64)
    if args.frame_time == "pts":
        frame_utc = pts + float(np.min(utc - pts))
    else:
        frame_utc = utc

    video_ms = video_frame_times_ms(video)
    fps_ms = float(np.median(np.diff(pts))) / 1e6 if len(pts) > 1 else 16.7
    idx, shift = match_frames(video_ms, screen, tol_ms=max(1.0, fps_ms / 3))
    matched_t = [(k, to_qpc(frame_utc[j])) for k, j in enumerate(idx) if j is not None]
    if not matched_t:
        raise SystemExit("no decoded frame matched a screen message")

    out = Path(args.out)
    (out / "segments").mkdir(parents=True, exist_ok=True)
    (out / "input").mkdir(parents=True, exist_ok=True)

    # One frames.jsonl row per decoded frame (analysis zips them with the video). Frames without a
    # screen message get an interpolated time and unmatched=true; their count is reported.
    ks = np.asarray([k for k, _ in matched_t], dtype=np.float64)
    ts = np.asarray([t for _, t in matched_t], dtype=np.float64)
    rows = []
    for k, j in enumerate(idx):
        t = int(round(np.interp(k, ks, ts))) if j is None else to_qpc(frame_utc[j])
        rows.append({"global_frame_id": k, "t_capture_start_ns": t, "is_new_frame": None,
                     "unmatched": j is None})
    (out / "segments" / "segment_000000.frames.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    dst_video = out / "segments" / ("segment_000000" + video.suffix.lower())
    if not dst_video.exists():
        shutil.copyfile(video, dst_video)

    kb, ms = [], []
    seq = 0
    for t_log, m in msgs["keyboard"]:
        vk = int(m["vk"])
        flags = KEY_UP_FLAG if m.get("event_type") == "release" else 0
        kb.append({"type": "keyboard", "t_ns": to_qpc(t_log), "seq": seq,
                   "scan_code": ESC_SCAN if vk == VK_ESCAPE else 1000 + vk, "flags": flags, "vk": vk})
        seq += 1
    for t_log, m in msgs["mouse"]:
        if m.get("event_type") != "click" or m.get("button") not in BUTTONS:
            continue
        down, up = BUTTONS[m["button"]]
        ms.append({"type": "mouse", "t_ns": to_qpc(t_log), "seq": seq,
                   "button_flags": down if m.get("pressed") else up})
        seq += 1
    (out / "input" / "keyboard_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in kb), encoding="utf-8")
    (out / "input" / "mouse_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ms), encoding="utf-8")

    unmatched = sum(1 for j in idx if j is None)
    meta = {
        "session_id": out.name,
        "session_t0_ns": 0,
        "source": "ocap",
        "ocap_mcap": str(mcap_path),
        "ocap_video": str(video),
        "frame_time": args.frame_time,
        "clock_fit": clock_info,
        "screen_messages": len(screen),
        "decoded_frames": len(video_ms),
        "frames_unmatched": unmatched,
        "pts_shift_ms": shift,
        "keyboard_events": len(kb),
        "mouse_click_events": len(ms),
    }
    with (out / "session_meta.yaml").open("w", encoding="utf-8") as f:
        yaml.safe_dump(meta, f, sort_keys=False)
    return meta


def main():
    ap = argparse.ArgumentParser(description="Convert an ocap recording of the calibration app into a session folder.")
    ap.add_argument("--mcap", required=True)
    ap.add_argument("--video", default=None, help="default: the .mkv next to the .mcap")
    ap.add_argument("--calib-log", required=True, help="calib_log.jsonl from calib_app.py (needs clock rows)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--frame-time", choices=["utc", "pts"], default="utc")
    args = ap.parse_args()
    meta = convert(args)
    print(json.dumps(meta, indent=2))
    if meta["frames_unmatched"]:
        print(f"WARNING: {meta['frames_unmatched']} decoded frames had no screen message (interpolated times)")


if __name__ == "__main__":
    main()
