"""Offline end-to-end test: synthetic session -> tools.export -> validate (L0 + L1).

Run from the repo root:  python -m tests.test_pipeline
Needs ffmpeg, numpy, opencv-python, pyyaml, pillow (no Windows APIs).
"""
import json
import sys
import tempfile
from pathlib import Path

from tests.synthetic_session import make_session
from tools import align, export, validate_session
from tools.session_io import SCAN_TO_KEY


def run(argv, mod):
    return mod.build_parser().parse_args(argv)


def rows(out):
    return [json.loads(l) for l in (Path(out) / "steps.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="millicap_test_"))
    sess = tmp / "session_test"
    make_session(sess)
    failures = []

    # Export with both pairings, then L0 + L1 must pass.
    for window in ("next", "prev"):
        out = tmp / f"exp_{window}"
        export.export(run(["--session", str(sess), "--out", str(out), "--window", window,
                           "--time-source", "capture"], export))
        rep = validate_session.validate(run(["--session", str(sess), "--export", str(out)], validate_session))
        bad = [c for c in rep.checks if c["status"] == "fail"]
        print(window, "fails:", bad)
        failures += bad

    # Images and filters.
    out = tmp / "exp_images"
    export.export(run(["--session", str(sess), "--out", str(out), "--time-source", "capture", "--images",
                       "--size", "80x45", "--devices", "keyboard"], export))
    r = rows(out)
    n_png = len(list((out / "frames").glob("*.png")))
    only_kb = all(e["type"] == "keyboard" for x in r for e in x["events"])
    print("images:", n_png, "keyboard only:", only_kb)
    if n_png != len({x["frame_id"] for x in r}) or not only_kb:
        failures.append({"name": "images_or_device_filter", "png": n_png, "keyboard_only": only_kb})
    rep = validate_session.validate(run(["--session", str(sess), "--export", str(out)], validate_session))
    failures += [c for c in rep.checks if c["status"] == "fail" and c["name"].startswith("l1_")]

    # Pairing semantics: the tap of key "3" between T_10 and T_11 must be in step 10 with
    # --window next and in step 11 with --window prev, and nowhere else.
    sc3 = next(sc for sc, name in SCAN_TO_KEY.items() if name == "3")

    def frames_with_tap(out):
        return [x["frame_id"] for x in rows(out)
                if any(e["type"] == "keyboard" and int(e.get("scan_code", -1)) == sc3 for e in x["events"])]

    nxt, prv = frames_with_tap(tmp / "exp_next"), frames_with_tap(tmp / "exp_prev")
    print("frames with the tap: next ->", nxt, " prev ->", prv)
    if nxt != [10] or prv != [11]:
        failures.append({"name": "pairing_semantics", "next": nxt, "prev": prv})

    # Negative test: removing or moving an event must be caught by L1.
    victim = tmp / "exp_next"
    r = rows(victim)
    k = next(i for i, x in enumerate(r) if len(x["events"]) >= 2)
    r[k]["events"].pop(0)
    r[k + 1]["events"].append(dict(r[k]["events"][0]))
    (victim / "steps.jsonl").write_text("".join(json.dumps(x) + "\n" for x in r), encoding="utf-8")
    rep = validate_session.validate(run(["--session", str(sess), "--export", str(victim)], validate_session))
    caught = {c["name"] for c in rep.checks if c["status"] == "fail"}
    print("corruption caught by:", sorted(caught))
    if not {"l1_events_conserved", "l1_events_in_window"} <= caught:
        failures.append({"name": "negative_test_not_caught", "caught": sorted(caught)})

    # Offset resolution: manual > calibration report > refresh-rate estimate > none.
    rep_path = tmp / "calibration_report.json"
    rep_path.write_text('{"recommended_offset_ms": -6.4}')
    wgc = {"capture_backend": "wgc", "display_refresh_hz": 180}
    got = {
        "auto_180hz": align.resolve_offset_ms({"meta": wgc}),
        "auto_60hz": align.resolve_offset_ms({"meta": {"capture_backend": "wgc", "display_refresh_hz": 60}}),
        "no_meta": align.resolve_offset_ms({"meta": {}}),
        "calibration": align.resolve_offset_ms({"meta": wgc}, "auto", str(rep_path)),
        "manual": align.resolve_offset_ms({"meta": wgc}, "0", str(rep_path)),
    }
    print("offsets:", got)
    want = {"auto_180hz": (-(1000 / 180 + 1.15), "refresh_rate"), "auto_60hz": (-(1000 / 60 + 1.15), "refresh_rate"),
            "calibration": (-6.4, "calibration"), "manual": (0.0, "manual")}
    for k, (v, src) in want.items():
        if abs(got[k][0] - v) > 1e-9 or got[k][1] != src:
            failures.append({"name": f"offset_{k}", "got": got[k], "want": (v, src)})
    if got["no_meta"][0] != 0.0:
        failures.append({"name": "offset_no_meta", "got": got["no_meta"]})

    # Calibration lookup: the newest report measured at the recording's refresh rate and backend.
    cal_dir = tmp / "calibration"
    cal_dir.mkdir()
    sess_d = {"meta": {"capture_backend": "wgc", "display_refresh_hz": 180, "fps": 60}, "frames": [], "t0": 0}
    none_path, none_warn = align.find_calibration(sess_d, cal_dir)
    (cal_dir / "calibration_report_a.json").write_text(json.dumps(
        {"recommended_offset_ms": -6.9, "setup": {"display_refresh_hz": 180.0, "capture_backend": "wgc"}}))
    (cal_dir / "calibration_report_b.json").write_text(json.dumps(
        {"recommended_offset_ms": -9.0, "setup": {"display_refresh_hz": 144.0, "capture_backend": "wgc"}}))
    hit, _ = align.find_calibration(sess_d, cal_dir)
    sess_d["meta"]["display_refresh_hz"] = 60
    miss, miss_warn = align.find_calibration(sess_d, cal_dir)
    print("calibration lookup:", none_path, hit and hit.name, miss, miss_warn)
    if none_path or not none_warn or not hit or hit.name != "calibration_report_a.json" or miss or not miss_warn:
        failures.append({"name": "find_calibration", "hit": str(hit), "miss": str(miss)})

    print("RESULT:", "OK" if not failures else f"{len(failures)} failure(s): {failures}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
