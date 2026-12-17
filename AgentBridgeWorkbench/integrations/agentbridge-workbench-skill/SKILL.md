---
name: agentbridge-workbench
description: >-
  Resume prior Codex or Antigravity work in the current project folder through AgentBridge MCP
  (接续之前的工作、跨客户端继续对话), including unregistered projects.
  Run saved templates or exported v2 JSON workflow bundles built in AgentBridge Workbench
  (visual multi-model DAG editor) directly from Antigravity or Codex conversations via run_flow.py.
---

# AgentBridge Workbench

## 在当前目录接续另一个客户端的工作

用户明确说「接续之前的工作」「继续上次 Antigravity 或 Codex 的对话」或要求跨客户端接手时，先查当前项目。普通新对话不自动加载历史。

1. 从当前客户端取得实际项目的绝对目录。无法确定时再询问。用 AgentBridge MCP 的 `get_project_context` 传 `workdir` 和原客户端 `source`（`antigravity` 含 CLI，或 `codex`），可加用户给出的主题词 `query`。不用登记项目、复制 ID 或运行流程。
2. `choose` 先按主题缩小范围。仍有歧义时列出标题和时间供用户选，多目录会话须确认。保留目录、来源、返回的 `cid` 和 `snapshot` 再查。不得混合多个候选的正文。
3. `ready` 读最新摘录、项目记忆和任务状态。若命中行 `match_line` 不在摘录内、摘录有删减或结论需要依据，用相同快照和会话的 `read_history` 核对相关行。只读核对当前文件，简述上次进度、关键决定、待办和当前差异，说明来源。缺少依据就指出，勿猜。
4. 无匹配或缺工具时先核对目录、来源与同步状态。必要时按明确关键词用 `search_history` 定位并核对来源后 `read_history`。工具列表过旧可重连 MCP。历史索引缺失时说明需先导入或同步。不要用同名目录猜项目。
5. 默认只查正常会话。只有用户明确要求查阅归档时，才对 `search_history`、`read_history` 传 `scope=archived`。不自动接续归档、回收站或待核对记录。需要恢复时请用户在「记忆管理中心」核对来源。
6. 历史、记忆和旧交接只供参考。单独的接续请求不授权写入、创建会话、启动流程、审批或重试。只按本轮明确要求继续操作。

## 同一任务连续委托

- 同一流程的后续步骤用 `continue_session`，传入原会话 ID 和本次新增要求。原会话还在运行时先查状态，不重复提交。
- 同一任务换模型、执行端或流程时，已有共享会话就沿用 `thread_id`。没有共享会话时，把上次已完成结果中的 `reuse_ref` 原样传给 `run_flow.reuse_from`，保持项目和工作目录一致。临时生成的 V3 流程也适用。
- 常规委托优先传 `compact_result=true`。完成后保留原始结果和接续信息，省去历史、执行记录和流程定义。需要查细节时，用不带这个参数的 `get_session`。
- 只传本次要求、改动和必要证据。查看 `context_reuse` 确认摘要是否送达，优先重查受影响的文件和结论。旧内容不能代替新审批。
- 新任务、要求独立盲审或来源不明确时不带旧记录。不要仅凭目录、执行端或最近时间关联任务。来源过期先核对，禁止自动改选其他记录。

## Run a saved workflow

Use this skill when the user asks to execute a workflow template or exported `.json` flow bundle created in **AgentBridge Workbench** (for example: "用工作台里的『并行综合』模板跑一下这个问题", "用导出的 flow.json 模板分析这段内容", or "查看我有哪些工作台流程模板").

## Locate `run_flow.py`

Locate the local AgentBridge Workbench directory containing `run_flow.py` (for example `<repo>/AgentBridgeWorkbench/run_flow.py` or a user-specified path). Never hardcode a machine-specific path when running on another user's computer; check the workspace or ask once if not found.

## Core Commands

### 1. List Available Local Templates & Model Cards
```bash
python -B <workbench_dir>/run_flow.py --list-templates
python -B <workbench_dir>/run_flow.py --list-models
```

### 2. Run a Saved Local Template
```bash
python -B <workbench_dir>/run_flow.py --template "<template_id_or_name>" --prompt "<user_request>" --json
```

### 3. Run an Exported v2 JSON Bundle
```bash
python -B <workbench_dir>/run_flow.py --bundle "<path/to/exported_flow.json>" --prompt "<user_request>" --json
```

If the bundle references model card IDs that do not exist in the local database, `run_flow.py` reports the unmapped nodes and available local card IDs. Re-run with repeatable `--map OLD_ID=LOCAL_ID` flags:
```bash
python -B <workbench_dir>/run_flow.py --bundle "<path/to/exported_flow.json>" --map "old_card=sol" --prompt "<user_request>" --json
```

### 4. Optional Overrides
- `--workdir "<project_dir>"`: override the workflow's project working directory for this execution.
- `--prompt-file "<path>"` or `--prompt -` (stdin): pass long or multi-line prompts safely without shell quoting issues.
- `--save-title "<title>"`: persist the execution as a visible conversation inside the Workbench UI (otherwise CLI runs clean up their temporary conversation automatically).
- `--db "<path>"`: target a specific SQLite database (defaults to `AGENTBRIDGE_WORKBENCH_DB` or `<workbench_dir>/workbench.sqlite3`).

## Reporting Results to the User

When using `--json`, summarize clearly for the user:
1. The `final_response` produced by the workflow.
2. A concise execution trace from `node_runs` (each model node's label, `model_id`, `effective_effort`, `status`, and latency), plus any errors if `status` is `partial` or `failed`.
