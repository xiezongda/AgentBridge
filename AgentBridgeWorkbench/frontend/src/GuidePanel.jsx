import { useState } from 'react'
import { ArrowUpRight, BookOpen, ChevronDown, Copy, SlidersHorizontal } from 'lucide-react'
import { api } from './api.js'

const cases = [
  {
    id: 'models',
    title: '案例 1：3 分钟学会实时换模型与推理强度（流程不动，节点随时换）',
    steps: [
      '打开「模型总开关 & MCP」，在「全局角色绑定」找到 planner，选择 Neon 和可用的推理强度，再点击该行「保存」。',
      '在「项目覆盖」输入 my_project，点击「打开项目」。为 reviewer 选择 Astra 和 high，保存后这个项目会优先使用该设置。',
      '运行文献素材流，展开会话的「实际使用的模型绑定」核对角色与强度。暂停时也可在审批区覆盖本次运行的后续节点。',
    ],
    prompt: '请先用 list_models 核对模型卡与角色。把全局 planner 绑定到 neon，再用 switch_model_binding 把 my_project 的 reviewer 绑定到 astra，推理强度设为 high。请回报本项目生效的绑定。',
    actions: [{ label: '去模型总开关', registry: true }],
  },
  {
    id: 'literature',
    title: '案例 2：Zotero → Obsidian 文献素材库双闸门实战',
    steps: [
      '在「本地工具配置」选择真实模式，填写包含 cli.py 的 ZoteroIntroLib 目录并保存。先在 ZoteroIntroLib 配好 Zotero 和 Obsidian 路径。初次练习可选择演示模式。',
      '在 Antigravity 或 Codex 粘贴下方话术，也可在工作台打开 zotero_obsidian_live，输入同一主题并启动会话。',
      '第一道闸门显示检索候选。核对题名、来源和相关性后批准，流程会生成只读摘录预览。证据审查通过后进入第二道闸门。',
      '第二道闸门核对原文依据、目标笔记和 run_id。确认这批写入后批准，最后查看写入回执。',
    ],
    prompt: '请用 run_flow 启动 zotero_obsidian_live，主题为「城市绿地与夏季气温的关系」。第一道闸门请展示 Zotero 候选和 checkpoint_id。等我批准后再继续生成摘录预览。第二道闸门请展示原文依据、run_id 和计划写入项，等我再次明确批准后再写入 Obsidian。',
    actions: [
      { label: '打开该流程', entry: { flowId: 'zotero_obsidian_live', target: 'run-flow' } },
      { label: '配置本地工具', entry: { target: 'tool-settings' } },
    ],
  },
  {
    id: 'research',
    title: '案例 3：科研课题与数值模拟全流程实战',
    steps: [
      '打开「科研课题研究与计算流」，输入研究问题、已有数据、对照条件及可量化的验收指标。需要执行本地独立验证时，填写待实施和验证的项目目录，把「工程验收模式」设为真实。',
      '先看 Astra 的假设审查与 Neon 的研究计划。核对检验变量和通过条件，再批准 gate_lock_hypothesis，启动 Sol 实现。',
      '查看独立验证器回执和 Astra 的结论审计，对照数值结果、验收阈值与适用范围。有关键证据缺口时按审计意见补齐。',
      '在 gate_confirm_release 核对可发布结论与对应证据，再决定是否发布。',
    ],
    prompt: '请用 run_flow 启动 research_project_flow，研究「排队模型中改变服务窗口数量对平均等待时间有何影响」。先提出可证伪假设、对照方案和独立验证标准，等我在 gate_lock_hypothesis 批准后实现。结论审计时分开写模拟观察、候选机制和已验证机制，并在 gate_confirm_release 等我检查。',
    actions: [{ label: '打开该流程', entry: { flowId: 'research_project_flow', target: 'run-flow' } }],
  },
  {
    id: 'intent',
    title: '案例 4：用自然语言造一条新流程，自动存入流程库并复用',
    steps: [
      '在「流程库」点击「白话生成流程」，填写名称和下面的话术。用「模型」「人工审批」按钮补齐写在话术里的步骤，保留「自动保存到流程库」。',
      '点击「生成流程」，检查画布中的节点与连线。返回「流程库」，用「自定义」筛选找到它，选择流程即可启动新会话。',
      '在 Antigravity 或 Codex 中也可直接使用同一段话术，请客户端整理为 compile_intent_flow 所需的结构化步骤。默认自动保存，临时预览可显式传入 save_as_template: false。',
    ],
    prompt: '请创建「数据报告复核流程」，目标是按证据复核一份数据报告。步骤依次为：planner 只读归纳指标与数据来源，人工确认要复核的指标，reviewer 只读核对口径并给出逐项结论。在对话中请调用 compile_intent_flow 生成流程，保存到流程库，并回报流程 ID 供下次复用。',
    actions: [{ label: '白话生成流程', entry: { openIntent: true } }],
  },
  {
    id: 'mcp',
    title: '案例 5：一次挂载全局 MCP，在 Antigravity / Codex / Claude Code / 其他 Harness 无缝使用',
    steps: [
      '点击「复制全局 MCP 配置」，将 <WORKBENCH_DIR> 换成工作台的绝对目录。确认客户端能启动 Python 3.12，或指定该解释器的绝对路径。',
      '在 Antigravity、Claude Code 或其他支持 JSON 的客户端，将 mcpServers 条目加入该客户端的全局配置。Codex 或使用表单的客户端，在全局 MCP 设置中选择 stdio，按客户端格式填入配置里的 command 和 args。',
      '让工作台和各客户端使用同一 SQLite 文件与共享注册表。自定义位置时，在 args 追加 --db 和 --registry 及各自路径，再让客户端重新加载配置。',
      '先用下面的话术确认目录可见，再用 bind_project_flow 绑定项目。之后可在任一已配置的客户端查看会话，用同一 session_id 和当前 checkpoint_id 继续审批。',
    ],
    prompt: '请用 list_flows 和 list_models 确认已连到 AgentBridge Workbench。调用 bind_project_flow，把 my_project 绑定到 research_project_flow，把 scientist 设为 astra、推理强度设为 high。告诉我项目与流程 ID。',
    actions: [{ label: '复制全局 MCP 配置', copyConfig: true }, { label: '去模型总开关', registry: true }],
  },
  {
    id: 'project-new-flow',
    title: '案例 6：为新项目从零搭建 V3 流程',
    steps: [
      '先找到本机项目根目录的绝对路径，再给项目取一个工作台 ID，例如 my_project。项目 ID 用来选择流程和角色，工作目录指定模型访问的文件。',
      '在「白话生成流程」填写名称和目标，再添加三个步骤：planner 只读梳理项目 → 人工确认范围 → reviewer 只读给出复核结论。点击「生成流程」，检查连线并保存模板。后续需要实施时，可以在审批后加入 executor，并为它选择「工作区编辑」。',
      '在「新建项目绑定流程」填写项目 ID，选择新模板。节点选「使用角色绑定」时，可用「添加角色覆盖」为本项目换模型或推理强度。保存后点击「使用此绑定」。',
      '在「运行流程」填工作目录和任务，启动会话。查看「待审批预览」，确认后继续。结束时展开「实际使用的模型绑定」，核对每个节点使用的卡片与推理强度。',
    ],
    prompt: '用 AgentBridge Workbench 的 compile_intent_flow 新建「项目目录只读检查」。步骤为 planner 只读梳理仓库结构和测试入口 → 人工确认复核范围 → reviewer 只读核查并列出结论。保存模板并告诉我流程 ID，等我选好项目目录后再启动。',
    actions: [
      { label: '白话生成流程', entry: { openIntent: true } },
      { label: '绑定新项目', entry: { target: 'project-flow-binding' } },
    ],
  },
  {
    id: 'project-library-flow',
    title: '案例 7：把流程库模板绑定到另一个项目',
    steps: [
      '在流程库选择适合任务的模板。以「工程与工具构建流」为例，流程依次拟方案、审批范围、实施、运行验证工具和审查。临时运行时，填任务和工作目录即可。',
      '需要长期复用时，在「新建项目绑定流程」填写新项目 ID，选择同一个模板并保存。可为各项目分别设置 coordinator、executor、reviewer 的模型卡或强度。固定了模型卡的节点优先使用该卡。',
      '点击「使用此绑定」，在「运行流程」填写目标仓库或 Git worktree 的绝对路径。只改本次选模时展开「覆盖本次模型和推理强度」。启动后在「会话记录」继续审批或查看回执。',
      '编辑已有模板并点「保存模板」会更新该模板。仅切换项目、目录或模型时，在项目绑定或运行表单修改。若要独立修改步骤，用「白话生成流程」保存为新模板。',
      '如果要核对真实测试结果，先检查「本地工具配置」里的「工程验收模式」。演示模式返回模拟回执，真实模式下此模板的验证工具会在指定目录运行 Python unittest。',
    ],
    prompt: '用 AgentBridge Workbench 的 run_flow 启动项目 my_project 的默认流程，将工作目录设为当前项目根目录的绝对路径。先给出仓库结构、测试入口和拟定范围。在审批点展示预览和 checkpoint_id，等我决定后继续。',
    actions: [
      { label: '绑定到工程与工具构建流', entry: { flowId: 'engineering_build_flow', target: 'project-flow-binding' } },
      { label: '运行工程与工具构建流', entry: { flowId: 'engineering_build_flow', target: 'run-flow' } },
    ],
  },
  {
    id: 'project-cli-plugins',
    title: '案例 8：指定 Codex、Antigravity 节点的目录与插件',
    steps: [
      '想为单个节点设置 CLI 参数时，从「新建 V2 对话」选择空白流程或现有 V2 模板，进入「编辑流程」。在画布顶部「工作区与插件」设置全流程目录。选中模型节点，展开右侧同名区域，可为它单独指定工作目录和额外目录。保存流程后回对话试跑。',
      'Codex 节点选择 Sol 或 Astra。先在目标目录用模型卡对应的 Codex CLI 检查 plugin list --json 和 mcp list。按需使用受信任项目的 .codex/config.toml，或在 V2 节点的「Codex 额外配置」填已安装插件或 MCP 的配置键，例如 mcp_servers.origin.enabled=true。需要服务授权时先在该 CLI 账号下完成。',
      'Antigravity 节点选择 Neon 或其他 AGY 模型卡。填写工作目录。要在 Antigravity 已有项目内启动时，另填「AGY 项目」的原生项目 ID。需要展开已安装技能时启用「AGY 插件与技能」。在相同的 agy CLI 中用 plugin list、mcp list 检查配置，在节点提示词中点名要用的能力。',
      '使用 V3 时，在「运行流程」填写本次工作目录，Codex 使用自身可加载的用户与项目配置。V3 的「本地工具权限」用于已注册的工作台工具节点。AGY 原生项目参数、技能展开开关和 Codex 额外 CLI 参数在 V2 画布中设置。',
      '先做只读试跑，核对实际工作目录，再用指定的插件或 MCP 做一次可验证的只读操作。工作台从 CLI 启动节点并保存自己的会话。已有的 Codex 或 Antigravity 聊天在各自客户端续接。',
    ],
    prompt: '先报告你的实际工作目录，再使用我指定的已安装插件或 MCP 做一次只读检查，返回所用工具和可核对的结果。如果当前 CLI 看不到该能力，请说明缺少的配置或授权。',
    actions: [
      { label: '新建 V2 对话', templateId: 'blank' },
      { label: '查看模型卡与 MCP', registry: true },
    ],
  },
  {
    id: 'memory-center',
    title: '案例 9 · 管理归档、已删除聊天与项目记忆',
    steps: [
      '在「记忆管理中心」选择来源，用标题或原文查找聊天。点「查看关联记忆」核对每条记忆的来源和引用状态。',
      '客户端归档会暂停接续。已删除的会话进入回收站，来源暂时不可读时先进入待核对。工作台只管理本地副本。',
      '恢复后核对当前状态。清理回收站副本前，请核对受影响的消息、记忆和交接快照。手工填写的项目档案独立保存。',
    ],
    prompt: '请只读查找我在这个目录下已经归档的会话，列出标题和时间。不要恢复、接续或启动流程。',
    actions: [{ label: '打开记忆管理中心', memory: true }],
  },
]

