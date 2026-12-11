# AgentBridge Engineering Guidelines

以下约束同时适用于 Antigravity 与 Codex CLI（Astra / Sol）：

## 1. 避免过度防御性哈希（克制使用哈希）
- 仅在**防止不可逆覆盖**（如原稿 `source.sha256`、外部定稿路径漂移校验）或**必要的内容寻址/路径安全化**（如 `workflow_digest`、临时锁文件名）处保留**单层轻量哈希**。
- **禁止哈希套哈希**：同一份记录不得同时维护两套 64 位摘要（例如既用 `op_id` 做内容寻址又追加 `record_sha256`）。
- **禁止在审批/MCP/插件层叠多余校验码**：审批门禁已由一次性 `checkpoint_id` 锁定版本，不再引入 `full_preview_sha256` 类强制回传哈希制造交互摩擦。
- **禁止要求模型手工抄写冗余哈希**：只读参考文件（如 `evidence`）或已包含完整 `text` 的基线，不得强制模型逐个计算并填写 64 位 SHA-256。

## 2. 避免隐蔽的短硬编码超时与限制
- 不得未经明确说明引入隐蔽的短超时、静默截断或低轮次预算；长耗时节点/多节点流程须预留充足默认时长，并支持环境变量或显式配置覆盖。
- 发生超时或停滞时，错误信息必须如实反映真实原因与触发阈值，不得用总节点超时文案掩盖内部空闲/重连阈值。
- 上游可恢复提示（如 Codex WebSockets 降级到 HTTPS）在后续 `turn.completed` 正常完成时不得误判失败或丢弃结果。

## 3. 开发仓与运行目录隔离
- 开发与回归测试一律在 `D:\AI\AgentBridge\AgentBridgeWorkbench` 进行，串行通过 `python -I -B -m unittest discover -s tests` 与 `python -B -m pytest -p no:cacheprovider -q tests` 后再同步到运行目录 `D:\AI\AgentBridgeWorkbench`。
- 同步前先核对运行目录是否有尚未合入开发仓的本地插件改动（例如 `mcp_server.py` 中的修订审阅面板），避免直接覆盖丢失功能。
- 未经用户明确要求，不执行 `git commit` 或 `git push`。
