import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import {
  Activity, Brain, FolderKanban, ArrowRight, ArrowUp, BookOpen, ChevronRight, CircleAlert, GitBranch, History, LibraryBig, ListChecks, LoaderCircle,
  MessageSquare, Network, Pencil, Plus, RotateCcw, Settings2, Sparkles, Terminal, Trash2,
} from 'lucide-react'
import { api } from './api.js'
import BrandMark from './BrandMark.jsx'
import ThemeToggle, { useTheme } from './ThemeToggle.jsx'
import FlowEditor, { editorDraft } from './FlowEditor.jsx'
import ModelLibrary from './ModelLibrary.jsx'
import { elapsedMs, formatLatency, RuntimeStatus, runtimeStatus, useElapsedClock } from './runtimeDisplay.jsx'
import { registryCards } from './v3Options.jsx'
import './styles.css'

const RegistryPanel = lazy(() => import('./RegistryPanel.jsx'))
const V3Sessions = lazy(() => import('./V3Sessions.jsx'))
const ProjectCenter = lazy(() => import('./ProjectCenter.jsx'))
const TaskCenter = lazy(() => import('./TaskCenter.jsx'))
const MemoryCenter = lazy(() => import('./MemoryCenter.jsx'))
const HistoryLibrary = lazy(() => import('./HistoryLibrary.jsx'))
const UsageMonitor = lazy(() => import('./UsageMonitor.jsx'))
const GuidePanel = lazy(() => import('./GuidePanel.jsx'))
const SetupWizard = lazy(() => import('./SetupWizard.jsx'))

const templateDescriptions = {
  direct_sol: '用 Sol 单模型对话。',
  draft_review: 'Neon 起草，Astra 审阅。',
  parallel_synth: 'Neon 与 Sol 并行，Astra 综合。',
  blank: '从输入与输出节点开始搭建。',
}

function Rail({ activeId, rooms, page, health, theme, onSelect, onNew, onLibrary, onRegistry, onV3, onProjects, onTasks, onHistory, onMemory, onMonitor, onGuide }) {
  return (
    <aside className="rail">
      <div className="brand"><BrandMark className="brand-mark" /><div><strong>AgentBridge</strong><small>WORKBENCH</small></div></div>
      <button className="new-chat" onClick={onNew}><Plus size={17} />新建对话</button>
      <nav className="room-list" aria-label="对话列表">
        <h2>对话</h2>
        {rooms.map((room) => <button className={`room-button ${room.id === activeId && page === 'chat' ? 'active' : ''}`} aria-current={room.id === activeId && page === 'chat' ? 'page' : undefined} key={room.id} onClick={() => onSelect(room.id)}><MessageSquare size={15} /><span>{room.title}</span></button>)}
        {!rooms.length && <small className="rail-empty">暂无对话</small>}
      </nav>
      <div className="rail-bottom">
        <nav className="rail-navigation" aria-label="工作台导航">
          <button className={`room-button ${page === 'library' ? 'active' : ''}`} aria-current={page === 'library' ? 'page' : undefined} onClick={onLibrary}><LibraryBig size={16} /><span>模型库</span></button>
          <button className={`room-button ${page === 'registry' ? 'active' : ''}`} aria-current={page === 'registry' ? 'page' : undefined} title="模型总开关 &amp; MCP" onClick={onRegistry}><Settings2 size={16} /><span>模型总开关 &amp; MCP</span></button>
          <button className={`room-button ${page === 'projects' ? 'active' : ''}`} aria-current={page === 'projects' ? 'page' : undefined} title="项目中心" onClick={onProjects}><FolderKanban size={16} /><span>项目中心</span></button>
          <button className={`room-button ${page.startsWith('v3-') ? 'active' : ''}`} aria-current={page.startsWith('v3-') ? 'page' : undefined} title="流程库" onClick={onV3}><GitBranch size={16} /><span>流程库</span></button>
          <button className={`room-button ${page === 'tasks' ? 'active' : ''}`} aria-current={page === 'tasks' ? 'page' : undefined} title="后台任务中心" onClick={onTasks}><ListChecks size={16} /><span>后台任务中心</span></button>
          <button className={`room-button ${page === 'history' ? 'active' : ''}`} aria-current={page === 'history' ? 'page' : undefined} title="历史检索" onClick={onHistory}><History size={16} /><span>历史检索</span></button>
          <button className={`room-button ${page === 'memory' ? 'active' : ''}`} aria-current={page === 'memory' ? 'page' : undefined} title="记忆管理中心" onClick={onMemory}><Brain size={16} /><span>记忆管理中心</span></button>
          <button className={`room-button ${page === 'monitor' ? 'active' : ''}`} aria-current={page === 'monitor' ? 'page' : undefined} title="消耗监控" onClick={onMonitor}><Activity size={16} /><span>消耗监控</span></button>
          <button className={`room-button ${['guide', 'setup'].includes(page) ? 'active' : ''}`} aria-current={['guide', 'setup'].includes(page) ? 'page' : undefined} title="快速上手 &amp; 案例" onClick={onGuide}><BookOpen size={16} /><span>快速上手 &amp; 案例</span></button>
        </nav>
        <ThemeToggle preference={theme.preference} onChange={theme.changeTheme} />
        <div className="connection"><span className={`indicator ${health}`} />{health === 'online' ? '本地服务已连接' : health === 'offline' ? '本地服务未连接' : '正在连接本地服务'}</div>
      </div>
    </aside>
  )
}

