# NVR 本地运动检测对照

在 Windows 或 Linux 开发机上运行本评测工具，可让 ViBe 与可选的 Hub 检测器读取同一批灰度关键帧，对比哪些动作能在离场前触发以及哪些静止区间会产生误触。所有输入视频、标注文件和报告均保留在本机，工具与插件市场构建及 NAS 部署相互独立。

## 构建与运行

准备 Python 3.11 或更新版本、支持 H.264/HEVC 的 FFmpeg 与 FFprobe，以及与 Python 架构相符的 C 编译器。ViBe 只用标准 C，无需 OpenCV 或额外的 Python 包。以下命令从本目录运行。

Windows PowerShell 可以使用加入 PATH 的 MinGW-w64 GCC、Clang 或 TinyCC，也可以在 Visual Studio 的 x64 开发者命令提示符中使用 MSVC。

```powershell
python build_vibe.py
python make_example.py --out artifacts/example
python evaluate.py --video artifacts/example/motion.mp4 --annotations artifacts/example/annotations.csv --out artifacts/motion-report
python evaluate.py --video artifacts/example/quiet.mp4 --annotations artifacts/example/annotations.csv --out artifacts/quiet-report
```

Linux 使用系统 C 编译器。示例还需要 FFmpeg 的 libx264 编码器。

```sh
python3 build_vibe.py
python3 make_example.py --out artifacts/example
python3 evaluate.py --video artifacts/example/motion.mp4 --annotations artifacts/example/annotations.csv --out artifacts/motion-report
python3 evaluate.py --video artifacts/example/quiet.mp4 --annotations artifacts/example/annotations.csv --out artifacts/quiet-report
```

`build_vibe.py --cc <编译器路径>` 可指定编译器。默认产物是 Windows 的 `artifacts/nvr-vibe.dll` 或 Linux 的 `artifacts/libnvr-vibe.so`。如通过 `--out` 自定义库路径，在评测时使用 `--vibe-library <路径>`。每次评测指定新的报告目录，以便比较结果。

### 加入当前 Hub 检测器

如果开发机安装了 Go 与 Git，可直接基于本仓库补丁和固定版本的 MiBee 源码构建本地检测器（实际生产判定代码直接取自当前检出版本）。Windows 示例：

```powershell
python hub/build.py --out artifacts/hub.exe
python evaluate.py --detector artifacts/hub.exe --level high --video artifacts/example/motion.mp4 --annotations artifacts/example/annotations.csv --out artifacts/compare-motion
python evaluate.py --detector artifacts/hub.exe --level high --video artifacts/example/quiet.mp4 --annotations artifacts/example/annotations.csv --out artifacts/compare-quiet
```

Linux 使用 `python3` 和 `artifacts/hub`。构建 Hub 时默认从上游获取锁定提交；已有包含该 Git 对象的本地检出时，可加 `--source-dir <MiBee源码仓库>` 离线构建。为比较自适应检测与原有相邻帧判据，可再用 `hub/build.py --pair-only --out <另一可执行文件>` 构建基线，配合同一段视频、标签和档位重跑。

### 评测自己的录像

在本机浏览器中打开 [annotate.html](annotate.html)，选择连续录像，标记运动、已确认静止及忽略时段，然后导出 CSV。也可使用已有标注，以下为与示例无关的格式示意：

```csv
video_id,start_s,end_s,label
door,0,12.4,quiet
door,12.4,14.8,motion
door,14.8,30,quiet
```

默认按文件名去扩展名选择 `video_id`，同一 CSV 可包含多条视频。标注以浏览器播放时间为准。使用原视频与原标注，例如：

```sh
python3 evaluate.py --video door.mp4 --annotations door.csv --detector artifacts/hub --level high --out artifacts/door-report
```

每段视频从空模型开始，首个有效采样用于初始化。如果要评估学习后的表现，在同一段连续录像开头保留预热画面并标记为 `ignore`。所有有效帧都会送给检测器，忽略和未标注区间只影响计分。评测固定机位长时间使用效果时，保留源视频的时间顺序。

## ViBe 配置与结果

ViBe 为 160×120 灰度网格的每个像素维护 30 个背景样本。默认亮度匹配距离为 10、更新因子为 8，可以用 `--threshold`、`--update-factor` 调整。优先锁定采样率和档位，每次改一个参数。`--seed` 默认为 741，取值范围是 0 至 4,294,967,295。在相同 C 运行库中可以重放同一随机序列，Windows 和 Linux 的 C 运行库所用的 `rand()` 实现可能不同。

