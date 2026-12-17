<h1 align="center">
  <img src="./AgentBridgeWorkbench/frontend/public/favicon.svg" width="42" height="42" alt="" align="middle">
  AgentBridge
</h1>

<p align="center">
  <strong>连接 Codex 和 Antigravity 的本地多模型工作台</strong><br>
  在画布上给模型分工，在关键步骤亲自确认，换个客户端也能接着做。
</p>

<p align="center">
  <a href="https://github.com/xiezongda/AgentBridge/releases/download/v0.8.0-rc.3/AgentBridgeWorkbench-0.8.0-rc.3-windows-x64.zip"><strong>下载 Windows x64 便携包</strong></a>
  · <a href="https://github.com/xiezongda/AgentBridge/releases/tag/v0.8.0-rc.3">v0.8.0-rc.3 预发布说明</a>
  · <a href="./AgentBridgeWorkbench/USER_GUIDE.md">中文手册</a>
  · <a href="#项目验收命令行">项目验收 CLI</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/images/parallel-dark.png">
  <img src="./docs/images/parallel-light.png" width="100%" alt="给笔记加搜索的流程示例。Neon 设计方案，Sol 同时排查风险，Astra 将两份建议整理成开发任务清单。">
</picture>

<p align="center"><em>给笔记加搜索时，Neon 设计方案，Sol 同时排查风险，Astra 把两份意见整理成开发清单。</em></p>

## 先跑一次离线演示

**不需要模型账号、API 密钥或 Zotero。** 先用模拟数据体验一次文献摘录，看看工作台如何在关键步骤等你确认。

