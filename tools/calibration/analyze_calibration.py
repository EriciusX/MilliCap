"""Analyze a recording of the calibration app (validation V1).

Inputs: the recorder session that captured the calibration window, and the
calib_log.jsonl the app wrote. Both use perf_counter_ns, so differences are
real latencies on one clock.

Reports (and writes <session>/calibration_report.json):
  frame_age_ms       recorded frame time - time the app flipped the frame shown in it
                     (how old the captured content is; should be small and stable)
  present_age_ms     same, using the DXGI present time when recorded
  input_latency_ms   app receive time - recorder event time (recorder stamp error + forward path)
  e2e_frame_offset   for each input: index of the first recorded frame that shows it, minus the
                     index of the frame whose [T_i, T_{i+1}) window holds it. Stable = good.
  recommended_offset_ms  --offset-ms for tools.export (use via --calibration)
  drift_ms_per_hour  slope of frame_age over the session (should be ~0)
  dup_flag_mismatch  frames whose is_new_frame flag disagrees with the decoded counter
  alignment_error_ms for each matched input: error of its position relative to the frame
                     timeline, -(input_latency + age of the frame whose window holds it).
                     The median is the fixed offset (what --offset-ms removes);
                     alignment_residual_ms is what is left after removing it (jitter).

Usage:
  python -m tools.calibration.analyze_calibration --session recordings/session_X --calib-log calib_log.jsonl
"""
import argparse
import bisect
import json
import sys
from pathlib import Path

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.calibration.layout import GAP, MARKER_W, N_BITS, decode  # noqa: E402
from tools.session_io import KEY_UP_FLAG, frame_time_ns, iter_video_frames, load_session  # noqa: E402
from tools.align import CALIBRATION_DIR, session_setup  # noqa: E402

ESC_SCAN = 1


class StripReader:
    """Finds the two green markers and samples the 2 x 32 cells between them."""

    def __init__(self):
        self.geom = None

    def _locate(self, img):
        import cv2

        b, g, r = img[:, :, 0].astype(np.int16), img[:, :, 1].astype(np.int16), img[:, :, 2].astype(np.int16)
        mask = ((g > 170) & (r < 110) & (b < 110)).astype(np.uint8)
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        boxes = [tuple(stats[i][:4]) for i in range(1, n) if stats[i][4] >= 30]
        if len(boxes) < 2:
            return None
        boxes.sort(key=lambda bx: bx[2] * bx[3], reverse=True)
        cand = boxes[:6]
        best = None
        for i in range(len(cand)):
            for j in range(len(cand)):
                L, R = cand[i], cand[j]
                if R[0] <= L[0] or abs(L[1] - R[1]) > max(3, L[3] * 0.2) or abs(L[3] - R[3]) > max(3, L[3] * 0.2):
                    continue
                span = R[0] - (L[0] + L[2])
                if best is None or span > best[0]:
                    best = (span, L, R)
        if best is None:
            return None
        _, L, R = best
        scale = L[2] / MARKER_W
        x_start = L[0] + L[2] + GAP * scale
        x_end = R[0] - GAP * scale
        cell_w = (x_end - x_start) / N_BITS
        return {"x_start": x_start, "cell_w": cell_w, "y0": L[1], "row_h": L[3] / 2.0}

    def _sample(self, img, geom):
        gray = img.mean(axis=2)
        rows = []
        for row in range(2):
            cy = int(geom["y0"] + (row + 0.5) * geom["row_h"])
            bits = []
            for i in range(N_BITS):
                cx = int(geom["x_start"] + (i + 0.5) * geom["cell_w"])
                patch = gray[max(0, cy - 2):cy + 3, max(0, cx - 2):cx + 3]
                bits.append(1 if patch.size and patch.mean() > 127 else 0)
            rows.append(bits)
        return decode(rows[0], rows[1])

    def read(self, img):
        if self.geom is not None:
            res = self._sample(img, self.geom)
            if res[2]:
                return res
        geom = self._locate(img)
        if geom is None:
            return None
        res = self._sample(img, geom)
        if res[2]:
            self.geom = geom
            return res
        return None


def stats(a):
    a = np.asarray(a, dtype=np.float64)
    if not len(a):
        return None
    return {"n": int(len(a)), "mean": float(a.mean()), "std": float(a.std()), "p1": float(np.percentile(a, 1)),
            "p50": float(np.percentile(a, 50)), "p99": float(np.percentile(a, 99)),
            "min": float(a.min()), "max": float(a.max())}


