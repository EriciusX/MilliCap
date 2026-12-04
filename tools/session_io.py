"""Reading a recorded session (raw layer).

Layout written by main.py:
  session_xxx/
    session_meta.yaml
    clock_sync.jsonl
    input/mouse_log.jsonl, input/keyboard_log.jsonl
    segments/segment_NNNNNN.{mkv,mp4,avi}
    segments/segment_NNNNNN.frames.jsonl   (line N <-> video frame N)
    segments/segment_NNNNNN.manifest.json

or packed by tools/pack_session.py (for sharing):
  session_xxx/
    session_meta.yaml
    video.mkv                (all segments joined; video_NNN.mkv if the size changed)
    session.mcap             frames, input, focus and clock sync as JSON messages

Both read the same through the functions below. In a packed session each video is
one segment and segment_frame_id is the frame's index in that video.

All times returned here are integers on one timeline (QPC ns). Sessions
recorded before t_ns existed fall back to the float *_ts_rel fields, which are
also mapped onto that timeline, so frames and events stay comparable.
"""
import json
from pathlib import Path
from typing import Dict, Iterator, List, Optional

import yaml

VIDEO_SUFFIXES = (".mkv", ".mp4", ".avi", ".mov")
PACK_FILE = "session.mcap"
PACK_VERSION = "1"

# Scan code -> action key, same order as config.py (w,a,s,d,space,ctrl,shift,1,2,3,r).
KEY_ORDER = ["w", "a", "s", "d", "space", "ctrl", "shift", "1", "2", "3", "r"]
SCAN_TO_KEY = {17: "w", 30: "a", 31: "s", 32: "d", 57: "space", 29: "ctrl", 42: "shift", 54: "shift",
               2: "1", 3: "2", 4: "3", 19: "r"}

# Interception flags
KEY_UP_FLAG = 0x01
MOUSE_MOVE_ABSOLUTE = 0x01
BTN_LEFT_DOWN, BTN_LEFT_UP = 0x001, 0x002
BTN_RIGHT_DOWN, BTN_RIGHT_UP = 0x004, 0x008
BTN_MIDDLE_DOWN = 0x010
BTN_X1_DOWN, BTN_X2_DOWN = 0x040, 0x100


def _read_jsonl(path: Path) -> List[Dict]:
    out = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                # A crash can leave a half-written last line.
                continue
    return out


def is_packed(session_dir) -> bool:
    return (Path(session_dir) / PACK_FILE).exists()


def _pack_messages(session_dir, topics: List[str]) -> Dict[str, List[Dict]]:
    """{topic: [records]} from a packed session, in file order per topic."""
    from mcap.reader import make_reader

    out = {t: [] for t in topics}
    with (Path(session_dir) / PACK_FILE).open("rb") as f:
        for _schema, channel, message in make_reader(f).iter_messages(topics=topics, log_time_order=False):
            out[channel.topic].append(json.loads(message.data))
    return out


def _pack_metadata(session_dir) -> Dict[str, Dict]:
    from mcap.reader import make_reader

    with (Path(session_dir) / PACK_FILE).open("rb") as f:
        return {m.name: dict(m.metadata) for m in make_reader(f).iter_metadata()}


def _jsonl_or_topic(session_dir, rel: str, topic: str) -> List[Dict]:
    if is_packed(session_dir):
        return _pack_messages(session_dir, [topic])[topic]
    return _read_jsonl(Path(session_dir) / rel)


def session_dirs(root, pattern: str = "session_*") -> List[Path]:
    """Session folders under root, flat (root/session_*) or grouped by game
    (root/<game>/session_*), sorted by name = start time. "packed" and "exports" are skipped."""
    root = Path(root)
    found = [p for p in root.glob(pattern) if p.is_dir()]
    for sub in root.iterdir() if root.is_dir() else []:
        if sub.is_dir() and sub.name not in ("packed", "exports") and not sub.match(pattern):
            found += [p for p in sub.glob(pattern) if p.is_dir()]
    return sorted(found, key=lambda p: p.name)


def find_sessions(root, pattern: str = "session_*") -> List[Path]:
    """Complete sessions (with session_meta.yaml) under root; root may itself be a session."""
    root = Path(root)
    if (root / "session_meta.yaml").exists():
        return [root]
    return [p for p in session_dirs(root, pattern) if (p / "session_meta.yaml").exists()]


def load_meta(session_dir: Path) -> Dict:
    p = Path(session_dir) / "session_meta.yaml"
    if not p.exists():
        return {}
    with p.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _t0(meta: Dict) -> int:
    return int(meta.get("session_t0_ns") or 0)


def frame_capture_ns(fr: Dict, t0: int) -> int:
    if fr.get("t_capture_start_ns") is not None:
        return int(fr["t_capture_start_ns"])
    return t0 + int(round(float(fr["capture_start_ts_rel"]) * 1e9))


def frame_time_ns(fr: Dict, t0: int, source: str = "present") -> int:
    """Time the frame represents. 'present' = DXGI present time when known."""
    if source == "present" and fr.get("present_qpc_ns"):
        return int(fr["present_qpc_ns"])
    return frame_capture_ns(fr, t0)


def event_ns(ev: Dict, t0: int) -> int:
    if ev.get("t_ns") is not None:
        return int(ev["t_ns"])
    return t0 + int(round(float(ev["ts_rel"]) * 1e9))