export default function GuidePanel({ onSetup, onRegistry, onFlows, onNew, onMemory }) {
  const [notice, setNotice] = useState(null)

  async function copy(caseId, prompt) {
    try {
      let text = prompt
      if (!text) {
        const { mcp_config_snippet: config } = await api.registry()
        if (!config) throw new Error('共享注册表未返回 MCP 配置。')
        text = typeof config === 'string' ? config : JSON.stringify(config, null, 2)
      }
      await navigator.clipboard.writeText(text)
      setNotice({ caseId, text: prompt ? '话术已复制。' : 'MCP 配置已复制。' })
    } catch {
      setNotice({ caseId, error: true, text: prompt ? '剪贴板不可用，请选中话术手动复制。' : '复制未完成，请在「模型总开关 & MCP」查看配置文本。' })
    }
  }

  function openCaseAction(action, caseId) {
    if (action.copyConfig) return copy(caseId)
    if (action.registry) return onRegistry()
    if (action.memory) return onMemory()
    if (action.templateId) return onNew(action.templateId)
    return onFlows(action.entry)
  }

  return <section className="v3-page guide-page">
    <header className="page-header">
      <div className="page-title"><h1>快速上手 &amp; 案例</h1></div>
      <button className="secondary-button" onClick={onSetup}><SlidersHorizontal size={15} />设置向导</button>
      <button className="secondary-button" onClick={() => onFlows()}><ArrowUpRight size={15} />打开流程库</button>
    </header>
    <div className="v3-page-body guide-body">
      {cases.map(({ id, title, steps, prompt, actions }, index) =>
        <details className="guide-case" key={id} open={index === 0 || undefined}>
          <summary><BookOpen size={17} aria-hidden="true" /><h2>{title}</h2><ChevronDown className="guide-chevron" size={16} aria-hidden="true" /></summary>
          <div className="guide-case-body">
            <ol>{steps.map((step) => <li key={step}>{step}</li>)}</ol>
            <div className="guide-prompt">
              <pre tabIndex={0}>{prompt}</pre>
              <button type="button" className="secondary-button" onClick={() => copy(id, prompt)}><Copy size={15} />复制话术</button>
            </div>
            <div className="v3-actions guide-case-actions">
              {actions.map((action) => <button type="button" className="secondary-button" key={action.label}
                onClick={() => openCaseAction(action, id)}>
                {action.copyConfig ? <Copy size={15} /> : <ArrowUpRight size={15} />}{action.label}
              </button>)}
            </div>
            {notice?.caseId === id && <p className={notice.error ? 'error-text' : 'pass-text'} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
          </div>
        </details>
      )}
    </div>
  </section>
}
