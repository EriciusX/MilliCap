"""Helpers the GUI runs in a child process (the box selector has its own Tk root).

  python -m ui.capture_tool snapshot --hwnd N --out preview.png
  python -m ui.capture_tool select   --hwnd N [--crop x,y,w,h]
  (--monitor N instead of --hwnd: a whole monitor, numbered from 1)

Both grab one frame of the window's client area with WGC. `select` then opens the
box selector and prints one JSON line: {"crop": [x, y, w, h] | null, "size": [w, h]}.
"""
import argparse
import json
import sys
import time

import numpy as np


def grab(hwnd, timeout_s: float = 5.0, monitor=None):
    from screens.screen import _set_dpi_awareness, get_window_rect
    from screens.wgc_source import WgcSource
    from utils.display_info import monitor_rect

    _set_dpi_awareness()
    src = WgcSource(hwnd, cursor_capture=False, monitor_index=monitor)
    src.set_region(monitor_rect(monitor) if monitor else get_window_rect(hwnd, "client"))
    src.start()
    try:
        deadline = time.perf_counter() + timeout_s
        while time.perf_counter() < deadline:
            img, _ = src.screenshot_ex()
            if img is not None:
                return img
            time.sleep(0.03)
    finally:
        src.stop()
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["snapshot", "select"])
    target = ap.add_mutually_exclusive_group(required=True)
    target.add_argument("--hwnd", type=int)
    target.add_argument("--monitor", type=int, help="whole monitor, numbered from 1")
    ap.add_argument("--out", default=None)
    ap.add_argument("--crop", default=None)
    args = ap.parse_args()

    img = grab(args.hwnd, monitor=args.monitor)
    if img is None:
        print(json.dumps({"error": "no frame from the window (minimized or closed?)"}), flush=True)
        return 1
    h, w = img.shape[:2]
    if args.mode == "snapshot":
        from PIL import Image

        Image.fromarray(np.ascontiguousarray(img[:, :, 2::-1])).save(args.out)
        print(json.dumps({"size": [w, h]}), flush=True)
        return 0

    from screens.region_select import select_region

    initial = [int(v) for v in args.crop.split(",")] if args.crop else None
    crop = select_region(img, initial)
    print(json.dumps({"crop": list(crop) if crop else None, "size": [w, h]}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
