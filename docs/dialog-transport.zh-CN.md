# FL Studio 弹窗与播放回执

在客户端重新连接 `fl-studio` MCP 服务后可使用新版工具。无需替换设备脚本。测试或升级时请勿用打开的工程试发命令。

## 读取弹窗

调用 `fl_get_dialog_state()` 可读取单个可见 FL Studio 主窗口所对应的进程、主窗状态及可见弹窗。仅支持 Windows 上的 FL64.exe。未发现唯一主窗口会返回 `unavailable`。名称和正文优先从 WM_GETTEXT 读取，FL 自绘消息及按钮额外查询这些控件自身的辅助功能文本。读不到的内容保持为空。

`fl_get_dialog_state(include_preview=true)` 仅在主窗禁用、有唯一可见活动弹窗、该弹窗是主窗直接拥有的 TMsgForm，且进程和子窗口归属通过核验时才会请求绘制。工具使用 PrintWindow 将弹窗绘制到私有内存，返回 `preview.mime_type`、`preview.base64` 和 `preview.sha256`。客户端可将 base64 解码为 PNG。预览默认关闭，不读取桌面，不写出文件。调用方仍应注意客户端可能保存包含工程信息的返回内容。窗口变化、空白或超限时不返回图像。系统绘制可能阻塞，图像也可能缺少自绘内容。

**所有 TMsgForm 均只读。** 即使正文、按钮和图像均可读，也不允许通过本工具响应。哈希仅用于比对图像，不能证明按钮用途。

## 标准保存确认

只有 `status=save_confirmation` 且 `allowed_actions` 明确包含目标动作时才可考虑调用 `fl_respond_to_save_dialog(snapshot_id, expected_pid, expected_project_name, action)`。需先取得用户对本次保存或取消的明确授权。工程名包含 .flp 扩展名，不含目录。动作仅限 `save`、`cancel`。

- 仅识别原生 #32770 弹窗。要求同一进程和窗口、确切的工程名与提示原文、唯一正文和三个已启用的标准按钮，且按钮文字与 ID 完全匹配。另存为、覆盖、丢弃和其他未识别对话框均不支持。
- 同一服务进程只保留最新的一次性快照，有效期 30 秒。重新读取会使旧快照失效。执行前再次检查窗口身份和内容。只向已验证目标发送一次标准按钮消息，不控制键盘、鼠标或焦点。
- `dispatched=true` 仅说明消息送达。不会断言已写入磁盘，也不会处理后续弹窗。可用 `fl_inspect_project_file` 独立核对磁盘文件。超时或状态变化时请重新读取，不要自动重试。

## 播放及定位

`fl_play`、`fl_stop`、`fl_toggle_play`、`fl_record`、`fl_set_song_position` 在发送前读取当前状态，每次调用至多发送一次写命令。收到设备响应后，在 MCP 工作线程中间隔短暂等待，预算 350 毫秒，最多回读五轮。前置检查、设备处理和系统调度时间另计。工程令牌可用时会随写命令和回读一起校验。旧设备缺少令牌时 `project_guarded=false`，无法排除同时切换了工程。

连续两次观测与目标吻合时才给出 `verified=true` 和 `applied=true`。定位使用设备的毫秒与当前 BPM 换算，允许 2 毫秒误差及播放时的短暂前移。回执只反映采样时间内的状态，不能保证稍后不会发生回环或外部操作。

没有完成核验时 `verified=false`。明确未发送时 `applied=false`，发送结果或生效情况不明时 `applied=null`。返回的播放和位置值只来自实际回读。请用 `fl_get_play_state` 或 `fl_get_song_position` 再次查询，避免重复写入或切换录音。
