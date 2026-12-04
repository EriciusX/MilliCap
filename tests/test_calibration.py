"""Offline test of the calibration pipeline with a simulated app + recorder.

The app "flips" a frame every 2 ms; the recorder captures every 50 ms and sees
the newest frame flipped at least 8 ms earlier (compositor latency). Inputs are
stamped by the recorder and reach the app 0.5 ms later. The analysis must
recover those numbers.
Run from the repo root:  python -m tests.test_calibration   (needs pygame, ffmpeg)
"""
import json
import os
import sys
import tempfile
from argparse import Namespace
from pathlib import Path

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import numpy as np  # noqa: E402
import pygame  # noqa: E402
import yaml  # noqa: E402
from PIL import Image  # noqa: E402

from screens.video_segment_writer import make_segment_writer  # noqa: E402
from tools.calibration.analyze_calibration import analyze  # noqa: E402
from tools.calibration.calib_app import draw_strip  # noqa: E402

T0 = 5_000_000_000
APP_DT = 2_000_000
COMPOSE = 8_000_000
IN_LAT = 500_000


def main():
    tmp = Path(tempfile.mkdtemp(prefix="millicap_calib_"))
    sess = tmp / "session_calib"
    (sess / "input").mkdir(parents=True)
    yaml.safe_dump({"session_id": "calib", "fps": 20, "session_t0_ns": T0}, (sess / "session_meta.yaml").open("w"))

    presses = [T0 + int(x * 1e6) for x in np.arange(300, 9500, 237.3)]
    app_inputs = [(p + IN_LAT, i + 1) for i, p in enumerate(presses)]

    def app_count_at(t):
        return sum(1 for ta, _ in app_inputs if ta <= t)

    pygame.init()
    surf = pygame.Surface((760, 300))
    log = []
    writer = make_segment_writer(str(sess / "segments"), 20, {"backend": "ffmpeg", "segment_frames": 100})
    n_app = 10_000 * 1_000_000 // APP_DT
    app_flip = {i: T0 + i * APP_DT for i in range(n_app)}
    for i, t in app_flip.items():
        log.append({"kind": "frame", "idx": i, "t_draw_ns": t - 100_000, "t_flip_ns": t, "input_count": app_count_at(t)})
    for t, c in app_inputs:
        log.append({"kind": "input", "t_ns": t, "device": "keyboard", "input_count": c})
    (tmp / "calib_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in log))

    for k, t_cap in enumerate(range(T0 + 100_000_000, T0 + 9_900_000_000, 50_000_000)):
        idx = (t_cap - COMPOSE - T0) // APP_DT
        surf.fill((40, 40, 40))
        draw_strip(surf, pygame, idx, app_count_at(app_flip[idx]))
        arr = pygame.surfarray.array3d(surf).swapaxes(0, 1)
        writer.write({"global_frame_id": k, "t_capture_start_ns": t_cap, "present_qpc_ns": app_flip[idx] + COMPOSE // 2,
                      "is_new_frame": True, "image": Image.fromarray(arr)})
    writer.close()

    with (sess / "input" / "keyboard_log.jsonl").open("w") as f:
        for i, p in enumerate(presses):
            f.write(json.dumps({"type": "keyboard", "t_ns": p, "seq": 2 * i, "scan_code": 30, "flags": 0}) + "\n")
            f.write(json.dumps({"type": "keyboard", "t_ns": p + 3_000_000, "seq": 2 * i + 1, "scan_code": 30, "flags": 1}) + "\n")

    rep = analyze(Namespace(session=str(sess), calib_log=str(tmp / "calib_log.jsonl"),
                            time_source="capture", max_input_latency_ms=50))
    print(json.dumps({k: rep[k] for k in ("frames_decoded", "frames_undecoded", "frame_age_ms",
                                          "input_latency_ms", "e2e_frame_offset_hist", "inputs_matched")}, indent=1))
    ok = (rep["frames_undecoded"] == 0
          and 8.0 <= rep["frame_age_ms"]["min"] and rep["frame_age_ms"]["max"] < 10.01
          and abs(rep["input_latency_ms"]["mean"] - 0.5) < 1e-6
          and rep["inputs_matched"] == len(presses)
          and rep["e2e_most_common_share"] >= 0.75)
    print("RESULT:", "OK" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
