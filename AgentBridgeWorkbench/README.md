# AgentBridge Workbench

在浏览器里编排本机工具和多个模型，用同一个工作台在 Codex、Antigravity 和网页之间接续任务。工作台保存流程、执行记录与人工审批位置。连接外部模型、导入聊天、提取项目记忆和代理保护均可按需配置。

## 用项目接续工作

只想换客户端继续聊，无需登记每个项目。历史已同步、两端已连接同一个 AgentBridge MCP 时，在 Codex 打开原项目目录，说「接续之前在 Antigravity 的工作」。反向也可以。多个可能的聊天会先让你选择。

要保存进度、绑定流程或管理工具权限，再打开「项目中心」，把常用目录与原来的历史分类关联起来。可在同一处查看项目进度、决策、任务、成果和 Git 状态。选择历史消息后可预览交接给 Codex、Antigravity 或工作台。模型请求前可核对本轮引用、目录权限和工具模式。详细步骤见[项目中心与跨客户端接管](./USER_GUIDE.md#十二项目中心与跨客户端接管)。

## 第一次使用

| 安装包 | 启动方法 | 需要准备 |
|---|---|---|
| Windows x64 便携包 | 完整解压后双击 `Start-AgentBridge.cmd` | 内含 Python 3.13.17 和已构建的前端，使用本机浏览器 |
| 源码包 | Windows 双击 `Start-AgentBridge.cmd`，macOS / Linux 运行 `sh ./start_workbench.sh` | Python 3.12 及以上，历史检索需要 SQLite FTS5 和 trigram 分词器 |

两种包都无需 Node.js 即可使用。请解压到自己有写权限的本机目录。Windows x64 已进行离线启动验证，macOS 和 Linux 入口尚未在对应系统实测。模型客户端、账号、密钥、ZoteroIntroLib 及用户数据需自行准备。

1. 启动后访问终端显示的本机网址，默认是 `http://127.0.0.1:8765/`。保留终端窗口。停止服务时回到终端按 Ctrl+C。
2. 新数据库首次打开时会显示**设置向导**。只想体验界面可点「保留现状并完成」。已有工作台可从「快速上手 & 案例 → 设置向导」进入。
3. 先打开「流程库」里的 **Zotero 审批演示**（`zotero_v3_gated`），输入一个主题，查看候选、预览和两次人工确认。这个内置演示使用模拟模型和数据。其他流程中的模型节点可能访问真实服务。
4. 需要真实调用时，在「模型库」核对模型 ID 和可执行文件，测试连接。再到「模型总开关 & MCP」检查角色绑定和项目覆盖。工作台支持 Codex CLI、Antigravity CLI、OpenAI 兼容 API 与 Ollama。预设名称只是示例，具体模型 ID 和推理等级取决于自己的账号和客户端。

## 数据位置和隔离试用

默认的 `workbench.sqlite3` 在工作台目录，模型注册表默认位于 `~/.agentbridge/registry.json`。同一用户的两份安装可能共用模型配置。历史索引在主数据库所在目录下的 `data/antigravity_history/`。要和旧版本分开试用，请同时指定**单独的数据库目录和注册表**。以下命令在新解压的 Windows 便携包目录内运行，端口 0 会自动选择空闲端口。

```powershell
.\Start-AgentBridge.cmd --port 0 --db ".\trial\workbench.sqlite3" --registry ".\trial\registry.json"
```

在源码目录也可以运行 `python -I -B run_workbench.py --port 0 --db ./trial/workbench.sqlite3 --registry ./trial/registry.json`。启动参数优先于环境变量 `AGENTBRIDGE_WORKBENCH_DB` 和 `AGENTBRIDGE_REGISTRY`。关闭浏览器标签页后，本地服务仍可运行。退出前请到「后台任务中心」核对独立后台任务。

## 跨客户端使用

- 在向导的「连接客户端」页选择 Codex 或 Antigravity，复制 TOML 或 JSON 条目，合并进各自的 MCP 配置，再重新加载连接。两端应指向同一份数据库、同一份注册表。迁移目录后重新生成配置。向导不会改写客户端文件。
- 如需检索旧聊天，在「数据与网络」授权来源。Antigravity 包括已有可读记录。Codex 按填写的 UTC 起点导入可见消息。默认每 30 秒检查一次，随工作台服务运行。只启用其中一端也可以使用。历史、记忆和备份包含未加密的可读内容，请存放在私人目录。
- 通过「历史检索」找原文、复制接续指令。通过「后台任务中心」查看运行状态、暂停或终止受管任务。历史搜索结果可返回发起查询的客户端，引用的记忆可能随提示词发送给模型。切换客户端后保留原有审批要求。
- 在「记忆管理中心」按来源和项目查看会话、关联记忆及引用状态。客户端归档会暂停接续，确认已删除的会话进入可恢复的回收站，原目录暂不可用时先标为待核对。本地清理不改动客户端原始聊天。详见[归档、删除与恢复](./USER_GUIDE.md#记忆管理中心)。
- Windows 上可选择启用 Clash Verge Rev 系统代理检查。默认等待 120 秒。工作台检测到代理关闭或节点改变时会停止受保护的调用。应用内检查无法保证固定出口 IP，不修改防火墙。

更多用法见[中文使用手册](./USER_GUIDE.md)，包括工作目录、权限、流程导入、命令行和[配套 Skill](./integrations/agentbridge-workbench-skill/SKILL.md)。

## 从源码构建

源码包提供后端、前端源码、已构建资源和打包脚本。仅修改前端时需要 Node.js 和 npm。在 `frontend/` 执行 `npm ci`，然后执行 `npm run build`。已有匹配依赖时可以直接构建。回到工作台根目录，用 `python -I -B tools/write_notices.py` 更新第三方声明。完整仓库含测试集，可依次执行以下命令。

```sh
python -I -B -m unittest discover -s tests
python -B -m pytest -p no:cacheprovider -q tests
```

在 Windows x64 上构建并验证两种安装包。下例使用本地版本标识，文件只写到 `data/release/`。首次构建 Windows 包需要从 python.org 获取官方嵌入式 Python，脚本核对归档摘要。已有对应缓存时加 `--offline`。仅打源码包可用 `--target source --offline`。

```sh
python -I -B tools/package_workbench.py --version 0.8.0-rc.1
python -I -B tools/check_release.py data/release/AgentBridgeWorkbench-0.8.0-rc.1-source.zip data/release/AgentBridgeWorkbench-0.8.0-rc.1-windows-x64.zip
```

打包脚本只选取清单内的程序、模板、静态资源和文档。请勿分享运行过的整个目录。第三方组件声明见 [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)，便携包另含 `runtime/LICENSE.txt`。本项目暂未添加项目许可证。
