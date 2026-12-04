"""Calibration target for measuring recorder accuracy (validation V1).

Run this window, record it with main.py (screen.window_title: "MilliCap Calibration"),
tap keys / click (do not hold keys down) for a few minutes, then quit with ESC
and run analyze_calibration.py.

Every rendered frame shows a code strip with its frame counter and the number
of inputs seen so far, and logs (frame idx, QPC time before/after flip). Every
key press / mouse button press is logged with the QPC time it was received.
Because the recorder and this app run on the same machine, perf_counter_ns()
is the same clock on both sides, so the analysis gets ground truth for:
  - frame timestamp error  (recorded frame time vs. when this frame was drawn)
  - input timestamp error  (recorder event time vs. when this app received it)
  - end-to-end pairing     (which recorded frame first shows each input)

It also logs "clock" rows pairing perf_counter_ns with the precise UTC time
(GetSystemTimePreciseAsFileTime on Windows), so recorders that stamp with the
wall clock (e.g. ocap, time.time_ns) can be mapped onto the same QPC timeline
(see ocap_to_session.py).

Usage:  python -m tools.calibration.calib_app --out calib_log.jsonl [--vsync] [--max-fps 500]
"""
import argparse
import json
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.calibration.layout import CELL, GAP, MARKER_W, N_BITS, ORIGIN, STRIP_H, encode  # noqa: E402

WINDOW_TITLE = "MilliCap Calibration"
GREEN = (0, 255, 0)


def _precise_utc_ns():
    """(utc_ns, source). Windows: GetSystemTimePreciseAsFileTime (sub-microsecond), independent of
    the Python version (time.time_ns() is only ~1-16 ms precise on Windows before Python 3.13)."""
    if sys.platform == "win32":
        import ctypes

        ft = ctypes.c_ulonglong(0)
        ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime(ctypes.byref(ft))
        return (ft.value - 116444736000000000) * 100, "precise"
    return time.time_ns(), "time_ns"


def clock_row():
    """One QPC <-> UTC pair, bracketed by two QPC reads."""
    q0 = time.perf_counter_ns()
    utc, src = _precise_utc_ns()
    q1 = time.perf_counter_ns()
    return {"kind": "clock", "qpc_before_ns": q0, "qpc_after_ns": q1, "utc_ns": utc, "utc_source": src}


CLOCK_EVERY_NS = 500_000_000


def draw_strip(screen, pygame, frame_idx, input_count):
    x0, y0 = ORIGIN
    pygame.draw.rect(screen, GREEN, (x0, y0, MARKER_W, STRIP_H))
    cx = x0 + MARKER_W + GAP
    for row, bits in enumerate(encode(frame_idx, input_count)):
        for i, b in enumerate(bits):
            c = (255, 255, 255) if b else (0, 0, 0)
            pygame.draw.rect(screen, c, (cx + i * CELL, y0 + row * CELL, CELL, CELL))
    rx = cx + N_BITS * CELL + GAP
    pygame.draw.rect(screen, GREEN, (rx, y0, MARKER_W, STRIP_H))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="calib_log.jsonl")
    ap.add_argument("--size", default="960x540")
    ap.add_argument("--vsync", action="store_true", help="present at display refresh")
    ap.add_argument("--max-fps", type=float, default=0, help="0 = uncapped (finest timing)")
    ap.add_argument("--duration-s", type=float, default=0, help="auto quit after N seconds (0 = ESC)")
    args = ap.parse_args()

    import pygame

    pygame.init()
    w, h = (int(v) for v in args.size.lower().split("x"))
    flags = pygame.SCALED if args.vsync else 0
    try:
        screen = pygame.display.set_mode((w, h), flags, vsync=1 if args.vsync else 0)
    except Exception:
        screen = pygame.display.set_mode((w, h))
    pygame.display.set_caption(WINDOW_TITLE)
    try:
        pygame.key.stop_text_input()  # keep the IME from swallowing key presses
    except Exception:
        pass
    font = pygame.font.SysFont(None, 28)

    out = Path(args.out)
    log = out.open("w", encoding="utf-8")
    log.write(json.dumps({"kind": "header", "t_ns": time.perf_counter_ns(), "size": [w, h],
                          "vsync": args.vsync, "max_fps": args.max_fps}) + "\n")
    buf = []
    frame_idx = 0
    input_count = 0
    n_keys = n_clicks = 0
    t_start = time.perf_counter_ns()
    min_dt = int(1e9 / args.max_fps) if args.max_fps > 0 else 0
    last_flip = 0
    buf.append(clock_row())
    last_clock = time.perf_counter_ns()
    running = True
    while running:
        for ev in pygame.event.get():
            t_ev = time.perf_counter_ns()
            if ev.type == pygame.QUIT:
                running = False
            elif ev.type == pygame.KEYDOWN:
                if ev.key == pygame.K_ESCAPE:
                    running = False
                    continue
                input_count += 1
                n_keys += 1
                buf.append({"kind": "input", "t_ns": t_ev, "device": "keyboard", "scancode": ev.scancode,
                            "input_count": input_count})
            elif ev.type == pygame.MOUSEBUTTONDOWN and ev.button in (1, 2, 3):
                input_count += 1
                n_clicks += 1
                buf.append({"kind": "input", "t_ns": t_ev, "device": "mouse", "button": ev.button,
                            "input_count": input_count})

        screen.fill((40, 40, 40))
        draw_strip(screen, pygame, frame_idx, input_count)
        flash = (255, 255, 255) if input_count % 2 else (0, 0, 0)
        pygame.draw.rect(screen, flash, (ORIGIN[0], ORIGIN[1] + STRIP_H + 30, 200, 200))
        txt = font.render(f"frame {frame_idx}  keys {n_keys}  clicks {n_clicks}  (ESC to quit)", True, (200, 200, 200))
        screen.blit(txt, (ORIGIN[0] + 230, ORIGIN[1] + STRIP_H + 30))

        if min_dt:
            while time.perf_counter_ns() - last_flip < min_dt:
                pass
        t_draw = time.perf_counter_ns()
        pygame.display.flip()
        t_flip = time.perf_counter_ns()
        last_flip = t_flip
        buf.append({"kind": "frame", "idx": frame_idx, "t_draw_ns": t_draw, "t_flip_ns": t_flip,
                    "input_count": input_count})
        frame_idx += 1
        if t_flip - last_clock >= CLOCK_EVERY_NS:
            buf.append(clock_row())
            last_clock = t_flip
        if len(buf) >= 2000:
            log.write("".join(json.dumps(r) + "\n" for r in buf))
            buf.clear()
        if args.duration_s and (t_flip - t_start) > args.duration_s * 1e9:
            running = False

    buf.append(clock_row())
    log.write("".join(json.dumps(r) + "\n" for r in buf))
    log.close()
    pygame.quit()
    print(f"wrote {out} ({frame_idx} frames, {input_count} inputs)")


if __name__ == "__main__":
    main()
