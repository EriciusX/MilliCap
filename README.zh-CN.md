<div align="center">

# MilliCap

**Windows 上毫秒级同步的键盘、鼠标与屏幕录制。**

把人看到的画面和每一次输入记录在同一个时钟上，再转成模仿学习、世界模型等智能体研究用的训练数据。

[![Release](https://img.shields.io/github/v/release/EriciusX/MilliCap)](https://github.com/EriciusX/MilliCap/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Platform: Windows 10/11](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24835176.svg)](https://doi.org/10.5281/zenodo.24835176)

[English](README.md) · **简体中文**

[快速开始](#快速开始) · [精度](#实测精度) · [数据格式](#录制内容) · [训练数据](#从录制到训练数据) · [完整指南（英文）](docs/USAGE.md)

</div>

---

## 为什么做 MilliCap

一次按键或鼠标移动，通常落在两帧视频之间。大多数游戏录制工具把画面和输入记在不同的时钟上，或者把每个输入四舍五入到最近的一帧，而且从不测量两者差了多少。慢节奏任务无所谓，但在判定窗口只有一帧宽左右的游戏里（节奏游戏、射击、平台跳跃）就不行了。

MilliCap 就是为这种情况做的：

- **所有数据一个时钟。** 画面、键盘、鼠标和窗口前台状态都用 QPC 纳秒打时间戳（`time.perf_counter_ns()`）。
- **原始输入，不重采样。** 通过 [Interception](https://github.com/oblitum/Interception) 驱动，按鼠标自己的上报率保留每一条鼠标报告（1000 Hz 鼠标就是 1 ms 间隔）。
- **测出来，而不是假设。** 自带校准窗口和分析脚本，在你自己的机器上测出输入与画面的对齐情况，导出时使用实测的偏移。
- **放心长时间运行。** 输入在独立进程里采集，并有看门狗兜底，程序崩溃或卡死都不会让你失去键盘鼠标。

## 亮点

- ⏱️ **亚毫秒输入时间戳**：系统收到输入到 MilliCap 打上时间戳之间约 ±0.1 ms 抖动
- 🎯 **校准后的画面对齐**：扣除固定显示偏移后残差 σ 1.1–1.9 ms
- 🖼️ **不卡顿的窗口截取**：原生线程上的 Windows Graphics Capture；窗口被遮挡也能录
- 🎞️ **紧凑、防崩溃的视频**：HEVC/H.264（NVENC 或 x264）分段写入；只存新帧
- 🧪 **内置校验**：每个会话检查断档、重复、时钟漂移和文件损坏
- 🧰 **通用导出**：每帧配上属于它的原始输入（JSONL），带延迟补偿和过滤；不限定动作格式。可打包成 MCAP 分享
- 🖥️ **桌面应用**：选窗口或整个屏幕、框选区域、一键开始/停止，浏览和校验会话

## 实测精度

使用自带的校准流程测量（Windows 11，180 Hz 显示器，窗口模式，同时同一块 GPU 上在跑模型训练，负载约 94%）。

| 指标 | 结果 |
|---|---|
| 鼠标事件间隔（1000 Hz 鼠标，连续移动） | 中位数 1.000 ms，p1 0.91 ms，小于 300 µs 的间隔 0–0.017% |
| 输入时间戳抖动 | 约 ±0.1 ms |
| 扣除固定偏移后的输入–画面对齐残差 | σ 1.1–1.9 ms，p95 2–4.6 ms |
| 固定画面偏移（窗口模式，180 Hz） | 约 7 ms，导出时测量并补偿 |

与通过后台 Raw Input 窗口读取输入的录制器（如 ocap）对比，用同一套方法测量：

| | MilliCap（Interception） | 后台 Raw Input |
|---|---|---|
| 鼠标事件率 | 设备全速（约 1000 Hz） | 被 Windows 11 限流到约 100–126 Hz |
| 被合并的鼠标事件 | 约 0% | 约 10% 的间隔 < 300 µs |
| 画面偏移 | 测量并补偿 | ocap：约 4–5 ms，不记录 |

**尚未测量：** 相对物理真值的绝对精度（例如用单片机按键），以及超长时间录制的稳定性。通过 Interception 录制会给游戏增加约 1 ms 的输入延迟。

## 快速开始

### 1. 安装

```bash
git clone https://github.com/EriciusX/MilliCap.git
cd MilliCap
pip install -r requirements.txt
```

还需要：

- **[Interception](https://github.com/oblitum/Interception) 驱动**（推荐的输入后端）。下载最新 release，进入 `command line installer` 文件夹，用管理员权限运行：
  ```bash
  install-interception.exe /install
  ```
  然后重启电脑。不想装驱动？改用 `input.backend: rawinput`，限制见上表。
- **[ffmpeg](https://ffmpeg.org/download.html)**，需要在 `PATH` 里。默认编码器是 `hevc_nvenc`（NVIDIA 显卡）；没有的话设置 `recording.encoder: libx264`。

### 2. 录制

**桌面应用：** 双击 `MilliCap.bat`（或运行 `python -m ui.app`），选一个窗口（或整个屏幕），可选框选区域，然后在游戏里按 **F3** 或点 **Start** 开始；**F4** 停止。

**命令行：**

```bash
python main.py
```

从列表里选目标窗口，切到游戏按 **F3** 开始。**F4** 停止并收尾。这两个键都不会写进日志。

### 3. 检查和使用录制结果

```bash
python -m tools.validate_session --session recordings/<game>/session_YYYYmmdd_HHMMSS
```

```python
from tools.align import iter_steps

for step in iter_steps("recordings/cs2/session_A"):   # 自动应用延迟偏移
    frame  = step["frame"]    # 对应的视频帧（segment、segment_frame_id 等）
    events = step["events"]   # 这一帧到下一帧之间的原始键鼠事件
    # 按你的模型需要，把 events 转成任意动作表示
```

### 4. 校准（可选，每套显示器配置做一次）

导出时会补偿“输入”和“显示该输入的画面”之间的固定延迟。没有校准时按显示器刷新率估算；要在你的机器上实测，在桌面应用里打开 **Sessions → Calibrate**，按三步操作（打开校准窗口、录制 1–3 分钟、分析）。报告保存在 `calibration/`；之后每次导出会自动选用与录制时刷新率和采集后端匹配的最新报告，找不到匹配时会在输出和 `export_meta.json` 里提示。需要 `pip install pygame`。命令行步骤见[完整指南（英文）](docs/USAGE.md#calibrate)。

## 录制内容

MilliCap 只保存带精确时间戳的原始数据。训练数据集离线生成，所以之后可以改帧率、动作格式或延迟偏移，不用重新录。

```
recordings/<game>/session_YYYYmmdd_HHMMSS/
├── session_meta.yaml          设置、session_t0_ns、时钟锚点、显示器刷新率、裁剪区域
├── clock_sync.jsonl           (qpc_ns, utc_ns) 对
├── session_summary.json       帧数/事件数、停止原因、错误
├── recorder.log               录制器输出的所有内容（警告、错误）
├── input/
│   ├── mouse_log.jsonl        原始相对鼠标事件，带 t_ns 和 seq
│   ├── keyboard_log.jsonl     按下/抬起，带 t_ns（系统自动重复会标记）
│   └── focus_log.jsonl        被录窗口何时获得/失去前台
└── segments/
    ├── segment_000000.mkv            视频，每秒一个关键帧
    ├── segment_000000.frames.jsonl   每帧一行：截取/合成时间、跳过的 tick
    └── segment_000000.manifest.json  帧数、时间范围、sha256
```

桌面应用里，导出结果放在 `recordings/exports/<session>/`，打包的会话放在 `recordings/packed/`，校准窗口的录制放在 `recordings/calibration/`，整个屏幕的录制放在 `recordings/screen/`。

## 从录制到训练数据

MilliCap 不替你决定“动作”是什么。每个游戏、每个模型想要的都不一样（按键状态、鼠标分箱、毫秒时间戳……），所以工具只做到对齐好的原始数据，编码由你来：

| 工具 | 作用 |
|---|---|
| `tools.export` | 把每帧和属于它的原始输入写进 `steps.jsonl`，可选导出 PNG 帧 |
| `tools.align` | 同样的配对，以 Python 迭代器形式提供（`iter_steps`），不想写文件时用 |
| `tools.session_io` | 读取录制或打包后的会话：帧、事件、元数据 |
| `tools.validate_session` | 检查原始数据层；给了导出结果时也一起检查（没有事件丢失、重复或放错窗口） |
| `tools.pack_session` | 合并分段，把所有事件打包成一个 MCAP 文件，方便分享 |
| `tools.calibration` | 校准窗口 + 分析：画面年龄、输入延迟、对齐残差。也能转换 ocap 录制结果做并排对比 |

### 导出

```bash
python -m tools.export --session recordings/cs2/session_X --out exports/session_X
```

`steps.jsonl` 每帧一行。每个事件是原始日志记录，加上 `t_ns`（会话时钟）和 `dt_ns`（相对该帧窗口起点的偏移，即帧内时序）：

```json
{"step": 154, "frame_id": 155, "segment": "segment_000002", "segment_frame_id": 35, "is_new_frame": true,
 "t_frame_ns": 17802462582, "win_start_ns": 17750747795, "win_end_ns": 17802462582, "run": 0,
 "events": [
   {"type": "keyboard", "t_ns": 17755084882, "seq": 910, "scan_code": 29, "flags": 1, "dt_ns": 4337087},
   {"type": "mouse", "t_ns": 17795084882, "seq": 911, "x": 0, "y": 0, "button_flags": 1, "dt_ns": 44337087}]}
```

用到的所有设置都会存在旁边的 `export_meta.json` 里。这些选项都只是过滤条件，同一份录制可以导出多种版本：

| 选项 | 默认 | 含义 |
|---|---|---|
| `--window next\|prev` | `next` | 第 *i* 帧拿到直到第 *i+1* 帧为止的输入，或从第 *i−1* 帧以来的输入 |
| `--offset-ms` | `auto` | 延迟偏移：用校准报告，没有就按刷新率估算；填数字则覆盖，`0` 关闭 |
| `--calibration` | `auto` | `calibration/` 里最新的匹配报告；或指定路径；或 `none`。选择结果和不匹配的警告写进 `export_meta.json` |
| `--grid-fps` | `auto` | 重采样到固定时间网格；`0` 表示每个存下的帧一步 |
| `--skip-unfocused` | 开 | 去掉游戏窗口不在前台的时段（每次断开 `run` 会变） |
| `--devices` | `keyboard,mouse` | 只保留部分设备 |
| `--drop-key-repeat`、`--drop-duplicates`、`--stride k` | 关 | 去掉系统自动重复、去掉没变化的帧，或每 k 帧取一帧 |
| `--images [--crop x,y,w,h] [--size WxH]` | 关 | 同时写出 `frames/<frame_id>.png`；否则按 id 从会话视频里解码 |

全部选项见[完整指南（英文）](docs/USAGE.md)。

## 配置

所有设置都在 [`params.yaml`](params.yaml)。最常改的几项：

| 键 | 默认 | 含义 |
|---|---|---|
| `screen.fps` | `20` | 采集帧率 |
| `screen.select_region` | `false` | 在预览图上框选，只录窗口的一部分 |
| `screen.monitor` | `0` | 录整个显示器（1 = 第一个）而不是窗口；`0` 关闭 |
| `recording.encoder` | `hevc_nvenc` | `h264_nvenc`、`libx264`（CPU）或 `ffv1`（无损） |
| `input.backend` | `interception` | 或 `rawinput`（不需要驱动，只能录制） |
| `input.start_key` / `stop_key` | `f3` / `f4` | 开始和停止键 |
| `watchdog.min_free_disk_gb` | `50` | 磁盘快满之前停止录制 |

## 安全

录制期间所有键鼠输入都会经过录制器，所以 MilliCap 的设计是“出故障时放行”：

- 输入在独立进程里运行；如果输入循环 1.5 秒没有心跳，守护进程会结束它，Windows 随即恢复正常输入。
- 每个收到的输入都会被转发，关闭过程中也一样，不会出现按键卡住。
- 停止键始终有效，退出时最先移除 Interception 过滤。

> ⚠️ **反作弊：** 部分反作弊系统会标记 Interception 驱动。请在离线或单机游戏中使用 MilliCap，或改用 `rawinput` 后端。见[免责声明](#免责声明)。

## 测试

离线测试不需要 Windows 或真实硬件（使用合成会话和模拟驱动）：

```bash
python -m tests.test_pipeline        # 合成会话 -> 导出 -> 校验
python -m tests.test_calibration     # 校准编码条经过 H.264 编码后的解码与分析
python -m tests.test_interceptor_safety  # 模拟驱动：输入始终被转发，不会卡住
```

## 已知限制

- 录制只支持 Windows 10/11（离线工具和测试在任何系统上都能跑）。
- 不记录全屏/窗口模式和 VRR（G-Sync/FreeSync），所以在另一种模式下做的校准不会被识别为不匹配。改动这些设置后请重新校准。
- 刷新率在开始录制时读取一次；录制中途把窗口拖到另一个刷新率的显示器上不会被发现。
- 校准窗口不限帧率，日志每分钟大约增长 100 MB；分析完用清理按钮删掉。
- 游戏帧率低于显示器刷新率时，相对不限帧的校准，偏移最多可能差半个刷新周期（`calib_app --max-fps <fps>` 可测这种情况）。

## 路线图

- [ ] 长时间录制稳定性测试
- [ ] 完善基于 Interception 的回放（目前为实验功能）

## 致谢

- Francisco Lopes 的 [Interception](https://github.com/oblitum/Interception)，用于驱动层输入采集
- [windows-capture](https://github.com/NiiightmareXD/windows-capture)，用于 Windows Graphics Capture
- [D3DShot](https://github.com/SerpentAI/D3DShot)（内置在 `libs/`，MIT），旧版截屏后端
- [ocap / Open World Agents](https://github.com/open-world-agents/open-world-agents)，我们用来对比的录制器

## 免责声明

MilliCap 是一个研究工具，按“现状”提供，不附带任何形式的担保（见 [LICENSE](LICENSE)）。使用即表示你接受以下内容：

- **它会记录你输入的所有内容。** 录制期间每一次按键都会被记录，包括打进其他窗口的内容（前台日志会标出，导出时会跳过，但原始日志仍然保留）。录制时不要输入密码或其他隐私信息，分享会话前请先检查。
- **只在获得同意时录制。** 如果有其他人使用这台电脑或出现在画面中，请先征得同意。你需要自行遵守适用的隐私和数据保护法律。
- **游戏与反作弊。** 内核级输入驱动和输入注入可能违反游戏服务条款，并可能被反作弊系统标记，导致封号。请在单机或离线游戏中使用 MilliCap，或使用 `rawinput` 后端，并事先确认游戏规则。作者不对任何后果负责。
- **无关联。** MilliCap 与任何游戏开发商或发行商无关联，也未获得其认可或赞助。仓库中出现的游戏名称仅用于说明测试环境。
- **录制内容。** 录制中的游戏画面和游戏素材归其所有者所有。再分发录制内容或数据集前，请先查看相关条款。

## 引用

如果 MilliCap 对你的研究有帮助，请引用：

```bibtex
@software{xue2026millicap,
  author = {Xue, Chenghao},
  title  = {{MilliCap}: Millisecond-Synchronized Keyboard, Mouse and Screen Recording on Windows},
  year   = {2026},
  doi    = {10.5281/zenodo.24835176},
  url    = {https://github.com/EriciusX/MilliCap}
}
```

GitHub 页面上的 **Cite this repository** 按钮（来自 [`CITATION.cff`](CITATION.cff)）会给出同样条目的其他格式。

## 许可证

MilliCap 以 [MIT 许可证](LICENSE)发布。Interception 驱动单独分发，有自己的许可证（仅限非商业用途）；MilliCap 不包含该驱动。
