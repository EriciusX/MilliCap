"""Pack a recorded session into a few files for sharing.

The recorder writes many small files on purpose (a crash loses at most the open
segment). For handing data to someone else that layout is awkward, so this
turns one session folder into:

  <out>/<session name>/
    session_meta.yaml   same file as in the recording (written last: its presence
                        means the pack is complete)
    video.mkv           all segments joined without re-encoding
                        (video_000.mkv, video_001.mkv, ... if the window size changed)
    session.mcap        mouse, keyboard, focus, per-frame timing, clock sync and the
                        session summary/manifests, zstd-compressed (MCAP, as in OWA/D2E)

tools.session_io reads a packed folder like a recorded one, so tools.export
and the validator work on either.

  python -m tools.pack_session recordings/session_xxx [more sessions] [--out DIR]
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.session_io import (  # noqa: E402
    PACK_FILE, PACK_VERSION, _read_jsonl, event_ns, frame_capture_ns, is_packed, load_meta, load_segments, _t0,
)

TOPICS = {"mouse_log.jsonl": "/mouse", "keyboard_log.jsonl": "/keyboard", "focus_log.jsonl": "/focus"}


def _runs(segments: List[Dict]) -> List[List[Dict]]:
    """Consecutive segments that can be joined into one video (same size and encoder)."""
    runs = []
    for seg in segments:
        man = seg["manifest"] or {}
        key = (man.get("width"), man.get("height"), json.dumps(man.get("encoder"), sort_keys=True),
               seg["video_path"].suffix.lower())
        if runs and runs[-1][0] == key:
            runs[-1][1].append(seg)
        else:
            runs.append((key, [seg]))
    return [r[1] for r in runs]


def _ffprobe(ffmpeg: str) -> Optional[str]:
    cand = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
    if cand.exists():
        return str(cand)
    return shutil.which("ffprobe")


def _count_packets(ffprobe: str, path: Path) -> Optional[int]:
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-count_packets",
                          "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True)
    try:
        return int(out.stdout.strip().split(",")[0])
    except ValueError:
        return None


def _join_videos(paths: List[Path], out: Path, ffmpeg: str):
    if len(paths) == 1:
        shutil.copyfile(paths[0], out)
        return
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        for p in paths:
            f.write("file '" + str(p.resolve()).replace("'", "'\\''") + "'\n")
        listing = f.name
    try:
        res = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                              "-i", listing, "-map", "0:v", "-c", "copy", str(out)], capture_output=True, text=True)
    finally:
        Path(listing).unlink(missing_ok=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg concat failed: {res.stderr.strip()}")


def _jdump(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def pack(session_dir: Path, out_root: Path, ffmpeg: str = "ffmpeg", overwrite: bool = False) -> Path:
    from mcap.writer import CompressionType, IndexType, Writer
    from screens.video_segment_writer import _sha256

    session_dir = Path(session_dir)
    if is_packed(session_dir):
        raise ValueError(f"{session_dir} is already packed")
    meta = load_meta(session_dir)
    if not meta:
        raise ValueError(f"{session_dir}: no session_meta.yaml")
    t0 = _t0(meta)
    segments = load_segments(session_dir)
    bad = [s["stem"] for s in segments if s.get("unfinished") or s["video_path"] is None]
    if bad:
        raise ValueError(f"{session_dir}: unfinished or missing segments {bad}; run the validator first")
    if not segments:
        raise ValueError(f"{session_dir}: no segments")
    if not (shutil.which(ffmpeg) or Path(ffmpeg).exists()):
        raise FileNotFoundError(f"ffmpeg not found at '{ffmpeg}'")

    dest = Path(out_root) / session_dir.name
    if dest.exists():
        if not overwrite:
            raise FileExistsError(f"{dest} exists (use --overwrite)")
        shutil.rmtree(dest)
    work = dest.with_name(dest.name + ".packing")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    runs = _runs(segments)
    probe = _ffprobe(ffmpeg)
    videos, frames = [], []
    for k, run in enumerate(runs):
        stem = "video" if len(runs) == 1 else f"video_{k:03d}"
        path = work / f"{stem}{run[0]['video_path'].suffix.lower()}"
        _join_videos([s["video_path"] for s in run], path, ffmpeg)
        n = 0
        for seg in run:
            for i, fr in enumerate(seg["frames"]):  # line i <-> video frame i of its segment
                fr = dict(fr, source_segment_id=fr.get("segment_id"), source_segment_frame_id=i,
                          segment_frame_id=n + i, video=stem)
                frames.append(fr)
            n += len(seg["frames"])
        if probe:
            got = _count_packets(probe, path)
            if got is not None and got != n:
                raise RuntimeError(f"{path.name}: {got} video frames after joining, expected {n}")
        man0 = run[0]["manifest"] or {}
        videos.append({"stem": stem, "video": path.name, "frame_count": n, "width": man0.get("width"),
                       "height": man0.get("height"), "nominal_fps": man0.get("nominal_fps"),
                       "encoder": man0.get("encoder"), "video_bytes": path.stat().st_size,
                       "video_sha256": _sha256(path), "source_segments": [s["manifest"] for s in run]})

    summary_path = session_dir / "session_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else None
    counts = {}
    with (work / PACK_FILE).open("wb") as f:
        # Chunk indexes only: per-message indexes would add 16 bytes per mouse event (~30% of the file).
        w = Writer(f, compression=CompressionType.ZSTD, index_types=IndexType.CHUNK | IndexType.METADATA)
        w.start(profile="", library="millicap pack_session")
        schema = w.register_schema(name="millicap.record", encoding="jsonschema", data=b"{}")

        def channel(topic):
            return w.register_channel(topic=topic, message_encoding="json", schema_id=schema)

        def add(ch, topic, t, rec, seq):
            t = max(0, int(t))
            w.add_message(channel_id=ch, log_time=t, publish_time=t, sequence=seq & 0xFFFFFFFF, data=_jdump(rec))
            counts[topic] = counts.get(topic, 0) + 1

        ch = channel("/frames")
        for i, fr in enumerate(frames):
            add(ch, "/frames", frame_capture_ns(fr, t0), fr, i)
        inp = session_dir / "input"
        for p in sorted(inp.glob("*.jsonl")):
            topic = TOPICS.get(p.name, "/input/" + p.name[: -len(".jsonl")])
            ch = channel(topic)
            for i, ev in enumerate(_read_jsonl(p)):
                t = ev["t_ns"] if ev.get("t_ns") is not None else event_ns(ev, t0) if "ts_rel" in ev else t0
                add(ch, topic, t, ev, int(ev.get("seq", i)))
        ch = channel("/clock_sync")
        for i, row in enumerate(_read_jsonl(session_dir / "clock_sync.jsonl")):
            add(ch, "/clock_sync", row.get("qpc_ns") or 0, row, i)

        w.add_metadata("millicap_pack", {"version": PACK_VERSION, "source": session_dir.name,
                                          "counts": json.dumps(counts)})
        w.add_metadata("session_meta", {"json": json.dumps(meta, ensure_ascii=False, default=str)})
        w.add_metadata("videos", {"json": json.dumps(videos, ensure_ascii=False)})
        if summary is not None:
            w.add_metadata("session_summary", {"json": json.dumps(summary, ensure_ascii=False)})
        w.finish()

    shutil.copyfile(session_dir / "session_meta.yaml", work / "session_meta.yaml")
    work.rename(dest)
    return dest


def build_parser():
    p = argparse.ArgumentParser(description="Pack recorded sessions into video + session.mcap for sharing.")
    p.add_argument("sessions", nargs="+", help="session folders")
    p.add_argument("--out", default=None, help="output folder (default: <recordings>/packed[/<game>])")
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--overwrite", action="store_true")
    return p


def default_out(session_dir: Path) -> Path:
    """<recordings>/packed, keeping the game folder: recordings/osu/session_x -> recordings/packed/osu."""
    session_dir = Path(session_dir).resolve()
    game = load_meta(session_dir).get("game")
    if game and session_dir.parent.name == game:
        return session_dir.parent.parent / "packed" / game
    return session_dir.parent / "packed"


def _size_mb(path: Path) -> float:
    return sum(p.stat().st_size for p in Path(path).rglob("*") if p.is_file()) / 1e6


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    failed = 0
    for s in args.sessions:
        s = Path(s)
        out = Path(args.out) if args.out else default_out(s)
        try:
            dest = pack(s, out, ffmpeg=args.ffmpeg, overwrite=args.overwrite)
        except Exception as exc:
            print(f"[FAIL] {s.name}: {exc}", flush=True)
            failed += 1
            continue
        n_files = sum(1 for p in dest.iterdir() if p.is_file())
        print(f"[PASS] {s.name}: {sum(1 for p in s.rglob('*') if p.is_file())} files, {_size_mb(s):.1f} MB -> "
              f"{n_files} files, {_size_mb(dest):.1f} MB in {dest}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