def residual_stats(a):
    """Spread left after removing the median (the fixed offset): std and |error| percentiles."""
    a = np.asarray(a, dtype=np.float64)
    if not len(a):
        return None
    r = a - np.median(a)
    ab = np.abs(r)
    return {"n": int(len(a)), "median_removed_ms": float(np.median(a)), "std": float(r.std()),
            "abs_p50": float(np.percentile(ab, 50)), "abs_p95": float(np.percentile(ab, 95)),
            "abs_p99": float(np.percentile(ab, 99)), "abs_max": float(ab.max())}


def load_calib(path):
    frames, inputs = {}, []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if r["kind"] == "frame":
                frames[int(r["idx"])] = r
            elif r["kind"] == "input":
                inputs.append(r)
    inputs.sort(key=lambda r: r["t_ns"])
    return frames, inputs


def recorder_presses(events):
    """Key downs (no auto-repeat, no ESC) and mouse left/right/middle downs, as {device: [t_ns]}."""
    out, held = {"keyboard": [], "mouse": []}, set()
    for e in events:
        if e["type"] == "keyboard":
            sc = int(e.get("scan_code", 0))
            code = (sc, int(e.get("flags", 0)) & 0x2)
            if int(e.get("flags", 0)) & KEY_UP_FLAG:
                held.discard(code)
                continue
            if code in held or sc == ESC_SCAN:
                held.add(code)
                continue
            held.add(code)
            out["keyboard"].append(e["_t"])
        else:
            if int(e.get("button_flags", 0)) & (0x001 | 0x004 | 0x010):
                out["mouse"].append(e["_t"])
    return out


def match_greedy(app_inputs, presses, max_lat, neg):
    """Original rule: each app input takes the latest unused recorder press of its device at or
    before its own time (+ neg). Fast consecutive presses can be paired crosswise when neg > 0."""
    used = {d: set() for d in presses}
    out = []
    for a in app_inputs:
        dev = a.get("device", "mouse")
        if dev not in presses:
            continue
        plist = presses[dev]
        j = bisect.bisect_right(plist, a["t_ns"] + neg) - 1
        while j >= 0 and j in used[dev]:
            j -= 1
        if j >= 0 and a["t_ns"] - plist[j] <= max_lat:
            used[dev].add(j)
            out.append((a, plist[j], dev))
    return out


def match_ordered(app_inputs, presses, max_lat, neg):
    """Order-preserving one-to-one matching per device: the app and the recorder see the same
    physical presses in the same order, so pairs must not cross. Among non-crossing matchings it
    keeps the most pairs, then the smallest total |latency - median latency of the greedy match|
    (max-weight increasing chain over the candidate pairs, Fenwick tree on the press index)."""
    greedy = match_greedy(app_inputs, presses, max_lat, neg)
    med = float(np.median([a["t_ns"] - t for a, t, _ in greedy])) if greedy else 0.0
    big = float(max_lat + neg + 1)
    out = []
    for dev, plist in presses.items():
        apps = [a for a in app_inputs if a.get("device", "mouse") == dev]
        m = len(plist)
        tree = [(-1.0, -1)] * (m + 1)  # prefix max over press index: (score, candidate id)

        def query(j):  # best over press indices < j
            best = (-1.0, -1)
            while j > 0:
                if tree[j][0] > best[0]:
                    best = tree[j]
                j -= j & -j
            return best

        def update(j, val):  # press index j (0-based)
            j += 1
            while j <= m:
                if val[0] > tree[j][0]:
                    tree[j] = val
                j += j & -j

        cands = []  # (app index, press index, score, prev candidate id)
        for i, a in enumerate(apps):
            lo = bisect.bisect_left(plist, a["t_ns"] - max_lat)
            hi = bisect.bisect_right(plist, a["t_ns"] + neg)
            batch = []
            for j in range(lo, hi):
                prev_score, prev_id = query(j)
                w = big - abs((a["t_ns"] - plist[j]) - med)  # each pair outweighs any latency cost
                batch.append((i, j, max(prev_score, 0.0) + w, prev_id))
            for c in batch:
                cands.append(c)
                update(c[1], (c[2], len(cands) - 1))
        best = query(m)
        k = best[1]
        while k >= 0:
            i, j, _score, prev = cands[k]
            out.append((apps[i], plist[j], dev))
            k = prev
    return out


