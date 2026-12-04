"""Build a fake recorded session (same files main.py writes) for offline tests."""
import json
import random
from pathlib import Path

import numpy as np
import yaml
from PIL import Image

from screens.video_segment_writer import make_segment_writer

T0 = 10_000_000_000  # fake QPC ns at session start


def make_session(root, n_frames=300, fps=20, seed=0, segment_frames=120, backend="ffmpeg",
                 dup_prob=0.005, write_duplicates=True):
    """write_duplicates=False stores only new frames, like screen.write_duplicates: false
    (same seed -> same ticks, events and pixels as the full session)."""
    rnd = random.Random(seed)
    root = Path(root)
    seg_dir = root / "segments"
    inp = root / "input"
    inp.mkdir(parents=True, exist_ok=True)
    period = int(1e9 / fps)

    yaml.safe_dump({"session_id": root.name, "fps": fps, "session_t0_ns": T0, "timebase": "qpc_ns",
                    "write_duplicates": bool(write_duplicates)},
                   (root / "session_meta.yaml").open("w"))

    writer = make_segment_writer(str(seg_dir), fps, {"backend": backend, "segment_frames": segment_frames,
                                                     "container": "mkv"})
    frame_times = []
    t = T0 + 50_000_000
    shown = None  # a duplicate shows the last new image
    gid, pending_dup = 0, 0
    for i in range(n_frames):
        t_cap = t + rnd.randint(0, 3_000_000)
        is_new = rnd.random() > dup_prob or i == 0
        if is_new:
            shown = np.zeros((90, 161, 3), np.uint8)
            shown[:, :, 1] = (i * 7) % 255
        frame_times.append(t_cap)
        t += period
        if not is_new and not write_duplicates:
            pending_dup += 1
            continue
        writer.write({
            "global_frame_id": gid, "tick_index": i, "t_scheduled_ns": t - period, "t_capture_start_ns": t_cap,
            "t_capture_end_ns": t_cap + 2_000_000, "present_qpc_ns": t_cap - 4_000_000 if is_new else None,
            "is_new_frame": is_new, "gap_ticks_before": 0, "dup_ticks_before": pending_dup, "dropped_before": 0,
            "image": Image.fromarray(shown.copy()),
        })
        gid += 1
        pending_dup = 0
    writer.close()

    events = []
    seq = 0

    def add(kind, tt, **kw):
        nonlocal seq
        events.append(dict(type=kind, t_ns=int(tt), seq=seq, ts_rel=(tt - T0) / 1e9, **kw))
        seq += 1

    t_end = frame_times[-1]
    tt = T0 + 60_000_000
    while tt < t_end:
        r = rnd.random()
        if r < 0.3:  # mouse motion burst at 1000 Hz
            for _ in range(rnd.randint(5, 80)):
                add("mouse", tt, x=rnd.randint(-5, 5), y=rnd.randint(-3, 3), flags=0, button_flags=0, button_data=0)
                tt += 1_000_000 + rnd.randint(-50_000, 50_000)
        elif r < 0.5:  # key tap shorter than a frame
            sc = rnd.choice([17, 30, 31, 32, 57, 19])
            add("keyboard", tt, scan_code=sc, flags=0)
            tt += rnd.randint(5, 30) * 1_000_000
            add("keyboard", tt, scan_code=sc, flags=1)
        elif r < 0.6:  # key hold across frames
            sc = rnd.choice([17, 42, 29])
            add("keyboard", tt, scan_code=sc, flags=0)
            tt += rnd.randint(100, 600) * 1_000_000
            add("keyboard", tt, scan_code=sc, flags=1)
        elif r < 0.7:  # click
            add("mouse", tt, x=0, y=0, flags=0, button_flags=1, button_data=0)
            tt += rnd.randint(20, 200) * 1_000_000
            add("mouse", tt, x=2, y=-1, flags=0, button_flags=2, button_data=0)
        tt += rnd.randint(1, 120) * 1_000_000
    # A known tap strictly between frame 10 and 11 (scan 4 = "3", unused above),
    # used to check the pairing semantics.
    tap_t = (frame_times[10] + frame_times[11]) // 2
    add("keyboard", tap_t, scan_code=4, flags=0)
    add("keyboard", tap_t + 5_000_000, scan_code=4, flags=1)
    events.sort(key=lambda e: e["t_ns"])
    for i, e in enumerate(events):
        e["seq"] = i
    with (inp / "mouse_log.jsonl").open("w") as fm, (inp / "keyboard_log.jsonl").open("w") as fk:
        for e in events:
            (fm if e["type"] == "mouse" else fk).write(json.dumps(e) + "\n")
    return frame_times, events