function FlowChips({ workflow, models }) {
  const cards = new Map(models.map((card) => [card.id, card]))
  return <div className="flow-chips" aria-label="当前流程">{(workflow?.nodes ?? []).map((node) => <span className={`flow-chip ${node.type}`} key={node.id}>{node.type === 'model' && <Sparkles size={12} />}{cards.get(node.config?.model_card_id)?.name ?? node.label ?? node.id}</span>)}</div>
}

const traceWorkspaceLabels = {
  workdir: '工作目录', extra_dirs: '额外目录', agy_project: 'AGY 项目', agy_mode: 'AGY 模式',
  enable_plugins_and_skills: 'AGY 插件与技能', agy_agent: 'AGY 智能体', sandbox_mode: 'Codex 沙箱模式',
  codex_profile: 'Codex 配置档', codex_trust: 'Codex 信任工作区', extra_cli_config: 'Codex 额外配置',
}

function TraceWorkspace({ settings }) {
  if (!settings) return null
  return (
    <details className="trace-attempts">
      <summary>工作区与插件</summary>
      <dl className="trace-workspace">
        {Object.entries(traceWorkspaceLabels).map(([field, label]) => {
          const value = settings[field]
          if (value == null) return null
          const display = typeof value === 'boolean' ? (value ? '启用' : '禁用')
            : Array.isArray(value) ? value.join('\n') || '无' : value
          return <div key={field}><dt>{label}</dt><dd>{display}</dd></div>
        })}
      </dl>
    </details>
  )
}

