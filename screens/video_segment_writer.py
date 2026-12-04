import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, Optional

import numpy as np
from PIL import Image


def _sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _to_array(image, want: str = "bgr"):
    """PIL / ndarray -> HxWx3 uint8 in 'bgr' or 'rgb' order."""
    if isinstance(image, Image.Image):
        if image.mode != "RGB":
            image = image.convert("RGB")
        arr = np.asarray(image)
        return arr[:, :, ::-1] if want == "bgr" else arr
    arr = np.asarray(image)
    if arr.ndim == 2:
        arr = np.repeat(arr[:, :, None], 3, axis=2)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, :3]
    return arr


class _SegmentWriterBase:
    """Shared segment bookkeeping.

    One segment = one video file + one `<stem>.frames.jsonl` (line N describes
    video frame N) + one `<stem>.manifest.json` written when the segment closes.
    Real timestamps live only in the jsonl; the container frame rate is nominal.
    """

    backend = "base"

    def __init__(
        self,
        segments_dir: str,
        fps: float = 20.0,
        segment_seconds: float = 300.0,
        segment_frames: int = 0,
        container: str = "mp4",
        strict_mode: bool = True,
        hash_segments: bool = True,
    ):
        self.segments_dir = Path(segments_dir)
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self.fps = max(0.1, float(fps))
        self.segment_seconds = max(1.0, float(segment_seconds))
        self.segment_frames = max(0, int(segment_frames or 0))
        self.container = str(container or "mp4").lstrip(".")
        self.strict_mode = bool(strict_mode)
        self.hash_segments = bool(hash_segments)

        self._open = False
        self._meta_file = None
        self._segment_id = 0
        self._segment_frame_id = 0
        self._segment_start_ns: Optional[int] = None
        self._width: Optional[int] = None
        self._height: Optional[int] = None
        self._video_tmp_path: Optional[Path] = None
        self._meta_tmp_path: Optional[Path] = None
        self._video_final_path: Optional[Path] = None
        self._meta_final_path: Optional[Path] = None
        self._seg_summary: Dict = {}

        self._stats = {
            "segments_written": 0,
            "frames_written": 0,
            "avg_write_ms": 0.0,
            "max_write_ms": 0.0,
            "io_error_count": 0,
            "last_error": None,
            "current_segment_id": None,
            "writer_backend": self.backend,
        }
        self._write_ms_total = 0.0

    @property
    def current_segment_id(self):
        return self._segment_id if self._open else None

    # --- backend hooks -------------------------------------------------
    def _backend_open(self, width: int, height: int):
        raise NotImplementedError

    def _backend_write(self, image):
        raise NotImplementedError

    def _backend_close(self):
        raise NotImplementedError

    def _encoder_info(self) -> Dict:
        return {"backend": self.backend}

    # --- segment lifecycle --------------------------------------------
    def _open_segment(self, width: int, height: int, t_ns: int):
        self._segment_id += 1
        self._segment_frame_id = 0
        self._segment_start_ns = int(t_ns)
        self._width = int(width)
        self._height = int(height)

        stem = f"segment_{self._segment_id:06d}"
        self._video_final_path = self.segments_dir / f"{stem}.{self.container}"
        self._meta_final_path = self.segments_dir / f"{stem}.frames.jsonl"
        self._video_tmp_path = self.segments_dir / f"{stem}.writing.{self.container}"
        self._meta_tmp_path = self.segments_dir / f"{stem}.frames.jsonl.writing"

        self._backend_open(self._width, self._height)
        self._meta_file = self._meta_tmp_path.open("a", encoding="utf-8")
        self._open = True
        self._seg_summary = {
            "first_global_frame_id": None,
            "last_global_frame_id": None,
            "first_t_ns": None,
            "last_t_ns": None,
            "duplicate_frames": 0,
            "duplicate_ticks_skipped": 0,
            "gap_ticks": 0,
            "dropped_frames": 0,
        }
        self._stats["current_segment_id"] = self._segment_id

    def _close_segment(self):
        if not self._open:
            return
        self._open = False
        self._backend_close()

        if self._meta_file is not None:
            self._meta_file.flush()
            self._meta_file.close()
            self._meta_file = None

        if self._video_tmp_path and self._video_final_path and self._video_tmp_path.exists():
            self._video_tmp_path.replace(self._video_final_path)
        if self._meta_tmp_path and self._meta_final_path and self._meta_tmp_path.exists():
            self._meta_tmp_path.replace(self._meta_final_path)

        manifest = {
            "segment_id": self._segment_id,
            "video": self._video_final_path.name,
            "frames_jsonl": self._meta_final_path.name,
            "frame_count": self._segment_frame_id,
            "width": self._width,
            "height": self._height,
            "nominal_fps": self.fps,
            "encoder": self._encoder_info(),
            **self._seg_summary,
        }
        if self._video_final_path.exists():
            manifest["video_bytes"] = self._video_final_path.stat().st_size
            if self.hash_segments:
                manifest["video_sha256"] = _sha256(self._video_final_path)
        manifest_path = self.segments_dir / f"segment_{self._segment_id:06d}.manifest.json"
        with manifest_path.open("w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        self._stats["segments_written"] += 1
        self._stats["current_segment_id"] = None

    def _needs_new_segment(self, width: int, height: int, t_ns: int) -> bool:
        if not self._open or self._segment_start_ns is None:
            return True
        if width != self._width or height != self._height:
            return True
        if self.segment_frames > 0:
            return self._segment_frame_id >= self.segment_frames
        return (t_ns - self._segment_start_ns) >= self.segment_seconds * 1e9

    def write(self, item: Dict) -> Dict:
        try:
            image = item.pop("image")
            if isinstance(image, Image.Image):
                width, height = image.size
            else:
                height, width = int(np.asarray(image).shape[0]), int(np.asarray(image).shape[1])

            t_ns = item.get("t_capture_start_ns")
            if t_ns is None:
                t_ns = int(float(item["capture_start_ts_rel"]) * 1e9)

            if self._needs_new_segment(width, height, int(t_ns)):
                self._close_segment()
                self._open_segment(width, height, int(t_ns))

            write_start = time.perf_counter()
            self._backend_write(image)
            write_ms = (time.perf_counter() - write_start) * 1000.0

            meta = dict(item)
            meta.update(
                {
                    "segment_id": int(self._segment_id),
                    "segment_frame_id": int(self._segment_frame_id),
                    "width": int(width),
                    "height": int(height),
                    "write_ms": write_ms,
                }
            )
            self._meta_file.write(json.dumps(meta, ensure_ascii=False))
            self._meta_file.write("\n")
            self._meta_file.flush()

            s = self._seg_summary
            gid = meta.get("global_frame_id")
            if s["first_global_frame_id"] is None:
                s["first_global_frame_id"] = gid
                s["first_t_ns"] = int(t_ns)
            s["last_global_frame_id"] = gid
            s["last_t_ns"] = int(t_ns)
            if meta.get("is_new_frame") is False:
                s["duplicate_frames"] += 1
            s["duplicate_ticks_skipped"] += int(meta.get("dup_ticks_before") or 0)
            s["gap_ticks"] += int(meta.get("gap_ticks_before") or 0)
            s["dropped_frames"] += int(meta.get("dropped_before") or 0)

            self._segment_frame_id += 1
            self._stats["frames_written"] += 1
            self._write_ms_total += write_ms
            self._stats["avg_write_ms"] = self._write_ms_total / max(1, self._stats["frames_written"])
            self._stats["max_write_ms"] = max(float(self._stats["max_write_ms"]), write_ms)
            return meta
        except Exception as exc:
            self._stats["io_error_count"] += 1
            self._stats["last_error"] = str(exc)
            raise

    def close(self):
        self._close_segment()

    def stats(self) -> Dict:
        out = dict(self._stats)
        out["current_segment_id"] = self.current_segment_id
        return out


class SegmentVideoWriter(_SegmentWriterBase):
    """OpenCV VideoWriter backend (kept for machines without ffmpeg)."""

    backend = "opencv"

    def __init__(self, segments_dir: str, fps: float = 20.0, segment_seconds: float = 300.0,
                 container: str = "mp4", codec: str = "mp4v", strict_mode: bool = True,
                 segment_frames: int = 0, hash_segments: bool = True):
        super().__init__(segments_dir, fps, segment_seconds, segment_frames, container, strict_mode, hash_segments)
        self.codec = str(codec or "mp4v")
        self._cv2 = None
        self._video_writer = None

    def _load_cv2(self):
        if self._cv2 is None:
            import cv2

            self._cv2 = cv2
        return self._cv2

    def _backend_open(self, width, height):
        cv2 = self._load_cv2()
        fourcc = cv2.VideoWriter_fourcc(*self.codec)
        self._video_writer = cv2.VideoWriter(str(self._video_tmp_path), fourcc, self.fps, (width, height))
        if not self._video_writer.isOpened():
            self._video_writer = None
            raise RuntimeError(f"failed to open video writer: {self._video_tmp_path}")

    def _backend_write(self, image):
        self._video_writer.write(np.ascontiguousarray(_to_array(image, "bgr")))

    def _backend_close(self):
        if self._video_writer is not None:
            self._video_writer.release()
            self._video_writer = None

    def _encoder_info(self):
        return {"backend": self.backend, "codec": self.codec}


class FfmpegSegmentWriter(_SegmentWriterBase):
    """Pipes raw RGB frames into an ffmpeg process per segment.

    Frames are never dropped or duplicated by ffmpeg (constant-rate rawvideo in,
    one packet out per frame); validate_session.py checks the decoded count
    against the jsonl anyway. Use mkv or fragmented mp4 so a crash only loses
    the last few seconds of the open segment.
    """

    backend = "ffmpeg"

    def __init__(self, segments_dir: str, fps: float = 20.0, segment_seconds: float = 300.0,
                 segment_frames: int = 0, container: str = "mkv", strict_mode: bool = True,
                 hash_segments: bool = True, ffmpeg_path: str = "ffmpeg", encoder: str = "libx264",
                 quality: int = 18, preset: Optional[str] = None, gop: Optional[int] = None,
                 pix_fmt: str = "yuv420p"):
        super().__init__(segments_dir, fps, segment_seconds, segment_frames, container, strict_mode, hash_segments)
        self.ffmpeg_path = ffmpeg_path or "ffmpeg"
        self.encoder = encoder or "libx264"
        self.quality = int(quality)
        self.preset = preset
        self.gop = int(gop) if gop else max(1, int(round(self.fps)))
        self.pix_fmt = pix_fmt or "yuv420p"
        self._proc: Optional[subprocess.Popen] = None
        self._log_file = None
        self._log_path: Optional[Path] = None
        self._in_pix_fmt = "rgb24"
        self._next_in_pix_fmt = "rgb24"

    @staticmethod
    def _is_bgra(image) -> bool:
        return isinstance(image, np.ndarray) and image.ndim == 3 and image.shape[2] == 4

    def write(self, item: Dict) -> Dict:
        # BGRA arrays (WGC) go to ffmpeg as-is; PIL / 3-channel images as rgb24.
        self._next_in_pix_fmt = "bgra" if self._is_bgra(item.get("image")) else "rgb24"
        return super().write(item)

    def _codec_args(self):
        enc = self.encoder
        if enc in ("libx264", "libx265"):
            return ["-c:v", enc, "-preset", self.preset or "veryfast", "-crf", str(self.quality),
                    "-g", str(self.gop), "-pix_fmt", self.pix_fmt]
        if enc.endswith("_nvenc"):
            return ["-c:v", enc, "-preset", self.preset or "p4", "-rc", "vbr", "-cq", str(self.quality),
                    "-b:v", "0", "-g", str(self.gop), "-pix_fmt", self.pix_fmt]
        if enc == "ffv1":
            return ["-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "bgr0"]
        return ["-c:v", enc, "-g", str(self.gop), "-pix_fmt", self.pix_fmt]

    def _format_args(self):
        if self.container == "mp4":
            return ["-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", "mp4"]
        if self.container == "mkv":
            return ["-f", "matroska"]
        return []

    def _backend_open(self, width, height):
        filters = []
        if self.encoder != "ffv1" and (self.pix_fmt.startswith("yuv420") or self.pix_fmt.startswith("nv12")):
            # 4:2:0 needs even dimensions; pad, export crops back to width/height.
            filters = ["-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2"]
        self._in_pix_fmt = self._next_in_pix_fmt
        cmd = [
            self.ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", self._in_pix_fmt, "-s", f"{width}x{height}", "-r", f"{self.fps:g}",
            "-i", "-", "-an", *filters, *self._codec_args(), *self._format_args(),
            str(self._video_tmp_path),
        ]
        self._log_path = self.segments_dir / f"segment_{self._segment_id:06d}.ffmpeg.log"
        self._log_file = self._log_path.open("w", encoding="utf-8")
        self._log_file.write(" ".join(cmd) + "\n")
        self._log_file.flush()
        # CREATE_NO_WINDOW: started from the desktop app the recorder has no console, and ffmpeg
        # would otherwise open an empty terminal window for every segment.
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self._log_file,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _log_tail(self) -> str:
        try:
            return self._log_path.read_text(encoding="utf-8", errors="replace")[-500:]
        except Exception:
            return ""

    def _backend_write(self, image):
        if self._in_pix_fmt == "bgra":
            arr = np.ascontiguousarray(image) if self._is_bgra(image) else np.dstack(
                [_to_array(image, "bgr"), np.full(np.asarray(image).shape[:2], 255, np.uint8)])
        else:
            arr = np.ascontiguousarray(_to_array(image, "rgb"))
        try:
            # memoryview avoids a tobytes() copy; the pipe write releases the GIL.
            self._proc.stdin.write(memoryview(arr).cast("B"))
        except (BrokenPipeError, OSError) as e:
            raise RuntimeError(f"ffmpeg pipe closed: {e}; log: {self._log_tail()}")

    def _backend_close(self):
        if self._proc is None:
            return
        try:
            self._proc.stdin.close()
        except Exception:
            pass
        try:
            rc = self._proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            rc = -9
        self._proc = None
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
        if rc != 0:
            raise RuntimeError(f"ffmpeg exited with {rc}; log: {self._log_tail()}")

    def _encoder_info(self):
        return {"backend": self.backend, "encoder": self.encoder, "quality": self.quality,
                "gop": self.gop, "pix_fmt": self.pix_fmt, "container": self.container}


def make_segment_writer(segments_dir: str, fps: float, cfg: Dict):
    """Pick a writer from the `recording:` section of params.yaml."""
    cfg = cfg or {}
    backend = str(cfg.get("backend") or ("ffmpeg" if cfg.get("prefer_ffmpeg") else "opencv")).lower()
    common = dict(
        segments_dir=segments_dir,
        fps=fps,
        segment_seconds=float(cfg.get("segment_seconds", 300)),
        segment_frames=int(cfg.get("segment_frames", 0) or 0),
        strict_mode=bool(cfg.get("strict_mode", True)),
        hash_segments=bool(cfg.get("hash_segments", True)),
    )
    if backend == "ffmpeg":
        ffmpeg_path = cfg.get("ffmpeg_path") or "ffmpeg"
        if shutil.which(ffmpeg_path) or Path(ffmpeg_path).exists():
            return FfmpegSegmentWriter(
                container=cfg.get("container", "mkv"),
                ffmpeg_path=ffmpeg_path,
                encoder=cfg.get("encoder", "libx264"),
                quality=int(cfg.get("quality", 18)),
                preset=cfg.get("preset"),
                gop=cfg.get("gop"),
                pix_fmt=cfg.get("pix_fmt", "yuv420p"),
                **common,
            )
        print(f"[recording] ffmpeg not found at '{ffmpeg_path}', falling back to OpenCV writer")
    container = cfg.get("container", "mp4")
    if container == "mkv":
        container = "avi"
    return SegmentVideoWriter(container=container, codec=cfg.get("codec", "mp4v"), **common)
