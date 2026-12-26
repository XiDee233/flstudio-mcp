# 用 FL Studio MCP 处理现有录音与 MIDI

## 确认当前进程

在 MCP 客户端调用 `fl_audio_doctor`。返回的 `python` 指向实际运行服务的解释器。检查 `ready.analysis`、`ready.pyin`、`ready.chords`、`ready.drums`。这个工具会加载音频接口和 ONNX 模型，不读取工程、不下载模型、不触发播放。`fl_ping` 的 READY 只代表 FL 连接正常。

升级已安装的源码后，旧进程仍可能持有原有工具和参数表。等当前请求结束后，只断开并重新连接客户端里的 `fl-studio` MCP 服务，让客户端重新启动 stdio 进程并刷新工具列表。如果有多个客户端，各自持有的旧服务都需要重新连接。若另有常驻 MIDI 守护进程，钢琴卷帘回执逻辑还需在该进程下次启动时加载。无需重新启动 FL 或重新安装控制器。

检查新会话是否能看到 `fl_audio_doctor`、`fl_read_midi`、`fl_edit_midi`、`fl_prepare_stems`，以及 `fl_extract_melody` 的 `frame_length` 参数。

## 从录音提取音符

从混音估计速度和调性用 `fl_analyze_audio`。如已知工程速度，应将同一 `bpm` 传给各轨，避免独奏录音与伴奏被独立估速后错位。估速不会自动定位第一拍。

低音独奏可把下列参数交给 `fl_extract_melody`，再填入已授权录音的 `path` 和工程的 `bpm`。

```json
{
  "engine": "pyin",
  "fmin_note": "C1",
  "fmax_note": "C3",
  "frame_length": 4096,
  "hop_length": 256,
  "quantize_bars": 0,
  "save_midi": false
}
```

- pYIN 默认音域为 C2 至 C7。音名按科学音高记法解释。可用 `fmin_hz`、`fmax_hz` 分别覆盖上下限。返回的 `filters` 记录实际频率和窗口。
- pYIN 在 22050 Hz 下工作。省略帧长时自动选取至少容纳四个最低频周期的窗口。默认步长 512，256 的时间间隔约为 11.6 毫秒。较长窗口更容易覆盖低频周期，也会模糊很短的起音。
- `min_note_sec` 过滤短片段。`min_conf` 决定哪些音符进入 `bridge_notes` 和导出文件。检查 `notes_truncated` 与 `bridge_notes_truncated`，`max_notes` 只限制预览。`save_midi=true` 保存全部通过筛选的音符。单音转写使用固定力度，无法还原原始演奏力度。
- 多音素材用 `fl_extract_chords`。需要音符列表时设 `include_notes=true`。文件保留模型检测的时序，并写入所用 BPM。`quantize_bars` 仅作用于返回的 `bridge_notes`。和弦名按小节估计。
- `fl_extract_drums` 的分类基于频谱与衰减特征。混音中的候选鼓击需要复核。省略 `to_channels` 即不写 FL，`bars` 和 `start_bar` 控制步进预览，导出 MIDI 覆盖全段。
- 和弦和鼓提取默认导出 MIDI。只读分析请传 `save_midi=false`。单音默认不导出。自动文件名含随机后缀，默认目录为 `~/.flstudio-mcp/exports`。

## MIDI 读回与分轨整理

1. 用 `fl_read_midi(path)` 查看文件哈希、轨道索引、通道、速度、拍号、标记与音符。第 0 轨可能是速度轨。按 `track` 过滤，按 `next_offset` 翻页。支持不超过 32 MiB、使用 PPQ 的 SMF 0/1。非 4/4 文件只报告 tick。同一轨道、通道、音高的重叠事件按先进先出配对，时值不含延音踏板的延长。
2. 用 `fl_edit_midi` 的 `expected_sha256` 锁定已读文件。每个 `edits` 元素以 `index` 指定轨道，可设置 `name`、`shift_ticks`、`velocity_scale` 和 `channel`。位移作用于音符和通道控制事件，元事件和 SysEx 保持原位置。多通道轨禁止整体合并到单通道。输出写到新文件。
3. 用 `fl_export_midi` 整理已提取的 `bridge_notes`。每轨支持 `name`、`channel`、`offset_bars`、`notes`，起点接受 `time_bars` 或 `start_bars`。这是固定速度、固定拍号的音符导出。若要保留原文件的变速、控制器与弯音数据，使用 `fl_edit_midi`。
4. 所有 MIDI 输出都会核对音符开关配对、数量与落盘内容。已有文件返回 `OUTPUT_EXISTS`。提取工具的回执在 `midi_receipt`，其余工具直接返回 `verified` 与 `sha256`。
5. 用 `fl_prepare_stems` 的 `stems` 列表指定各轨 `path` 和可选 `name`，`output_dir` 必须是新目录。先设 `preview=true` 查看计划。默认复制文件并比对哈希。设 `align=true` 后，仅处理同采样率的 PCM 16/24/32 位或浮点 WAV，按 `[start_frame, end_frame)` 取段，在开头补 `offset_frames` 帧静音，尾部补齐到同一长度。逐采样核对，并将来源和校验值写入 `manifest.json`。对齐模式会重写 WAV 容器，原文件附加元数据不会迁移。

以上工具不在 FL 内放置剪辑、不保存 FLP，也不自动分配乐器。需要在 FL 中导入整理后的文件。

## 钢琴卷帘写入边界

`fl_write_piano_roll_notes` 仍使用原有平台脚本机制，会操作编辑器。有禁止图形界面操作的要求时，只使用前面的离线工具。若在允许操作界面的环境中指定 `channel`，应先打开目标钢琴卷帘。可以另传 `expected_channel_name` 和 `expected_pattern`。通道选择或重定向未确认时不会下发音符脚本。通道架回读与编辑器当前通道仍有区别，控制器无法原子地保证脚本执行期间目标不变。

Windows FL 2026 的回执会核对写入前后音符数量，无法证明每个音的内容正确。`NOTE_COUNT_MISMATCH` 或 `TARGET_CHANGED` 可能表示已经写入部分内容，请先检查再决定是否重试。不要直接重发追加操作。

## 故障定位

缺包或原生库加载失败时，查看报错内的 `module`、`error` 与 `install_argv`。每个列表是一组独立参数，使用 MCP 自己的解释器。Basic Pitch 0.4.0 在 Windows Python 3.12 上按仓库约定用 ONNX 后端。其包元数据仍声明了旧版 TensorFlow，`pip check` 会报告缺项。用 `fl_audio_doctor` 的 ONNX 加载结果和一次真实录音转写检查实际可用性。CREPE 属于独立可选后端。

运行录音集成测试时，可将 `FLMCP_TEST_LEAD` 和 `FLMCP_TEST_DRUMS` 设为两份已授权、采样率相同的 WAV 路径。测试使用临时目录，不会启动 FL。
