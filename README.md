<div align="center">

# MilliCap

**A Windows screen recorder for imitation learning and gameplay data collection.**

Record gameplay or desktop demonstrations with video, keyboard events and raw mouse input on one clock with millisecond timing. Export frame-aligned actions as JSONL for behavioral cloning, world models and computer-use agents.

[![Release](https://img.shields.io/github/v/release/EriciusX/MilliCap)](https://github.com/EriciusX/MilliCap/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Platform: Windows 10/11](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24835176.svg)](https://doi.org/10.5281/zenodo.24835176)

**English** · [简体中文](README.zh-CN.md)

[Quick start](#quick-start) · [Accuracy](#measured-accuracy) · [Data format](#what-a-recording-contains) · [Training data](#from-recording-to-training-data) · [Full guide](docs/USAGE.md)

</div>

---

<p align="center"><img src="docs/assets/timeline.svg" alt="MilliCap timeline" width="100%"></p>
<p align="center"><sub><em>Illustrative example: frame-rounded recording vs. MilliCap's raw timestamps.</em></sub></p>

## Why MilliCap

A player can press and release a key between two video frames. Sampling the keyboard state once per frame can miss the entire tap. MilliCap keeps both events and their timestamps, so you can recover the order and timing of actions within each frame.

For example, when building a dataset from a first-person game, you can sum mouse movements per frame to train a camera controller or keep each movement's timestamp for a finer-grained policy. You can do either with the same recording.

MilliCap was built for this case:

- **One clock for everything.** Frames, keyboard, mouse and focus are all stamped in QPC nanoseconds.
- **Raw input, not resampled input.** Through the [Interception](https://github.com/oblitum/Interception) driver, every mouse report is kept, at the mouse's own rate (1000 Hz mice give 1 ms intervals).
- **Measured, not assumed.** A calibration app and analysis script measure the input-to-frame alignment on your own machine, and the export uses the measured offset.
- **Safe to leave running.** Input is captured in its own process with a dead-man switch, so a crash or hang can never leave you without a keyboard or mouse.

## Highlights

- 🖼️ **Stall-free window capture**: Windows Graphics Capture on a native thread, even when covered
- 🎞️ **Compact, crash-safe video**: HEVC/H.264 (NVENC or x264) in segments; only new frames are stored
- 🧪 **Validation built in**: Per-session checks for gaps, duplicates, clock drift and corruption
- 🧰 **Export to any format**: Frames paired with their raw input and latency-compensated; JSONL built in, other formats in a few lines. MCAP packing for sharing
- 🖥️ **Desktop app**: Pick a window or screen, box-select a region, start/stop with one key, validate sessions

## Measured accuracy

Measured with the included calibration protocol (Windows 11, 180 Hz monitor, windowed mode, while a model was training on the same GPU at ~94% load).

| Metric | Result |
|---|---|
| Mouse event interval (1000 Hz, moving) | median 1.000 ms, p1 0.91 ms, <300 µs intervals 0–0.017% |
| Input timestamp jitter | ~±0.1 ms |
| Input–frame residual after fixed offset | σ 1.1–1.9 ms, p95 2–4.6 ms |
| Fixed frame offset (windowed, 180 Hz) | ~7 ms, measured and compensated at export |

How it compares with a recorder that reads input through a background Raw Input window (such as ocap), measured with the same protocol:

| | MilliCap (Interception) | Raw Input in background |
|---|---|---|
| Mouse event rate | full device rate (~1000 Hz) | throttled by Windows 11 to ~100–126 Hz |
| Merged mouse events | ~0% | ~10% of intervals < 300 µs |
| Frame offset | measured and compensated | ocap: ~4–5 ms, not recorded |

**Not measured yet:** absolute accuracy against a physical ground truth (e.g. a microcontroller pressing keys) and stability over very long sessions. Interception adds about 1 ms of input latency.

## Quick start

### 1. Install

```bash
git clone https://github.com/EriciusX/MilliCap.git
cd MilliCap
pip install -r requirements.txt
```

You also need:

- **[Interception](https://github.com/oblitum/Interception) driver** (recommended input backend). Download the latest release, open the `command line installer` folder and run as administrator:
  ```bash
  install-interception.exe /install
  ```
  Then reboot. Don't want a driver? Use `input.backend: rawinput` instead, with the limitations shown above.
- **[ffmpeg](https://ffmpeg.org/download.html)** on `PATH`. Default encoder `hevc_nvenc` (NVIDIA); otherwise `recording.encoder: libx264`.

### 2. Record

**Desktop app:** double-click `MilliCap.bat` (or `python -m ui.app`), pick a window (or a whole screen), optionally draw a box, then press **F3** in the game or click **Start**; **F4** stops.

**Command line:**

```bash
python main.py
```

Choose the target window from the list, switch to the game and press **F3** to start. **F4** stops and finalizes the session. Neither key is written to the logs.

### 3. Check and use the recording

```bash
python -m tools.validate_session --session recordings/<game>/session_YYYYmmdd_HHMMSS
```

```python
from tools.align import iter_steps

for step in iter_steps("recordings/cs2/session_A"):   # latency offset applied automatically
    frame  = step["frame"]    # which video frame (segment, segment_frame_id, ...)
    events = step["events"]   # raw keyboard/mouse events between this frame and the next
    # turn `events` into whatever action representation your model needs
```

### 4. Calibrate (optional, once per monitor setup)

The export compensates the fixed delay between an input and the frame that shows it, estimated from the refresh rate unless you calibrate. To measure it on your machine, open **Sessions → Calibrate** in the desktop app and follow the three steps (needs `pip install pygame`); details in the [guide](docs/USAGE.md#calibrate).

## What a recording contains

MilliCap stores only raw data with exact timestamps. Training datasets are produced offline, so you can change the frame rate, action format or latency offset later without re-recording.

```
recordings/<game>/session_YYYYmmdd_HHMMSS/
├── session_meta.yaml          settings, session_t0_ns, clock anchor, display refresh rate, crop
├── clock_sync.jsonl           (qpc_ns, utc_ns) pairs
├── session_summary.json       frame/event counts, stop reason, errors
├── recorder.log               everything the recorder printed (warnings, errors)
├── input/
│   ├── mouse_log.jsonl        raw relative mouse strokes with t_ns + seq
│   ├── keyboard_log.jsonl     key down/up with t_ns (OS auto-repeat marked)
│   └── focus_log.jsonl        when the recorded window gained/lost focus
└── segments/
    ├── segment_000000.mkv            video, one keyframe per second
    ├── segment_000000.frames.jsonl   one line per frame: capture/present times, skipped ticks
    └── segment_000000.manifest.json  frame count, time range, sha256
```

Exports go to `recordings/exports/<session>/` in the desktop app, packed sessions to `recordings/packed/`, recordings of the calibration window to `recordings/calibration/`, whole-screen recordings to `recordings/screen/`.

## From recording to training data

MilliCap does not decide what an "action" is. Every game and model wants something different (key states, mouse bins, millisecond timestamps, ...), so the tools stop at aligned raw data and you encode it yourself:

| Tool | What it does |
|---|---|
| `tools.export` | Writes each frame with its raw input to `steps.jsonl` (optional PNGs) |
| `tools.align` | The same pairing as a Python iterator (`iter_steps`), without writing files |
| `tools.session_io` | Loads a recorded or packed session: frames, events, metadata |
| `tools.validate_session` | Checks the raw layer and an optional export (nothing lost, duplicated or misplaced) |
| `tools.pack_session` | Joins segments and packs all events into one MCAP file for sharing |
| `tools.calibration` | Calibration app + analysis: frame age, input latency, alignment residual. Also converts ocap recordings for a side-by-side comparison |

### Export

```bash
python -m tools.export --session recordings/cs2/session_X --out exports/session_X
```

`steps.jsonl` has one line per frame. Each event is the raw log record plus `t_ns` (session clock) and `dt_ns` (offset from the start of the frame's window, i.e. the sub-frame timing):

```json
{"step": 154, "frame_id": 155, "segment": "segment_000002", "segment_frame_id": 35, "is_new_frame": true,
 "t_frame_ns": 17802462582, "win_start_ns": 17750747795, "win_end_ns": 17802462582, "run": 0,
 "events": [
   {"type": "keyboard", "t_ns": 17755084882, "seq": 910, "scan_code": 29, "flags": 1, "dt_ns": 4337087},
   {"type": "mouse", "t_ns": 17795084882, "seq": 911, "x": 0, "y": 0, "button_flags": 1, "dt_ns": 44337087}]}
```

Every setting used is saved next to it in `export_meta.json`. The options (input window, latency offset, calibration report, fixed time grid, focus and device filters, PNG frames) are plain filters, so the same recording can be exported several ways; see the [guide](docs/USAGE.md#export) for all of them.

## Configuration

Everything lives in [`params.yaml`](params.yaml). The settings people change most:

| Key | Default | Meaning |
|---|---|---|
| `screen.fps` | `20` | Capture rate |
| `screen.select_region` | `false` | Draw a box to record only part of the window |
| `screen.monitor` | `0` | Record a whole monitor (1 = first); `0` = off |
| `recording.encoder` | `hevc_nvenc` | `h264_nvenc`, `libx264` (CPU) or `ffv1` (lossless) |
| `input.backend` | `interception` | or `rawinput` (no driver, record only) |
| `input.start_key` / `stop_key` | `f3` / `f4` | Start and stop keys |
| `watchdog.min_free_disk_gb` | `50` | Stop recording before the disk fills up |

## FAQ

- **Can I use it without installing a driver?** Yes: set `input.backend: rawinput`, which needs no driver or administrator rights. Windows 11 then sends mouse movement to the background window only about every 8 ms, and the stop key also reaches the game; calibrate to check if that is accurate enough.
- **No NVIDIA GPU?** Set `recording.encoder: libx264` (CPU), or `ffv1` for lossless video.
- **`MilliCap.bat` does not start, or uses the wrong Python?** It uses the project's `.venv`/`venv`, else `python` on `PATH`, not conda. Activate your environment and run `python -m ui.app`.
- **The game never sees F3, or the game needs F3?** While the desktop app is idle it holds the start key as a Windows hotkey, so other programs do not receive it. Choose other keys in the app's start/stop key menus (`input.start_key` / `stop_key` in `params.yaml` for the command line).
- **Can a crash leave me without keyboard or mouse?** No. Input runs in its own process; a guard ends it after 1.5 s of silence and Windows restores normal input. Every stroke is forwarded, even during shutdown, so keys never stick, and the stop key always works. Details in the [guide](docs/USAGE.md#input-safety).
- **What about anti-cheat?** Some anti-cheat systems block or flag the Interception driver; it is known not to work with Valorant (Vanguard) or FACEIT (CS2), but regular CS2 (VAC) works. See the [Disclaimer](#disclaimer).
- **Does it add input latency?** About 1 ms when recording through Interception.
- **A recording stopped by itself?** The reason is in the session's `session_summary.json` and `recorder.log`. Recording also stops when free disk space drops below `watchdog.min_free_disk_gb` (50 GB by default).
- **Can I change the frame rate or action format later?** Yes. Recordings hold only raw, timestamped data; frame rate, latency offset and format are chosen at export. The tools give you aligned raw events to encode as JSONL, as one MCAP file (`tools.pack_session`), or in your own format.
- **When should I calibrate again?** After changing the monitor, the refresh rate, fullscreen/windowed mode or G-Sync/FreeSync (see [Known limitations](#known-limitations)).

## Known limitations

- Windows 10/11 only for recording (the offline tools and [tests](docs/USAGE.md#offline-tests) run anywhere).
- Fullscreen/windowed mode and VRR (G-Sync/FreeSync) are not recorded, so a calibration made under another mode is not detected as a mismatch. Recalibrate after changing them.
- The refresh rate is read once at start; moving to a monitor with another rate mid-session is not noticed.
- The calibration window runs uncapped and logs about 100 MB per minute; clean up after analyzing.
- A game that renders below the monitor's refresh rate can shift the offset by up to half a refresh period compared with an uncapped calibration (`calib_app --max-fps <fps>` measures that case).

## Roadmap

- [ ] Long-session stability tests
- [ ] Support for recording more signals
- [ ] Lossless replay of recorded input

## Acknowledgements

- [Interception](https://github.com/oblitum/Interception) by Francisco Lopes, for driver-level input capture
- [windows-capture](https://github.com/NiiightmareXD/windows-capture), for Windows Graphics Capture
- [D3DShot](https://github.com/SerpentAI/D3DShot) (vendored in `libs/`, MIT), the legacy capture backend
- [ocap / Open World Agents](https://github.com/open-world-agents/open-world-agents), whose recorder we compare against

## Disclaimer

MilliCap is a research tool, provided "as is" without warranty (see [LICENSE](LICENSE)). By using it you accept:

- **It records everything you type.** While a session runs, every key press is logged, including keys typed into other windows (the focus log marks them, and the export skips them, but the raw log keeps them). Do not enter passwords or other private information while recording, and review a session before sharing it.
- **Only record with consent.** If someone else uses the computer or appears on screen, get their permission first. You are responsible for complying with the privacy and data-protection laws that apply to you.
- **Games and anti-cheat.** Kernel-level input drivers and input injection may break a game's terms of service, and anti-cheat systems may flag them, which can lead to account bans. Use MilliCap with single-player or offline games, or with the `rawinput` backend, and check the rules of any game first. The authors are not responsible for any consequences.
- **Not affiliated.** MilliCap is not affiliated with, endorsed by or sponsored by any game developer or publisher. Game names in this repository are only used to describe where the tool was tested.
- **Recorded content.** Gameplay footage and game assets in your recordings belong to their owners. Check their terms before redistributing recordings or datasets.

## Citation

If MilliCap helps your research, please cite it:

```bibtex
@software{xue2026millicap,
  author = {Xue, Chenghao},
  title  = {{MilliCap}: Millisecond-Synchronized Keyboard, Mouse and Screen Recording on Windows},
  year   = {2026},
  doi    = {10.5281/zenodo.24835176},
  url    = {https://github.com/EriciusX/MilliCap}
}
```

GitHub's **Cite this repository** button (from [`CITATION.cff`](CITATION.cff)) gives the same entry in other formats.

## License

MilliCap is released under the [MIT License](LICENSE). The Interception driver is distributed separately under its own license (non-commercial use only); MilliCap does not include it.