原始前景掩码随后经过本工具的两步处理。若画面多个相隔区域同时发生显著亮度变化，去除常见的灰度位移和保持原亮度的像素，在同一帧检查其他前景，然后以当前画面重新初始化 ViBe。普通采样按 ViBe 默认策略渐进更新。再从掩码中取实心 3×3 的内部像素，以最大四连通区域的面积触发。低、中、高三档默认至少需要 180、42、3 个内部像素，`--min-core` 可单独覆盖。重建背景时若恰有物体在场，离场后可能留下暂时的前景残影，应结合静止区标签检查。

| 文件 | 阅读方式 |
|---|---|
| `samples.csv` | 按检测器、采样时间查看是否实际比较、是否触发和检测耗时。ViBe 另有原始前景像素数、过滤后最大连通核心面积和整幅光变标志。 |
| `events.csv` | 各检测器对每段标注动作的直接检出、首次触发时间与延迟。迟到或漏检时延迟留空。 |
| `summary.json` | 各检测器的事件检出数、漏检数及静止帧对误触率，另含采样数、运行参数、FFmpeg 版本与检测器文件摘要。跨平台比较前可用 `input_samples_sha256` 核对实际送入的样本。该字段按顺序对每个采样的时间戳（大端 IEEE 754 双精度秒）与 19,200 字节的灰度图作摘要。 |

静止误触只统计前后两个采样点及其间隔都处于同一已确认静止区间的比较。动作直接检出要求触发时刻位于标注区间 `[start_s,end_s)`。落在两个关键帧之间且没有触发的短动作仍计为漏检。

解码器从本地视频的首条 H.264 或 HEVC 视频轨读取可输出的关键帧，保持原有编码方向并用面积平均法缩放，再按媒体时间至少间隔 450 毫秒（高档）或 900 毫秒（中、低档）抽取测试帧，确保两款检测器输入完全相同的帧字节与时间戳。需要注意，离线文件解码取得的关键帧标记与媒体时间可能和 NAS 实时从 RTSP 解码的结果不同（尤其在开放 GOP、网络丢包或多路高负载时）；默认报告用于评估检测决策，提供 `--recordings` 后还会一并计算已录画面对标注时段的覆盖率，而完整的预录、封装写盘、回看与真机负载仍须使用正式引擎另行验收。

## 实际录像覆盖率

同时提供 `--recordings recordings.csv` 时，工具会解码已经写出的录像，按可播放视频帧的时间区间与同一份动作、静止标注求交集。每次评估只传入与当前输入视频对应的一组录像。建立两列 CSV，例如：

```csv
file,start_s
recordings/first.mp4,1.2
recordings/second.mp4,9.6
```

`file` 可以相对 CSV 所在目录填写。`start_s` 是该录像第一帧在标注视频时间轴上的位置，可通过同一画面的连续帧匹配，或经过核实的同步采集时间确定。录像早于标注视频开始时可填负数。确认没有写出录像时填写仅含表头的 CSV；未提供 `--recordings` 时仅报告检测结果。

`recorded-spans.csv` 列出实际录像中的连续画面区间，`recorded-coverage.csv` 逐段列出标注时长中的已录秒数与覆盖比例。`summary.json` 的 `recorded_coverage.motion` 给出动作总时长覆盖率，`quiet` 给出静止时间的已录比例，其中可包含预录与延录。同一帧时段跨文件重复录制只计一次，媒体时间戳的空档保留为空档。覆盖率取决于 `start_s` 的对齐精度。

## 来源与许可

`vibe/` 保留原作者 ViBe C 核心、作者声明及 Apache-2.0 许可证。项目的桌面构建和区域筛选位于其外部，固定来源为 [ViBe 提交 da0c197](https://github.com/vandroogenbroeckmarc/vibe/tree/da0c197d36272125589180e20fdd32b6fe3ba548/C)。[作者声明](vibe/AUTHORS) · [ViBe 许可证](vibe/LICENSE)

离线标注页来自 `nvr-motion-eval-20261203` 工具包，保留其 [AGPL-3.0 许可证](licenses/annotation-AGPL-3.0.txt)。Hub 的检测代码来源、许可证和再构建方式见 [NVR 引擎说明](../../adapters/nvr/patches/README.md)。