function TurnTrace({ turn, restoring, restore }) {
  const runs = Array.isArray(turn.node_runs) ? turn.node_runs : Object.values(turn.node_runs ?? {})
  const running = turn.status === 'running' || runs.some((run) => run.status === 'running'
    || (run.attempt_log ?? (Array.isArray(run.attempts) ? run.attempts : [])).some((attempt) => attempt.status === 'running'))
  const now = useElapsedClock(running)
  return (
    <details className="turn-trace">
      <summary><ChevronRight size={14} className="trace-chevron" /><GitBranch size={15} />执行记录<RuntimeStatus status={turn.status} /><span className="trace-summary">{turn.total_model_calls ?? 0} 次模型调用{turn.workflow_version != null ? ` · 流程 v${turn.workflow_version}` : ''}</span></summary>
      <div className="trace-content">
        {runs.map((run, index) => {
          const attempts = run.attempt_log ?? (Array.isArray(run.attempts) ? run.attempts : [])
          const duration = elapsedMs(run.status, run.latency_ms, run.started_at ?? run.created_at, now)
          return (
            <div className="trace-run" key={run.node_id ?? index}>
              <div className="trace-run-title"><span>{run.label || run.node_id || run.node_type}</span><RuntimeStatus status={run.status} />{run.effective_effort && <span className="muted">{run.effective_effort}</span>}{duration != null && <small>{formatLatency(duration)}</small>}</div>
              {run.output_text && <pre>{run.output_text}</pre>}
              {(run.error_message || run.error) && <p className="error-text">{run.error_message || run.error}</p>}
              <TraceWorkspace settings={run.effective_workspace} />
              {run.rendered_prompt && <details className="trace-attempts"><summary>本次提示词</summary><pre>{run.rendered_prompt}</pre></details>}
              {attempts.length > 1 && <details className="trace-attempts"><summary>{attempts.length} 次尝试</summary>{attempts.map((attempt, number) => {
                const duration = elapsedMs(attempt.status, attempt.latency_ms, attempt.started_at ?? attempt.created_at, now)
                return <p key={number}>第 {number + 1} 次 · {runtimeStatus(attempt.status).label}{duration != null ? ` · ${formatLatency(duration)}` : ''}{attempt.error_message || attempt.error ? ` · ${attempt.error_message || attempt.error}` : ''}</p>
              })}</details>}
            </div>
          )
        })}
        <button className="secondary-button restore-button" disabled={restoring} onClick={() => restore(turn.id)}><RotateCcw size={14} />{restoring ? '恢复中' : '恢复此轮流程'}</button>
      </div>
    </details>
  )
}

function Chat({ room, models, pending, restoring, onEdit, onLibrary, onRename, onDelete, restore, onSend }) {
  const [message, setMessage] = useState('')
  const bottom = useRef(null)
  const turns = room.turns ?? []
  const now = useElapsedClock(Boolean(pending))

  useEffect(() => { bottom.current?.scrollIntoView({ block: 'end' }) }, [turns.length, pending])

  async function submit(event) {
    event.preventDefault()
    if (!message.trim() || pending) return
    const sent = message
    setMessage('')
    if (!await onSend(sent)) setMessage((draft) => draft || sent)
  }

  return (
    <section className="chat-page">
      <header className="page-header chat-header">
        <div className="page-title"><h1>{room.title}</h1><small>流程 v{room.workflow_version}</small></div>
        <button className="icon-button" title="重命名对话" onClick={onRename}><Pencil size={16} /></button>
        <button className="icon-button danger" title="删除对话" onClick={onDelete}><Trash2 size={16} /></button>
        <button className="secondary-button" onClick={onEdit}><GitBranch size={16} />编辑流程</button>
        <button className="secondary-button" onClick={onLibrary}><LibraryBig size={16} />模型库</button>
      </header>
      <div className="chat-flow"><span><GitBranch size={14} />当前流程</span><FlowChips workflow={room.workflow} models={models} /></div>
      <div className="timeline" aria-live="polite">
        <div className="timeline-inner">
          {!turns.length && !pending && <div className="empty-chat"><div className="feature-icon"><MessageSquare size={27} /></div><h2>开始对话</h2><p>发送一条消息，运行当前流程。</p></div>}
          {turns.map((turn) => (
            <article key={turn.id} className="turn">
              <div className="user-message"><span>你</span><div>{turn.user_message}</div></div>
              <div className="assistant-message"><span className="assistant-icon"><Sparkles size={17} /></span><div>
                <h3>工作流响应</h3>
                {turn.final_response && <div className="assistant-text">{turn.final_response}</div>}
                {turn.error_message && <p className="error-text">{turn.error_message}</p>}
                {!turn.final_response && !turn.error_message && <p className="muted">当前流程未生成文本。</p>}
                <TurnTrace turn={turn} restore={restore} restoring={restoring} />
              </div></div>
            </article>
          ))}
          {pending && <article className="turn"><div className="user-message"><span>你</span><div>{pending.message}</div></div><div className="run-pending"><LoaderCircle size={17} className="spinning" /><RuntimeStatus status="running" /><span>已耗时 {formatLatency(elapsedMs('running', null, pending.startedAt, now))}</span></div></article>}
          <div ref={bottom} />
        </div>
      </div>
      <div className="composer-shell">
        <form className="composer" onSubmit={submit}>
          <textarea aria-label="消息" rows="2" placeholder="输入消息…" value={message} onChange={(event) => setMessage(event.target.value)} onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); event.currentTarget.form.requestSubmit() }
          }} />
          <button className="primary-button send-button" title="发送消息" aria-label="发送消息" disabled={!message.trim() || Boolean(pending)}><ArrowUp size={19} /></button>
        </form>
        <div className="composer-hint">Enter 发送 <span>·</span> Shift + Enter 换行</div>
      </div>
    </section>
  )
}