1. **启动工作台**　将 [Windows x64 便携包](https://github.com/xiezongda/AgentBridge/releases/download/v0.8.0-rc.3/AgentBridgeWorkbench-0.8.0-rc.3-windows-x64.zip) 完整解压到可写目录，双击 `Start-AgentBridge.cmd`。保留终端窗口，打开它显示的本机地址，默认是 `http://127.0.0.1:8765/`。
2. **选演示流程**　首次打开时点「保留现状并完成」。在左侧「快速上手 & 案例」选 **跑通第一次离线演示**，点「打开离线演示」，确认已填好的主题后点「启动会话」。
3. **核对两次预览**　在「人工审批」里先看候选文献 `Synthetic PDF`，再看第 1 页的摘录 `Synthetic excerpt.`。每次核对后点「批准并继续」。

看到 **已完成** 就跑通了。输出中的 `"offline_demo": true` 表示使用了模拟数据，`"applied": false` 表示没有写入真实笔记。

> 从「快速上手 & 案例」进入会使用内置原版，演示记录保存在本机。「Zotero → Obsidian 文献素材库流」用于连接实际工具，请另行配置。

<details>
<summary>查看流程库截图，找到「Zotero 审批演示」</summary>

![工作台左侧选中流程库，第一行第一张卡片是 Zotero 审批演示，旁边是另一个需要单独配置的文献流程。](./docs/images/flow-library.png)

</details>

<details>
<summary>其他安装方式和隔离试用</summary>

Windows 便携包内含 Python 和已构建的前端。以下两种源码启动方式需要 **Python 3.12+**，无需安装 Node.js。历史检索需要 SQLite FTS5 和 trigram 分词器。

| 你下载的是 | 如何启动工作台 |
| --- | --- |
| [工作台源码包](https://github.com/xiezongda/AgentBridge/releases/download/v0.8.0-rc.3/AgentBridgeWorkbench-0.8.0-rc.3-source.zip) | 解压后，Windows 双击 `Start-AgentBridge.cmd`，macOS / Linux 运行 `sh ./start_workbench.sh`。后两个系统尚未实机验证。 |
| 完整仓库（Git 克隆或 Download ZIP） | Windows 可双击 [启动工作台.bat](./AgentBridgeWorkbench/启动工作台.bat)。也可以从仓库根目录执行下面两行。 |

```sh
cd AgentBridgeWorkbench
python -I -B run_workbench.py
```

**已有旧安装？** 两份安装可能共用模型配置。要单独试用，在新解压的 Windows 便携包目录里打开 PowerShell，指定独立的数据库目录、模型注册表和空闲端口。

```powershell
.\Start-AgentBridge.cmd --port 0 --db ".\trial\workbench.sqlite3" --registry ".\trial\registry.json"
```

升级前先等任务结束，停止旧服务和独立同步进程，备份数据库、历史目录和模型注册表。详见[数据位置和隔离试用](./AgentBridgeWorkbench/README.md#数据位置和隔离试用)。

</details>

## 用自己的模型搭流程

工作台支持 **Codex CLI、Antigravity CLI、OpenAI 兼容 API 和 Ollama**。安装包不含外部客户端、账号或密钥。图里的 Neon、Sol 和 Astra 是示例模型卡，实际可用的模型 ID 和推理等级取决于你的服务。

1. 打开 **模型库 → 添加模型**，选择提供方，填写模型 ID 和对应的 CLI 路径或服务地址。先点「保存卡片」，再点「测试连接」。
2. 点 **新建对话**，在「流程模板」里选 **并行综合**，依次点「创建对话」和「编辑流程」。选中模型节点，在右侧指定模型卡和系统提示词。连线决定每一步能读到哪些上游结果。
3. 参照上图，给两个并行节点分别写上「设计实现方案」和「列出风险与测试用例」，让汇总节点「结合两份意见，按优先级列出开发任务」。保存流程，回到对话输入「给本地笔记加全文搜索，要求离线可用」。

想让流程等待你的决定，可在编辑页点「转换为 v3」，把「人工审批」节点接在需要确认的位置。除离线演示外，其他流程可能调用真实模型或写入文件。启动 v3 流程前，可用「运行前预览」核对工作目录、权限、模型和工具。

## 从 Antigravity 换到 Codex

**只想继续上次的讨论，无需给每个项目建档。** 两端通过 AgentBridge MCP 读取同一份本机历史索引。原始聊天保留在原客户端。

1. 打开 **快速上手 & 案例 → 设置向导**。在「数据与网络」勾选「允许在本机同步聊天历史」，选择 Antigravity 并核对数据目录。
2. 到 **连接客户端** 页，分别把 Codex 的 TOML 和 Antigravity 的 JSON 条目合并到各自的 MCP 配置。确认两端指向同一份数据库和模型注册表，点「完成设置」，在两个客户端重新加载 MCP。
3. 保持工作台服务运行，在「历史检索」里找到原对话后，用 Codex 打开**原来的项目目录**，在新聊天里发送下面这句话。

> 用 AgentBridge 接续我在 Antigravity 里对当前项目的工作。请先核对文件，总结已完成的事、待确认的问题和下一步，暂时不要修改文件。

有多个候选时，按标题和日期选一条。目录变了，可以在「历史检索」找到原文，点「复制接续指令」。反向接续时，在向导里启用 Codex 来源并核对同步起点（UTC）。

**数据范围**　历史同步默认关闭。历史、记忆和备份含可读原文，请保存在私人目录。查询结果可返回发起请求的客户端，被引用的内容可能随提示词发给模型。

## 常用入口

| 想做什么 | 打开哪里 |
| --- | --- |
| 固定项目目录、默认流程和工具权限 | [项目中心](./AgentBridgeWorkbench/USER_GUIDE.md#十二项目中心与跨客户端接管) |
| 查看原文、确认记忆或恢复已删除的会话索引 | [记忆管理中心](./AgentBridgeWorkbench/USER_GUIDE.md#记忆管理中心) |
| 关闭客户端前检查、暂停或终止任务 | [后台任务中心](./AgentBridgeWorkbench/USER_GUIDE.md#10-后台任务中心) |
| 设置 Windows 代理重连等待时间 | [模型库 → 代理重连](./AgentBridgeWorkbench/USER_GUIDE.md#9-代理重连) |
| 在 Codex 里审阅修订、阅读合并后的文稿 | [支持 MCP 对话标签页的桌面端 → 右侧「＋」](./AgentBridgeWorkbench/USER_GUIDE.md#4-在-codex-右侧审阅和阅读全文) |
| 从终端调用工作台流程 | [工作台 `run_flow.py`](./AgentBridgeWorkbench/run_flow.py) · [配套 Skill](./AgentBridgeWorkbench/integrations/agentbridge-workbench-skill/SKILL.md) |

## 项目验收命令行

如果你已有测试脚本，希望模型每次改完代码都由程序独立验收，使用完整仓库根目录的 [`run_agentbridge.py`](./run_agentbridge.py)。它先运行现有测试，记录修改前的结果，再根据计划执行修改、保存差异并复验。要调用工作台里保存的流程，请用 [`run_flow.py`](./AgentBridgeWorkbench/run_flow.py)。

### 先看一个不调用模型的例子

用 Python 3.12+ 在仓库根目录运行[交易汇总示例](./examples/mini_ledger/goal.txt)。它要求修复重复交易、退款和手续费计算。

```sh
python -B run_agentbridge.py validate --config examples/mini_ledger/project.json
python -B run_agentbridge.py start --config examples/mini_ledger/project.json --pause-after baseline_verify
```

示例故意保留了待修复的代码，首次运行 8 项测试会有失败项。看到 `PAUSED`、`pause after baseline_verify` 和退出码 `2`，说明程序已记录修改前的结果，按要求暂停。复制输出里的 `run_dir`，下方命令用它查看详情。

```powershell
$run = '替换为上一步输出的 run_dir'
python -B run_agentbridge.py status --run-dir $run
```

在 `budgets.max_model_calls` 中可看到 `used` 为 `0`。执行 `resume` 后会继续调度模型，执行角色可能修改项目文件。

<details>
<summary><strong>1　接入自己的项目与验收脚本</strong></summary>

1. 复制[外部项目配置模板](./examples/external_project_example.json)，另存为 `project.json`。填写 `goal` 或 `goal_file`、项目目录、独立验收目录、运行目录和可选的只读输入。参照上面的命令替换 `--config` 路径。
2. 在独立验收目录准备测试或测量脚本。`unittest` 查找 `test_*.py`。还支持 `pytest`、命令参数列表 `command`、数值指标 `numeric_metrics` 和产物检查 `artifact`。调度、快照和日志使用 Python 标准库。使用 `pytest` 验收时，请先在当前 Python 环境安装它。
3. 默认由 Neon 制订计划、Sol 修改项目，程序保存差异并独立验收。科学任务可设置 `agents.require_astra: true`，让 Astra 在锁定验收条件前检查假设、单位和判据。用 `scientific_claims` 将每条主张关联到验收器 ID，最终逐条核对证据。可对照[交易汇总配置](./examples/mini_ledger/project.json)和 [Lennard–Jones 配置](./examples/lj_physics/project.json)。

默认规划顺序为 `neon_first`。设置 `agents.planning_order: "astra_first"` 后，Astra 先以只读方式评审科学设计，再由 Neon 制订工程计划。验收通过需要确定性检查通过。启用 Astra 时，还要求每条锁定主张都有证据支持。

**目录规则**　`allow_external_paths` 默认关闭，外部项目模板已显式开启。相对路径以 `project.json` 所在目录为基准。项目、验收和运行目录互不重叠。只读输入可以是文件或目录，须与项目和运行目录分离。`project_dir` 使用 ASCII 路径，避开 cmd.exe 元字符。程序会拦截受保护位置、链接、硬链接和 NTFS 重解析点。`--output-dir` 只用于覆盖工作区内的输出位置，外部运行目录请在配置中指定。

</details>

<details>
<summary><strong>2　选择模型卡，给协调、执行和评审角色分工</strong></summary>

`models` 管理本地模型卡和角色绑定。未给出 `--registry` 时优先使用 `AGENTBRIDGE_REGISTRY`，然后使用 `~/.agentbridge/registry.json`。下面的 PowerShell 示例使用项目内的注册表，请勿提交含个人信息的配置。运行前将 `YOUR_MODEL_ID` 换成实际可用的模型 ID。

```powershell
$registry = './runs/config/registry.json'
python -B run_agentbridge.py models init --registry $registry
python -B run_agentbridge.py models list --registry $registry
python -B run_agentbridge.py models add-card --registry $registry --id codex_review --name 'Codex Review' --provider codex_cli --model-id YOUR_MODEL_ID --effort high --timeout-s 300
python -B run_agentbridge.py models bind --registry $registry --role coordinator --card codex_review --effort high --project example_research
```

`init` 补齐内置模型卡和绑定，`list` 输出脱敏信息。`python -B run_agentbridge.py models profile --registry $registry legacy` 会把命名配置应用到这份注册表的全局绑定。使用 HTTP 后端时，可用 `--api-key-env` 指定存放凭据的环境变量名。

将以下字段合并到项目配置。示例假设 `project.json` 在仓库根目录，注册表中已有 `legacy` 配置。将配置放在其他目录时，请同步调整 `registry_path`。

```json
{
  "project_id": "example_research",
  "agents": {
    "policy_profile": "registry",
    "registry_path": "runs/config/registry.json",
    "profile": "legacy"
  }
}
```

角色解析顺序为 **显式覆盖 → 项目绑定 → 命名配置 → 全局绑定**。推理强度可继承同一模型卡的绑定设置，或使用该卡的默认值。协调和科学评审角色只读，执行角色可写工作区。三个角色均可使用 `agy_cli` 或 `codex_cli`。

模型卡超时默认 300 秒，单次调用还受项目超时和剩余运行预算限制。省略 `policy_profile` 时沿用旧版默认策略和契约哈希。改变已锁定的模型策略后，使用 `revise` 开始新运行。

</details>

<details>
<summary><strong>3　查看进度、暂停、恢复和调整预算</strong></summary>

`status` 显示独立验收结果、模型建议、否决原因、下一步命令、预算、会话和审计文件路径。加 `--full` 可看原始检查点。以下命令按需单独执行，`$run` 为该次运行的目录。

```powershell
# 查看检查点
python -B run_agentbridge.py status --run-dir $run --full

# 任务运行时，在另一个终端指定同一个 $run，请求在当前步骤结束后暂停
python -B run_agentbridge.py pause --run-dir $run

# 确认允许调用模型和修改项目后，继续运行
python -B run_agentbridge.py resume --run-dir $run
```

`start`、`resume` 和 `revise` 支持 `--pause-after`，断点可选 `baseline_verify`、`neon_plan`、`astra_contract`、`sol_exec`、`round_verify`、`neon_review`、`astra_consult`。运行命令退出码为 `0`（验收通过）、`2`（暂停）或 `1`（其他停止或错误）。

| 遇到的情况 | 如何处理 |
| --- | --- |
| 需要补充指导 | 暂停、请求指导或科学评审停止后，用 `--human-note` 与 `--human-reason` 继续。已完成的步骤和经验证的会话 ID 会保留，新审查有独立编号。 |
| 子进程曾中断 | 先按照 `pending_check_items` 确认进程已退出，检查改动和最新审计。`retry` 重试当前步骤。Sol 已写入所需改动时，`reverify` 会记录差异并直接复验。 |
| 预算不足或需要收紧 | 在 `resume` 里提供新上限和 `--budget-reason`。新旧预算、时间和理由会写入 `state.json` 与 `events.jsonl`。 |
| 目标、假设或验收条件变了 | 另存新配置，执行 `revise`。子运行记录父运行、原契约哈希、差异及证据链接，重新跑基线。启用 Astra 时重新评审再锁定。旧运行保留原结果。 |

下面是不同情形的独立示例。`--decision-file` 接受 JSON，支持 `note`、`reason`、`resolve_pending`、`budget_reason` 和 `limits`。

```powershell
python -B run_agentbridge.py resume --run-dir $run --human-note '保留原误差判据，检查积分步长' --human-reason '核对离散化误差'
python -B run_agentbridge.py resume --run-dir $run --decision-file './decision.json'
python -B run_agentbridge.py resume --run-dir $run --resolve-pending retry
python -B run_agentbridge.py resume --run-dir $run --resolve-pending reverify
python -B run_agentbridge.py resume --run-dir $run --max-sol-attempts 6 --max-model-calls 20 --budget-reason '预留两条修复路径的复验预算'
python -B run_agentbridge.py revise --run-dir $run --config './project-v2.json' --reason '更新科学假设与验收判据' --pause-after baseline_verify
```

| `limits` 键 | 默认 | 可配置上限 |
|---|---:|---:|
| `max_sol_attempts` | 3 | 100 |
| `max_model_calls` | 12 | 500 |
| `max_astra_calls` | 4 | 100 |
| `max_plan_revisions` | 2 | 50 |
| `max_consecutive_failures` | 2 | 100 |
| `timeout_s` | 240 | 7200 |
| `max_total_seconds` | 1200 | 86400 |

预算使用有限正整数，模型总调用上限至少等于 Sol 尝试上限。`timeout_s` 是单次子进程上限，由项目配置设置。

恢复时还可设置 `--max-astra-calls`、`--max-plan-revisions`、`--max-total-seconds` 和 `--max-consecutive-failures`。模型服务恢复后可续跑。检测到输入或审计记录被篡改时，当前运行会停止并记录原因。

**旧检查点**　第三阶段检查点支持查看状态，或作为 `revise` 的父运行。正常暂停的旧检查点在续跑时升级格式并保留原契约哈希。若旧检查点在子进程执行中断开，因缺少封存快照，需通过新契约运行收录现有证据。

</details>

<details>
<summary><strong>4　核对文件、日志和差异记录</strong></summary>

| `file_policy` 键 | 默认 | 用途 |
|---|---|---|
| `ignore_globs` | `.git/**`、`__pycache__/**`、`*.pyc`、`.pytest_cache/**`、`*.tmp`、`.venv/**`、`node_modules/**` | 作用于项目和普通只读目录中的文件，清单标记 `ignored` |
| `stream_hash_globs` | `[]` | 指定超过哈希大小阈值仍需校验内容的文件 |
| `max_text_diff_bytes` | 256 KiB | 小型 UTF-8 文本记录为 `content_and_hash`，可生成 unified diff |
| `max_patch_bytes` | 512 KiB | 每次 Sol 尝试的 patch 上限，截断会在执行记录和 patch 中标注 |
| `max_full_hash_bytes` | 16 MiB | 阈值内的大文本和二进制用 64 KiB 分块计算 SHA-256，标记 `stream_hash_only`。超限且未强制哈希的文件标记 `metadata_only`，仅检查大小与修改时间 |
| `max_audit_stream_bytes` | 256 KiB | 每个 stdout 或 stderr 的内联上限。超限保存头尾、原始字节数与截断标记 |
| `max_context_chars` | 16,000 字符 | 模型提示词上限。Neon 命令还受 Windows 命令行长度约束 |

验收目录、源配置、目标文件及显式登记的单个只读文件始终做 SHA-256 校验。项目内由文件验收器明确引用的文件也不受忽略规则或大小阈值影响。普通只读目录内的 `metadata_only` 条目只核验元数据。需要内容完整性时，将对应路径加入 `stream_hash_globs`。

子进程输出暂存到磁盘，解析使用真实输出，审计 JSON 仅保留配置允许的字节数。模型协议 JSON 记录上限为 16 MiB。运行目录内的 `state.json` 保存检查点、验收摘要、指标快照及指针，`events.jsonl` 保存调度事件，`model_*.json`、`<step>.json`、`*.patch` 与 `artifacts/` 保存审计、差异和产物。历史产物封存后复用已记录的 SHA-256，对新增或大小、修改时间发生变化的文件重新哈希。

</details>

<details>
<summary><strong>5　离线测试与兼容入口</strong></summary>

在完整仓库根目录执行以下命令，测试项目验收 CLI。

```powershell
$env:AGENTBRIDGE_RUN_LIVE_TESTS = '0'
python -B -m unittest discover -s tests -v
python -B -m pytest -p no:cacheprovider -q
```

[`run_bridge_loop.py`](./run_bridge_loop.py) 和 [`run_iteration.py`](./run_iteration.py) 保留第一、二阶段的调用方式。工作台有独立的[构建、测试和打包步骤](./AgentBridgeWorkbench/README.md#从源码构建)。

</details>

---

[所有版本](https://github.com/xiezongda/AgentBridge/releases) · [工作台说明](./AgentBridgeWorkbench/README.md) · [中文使用手册](./AgentBridgeWorkbench/USER_GUIDE.md) · [第三方组件声明](./AgentBridgeWorkbench/THIRD_PARTY_NOTICES.md)