def analyze(args):
    session = load_session(args.session)
    t0 = session["t0"]
    app_frames, app_inputs = load_calib(args.calib_log)
    reader = StripReader()

    rec = []  # (frame dict, decoded idx, decoded input count)
    undecoded = 0
    for seg in session["segments"]:
        if seg["video_path"] is None:
            continue
        frames = seg["frames"]
        for fr, img in zip(frames, iter_video_frames(seg["video_path"])):
            img = img[: int(fr.get("height", img.shape[0])), : int(fr.get("width", img.shape[1]))]
            res = reader.read(img)
            if res is None:
                undecoded += 1
                continue
            rec.append((fr, res[0], res[1]))
    if not rec:
        raise SystemExit("could not decode the calibration strip in any frame (is the window fully visible?)")
    skip_ns = int(getattr(args, "skip_start_s", 0.0) * 1e9)
    if skip_ns:
        # Same rule for every recorder: drop the start-up period (first frames are often stamped late).
        t_keep = rec[0][0]["_t_capture"] + skip_ns
        rec = [r for r in rec if r[0]["_t_capture"] >= t_keep]
        app_inputs = [a for a in app_inputs if a["t_ns"] >= t_keep]

    frame_age, present_age, age_t = [], [], []
    age_by_rec = {}  # position in rec -> age (ms) on the analysis time source
    dup_mismatch = 0
    prev_idx = None
    for k, (fr, idx, _) in enumerate(rec):
        app = app_frames.get(idx)
        if app is None or fr.get("unmatched"):  # unmatched: converted frame with an interpolated time
            continue
        t_cap = fr["_t_capture"]
        frame_age.append((t_cap - app["t_flip_ns"]) / 1e6)
        age_t.append(t_cap)
        age_by_rec[k] = frame_age[-1]
        if fr.get("present_qpc_ns"):
            present_age.append((int(fr["present_qpc_ns"]) - app["t_flip_ns"]) / 1e6)
            if args.time_source == "present":
                age_by_rec[k] = present_age[-1]
        if prev_idx is not None and fr.get("is_new_frame") is not None:
            changed = idx != prev_idx
            if changed != bool(fr["is_new_frame"]):
                dup_mismatch += 1
        prev_idx = idx

    drift = None
    if len(age_t) > 10:
        hours = (np.asarray(age_t, dtype=np.float64) - age_t[0]) / 3.6e12
        if hours[-1] > 0:
            drift = float(np.polyfit(hours, np.asarray(frame_age), 1)[0])

    # Inputs: match each app input to the latest recorder press of the same device before it.
    presses = recorder_presses(session["events"])
    input_lat, matched = [], []
    lat_by_dev = {"keyboard": [], "mouse": []}
    app_by_dev = {"keyboard": 0, "mouse": 0}
    max_lat = int(args.max_input_latency_ms * 1e6)
    # Recorders whose clock is coarser than the input path (e.g. ocap) can stamp a press after the
    # app received it; allow that much negative latency (0 = original behaviour).
    neg = int(getattr(args, "max_negative_latency_ms", 0.0) * 1e6)
    if getattr(args, "match", "greedy") == "ordered":
        pairs = match_ordered(app_inputs, presses, max_lat, neg)
    else:
        pairs = match_greedy(app_inputs, presses, max_lat, neg)
    for a in app_inputs:
        if a.get("device", "mouse") in presses:
            app_by_dev[a.get("device", "mouse")] += 1
    for a, t_press, dev in pairs:
        lat = (a["t_ns"] - t_press) / 1e6
        input_lat.append(lat)
        lat_by_dev[dev].append(lat)
        matched.append((t_press, int(a["input_count"]), lat, dev))
    matched.sort(key=lambda m: m[0])

    # End-to-end: first recorded frame showing the input vs. the frame whose window holds it.
    rec_frames = [fr for fr, _, _ in rec]
    times = [frame_time_ns(fr, t0, args.time_source) for fr in rec_frames]
    counts = [c for _, _, c in rec]
    offsets, e2e_ms = [], []
    align, align_by_dev = [], {"keyboard": [], "mouse": []}
    for t_press, count, lat, dev in matched:
        p = bisect.bisect_right(times, t_press) - 1
        if p < 0:
            continue
        if p in age_by_rec:
            err = -(lat + age_by_rec[p])
            align.append(err)
            align_by_dev[dev].append(err)
        j = next((k for k in range(p, len(counts)) if counts[k] >= count), None)
        if j is None:
            continue
        offsets.append(j - p)
        e2e_ms.append((times[j] - t_press) / 1e6)
    hist = {}
    for o in offsets:
        hist[str(o)] = hist.get(str(o), 0) + 1

    # Window shift that cancels the frame being stamped late and the input being stamped early.
    frame_lag = stats(present_age) if args.time_source == "present" and present_age else stats(frame_age)
    inp = stats(input_lat)
    recommended = -(frame_lag["p50"] + inp["p50"]) if frame_lag and inp else None
    report = {
        "recommended_offset_ms": recommended,
        "alignment_error_ms": stats(align),
        "alignment_residual_ms": residual_stats(align),
        "alignment_residual_ms_by_device": {d: residual_stats(v) for d, v in align_by_dev.items()},
        "frames_decoded": len(rec),
        "frames_undecoded": undecoded,
        "frame_age_ms": stats(frame_age),
        "present_age_ms": stats(present_age),
        "drift_ms_per_hour": drift,
        "dup_flag_mismatch": dup_mismatch,
        "app_inputs": len(app_inputs),
        "app_inputs_by_device": app_by_dev,
        "recorder_presses": {d: len(v) for d, v in presses.items()},
        "inputs_matched": len(matched),
        "input_latency_ms": stats(input_lat),
        "input_latency_ms_by_device": {d: stats(v) for d, v in lat_by_dev.items()},
        "e2e_frame_offset_hist": dict(sorted(hist.items(), key=lambda kv: int(kv[0]))),
        "e2e_most_common_share": (max(hist.values()) / len(offsets)) if offsets else None,
        "e2e_latency_ms": stats(e2e_ms),
        "time_source": args.time_source,
        "match": getattr(args, "match", "greedy"),
        "skip_start_s": getattr(args, "skip_start_s", 0.0),
        "setup": calib_setup(session, args.calib_log, app_frames),
    }
    return report


