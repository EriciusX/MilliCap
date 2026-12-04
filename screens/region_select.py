"""Pick the part of the captured window to record, like a screenshot tool's box select.

select_region(image) shows one preview frame. Hover highlights the rectangle the
detector found under the cursor (the game canvas, a panel...); click picks it.
Or drag a box: its edges snap to the nearest strong image edge when you let go,
and the arrow keys nudge it one pixel (Shift resizes). Enter or a double click
confirms, Esc keeps the whole window. The box is returned in image pixels as
(x, y, w, h), relative to the captured area, so it follows the window when it moves.
"""
from typing import Optional, Tuple

MIN_SIZE = 16


def normalize_crop(box, area_w: int, area_h: int) -> Optional[Tuple[int, int, int, int]]:
    """Clip (x, y, w, h) to the area and round to even numbers (4:2:0 video), growing the box
    rather than cutting content. None when nothing usable is left."""
    if box is None:
        return None
    x, y, w, h = (int(round(v)) for v in box)
    x0, y0 = max(0, min(x, x + w)), max(0, min(y, y + h))
    x1, y1 = min(area_w, max(x, x + w)), min(area_h, max(y, y + h))
    x0, y0 = x0 // 2 * 2, y0 // 2 * 2
    x1, y1 = min(area_w, (x1 + 1) // 2 * 2), min(area_h, (y1 + 1) // 2 * 2)
    if x1 - x0 < MIN_SIZE or y1 - y0 < MIN_SIZE:
        return None
    return x0, y0, x1 - x0, y1 - y0


def _gray(image):
    import numpy as np

    if image.ndim == 2:
        return image.astype(np.float32)
    b, g, r = image[:, :, 0], image[:, :, 1], image[:, :, 2]
    return (0.114 * b + 0.587 * g + 0.299 * r).astype(np.float32)


MAG_RADIUS = 10  # source pixels shown on each side of the cursor
MAG_ZOOM = 8


def magnifier_patch(rgb, cx: int, cy: int, radius: int = MAG_RADIUS, zoom: int = MAG_ZOOM):
    """(2*radius+1)^2 source pixels around (cx, cy), enlarged `zoom` times without smoothing, as a PIL
    image. Pixels outside the picture are black. The centre pixel is the one under the cursor."""
    import numpy as np
    from PIL import Image

    h, w = rgb.shape[:2]
    n = 2 * radius + 1
    patch = np.zeros((n, n, 3), np.uint8)
    x0, y0 = cx - radius, cy - radius
    sx0, sy0, sx1, sy1 = max(0, x0), max(0, y0), min(w, x0 + n), min(h, y0 + n)
    if sx1 > sx0 and sy1 > sy0:
        patch[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = rgb[sy0:sy1, sx0:sx1, :3]
    return Image.fromarray(patch).resize((n * zoom, n * zoom), Image.NEAREST)


def find_candidates(image, min_frac: float = 0.02, max_frac: float = 0.98):
    """Rectangles that look like content areas (game canvas, panels): bounding boxes of
    closed outlines in the image's edges. Returns [(x, y, w, h)] largest first."""
    import cv2
    import numpy as np

    gray = _gray(image).astype(np.uint8)
    h, w = gray.shape
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 40, 120)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        x, y, bw, bh = x + 1, y + 1, bw - 2, bh - 2  # the dilated edge is 1 px thicker on each side
        frac = bw * bh / float(w * h)
        if bw < MIN_SIZE or bh < MIN_SIZE or frac < min_frac or frac > max_frac:
            continue
        boxes.append((x, y, bw, bh))
    boxes = [snap_box(image, b, radius=3) for b in boxes]  # land exactly on the content edge
    boxes.sort(key=lambda b: -b[2] * b[3])
    kept = []
    for b in boxes:
        if all(_iou(b, k) < 0.85 for k in kept):
            kept.append(b)
    return kept


def _iou(a, b):
    ax1, ay1, bx1, by1 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw, ih = min(ax1, bx1) - max(a[0], b[0]), min(ay1, by1) - max(a[1], b[1])
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    return inter / float(a[2] * a[3] + b[2] * b[3] - inter)


def candidate_at(candidates, x, y):
    """Smallest candidate containing the point, or None."""
    hit = [c for c in candidates if c[0] <= x < c[0] + c[2] and c[1] <= y < c[1] + c[3]]
    return min(hit, key=lambda c: c[2] * c[3]) if hit else None


def snap_box(image, box, radius: int = 6):
    """Move each edge of box (x, y, w, h) to the strongest image edge within `radius` px,
    measured along that edge. An edge with no clear nearby edge stays where it is."""
    import numpy as np

    gray = _gray(image)
    ih, iw = gray.shape
    x0, y0 = int(round(box[0])), int(round(box[1]))
    x1, y1 = int(round(box[0] + box[2])), int(round(box[1] + box[3]))

    def snap(pos, lo, hi, profile_fn, limit):
        best, best_score = pos, 0.0
        if pos <= 0 or pos >= limit:  # a box on the picture border stays there (a status bar nearby must not pull it in)
            return min(max(pos, 0), limit)
        cand = [p for p in range(max(1, pos - radius), min(limit - 1, pos + radius) + 1)]
        if not cand:
            return pos
        scores = np.array([profile_fn(p) for p in cand])
        floor = float(scores.mean() + 2 * scores.std()) if len(scores) > 3 else 0.0
        for p, sc in zip(cand, scores):
            if sc > best_score and sc >= max(floor, 8.0):
                best, best_score = p, sc
        if best == pos:  # no real edge nearby: sticking to the picture border keeps full-size boxes exact
            if pos <= radius:
                return 0
            if pos >= limit - radius:
                return limit
        return best

    ya, yb = max(0, y0), min(ih, y1)
    xa, xb = max(0, x0), min(iw, x1)
    if yb - ya >= 2 and xb - xa >= 2:
        col = lambda p: float(np.abs(gray[ya:yb, p] - gray[ya:yb, p - 1]).mean())
        row = lambda p: float(np.abs(gray[p, xa:xb] - gray[p - 1, xa:xb]).mean())
        x0, x1 = snap(x0, ya, yb, col, iw), snap(x1, ya, yb, col, iw)
        y0, y1 = snap(y0, xa, xb, row, ih), snap(y1, xa, xb, row, ih)
    return x0, y0, x1 - x0, y1 - y0


def crop_rect(rect, crop) -> Tuple[int, int, int, int]:
    """Screen rect (x0, y0, x1, y1) of `crop` (x, y, w, h) inside the captured area `rect`.
    A crop that no longer fits (the window shrank) is clipped to the area."""
    x0, y0, x1, y1 = rect
    if crop is None:
        return rect
    cx, cy, cw, ch = crop
    nx0 = min(x0 + cx, x1 - 2)
    ny0 = min(y0 + cy, y1 - 2)
    return nx0, ny0, min(x0 + cx + cw, x1), min(y0 + cy + ch, y1)


def select_region(image, initial=None, title: str = "Select the area to record") -> Optional[Tuple[int, int, int, int]]:
    """image: HxWx3/4 uint8 array in BGR(A). Returns (x, y, w, h) or None (whole window)."""
    import tkinter as tk

    import numpy as np
    from PIL import Image, ImageTk

    h, w = image.shape[:2]
    rgb = np.ascontiguousarray(image[:, :, 2::-1]) if image.shape[2] >= 3 else image

    root = tk.Tk()
    root.title(title)
    max_w, max_h = int(root.winfo_screenwidth() * 0.9), int(root.winfo_screenheight() * 0.85)
    scale = min(1.0, max_w / w, max_h / h)
    sw, sh = max(1, int(w * scale)), max(1, int(h * scale))
    photo = ImageTk.PhotoImage(Image.fromarray(rgb).resize((sw, sh)))

    canvas = tk.Canvas(root, width=sw, height=sh, highlightthickness=0, cursor="crosshair")
    canvas.pack()
    canvas.create_image(0, 0, anchor="nw", image=photo)
    mag_size = (2 * MAG_RADIUS + 1) * MAG_ZOOM
    mag_ref = {}  # keeps the PhotoImage alive; tkinter does not
    info = tk.Label(root, text="Drag a box.  Enter / double click = use it    Esc = whole window    "
                               "R = reset", anchor="w")
    info.pack(fill="x")

    try:
        candidates = find_candidates(image)
    except Exception:
        candidates = []  # no OpenCV or an odd image: manual drag still works
    state = {"start": None, "box": None, "result": None, "item": None, "shade": [], "hover": None,
             "hover_box": None, "dragged": False}
    if initial is not None:
        ix, iy, iw, ih = initial
        state["box"] = (ix * scale, iy * scale, (ix + iw) * scale, (iy + ih) * scale)

    def to_img(b):  # canvas box -> image (x, y, w, h)
        x0, y0, x1, y1 = min(b[0], b[2]), min(b[1], b[3]), max(b[0], b[2]), max(b[1], b[3])
        return x0 / scale, y0 / scale, (x1 - x0) / scale, (y1 - y0) / scale

    def from_img(b):  # image (x, y, w, h) -> canvas box
        return b[0] * scale, b[1] * scale, (b[0] + b[2]) * scale, (b[1] + b[3]) * scale

    def label():
        b = state["box"]
        if b is None:
            return "Hover to highlight an area and click it, or drag a box (the magnifier shows the exact pixel).  Esc = whole window"
        x, y, bw, bh = to_img(b)
        return (f"x={int(x)} y={int(y)}  {int(bw)} x {int(bh)} px    Enter / double click = use it    "
                "arrows = nudge, Shift+arrows = resize    R = reset    A = select all    Esc = whole window")

    def redraw():
        for item_id in state["shade"]:
            canvas.delete(item_id)
        state["shade"] = []
        if state["item"] is not None:
            canvas.delete(state["item"])
            state["item"] = None
        if state["hover"] is not None:
            canvas.delete(state["hover"])
            state["hover"] = None
        b = state["box"]
        if b is not None:
            x0, y0, x1, y1 = min(b[0], b[2]), min(b[1], b[3]), max(b[0], b[2]), max(b[1], b[3])
            for r in ((0, 0, sw, y0), (0, y1, sw, sh), (0, y0, x0, y1), (x1, y0, sw, y1)):
                state["shade"].append(canvas.create_rectangle(*r, fill="black", stipple="gray50", outline=""))
            state["item"] = canvas.create_rectangle(x0, y0, x1, y1, outline="#00ff00", width=2)
        elif state["hover_box"] is not None:
            hx0, hy0, hx1, hy1 = from_img(state["hover_box"])
            state["hover"] = canvas.create_rectangle(hx0, hy0, hx1, hy1, outline="#ffd400", width=2, dash=(6, 3))
        info.config(text=label())
        canvas.tag_raise("mag")

    def show_magnifier(e):
        """One magnifier, drawn as canvas items tagged "mag" and rebuilt on every move (a child
        widget moved with place() left stale copies behind)."""
        ix = min(max(int(e.x / scale), 0), w - 1)
        iy = min(max(int(e.y / scale), 0), h - 1)
        if mag_ref.get("key") != (ix, iy):
            mag_ref["img"] = ImageTk.PhotoImage(magnifier_patch(rgb, ix, iy))
            mag_ref["key"] = (ix, iy)
        mx, my = e.x + 24, e.y + 24
        if mx + mag_size + 4 > sw:
            mx = e.x - 24 - mag_size
        if my + mag_size + 24 > sh:
            my = e.y - 24 - mag_size - 20
        mx, my = max(0, mx), max(0, my)
        canvas.delete("mag")
        canvas.create_image(mx, my, anchor="nw", image=mag_ref["img"], tags="mag")
        c0 = MAG_RADIUS * MAG_ZOOM
        canvas.create_rectangle(mx, my, mx + mag_size, my + mag_size + 20, outline="#00ff00", tags="mag")
        canvas.create_rectangle(mx + c0, my + c0, mx + c0 + MAG_ZOOM, my + c0 + MAG_ZOOM, outline="#ff0040",
                                tags="mag")
        canvas.create_rectangle(mx, my + mag_size, mx + mag_size, my + mag_size + 20, fill="black", outline="",
                                tags="mag")
        canvas.create_text(mx + mag_size // 2, my + mag_size + 10, fill="#ffffff", text=f"x={ix} y={iy}",
                           tags="mag")
        canvas.tag_raise("mag")

    def press(e):
        state["start"] = (e.x, e.y)
        state["dragged"] = False

    def drag(e):
        show_magnifier(e)
        if state["start"] is None:
            return
        sx, sy = state["start"]
        if abs(e.x - sx) + abs(e.y - sy) > 4:
            state["dragged"] = True
        if state["dragged"]:
            state["box"] = (sx, sy, min(max(e.x, 0), sw), min(max(e.y, 0), sh))
            redraw()

    def release(e):
        if state["start"] is None:
            return
        if state["dragged"] and state["box"] is not None:
            try:  # let the edges settle on the nearest real image edge
                x, y, bw, bh = snap_box(image, to_img(state["box"]))
                state["box"] = from_img((x, y, bw, bh))
            except Exception:
                pass
        elif state["hover_box"] is not None:
            state["box"] = from_img(state["hover_box"])
        state["start"] = None
        redraw()

    def motion(e):
        show_magnifier(e)
        if state["start"] is not None or state["box"] is not None:
            return
        hb = candidate_at(candidates, e.x / scale, e.y / scale)
        if hb != state["hover_box"]:
            state["hover_box"] = hb
            redraw()

    def nudge(dx, dy, resize):
        def handler(_e=None):
            b = state["box"]
            if b is None:
                return
            x0, y0, x1, y1 = min(b[0], b[2]), min(b[1], b[3]), max(b[0], b[2]), max(b[1], b[3])
            dxs, dys = dx * scale, dy * scale
            state["box"] = (x0, y0, x1 + dxs, y1 + dys) if resize else (x0 + dxs, y0 + dys, x1 + dxs, y1 + dys)
            redraw()
        return handler

    def confirm(_e=None):
        b = state["box"]
        if b is not None:
            state["result"] = normalize_crop(to_img(b), w, h)
        root.destroy()

    def cancel(_e=None):
        state["result"] = None
        root.destroy()

    def select_all(_e=None):
        state["box"] = (0, 0, sw, sh)
        redraw()

    def reset(_e=None):
        state["box"] = None
        state["hover_box"] = None
        redraw()

    for key, (dx, dy) in {"Left": (-1, 0), "Right": (1, 0), "Up": (0, -1), "Down": (0, 1)}.items():
        root.bind(f"<{key}>", nudge(dx, dy, False))
        root.bind(f"<Shift-{key}>", nudge(dx, dy, True))
    canvas.bind("<Motion>", motion)
    canvas.bind("<Leave>", lambda _e: canvas.delete("mag"))
    canvas.bind("<ButtonRelease-1>", release)
    canvas.bind("<ButtonPress-1>", press)
    canvas.bind("<B1-Motion>", drag)
    canvas.bind("<Double-Button-1>", confirm)
    root.bind("<Return>", confirm)
    root.bind("<Escape>", cancel)
    root.bind("<r>", reset)
    root.bind("<a>", select_all)
    root.protocol("WM_DELETE_WINDOW", cancel)
    redraw()
    root.attributes("-topmost", True)
    root.focus_force()
    try:
        root.mainloop()
    finally:  # never leave a stray window behind, even after an error in a handler
        try:
            root.destroy()
        except Exception:
            pass
    return state["result"]
