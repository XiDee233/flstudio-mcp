# 回读已保存的 FL Studio 工程

`fl_inspect_project_file(path)` 读取本地 FLP，或含唯一 FLP 的 ZIP。工具只检查保存到磁盘的内容。它不连接 FL，不加载插件，也不会把压缩包解到磁盘。

## 直接调用

在仓库根目录的 PowerShell 中，将最后一个参数替换为待查文件。此方法可以在客户端重连之前使用。

```powershell
& '.\.venv\Scripts\python.exe' -B -X utf8 -c "import json,sys; from fl_studio_mcp.tools.project_file import fl_inspect_project_file as inspect; print(json.dumps(inspect(sys.argv[1]),ensure_ascii=False,indent=2))" 'D:\Example\project.flp'
if ($LASTEXITCODE -ne 0) { throw 'Python 调用失败' }
```

命令启动成功后仍需检查 JSON 中的 `status` 和 `ok`。在客户端重连 `fl-studio` MCP 服务后，可直接调用同名工具。

## 结果

- `parsed` 表示所检查的结构可解析。另查 `missing_audio` 与 `unresolved_audio`。解析成功不保证工程可播放，也不表示所有采样都齐全。
- `partial` 表示只确认了部分字段。`ok=false`，原因见 `issues`。不支持的音符布局返回空值，不支持的 Playlist 数据块列在 `playlist.unparsed_blocks`。
- `rejected` 表示路径、容器、事件边界或读取限制未通过检查。详见 `error`。

`version` 是文件中保存的版本。当前运行的 FL 可以比它新。`header.declared_channels` 来自工程头，`channels` 按工程内 ID 列出通道。`patterns` 汇总同一编号的名称与音符记录数，不输出音符内容。每个 Playlist 片段带有从 1 开始的轨道号、起点、长度、终点及通道或 Pattern 引用。位置和长度以 tick 计，四分音符数为 tick 除以 PPQ。`tempo_bpm` 只反映存储的速度，不推算速度自动化。标记区分编排和 Pattern 作用域。

本地采样相对路径以 FLP 所在目录为基准。只检查本地常规文件存在性，不读取音频内容，不展开环境变量，不搜索 FL 浏览器目录。ZIP 按压缩包内 FLP 所在目录解析路径，比较时忽略大小写。仅文件名命中、同名候选、目录逃逸和无法确认的引用均须复核。ZIP 中的音频条目只核对目录，未校验音频内容或音频 CRC。

## 核对实时数据

`fl_get_project_state.channel_count` 反映当前通道组。未取得全局实时计数时，`channel_count_global` 为空。不要直接将文件里的通道 ID 当作当前组的索引。

`fl_pattern_get_length(index, saved_project_path)` 可把实时读数与指定文件对照。旧版字段 `length_beats` 保留原始值，`length_ticks`、`length_bars` 保留按四分音符换算的历史结果。先看 `length_check`。不提供参考文件时，单位为未验证。若 Pattern 编号、名称和 PPQ 一致，且保存的所有相关片段长度相同，工具才会比较四分音符、十六分步进和 tick 三种解释。只有单一解释吻合才返回 `matched_unit`。片段可能经过裁切、拉伸或循环，工程也可能已修改。该结果只说明与片段相符，不会改动控制器、全局设置或原返回值。

## 边界

按已知的明文布局检查 FL 8.1.0 起、早于 26.1.7 的文件。额外支持 26.2.3.5893 且事件 169 为 15 的布局，已核对 88 字节 Playlist 记录。音频片段的内部偏移只提供原始值，不推断时间单位。其他较新或缺少版本的文件只报告可验证的框架。Playlist 支持 32、60、80、88 字节记录，布局依据版本及事件 169 决定。单个 FLP 上限 64 MiB，ZIP 最多 10000 个成员，中央目录不超过 8 MiB，FLP 成员须为存储或 Deflate。拒绝加密、分卷、ZIP64 目录、链接、不安全的成员路径和重复文件名。最多展示前 1000 个片段，统计覆盖所有通过校验的片段。

格式核对可查阅 [FLP 事件结构](https://fileformats.org/audio/music-project/flp/fl26/events/)、[Playlist 记录](https://fileformats.org/audio/music-project/flp/fl26/playlist-items/)、[Pattern 音符记录](https://fileformats.org/audio/music-project/flp/fl26/notes/) 和 [Image-Line 脚本接口](https://www.image-line.com/fl-studio-learning/fl-studio-online-manual/html/midi_scripting.htm)。