def calib_setup(session, calib_log, app_frames):
    """Conditions of this calibration, so tools.export can warn when a recording was made under others."""
    import platform

    header = {}
    with open(calib_log, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                if r.get("kind") == "header":
                    header = r
                    break
    flips = sorted(int(r["t_flip_ns"]) for r in app_frames.values())
    app_fps = (len(flips) - 1) / ((flips[-1] - flips[0]) / 1e9) if len(flips) > 1 and flips[-1] > flips[0] else None
    setup = session_setup(session)
    setup.pop("content_fps", None)  # the calibration window's own rate is below
    setup.update({"calib_app_fps": round(app_fps, 1) if app_fps else None,
                  "calib_max_fps": header.get("max_fps") or None, "calib_vsync": header.get("vsync"),
                  "computer": platform.node()})
    return setup


def main():
    ap = argparse.ArgumentParser(description="Analyze a recording of the calibration app.")
    ap.add_argument("--session", required=True)
    ap.add_argument("--calib-log", required=True)
    ap.add_argument("--time-source", choices=["present", "capture"], default="present")
    ap.add_argument("--max-input-latency-ms", type=float, default=50.0)
    ap.add_argument("--max-negative-latency-ms", type=float, default=0.0,
                    help="also match recorder presses stamped up to this much after the app saw them")
    ap.add_argument("--skip-start-s", type=float, default=0.0,
                    help="ignore the first N seconds of the recording (frames and inputs)")
    ap.add_argument("--match", choices=["greedy", "ordered"], default="greedy",
                    help="ordered: one-to-one, order-preserving pairing (use with --max-negative-latency-ms)")
    ap.add_argument("--out", default=None)
    ap.add_argument("--store", action=argparse.BooleanOptionalAction, default=True,
                    help="also keep a copy in calibration/, where tools.export finds it (default on)")
    args = ap.parse_args()
    report = analyze(args)
    out = Path(args.out) if args.out else Path(args.session) / "calibration_report.json"
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"report: {out}")
    if args.store:
        CALIBRATION_DIR.mkdir(parents=True, exist_ok=True)
        kept = CALIBRATION_DIR / f"calibration_report_{Path(args.session).name.replace('session_', '')}.json"
        kept.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"stored: {kept}")


if __name__ == "__main__":
    main()