def find_video(segments_dir: Path, stem: str) -> Optional[Path]:
    for p in sorted(segments_dir.glob(f"{stem}.*")):
        if p.suffix.lower() in VIDEO_SUFFIXES and ".writing" not in p.name:
            return p
    return None


def _load_packed_segments(session_dir: Path) -> List[Dict]:
    videos = json.loads(_pack_metadata(session_dir)["videos"]["json"])
    frames = _pack_messages(session_dir, ["/frames"])["/frames"]
    by_video = {}
    for fr in frames:
        by_video.setdefault(fr["video"], []).append(fr)
    segs = []
    for v in videos:
        rows = sorted(by_video.get(v["stem"], []), key=lambda fr: int(fr["segment_frame_id"]))
        video = Path(session_dir) / v["video"]
        segs.append({"stem": v["stem"], "frames_path": Path(session_dir) / PACK_FILE, "frames": rows,
                     "video_path": video if video.exists() else None, "manifest": v})
    return segs


def load_segments(session_dir: Path) -> List[Dict]:
    if is_packed(session_dir):
        return _load_packed_segments(Path(session_dir))
    seg_dir = Path(session_dir) / "segments"
    segs = []
    for meta_path in sorted(seg_dir.glob("segment_*.frames.jsonl")):
        stem = meta_path.name[: -len(".frames.jsonl")]
        manifest_path = seg_dir / f"{stem}.manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else None
        segs.append(
            {
                "stem": stem,
                "frames_path": meta_path,
                "frames": _read_jsonl(meta_path),
                "video_path": find_video(seg_dir, stem),
                "manifest": manifest,
            }
        )
    # Unfinished segments (crash): keep them visible to the validator.
    for meta_path in sorted(seg_dir.glob("segment_*.frames.jsonl.writing")):
        stem = meta_path.name[: -len(".frames.jsonl.writing")]
        segs.append(
            {
                "stem": stem,
                "frames_path": meta_path,
                "frames": _read_jsonl(meta_path),
                "video_path": next(iter(sorted(seg_dir.glob(f"{stem}.writing.*"))), None),
                "manifest": None,
                "unfinished": True,
            }
        )
    segs.sort(key=lambda s: s["stem"])
    return segs


def load_events(session_dir: Path, t0: int) -> List[Dict]:
    if is_packed(session_dir):
        rows = [ev for t in _pack_messages(session_dir, ["/mouse", "/keyboard"]).values() for ev in t]
    else:
        rows = [ev for p in sorted((Path(session_dir) / "input").glob("*.jsonl")) for ev in _read_jsonl(p)]
    events = []
    for ev in rows:
        if ev.get("type") not in ("mouse", "keyboard"):
            continue
        ev["_t"] = event_ns(ev, t0)
        events.append(ev)
    events.sort(key=lambda e: (e["_t"], int(e.get("seq", 0))))
    return events


def load_unfocused(session_dir, t0: int = 0) -> List[tuple]:
    """(start_ns, end_ns) spans in which the recorded window was not in front, from
    input/focus_log.jsonl. Sessions without that file count as focused throughout."""
    rows = _jsonl_or_topic(session_dir, "input/focus_log.jsonl", "/focus")
    rows = sorted((r for r in rows if r.get("t_ns") is not None), key=lambda r: (int(r["t_ns"]), int(r.get("seq", 0))))
    spans, start = [], None
    for r in rows:
        t = int(r["t_ns"])
        if not r.get("focused") and start is None:
            start = t
        elif r.get("focused") and start is not None:
            spans.append((start, t))
            start = None
    if start is not None:
        spans.append((start, 1 << 62))  # still unfocused when the recording ended
    return spans


class UnfocusedMask:
    """Answers "does [a, b) touch an unfocused span (plus a margin on both sides)?"."""

    def __init__(self, spans: List[tuple], margin_ns: int = 0):
        self.spans = sorted(spans)
        self.margin = int(margin_ns)
        self._ends = [e + self.margin for _s, e in self.spans]

    def hits(self, a: int, b: int) -> bool:
        import bisect

        i = bisect.bisect_right(self._ends, a)  # first span that ends (with margin) after a
        return i < len(self.spans) and self.spans[i][0] - self.margin < b

    def __bool__(self):
        return bool(self.spans)


def load_session(session_dir) -> Dict:
    session_dir = Path(session_dir)
    meta = load_meta(session_dir)
    t0 = _t0(meta)
    segments = load_segments(session_dir)
    frames = []
    for seg in segments:
        for fr in seg["frames"]:
            fr["_seg"] = seg["stem"]
            fr["_t_capture"] = frame_capture_ns(fr, t0)
            frames.append(fr)
    return {
        "dir": session_dir,
        "meta": meta,
        "t0": t0,
        "segments": segments,
        "frames": frames,
        "events": load_events(session_dir, t0),
        "clock_sync": _jsonl_or_topic(session_dir, "clock_sync.jsonl", "/clock_sync"),
        "unfocused": load_unfocused(session_dir, t0),
    }


def iter_video_frames(video_path: Path, width: Optional[int] = None, height: Optional[int] = None) -> Iterator:
    """Decode a segment sequentially, yielding BGR arrays cropped to width x height
    (ffmpeg pads odd sizes to even for 4:2:0)."""
    import cv2

    cap = cv2.VideoCapture(str(video_path))
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if width and height:
                frame = frame[: int(height), : int(width)]
            yield frame
    finally:
        cap.release()
