<div align="center">

# MilliCap

**Millisecond-synchronized keyboard, mouse and screen recording on Windows.**

Record what a person sees and every input they make on one clock, then turn it into training data for imitation learning, world models and other agent research.

[![Release](https://img.shields.io/github/v/release/EriciusX/MilliCap)](https://github.com/EriciusX/MilliCap/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Platform: Windows 10/11](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24835176.svg)](https://doi.org/10.5281/zenodo.24835176)

**English** · [简体中文](README.zh-CN.md)

[Quick start](#quick-start) · [Accuracy](#measured-accuracy) · [Data format](#what-a-recording-contains) · [Training data](#from-recording-to-training-data) · [Full guide](docs/USAGE.md)

</div>

---

## Why MilliCap

A key press or mouse movement usually lands between two video frames. Most gameplay recorders store screen and input on separate clocks, or round every input to the nearest frame, and never measure how far the two drift apart. That is fine for slow tasks but not for games where timing windows are about one frame wide (rhythm games, shooters, platformers).

MilliCap was built for this case:

- **One clock for everything.** Frames, keyboard, mouse and window focus are all stamped with QPC nanoseconds (`time.perf_counter_ns()`).
- **Raw input, not resampled input.** Through the [Interception](https://github.com/oblitum/Interception) driver, every mouse report is kept, at the mouse's own rate (1000 Hz mice give 1 ms intervals).
- **Measured, not assumed.** A calibration app and analysis script measure the input-to-frame alignment on your own machine, and the export uses the measured offset.
- **Safe to leave running.** Input is captured in its own process with a dead-man switch, so a crash or hang can never leave you without a keyboard or mouse.

## Highlights

- ⏱️ **Sub-millisecond input timestamps**: ~±0.1 ms jitter between the OS receiving an input and MilliCap stamping it
- 🎯 **Calibrated frame alignment**: 1.1–1.9 ms residual (σ) after removing the fixed display offset
- 🖼️ **Window capture without stalls**: Windows Graphics Capture on a native thread; records the window even when covered
- 🎞️ **Compact, crash-safe video**: HEVC/H.264 (NVENC or x264) in segments; only new frames are stored
- 🧪 **Validation built in**: Per-session checks for gaps, duplicates, clock drift and corruption
- 🧰 **Generic export**: Every frame paired with its raw input (JSONL), latency compensation and filters; no fixed action format. MCAP packing for sharing
- 🖥️ **Desktop app**: Pick a window or the whole screen, box-select a region, start/stop with one key, browse and validate sessions

## Measured accuracy

Measured with the included calibration protocol (Windows 11, 180 Hz monitor, windowed mode, while a model was training on the same GPU at ~94% load).

| Metric | Result |
|---|---|
| Mouse event interval (1000 Hz mouse, continuous movement) | median 1.000 ms, p1 0.91 ms, <300 µs intervals 0–0.017% |
| Input timestamp jitter | ~±0.1 ms |
| Input–frame alignment residual after fixed offset | σ 1.1–1.9 ms, p95 2–4.6 ms |
| Fixed frame offset (windowed, 180 Hz) | ~7 ms, measured and compensated at export |

How it compares with a recorder that reads input through a background Raw Input window (such as ocap), measured with the same protocol:

| | MilliCap (Interception) | Raw Input in background |
|---|---|---|
| Mouse event rate | full device rate (~1000 Hz) | throttled by Windows 11 to ~100–126 Hz |
| Batched (merged) mouse events | ~0% | ~10% of intervals < 300 µs |
| Frame offset | measured and compensated | ocap: ~4–5 ms, not recorded |

**Not measured yet:** absolute accuracy against a physical ground truth (e.g. a microcontroller pressing keys) and stability over very long sessions. Recording through Interception adds about 1 ms of input latency to the game.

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
- **[ffmpeg](https://ffmpeg.org/download.html)** on `PATH`. The default encoder is `hevc_nvenc` (NVIDIA GPU); set `recording.encoder: libx264` otherwise.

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

The export compensates the fixed delay between an input and the frame that shows it. Without a calibration it estimates the delay from the refresh rate; to measure it on your machine, open **Sessions → Calibrate** in the desktop app and follow the three steps (open the calibration window, record it for 1–3 minutes, analyze). The report is stored in `calibration/`; every export then picks the newest report measured at the recording's refresh rate and capture backend, and warns (in the output and `export_meta.json`) when none matches. Needs `pip install pygame`. Command-line steps are in the [guide](docs/USAGE.md#calibrate).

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
| `tools.export` | Writes every frame with the raw input that belongs to it to `steps.jsonl`, plus optional PNG frames |
| `tools.align` | The same pairing as a Python iterator (`iter_steps`), if you would rather not write files |
| `tools.session_io` | Loads a recorded or packed session: frames, events, metadata |
| `tools.validate_session` | Checks the raw layer, and an export if given (no event lost, duplicated or put in the wrong window) |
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

Every setting used is saved next to it in `export_meta.json`. The options are plain filters, so the same recording can be exported several ways:

| Option | Default | Meaning |
|---|---|---|
| `--window next\|prev` | `next` | Frame *i* gets the input until frame *i+1*, or the input since frame *i−1* |
| `--offset-ms` | `auto` | Latency offset: the calibration report, else estimated from the refresh rate; a number overrides, `0` disables |
| `--calibration` | `auto` | Newest matching report in `calibration/`; or a path; or `none`. The choice and any mismatch warning go to `export_meta.json` |
| `--grid-fps` | `auto` | Resample to a fixed time grid; `0` = one step per stored frame |
| `--skip-unfocused` | on | Leave out time when the game window was not in front (`run` changes at each gap) |
| `--devices` | `keyboard,mouse` | Keep only some devices |
| `--drop-key-repeat`, `--drop-duplicates`, `--stride k` | off | Drop OS auto-repeat, unchanged frames, or keep every k-th frame |
| `--images [--crop x,y,w,h] [--size WxH]` | off | Also write `frames/<frame_id>.png`; otherwise decode frames from the session videos by id |

See the [full guide](docs/USAGE.md) for every option.

## Configuration

Everything lives in [`params.yaml`](params.yaml). The settings people change most:

| Key | Default | Meaning |
|---|---|---|
| `screen.fps` | `20` | Capture rate |
| `screen.select_region` | `false` | Draw a box on a preview to record only part of the window |
| `screen.monitor` | `0` | Record a whole monitor (1 = first) instead of a window; `0` = off |
| `recording.encoder` | `hevc_nvenc` | `h264_nvenc`, `libx264` (CPU) or `ffv1` (lossless) |
| `input.backend` | `interception` | or `rawinput` (no driver, record only) |
| `input.start_key` / `stop_key` | `f3` / `f4` | Start and stop keys |
| `watchdog.min_free_disk_gb` | `50` | Stop recording before the disk fills up |

## Safety

All keyboard and mouse input passes through the recorder while it runs, so MilliCap is built to fail open:

- Input runs in its own process; a guard process ends it if the input loop is silent for 1.5 s, and Windows then returns input to normal.
- Every received stroke is forwarded, even during shutdown, so keys never get stuck.
- The stop key always works, and the Interception filter is removed first on exit.

> ⚠️ **Anti-cheat:** some anti-cheat systems flag the Interception driver. Use MilliCap with offline or single-player games, or switch to the `rawinput` backend. See the [Disclaimer](#disclaimer).

## Tests

The offline tests run without Windows or real hardware (synthetic sessions and a fake driver):

```bash
python -m tests.test_pipeline        # synthetic session -> export -> validation
python -m tests.test_calibration     # calibration strip through H.264 and the analysis
python -m tests.test_interceptor_safety  # fake driver: input is always forwarded, never stuck
```


## Known limitations

- Windows 10/11 only for recording (the offline tools and tests run anywhere).
- Fullscreen/windowed mode and VRR (G-Sync/FreeSync) are not recorded, so a calibration made under another mode is not detected as a mismatch. Recalibrate after changing them.
- The refresh rate is read when recording starts; moving the window to a monitor with another refresh rate mid-session is not noticed.
- The calibration window runs uncapped and its log grows by roughly 100 MB per minute; use the cleanup button after analyzing.
- A game that renders below the monitor's refresh rate can shift the offset by up to half a refresh period compared with an uncapped calibration (`calib_app --max-fps <fps>` measures that case).

## Roadmap

- [ ] Long-session stability tests
- [ ] Stable replay through Interception (currently experimental)

## Acknowledgements

- [Interception](https://github.com/oblitum/Interception) by Francisco Lopes, for driver-level input capture
- [windows-capture](https://github.com/NiiightmareXD/windows-capture), for Windows Graphics Capture
- [D3DShot](https://github.com/SerpentAI/D3DShot) (vendored in `libs/`, MIT), the legacy capture backend
- [ocap / Open World Agents](https://github.com/open-world-agents/open-world-agents), whose recorder we compare against

## Disclaimer

MilliCap is a research tool, provided "as is" without warranty of any kind (see [LICENSE](LICENSE)). By using it you accept the following:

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