function Welcome({ templates, onNew, onLibrary }) {
  const featured = templates.filter((template) => template.id !== 'blank').slice(0, 3)
  return (
    <section className="welcome-page">
      <header className="page-header"><div className="page-title"><h1>工作台</h1></div><button className="secondary-button" onClick={onLibrary}><LibraryBig size={16} />模型库</button></header>
      <div className="welcome-content">
        <div className="feature-icon"><Network size={31} strokeWidth={1.6} /></div>
        <h2>多模型工作台</h2>
        <p>选择一个流程，开始对话。</p>
        {featured.length > 0 && <div className="starter-grid">{featured.map((template) => (
          <button key={template.id} className="starter-card" onClick={() => onNew(template.id)}>
            <div><GitBranch size={16} /><ArrowRight size={15} /></div>
            <strong>{template.name}</strong>
            <small>{templateDescriptions[template.id] ?? template.description}</small>
          </button>
        ))}</div>}
        <button className="primary-button" onClick={() => onNew()}><Plus size={17} />新建对话</button>
      </div>
    </section>
  )
}

function RoomDialog({ mode, templates, initial, onClose, onSave }) {
  const [title, setTitle] = useState(initial.title ?? '')
  const [template, setTemplate] = useState(initial.template ?? templates.find((item) => item.id === 'direct_sol')?.id ?? templates[0]?.id ?? '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const creating = mode === 'new'
  async function submit(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try { await onSave({ title: title.trim() || '新对话', ...(creating && template ? { template_id: template } : {}) }); onClose() }
    catch (err) { setError(err.message) }
    finally { setBusy(false) }
  }
  return (
    <div className="dialog-backdrop" onClick={busy ? undefined : onClose}>
      <form className="dialog" role="dialog" aria-modal="true" aria-label={creating ? '新建对话' : '重命名对话'} onSubmit={submit} onClick={(event) => event.stopPropagation()}>
        <h2>{creating ? '新建对话' : '重命名对话'}</h2>
        <label>对话名称<input autoFocus required={!creating} value={title} onChange={(event) => setTitle(event.target.value)} placeholder="新对话" /></label>
        {creating && templates.length > 0 && <label>流程模板<select value={template} onChange={(event) => setTemplate(event.target.value)}>{templates.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>}
        {error && <p className="error-text" role="alert">{error}</p>}
        <div className="dialog-actions"><button className="secondary-button" type="button" disabled={busy} onClick={onClose}>取消</button><button className="primary-button" disabled={busy || (!creating && !title.trim())}>{busy ? '保存中' : creating ? '创建对话' : '保存名称'}</button></div>
      </form>
    </div>
  )
}

export default function App() {
  const theme = useTheme()
  const [health, setHealth] = useState('loading')
  const [models, setModels] = useState([])
  const [rooms, setRooms] = useState([])
  const [templates, setTemplates] = useState([])
  const [activeId, setActiveId] = useState(null)
  const [details, setDetails] = useState({})
  const [registryId, setRegistryId] = useState('')
  const [projectEntry, setProjectEntry] = useState({})
  const [historyFilter, setHistoryFilter] = useState('')
  const [page, setPage] = useState(() => ['#history', '#tasks', '#projects', '#memory'].includes(window.location.hash) ? window.location.hash.slice(1) : 'chat')
  const [libraryReturn, setLibraryReturn] = useState('chat')
  const [firstSetup, setFirstSetup] = useState(null)
  const [workflow, setWorkflow] = useState(null)
  const [workflowVersion, setWorkflowVersion] = useState(null)
  const [v3Draft, setV3Draft] = useState(null)
  const [v3Models, setV3Models] = useState([])
  const [v3Entry, setV3Entry] = useState({})
  const [dialog, setDialog] = useState(null)
  const [pending, setPending] = useState({})
  const [restoring, setRestoring] = useState(false)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState(null)
  const room = details[activeId]

  useEffect(() => {
    function followHash() {
      if (['#history', '#tasks', '#projects', '#memory'].includes(window.location.hash)) setPage(window.location.hash.slice(1))
      else setPage(current => ['history', 'tasks', 'projects', 'memory'].includes(current) ? 'chat' : current)
    }
    window.addEventListener('hashchange', followHash)
    return () => window.removeEventListener('hashchange', followHash)
  }, [])

  useEffect(() => {
    if (['history', 'tasks', 'projects', 'memory'].includes(page)) {
      window.history.replaceState(window.history.state, '', '#' + page)
    } else if (['#history', '#tasks', '#projects', '#memory'].includes(window.location.hash)) {
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search)
    }
  }, [page])

  useEffect(() => {
    if (window.location.hash) return
    const controller = new AbortController()
    // Do not interrupt a user who has already started working while detection was pending.
    const cancel = () => controller.abort()
    window.addEventListener('pointerdown', cancel, { once: true })
    window.addEventListener('keydown', cancel, { once: true })
    function removeListeners() {
      window.removeEventListener('pointerdown', cancel)
      window.removeEventListener('keydown', cancel)
    }
    api.setup(controller.signal).then(info => {
      if (controller.signal.aborted || info?.first_run !== true) return
      setFirstSetup(info)
      setPage(current => current === 'chat' ? 'setup' : current)
    }).catch(() => {}).finally(removeListeners)
    return () => { cancel(); removeListeners() }
  }, [])

  function openSetup() {
    setFirstSetup(null)
    setNotice(null)
    setPage('setup')
  }

  function closeSetup() {
    setPage(current => current === 'setup' ? (firstSetup ? 'chat' : 'guide') : current)
    setFirstSetup(null)
  }

  function finishSetup(changes) {
    closeSetup()
    setNotice({ text: '设置向导已完成。可在「快速上手 & 案例」重新打开。' })
    if (changes.models) refreshModels().catch(err => setNotice({ text: err.message, error: true }))
  }

  function remember(record) {
    setDetails((current) => ({ ...current, [record.id]: record }))
    setRooms((current) => current.some((item) => item.id === record.id) ? current.map((item) => item.id === record.id ? record : item) : [record, ...current])
  }

  useEffect(() => {
    let disposed = false
    api.health().then(() => { if (!disposed) setHealth('online') }).catch(() => { if (!disposed) setHealth('offline') })
    Promise.all([api.models(), api.templates(), api.conversations()]).then(([cards, presets, conversations]) => {
      if (disposed) return
      setModels(cards)
      setTemplates(presets)
      setRooms(conversations)
      setActiveId((current) => current ?? conversations[0]?.id ?? null)
    }).catch((error) => { if (!disposed) setNotice({ text: error.message, error: true }) })
    return () => { disposed = true }
  }, [])

  useEffect(() => {
    if (!activeId) return
    const controller = new AbortController()
    api.conversation(activeId, controller.signal).then(remember).catch((error) => {
      if (!controller.signal.aborted) setNotice({ text: error.message, error: true })
    })
    return () => controller.abort()
  }, [activeId])

  useEffect(() => {
    if (page !== 'v3-editor') return
    const controller = new AbortController()
    api.registry(controller.signal).then((snapshot) => setV3Models(registryCards(snapshot))).catch((error) => {
      if (!controller.signal.aborted) setNotice({ text: error.message, error: true })
    })
    return () => controller.abort()
  }, [page])

  async function refreshModels() {
    const records = await api.models()
    setModels(records)
    return records
  }

  async function refreshTemplates() {
    setTemplates(await api.templates())
  }

  function selectRoom(id) {
    setPage('chat')
    setActiveId(id)
    setNotice(null)
  }

  function openLibrary() {
    if (page !== 'library') setLibraryReturn(page)
    setPage('library')
    setNotice(null)
  }

  function openV3(workflow, templateId = null, options = {}) {
    setV3Draft({
      draftKey: globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36),
      workflow: editorDraft(workflow), templateId,
      groupIds: options.groupIds ?? [], groupIdsChanged: options.groupIdsChanged ?? false,
    })
    setPage('v3-editor')
    setNotice(options.notice ? { text: options.notice } : null)
  }

  function openProjects(entry = {}) {
    setProjectEntry(entry)
    setPage('projects')
    setNotice(null)
  }

  function openHistory(project = '') {
    setHistoryFilter(project)
    setPage('history')
    setNotice(null)
  }

  function openV3Sessions(entry = {}) {
    setV3Entry(entry)
    setPage('v3-sessions')
    setNotice(null)
  }

  function openRegistry(id) {
    setRegistryId(typeof id === 'string' ? id : '')
    setPage('registry')
    setNotice(null)
  }

  function editV3Workflow(update) {
    setV3Draft((current) => ({ ...current, workflow: typeof update === 'function' ? update(current.workflow) : update }))
  }

  function syncRenamedV3Draft(previous, template) {
    setV3Draft((current) => current?.templateId === template.id && current.workflow.name === previous.workflow?.name
      ? { ...current, workflow: { ...current.workflow, name: template.name } }
      : current)
  }

  function editV3Groups(groupIds) {
    setV3Draft((current) => ({ ...current, groupIds, groupIdsChanged: true }))
  }

  async function saveV3Workflow() {
    const draft = v3Draft
    if (!draft) return
    setSaving(true)
    setNotice(null)
    try {
      const data = {
        name: draft.workflow.name,
        ...(draft.groupIdsChanged || !draft.templateId ? { group_ids: draft.groupIds } : {}),
        ...(typeof draft.workflow.goal === 'string' ? { description: draft.workflow.goal } : {}),
        workflow: draft.workflow,
      }
      const template = draft.templateId ? await api.updateTemplate(draft.templateId, data) : await api.createTemplate(data)
      setV3Draft((current) => current && current.draftKey === draft.draftKey ? {
        ...current, templateId: template.id,
        groupIds: template.group_ids ?? current.groupIds, groupIdsChanged: false,
      } : current)
      setNotice({ text: '流程已保存到流程库。' })
    } catch (error) { setNotice({ text: error.message, error: true }) }
    finally { setSaving(false) }
  }

  async function saveAsNewV3Workflow({ name, groupIds, description }) {
    const draft = v3Draft
    if (!draft) return false
    setSaving(true)
    setNotice(null)
    try {
      const nextWorkflow = {
        ...draft.workflow,
        name,
        ...(description ? { goal: description } : {}),
      }
      delete nextWorkflow.flow_id
      const template = await api.createTemplate({
        name,
        group_ids: groupIds,
        description: description ?? nextWorkflow.goal ?? '',
        workflow: nextWorkflow,
      })
      setV3Draft((current) => current && current.draftKey === draft.draftKey ? {
        draftKey: globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36),
        workflow: editorDraft(template.workflow), templateId: template.id,
        groupIds: template.group_ids ?? groupIds, groupIdsChanged: false,
      } : current)
      setNotice({ text: `已另存为新流程「${template.name}」。` })
      return true
    } catch (error) { setNotice({ text: error.message, error: true }); return false }
    finally { setSaving(false) }
  }

  function openEditor() {
    setWorkflow(editorDraft(room.workflow))
    setWorkflowVersion(room.workflow_version)
    setPage('editor')
    setNotice(null)
  }

  async function saveWorkflow() {
    setSaving(true)
    setNotice(null)
    try {
      const updated = await api.updateWorkflow(room.id, { workflow, workflow_version: workflowVersion })
      remember(updated)
      setWorkflowVersion(updated.workflow_version)
      setNotice({ text: `流程 v${updated.workflow_version} 已保存` })
    } catch (error) { setNotice({ text: error.message, error: true }) }
    finally { setSaving(false) }
  }

  async function sendMessage(message) {
    const id = room.id
    setPending((current) => ({ ...current, [id]: { message, startedAt: Date.now() } }))
    setNotice(null)
    try {
      const turn = await api.sendMessage(id, message)
      setDetails((current) => {
        const record = current[id]
        if (!record) return current
        const turns = record.turns ?? []
        if (turns.some((item) => item.id === turn.id)) return current
        return { ...current, [id]: { ...record, turns: [...turns, turn] } }
      })
      return true
    } catch (error) { setNotice({ text: error.message, error: true }); return false }
    finally {
      setPending((current) => {
        const next = { ...current }
        delete next[id]
        return next
      })
    }
  }

  async function restoreWorkflow(turnId) {
    setRestoring(true)
    setNotice(null)
    try {
      const restored = await api.restoreWorkflow(room.id, turnId)
      remember(restored)
      setNotice({ text: `已恢复为流程 v${restored.workflow_version}` })
    } catch (error) { setNotice({ text: error.message, error: true }) }
    finally { setRestoring(false) }
  }

  async function deleteRoom() {
    if (!window.confirm(`删除对话“${room.title}”及其执行记录？`)) return
    try {
      await api.deleteConversation(room.id)
      const next = rooms.filter((item) => item.id !== room.id)
      setRooms(next)
      setDetails((current) => {
        const remaining = { ...current }
        delete remaining[room.id]
        return remaining
      })
      setActiveId((current) => current === room.id ? next[0]?.id ?? null : current)
    } catch (error) { setNotice({ text: error.message, error: true }) }
  }

  const openNew = (template) => setDialog({ mode: 'new', template })
  return (
    <div className="app-shell">
      <Rail rooms={rooms} activeId={activeId} page={page} health={health} theme={theme} onSelect={selectRoom} onNew={() => openNew()} onLibrary={openLibrary}
        onRegistry={openRegistry} onV3={() => openV3Sessions()} onTasks={() => { setPage('tasks'); setNotice(null) }}
        onHistory={() => openHistory()} onMemory={() => { setPage('memory'); setNotice(null) }} onProjects={() => openProjects()}
        onMonitor={() => { setPage('monitor'); setNotice(null) }} onGuide={() => { setPage('guide'); setNotice(null) }} />
      <main className="app-main">
        {notice && <div className={`toast ${notice.error ? 'error' : ''}`} role={notice.error ? 'alert' : 'status'}>{notice.error ? <CircleAlert size={16} /> : <Terminal size={16} />}<span>{notice.text}</span><button className="icon-button" aria-label="关闭通知" onClick={() => setNotice(null)}>×</button></div>}
        {page === 'library' ? <ModelLibrary models={models} refresh={refreshModels} onBack={() => setPage(libraryReturn)} />
          : page === 'registry' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开共享注册表…</div>}>
            <RegistryPanel key={registryId} initialProject={registryId} onBack={() => registryId ? openProjects({ projectId: registryId }) : setPage('chat')} refreshModels={refreshModels} />
          </Suspense>
          : page === 'projects' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开项目中心…</div>}>
            <ProjectCenter key={JSON.stringify(projectEntry)} entry={projectEntry} onRegistry={openRegistry} onBack={() => setPage('chat')} onFlows={openV3Sessions} onHistory={openHistory} />
          </Suspense>
          : page === 'tasks' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开后台任务中心…</div>}>
            <TaskCenter onBack={() => setPage('chat')} onFlows={openV3Sessions} />
          </Suspense>
          : page === 'history' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开历史检索…</div>}>
            <HistoryLibrary key={historyFilter} project={historyFilter} onFlows={openV3Sessions} onProjects={openProjects} onBack={() => setPage('chat')} />
          </Suspense>
          : page === 'memory' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开记忆管理中心…</div>}>
            <MemoryCenter onBack={() => setPage('chat')} onProjects={openProjects} onSetup={() => setPage('setup')} />
          </Suspense>
          : page === 'monitor' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开消耗监控…</div>}>
            <UsageMonitor onBack={() => setPage('chat')} onFlows={openV3Sessions} />
          </Suspense>
          : page === 'setup' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开设置向导…</div>}>
            <SetupWizard initial={firstSetup} onClose={closeSetup} onDone={finishSetup} />
          </Suspense>
          : page === 'guide' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开案例…</div>}>
            <GuidePanel onMemory={() => setPage('memory')} onSetup={openSetup} onRegistry={openRegistry} onFlows={openV3Sessions} onNew={openNew} />
          </Suspense>
          : page === 'v3-sessions' ? <Suspense fallback={<div className="loading-room panel-loading" role="status">正在打开流程库…</div>}>
            <V3Sessions onProjects={openProjects} draft={v3Draft} entry={v3Entry} onOpen={openV3} onRenameDraft={syncRenamedV3Draft} onBack={() => setPage('chat')} />
          </Suspense>
          : page === 'v3-editor' && v3Draft ? <FlowEditor key="v3-editor" colorMode={theme.colorMode} flowId={v3Draft.templateId} workflow={v3Draft.workflow} setWorkflow={editV3Workflow} models={v3Models}
            onSave={saveV3Workflow} onSaveAs={saveAsNewV3Workflow} saving={saving} onBack={() => openV3Sessions()} onLibrary={openLibrary}
            groupIds={v3Draft.groupIds} onGroupsChange={editV3Groups}
            openV3={openV3} onRun={() => openV3Sessions({ preferDraft: true, target: 'run-flow' })} />
          : page === 'editor' && room && workflow ? <FlowEditor key="legacy-editor" colorMode={theme.colorMode} conversation={room} workflow={workflow} setWorkflow={setWorkflow} models={models} templates={templates}
            refreshTemplates={refreshTemplates} onSave={saveWorkflow} saving={saving} onBack={() => setPage('chat')} onLibrary={openLibrary}
            openV3={openV3} onError={(text) => setNotice({ text, error: true })} />
          : room ? <Chat key={room.id} room={room} models={models} pending={pending[room.id]} restoring={restoring} restore={restoreWorkflow}
            onEdit={openEditor} onLibrary={openLibrary} onSend={sendMessage} onRename={() => setDialog({ mode: 'rename', title: room.title, id: room.id })} onDelete={deleteRoom} />
          : activeId ? <div className="loading-room panel-loading" role="status"><LoaderCircle size={20} className="spinning" />正在加载对话</div>
          : <Welcome templates={templates} onNew={openNew} onLibrary={openLibrary} />}
      </main>
      {dialog && <RoomDialog mode={dialog.mode} initial={dialog} templates={templates} onClose={() => setDialog(null)} onSave={async (data) => {
        const record = dialog.mode === 'new' ? await api.createConversation(data) : await api.updateConversation(dialog.id, data)
        remember(record)
        selectRoom(record.id)
      }} />}
    </div>
  )
}
