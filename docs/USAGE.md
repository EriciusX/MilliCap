# MilliCap guide

This guide covers everything the [README](../README.md) leaves out: how recording works, every export option, calibration, and the input backends. Settings referred to as `section.key` live in [`params.yaml`](../params.yaml).

- [Install](#install)
- [Record](#record)
- [What a session contains](#what-a-session-contains)
- [Calibrate](#calibrate)
- [Export](#export)
- [Validate](#validate)
- [Pack a session for sharing](#pack-a-session-for-sharing)
- [Input backends](#input-backends)
- [Input safety](#input-safety)
- [Offline tests](#offline-tests)

## Install

```
pip install -r requirements.txt
```

A conda environment or venv keeps these packages separate from the rest of your system.

You also need:

- **ffmpeg** on `PATH`, or its location in `recording.ffmpeg_path`.
- **The Interception driver**, for the default input backend. Download the latest release from [oblitum/Interception](https://github.com/oblitum/Interception), open the `command line installer` folder and run, as administrator, `install-interception.exe /install`. Restart Windows afterwards. Without the driver, use the Raw Input backend (see [Input backends](#input-backends)).
- **pygame**, only for calibration: `pip install pygame`.
- **mcap and zstandard**, only for packing sessions: `pip install mcap zstandard`.

## Record

### Desktop app

Double-click `MilliCap.bat`, or run `python -m ui.app`. The launcher uses `.venv` (or `venv`) in the project folder if there is one, otherwise the `python` on `PATH`; a conda environment is not picked up, so start it from an activated prompt instead. If the app cannot start, the error stays on screen.

The Record page lists the open windows, minimized ones included, and one "Entire screen" entry per monitor. The list is read again each time you open it. Pick one, check the preview, and optionally use **Select…** to record only part of it; the box is remembered per window.

Start a recording in either of two ways:

- Press the start key (F3 by default) anywhere, for example inside the game. While the app is open it holds this key as a Windows hotkey, so other programs do not receive it.
- Click **Start**. Recording begins at once and the chosen window is brought to the front (a whole screen is left as it is).

Press the stop key (F4 by default) or click **Stop** to finish. The page shows duration, frames, fps, input events and free disk space while it records.

The recorder itself still runs as `main.py` in a separate process, so the app's window cannot slow down capture. Options this computer cannot use are greyed out: Interception when its driver is missing, and the GPU encoders when no working NVIDIA encoder is found.

The Sessions page lists your recordings with validation, export, packing, deletion (to the Recycle Bin) and calibration.

### Command line

```
python main.py
```

Choose the window from the list that appears. The recorder is now armed but records nothing yet. Switch to the game, get ready and press **F3**: recording starts, and the session clock (`session_t0_ns`) starts at that key press. Press **F4** to stop; the session is finalized and saved. Pressing F4 while armed cancels and leaves no session folder behind.

To skip the list, set `screen.window_title` to part of the window's title. To record a whole monitor instead, set `screen.monitor: 1` (or 2, 3, …). `input.start_key: ""` starts recording as soon as the window is chosen.

Neither key is written to the input logs. With the Interception backend the game does not receive them either; Raw Input can only listen, so there the game sees them too.

### Recording part of a window

In the desktop app, use **Select…**. On the command line, set `screen.select_region: true`.

After you choose the window, a preview frame opens:

- Hover to highlight the region found under the cursor (the game canvas, a panel…) and click to pick it.
- Or drag a box. Its edges snap to the nearest real edge in the image when you let go.
- Arrow keys move the box by one pixel; with Shift they resize it. A magnifier next to the cursor shows the exact pixel under it.
- Enter or a double click confirms. Esc records the whole window.

The preview appears before input capture starts, so the mouse behaves normally. Everything outside the box is dropped at capture time, which keeps videos small. The box is relative to the window, so it follows the window when it moves, and it is saved in `session_meta.yaml` as `crop`. The console prints a `screen.crop: [x, y, w, h]` line; paste it into `params.yaml` (with `select_region: false`) to reuse the same area without drawing it again.

## What a session contains

Recording keeps only raw data with exact timestamps. Training data is produced afterwards, so you can change the frame rate, the action format or the latency offset without recording again. All times are QPC nanoseconds (`time.perf_counter_ns()`), the same clock for frames and input.

```
recordings/<game>/session_YYYYmmdd_HHMMSS/
  session_meta.yaml        settings, session_t0_ns, clock anchor, refresh rate, crop
  session_summary.json     frame and event counts, stop reason, errors
  recorder.log             everything the recorder printed
  clock_sync.jsonl         (qpc_ns, utc_ns) pairs, one per heartbeat
  input/mouse_log.jsonl    raw strokes with t_ns and seq
  input/keyboard_log.jsonl
  input/focus_log.jsonl    when the recorded window gained or lost the foreground
  segments/segment_NNNNNN.mkv            video, one keyframe per second
  segments/segment_NNNNNN.frames.jsonl   line N describes video frame N: t_capture_start_ns,
                                         present_qpc_ns, is_new_frame, gap_ticks_before,
                                         dup_ticks_before, ...
  segments/segment_NNNNNN.manifest.json  frame count, time range, sha256
```

**Folders.** Each program gets its own folder, named after its executable in ASCII letters and digits (`cs2.exe` becomes `recordings/cs2/`). Whole-screen recordings go to `recordings/screen/` and recordings of the calibration window to `recordings/calibration/`. `path.group_by_game: false` puts every session directly in `recordings/`. The full window title is kept in `session_meta.yaml`. A session never spans two windows or two window sizes; `tools.session_io.find_sessions(root)` lists sessions in either layout, sorted by time.

**Frames.** Frames come from Windows Graphics Capture (`screen.backend: wgc`) on a native thread that only hands over the window's pixels, so capture never holds Python's GIL long enough to delay input timestamps. It records the window's own content even when another window covers it. The older D3DShot backend (`screen.backend: d3dshot`) copied the whole desktop in Python, about 18 ms per frame; it is still available but not recommended.

**Only new frames are stored.** With `screen.write_duplicates: false` (the default), a capture tick that brought no new image is not encoded. The next stored frame records how many ticks were repeats (`dup_ticks_before`) and how many the recorder missed (`gap_ticks_before`), so a still screen stays distinguishable from dropped frames. The export puts frames back on a fixed grid, so the training data looks the same as with `true`, which stores every tick and marks repeats with `is_new_frame: false`.

**Video.** `recording.encoder` picks the encoder: `hevc_nvenc` and `h264_nvenc` use an NVIDIA GPU, `libx264` runs on the CPU, `ffv1` is lossless. At the same quality setting HEVC files are about a third smaller. `recording.quality` is the CRF (x264) or CQ (NVENC) value: lower is sharper and bigger. Video is cut into segments of a few minutes (`recording.segment_frames`, or `segment_seconds` when that is 0), so a crash loses at most the current one.

## Calibrate

Even with exact timestamps, a recorded frame shows content that was drawn a little earlier; in windowed mode the compositor adds about one refresh period. Calibration measures this fixed offset on your machine, and the export removes it.

In the desktop app, open **Sessions → Calibrate** and follow the three steps. On the command line:

1. `python -m tools.calibration.calib_app --out calib_log.jsonl`
2. Record the window it opens: set `screen.window_title: "MilliCap Calibration"` and run `python main.py`. Press F3, tap keys and click for a few minutes (do not hold keys down), stop with F4, then close the calibration window with Esc.
3. `python -m tools.calibration.analyze_calibration --session recordings/calibration/session_X --calib-log calib_log.jsonl`

The analysis writes `<session>/calibration_report.json` and a copy in `calibration/`, which is where the export looks (`--no-store` skips the copy). The report's `setup` records the refresh rate, capture backend, calibration window fps and computer name.

What the report measures, all on the shared QPC clock:

- **frame age**: how old the content of each recorded frame is;
- **input latency**: when the calibration window received an input minus when MilliCap stamped it;
- **end-to-end offset**: which recorded frame first shows each input, and its drift over the session;
- **alignment residual** (`alignment_residual_ms`): for each input, the error of its position on the frame timeline after removing the fixed offset (std and |error| p50/p95/p99/max, overall and per device).

Calibrate again after changing the monitor, the refresh rate, or between windowed and fullscreen mode. The calibration window renders uncapped; if your game runs below the monitor's refresh rate, `calib_app --max-fps <game fps>` measures that case. Its log grows by roughly 100 MB per minute, so delete it after analysing (the desktop app has a button for this).

### Measuring ocap with the same protocol

ocap (the Open World Agents / D2E recorder) stamps with wall-clock time. The calibration window also logs QPC and precise UTC pairs, so an ocap recording can be put on the same timeline:

1. Run `calib_app` as above and record its window with ocap, e.g. `ocap record rec/calib --window-name "MilliCap Calibration"`.
2. `python -m tools.calibration.ocap_to_session --mcap rec/calib.mcap --calib-log calib_log.jsonl --out recordings/ocap_calib_1` (`--frame-time pts` uses the pipeline pts instead of the probe's wall-clock time).
3. `python -m tools.calibration.analyze_calibration --session recordings/ocap_calib_1 --calib-log calib_log.jsonl --time-source capture --max-negative-latency-ms 20`

Record MilliCap and ocap one after the other, not at the same time. For a fair comparison, analyse both with `--match ordered` (one-to-one pairing that keeps the order of inputs; the default greedy rule can cross-pair fast presses once `--max-negative-latency-ms` is above 0) and the same `--skip-start-s` (the first frames are often stamped late).

## Export

MilliCap does not choose an action format. The export pairs every frame with the input that belongs to it and writes the raw events unchanged; turning them into actions is up to you.

```
python -m tools.export --session recordings/cs2/session_X --out exports/session_X
```

```
exports/session_X/
  steps.jsonl        one line per step: step, frame_id, segment, segment_frame_id, is_new_frame,
                     t_frame_ns, win_start_ns, win_end_ns, run, events[...]
  export_meta.json   every setting used: offset and its source, window, grid, filters
  frames/<id>.png    only with --images
```

Each event is the raw log record plus `t_ns` (session clock) and `dt_ns` (time since the start of its window, i.e. its position within the frame). Frames are referenced by `frame_id`: decode them from the session videos, or pass `--images`. The desktop app writes exports to `recordings/exports/<session>/` and checks each one afterwards.

### Alignment

- `--window next` (default): step *i* holds the input in [T*i*, T*i+1*), what was done after seeing frame *i*. This suits behavior cloning (x*i* → a*i*) and world models ((x*i*, a*i*) → x*i+1*). `--window prev` gives [T*i−1*, T*i*).
- `--offset-ms` shifts the windows to compensate latency. With the default `auto` it uses the calibration report's `recommended_offset_ms`; without a report it uses one refresh period plus the 1.15 ms input path, from the `display_refresh_hz` in `session_meta.yaml`. A number overrides it and `0` turns it off.
- `--calibration` picks the report: `auto` (default) takes the newest report in `calibration/` measured at this recording's refresh rate and capture backend; a path picks a specific one; `none` skips reports. The choice, `calibration_status` (matched / chosen / no_report / no_match / skipped / manual_offset) and any warnings go to `export_meta.json`, and a mismatch is also printed. `calibration_notes` (not printed) flags recordings whose picture changed less often than the refresh rate while the calibration window ran uncapped; the offset may then be off by up to half a refresh period.
- `--grid-fps F` pairs on a fixed time grid: step *k* shows the newest frame at or before its start, repeated (with `is_new_frame: false`) while no new one has arrived. The default `auto` uses the session fps for sessions recorded with `write_duplicates: false`, otherwise one step per stored frame (`0`).
- `--time-source present|capture` picks which frame timestamp defines T*i*.

### Filters

- `--skip-unfocused` (default on) and `--focus-margin-ms` (default 100): leave out steps while the recorded window was not in front, plus the margin around those periods. `run` changes at each gap, so code that needs consecutive steps can split on it. `--no-skip-unfocused` keeps them.
- `--drop-duplicates` skips unchanged frames; `--stride k` keeps every k-th frame.
- `--devices keyboard|mouse|keyboard,mouse` and `--drop-key-repeat` choose which events to keep.
- `--images`, `--crop x,y,w,h` and `--size WxH` also write the frames as PNG.

### From Python

The same pairing without writing files:

```python
from tools.align import iter_steps

for step in iter_steps("recordings/cs2/session_X"):
    step["frame"], step["win_start_ns"], step["win_end_ns"], step["events"]
```

## Validate

```
python -m tools.validate_session --session recordings/cs2/session_X                            # L0: the raw session
python -m tools.validate_session --session recordings/cs2/session_X --export exports/session_X  # L0 + L1: the export too
```

L0 checks the recording for gaps, duplicates, clock drift, non-monotonic times and damaged segments, and reports how much time the window was not in front. L1 checks that the export lost or duplicated no event and put each one in the right window. `--export-only` checks just the export and writes `export_check.json` next to it.

## Pack a session for sharing

A session is many small files, so that a crash loses at most one segment. To hand one to someone, pack it (the desktop app's **Pack** button does the same):

```
python -m tools.pack_session recordings/cs2/session_* [--out DIR]     # default: recordings/packed/cs2/
```

```
recordings/packed/<game>/session_X/
  session_meta.yaml   unchanged copy, written last (present = pack complete)
  video.mkv           segments joined without re-encoding (video_000.mkv, ... if the window size changed)
  session.mcap        frames, mouse, keyboard, focus and clock sync as JSON messages (topics /frames, /mouse,
                      /keyboard, /focus, /clock_sync) in zstd chunks; metadata session_meta, session_summary, videos
```

Records are stored exactly as written, so nothing is lost; status files and ffmpeg logs are left out. A 2-minute gameplay session went from 11 files and 106 MB to 3 files and 91 MB (the 17.8 MB of JSONL became 2.8 MB of MCAP). The export and the validator read a packed session like a recorded one. In a packed session each video counts as one segment and `segment_frame_id` counts frames within that video; `source_segment_id` and `source_segment_frame_id` keep the original position.

## Input backends

`input.backend` chooses how keyboard and mouse are captured.

**`interception` (default)** uses the Interception driver. Every stroke passes through MilliCap, which stamps it and forwards it to the system. It needs a driver install (administrator rights and a restart), and stamps at driver level. Some anti-cheat systems object to the driver, and its licence allows non-commercial use only.

**`rawinput`** uses the Windows Raw Input API through a hidden message-only window. It needs no driver and no administrator rights, and it can only listen, so it can never block or delay your input. The log format is the same. The differences: Windows 11 delivers mouse movement to a background window only about every 8 ms, the stop key also reaches the game, and the fake Shift strokes Windows adds around Insert, Home and the arrow keys are not logged. Measure it with a calibration before relying on it.

**Key repeats.** Holding a key makes Windows repeat the key-down. Repeats are logged with `"repeat": true`; datasets are built from key state, so they change nothing there. `input.drop_key_repeat: true` leaves them out of the log instead.

**Window focus.** `input/focus_log.jsonl` records when the recorded window gains or loses the foreground: only true or false, never another window's title. `input.focus_log: false` turns it off. Sessions without the file are treated as focused throughout.

**Native input loop.** `input.native_loop: auto` moves the time-critical part of either backend into `interceptions/bin/millicap_input.dll`, on a native thread at TIME_CRITICAL priority: wait for the driver (or `WM_INPUT`), stamp with QPC, handle the start and stop keys, forward, and push the event into a lock-free ring that Python only drains. Python's GIL, the log writers and the garbage collector can then no longer delay timestamps or forwarding, and with Interception a stalled Python process cannot freeze your input. The DLL is not shipped: build it with `sh native/build.sh` (MinGW-w64, on Linux, WSL or MSYS2). If it does not load, the Python loop is used. The default is `off`, because in calibration (2026-11-13, both backends, under a model-training load) the native loop measured no better than the Python loop, whose mouse timestamps already follow a 1000 Hz report rate (median 1.000 ms, under 0.02% of intervals below 300 µs). Use `auto` for the safety property or for very high mouse report rates. `session_summary.json` records which loop ran (`input_loop`) and the ring statistics (`native_input`).

## Input safety

With Interception, all keyboard and mouse input passes through the recorder. These measures make sure a bug can never leave you without input:

- Input is captured in its own process (`input.separate_process: true`, priority `input.process_priority`). It has its own GIL, so screen capture and encoding cannot delay it. F4 in the input process stops the whole session; a stop elsewhere (low disk, a screen error) ends the input process, and so does the main process dying.
- A guard process watches a heartbeat that the input loop writes on every iteration. If the loop is silent for `input.guard_timeout_ms` (1.5 s), the guard ends the input process, Windows closes the Interception handles and input returns to normal. Its log is `status/input_guard.log`.
- Every received stroke is forwarded, even at the moment a stop is requested, so no key gets stuck.
- On stop, the filter is removed first.
- `input.sim_input` only chooses whether the original stroke or a copy is forwarded; the game receives the input either way.

To test the guard safely, set `input.debug_hang_after_s: 10`: the input loop hangs on purpose after 10 s and the guard should end the program about 1.5 s later.

## Offline tests

These run without Windows or real hardware:

```
python -m tests.test_pipeline            # synthetic session -> export -> L0/L1, pairing, corruption detection, filters
python -m tests.test_calibration         # calibration strip through H.264 and the analysis
python -m tests.test_interceptor_safety  # fake driver: every stroke forwarded, filter removed promptly on stop
```

They also run on every push through GitHub Actions.
