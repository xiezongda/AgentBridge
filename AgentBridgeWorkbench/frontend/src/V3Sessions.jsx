import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeft, Check, Clock3, Copy, GitBranch, Pencil, Play, Plus, RefreshCw, Sparkles, Trash2 } from 'lucide-react'
import { api, archiveRequest } from './api.js'
import { CardOptions, EffortOptions, isV3, registryCards } from './v3Options.jsx'
import { DEFAULT_TURN_TIMEOUT_S, effortSources, IntentDialog, resolveNodeModel, turnTimeoutDescription } from './V3Controls.jsx'
import { CloneFlowDialog, FlowCatalog, ProjectFlowBindings, ToolSettings } from './FlowLibrary.jsx'
import FlowMonitorPanel from './FlowMonitorPanel.jsx'
import SessionHandoff from './SessionHandoff.jsx'
import ProjectContext, { contextSelection } from './ProjectContext.jsx'
import { Preflight, ProjectDirectory } from './ProjectWorkspace.jsx'
import RunFlowPicker from './RunFlowPicker.jsx'
import { TaskSource, TaskReceipt, taskSources } from './TaskReuse.jsx'
import { focusRunMode, RunMode } from './RunSafety.jsx'
import {
  elapsedMs, formatLatency, modelWallClockDescription, modelWallClockLabel, RuntimeStatus, useElapsedClock,
} from './runtimeDisplay.jsx'

const Catalog = memo(FlowCatalog)
const ModelMonitor = memo(FlowMonitorPanel)
const newThreadId = '__new_thread__'

function ModelOverrides({ rows, setRows, models, workflow, scope, busy }) {
  const nodes = (workflow?.nodes ?? []).filter((node) => node.type === 'model')
  const targets = [...new Set(nodes.flatMap((node) => [node.id, node.config?.role ?? node.role]).filter(Boolean))]
  function update(key, patch) {
    setRows((current) => current.map((row) => row.key === key ? { ...row, ...patch } : row))
  }
  return <details className="v3-node-options" open={rows.length > 0 || undefined}>
    <summary>本轮临时覆盖模型与推理等级</summary>
    <small className="muted">临时推理等级优先于画布节点和继承值。本轮审批续跑和重试沿用该设置。</small>
    <datalist id={`override-${scope}`}>{targets.map((target) => <option value={target} key={target} />)}</datalist>
    {rows.map((row) => <div className="v3-override" key={row.key}>
      <label>节点 ID 或角色<input list={`override-${scope}`} value={row.target} onChange={(event) => update(row.key, { target: event.target.value })} /></label>
      <label>模型<select value={row.cardId} disabled={busy} onChange={(event) => update(row.key, { cardId: event.target.value })}>
        <option value="">沿用绑定</option><CardOptions cards={models} current={row.cardId} />
      </select></label>
      <label>推理等级<select value={row.effort} disabled={busy} onChange={(event) => update(row.key, { effort: event.target.value })}>
        <option value="">沿用节点设置及其继承规则</option><EffortOptions current={row.effort} />
      </select></label>
      <button type="button" className="icon-button danger" title="移除模型覆盖" disabled={busy}
        onClick={() => setRows((current) => current.filter((item) => item.key !== row.key))}><Trash2 size={15} /></button>
    </div>)}
    <button type="button" className="secondary-button" disabled={busy} onClick={() => setRows((current) => [...current, {
      key: globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36), target: '', cardId: '', effort: '',
    }])}><Plus size={15} />添加模型覆盖</button>
  </details>
}

function modelOverrides(rows) {
  const entries = rows.map(({ target, cardId, effort }) => {
    if (!target.trim() || (!cardId && !effort)) throw new Error('请为每项模型覆盖选择目标，并设置模型或推理强度。')
    return [target.trim(), { ...(cardId ? { card_id: cardId } : {}), ...(effort ? { effort } : {}) }]
  })
  if (new Set(entries.map(([target]) => target)).size !== entries.length) throw new Error('每个目标只需要一项模型覆盖。')
  return Object.fromEntries(entries)
}

function previewOverrides(rows) {
  try { return modelOverrides(rows) } catch { return null }
}

function SessionData({ title, value }) {
  if (value == null) return null
  return <div className="v3-data"><h3>{title}</h3><pre>{typeof value === 'string' ? value : JSON.stringify(value, null, 2)}</pre></div>
}

function RoundTimeout({ workflow }) {
  const timeout = workflow.schedule?.turn_timeout_s
  return <p className="muted" title={turnTimeoutDescription}>单轮总超时 <strong>{timeout ?? DEFAULT_TURN_TIMEOUT_S} 秒</strong>
    {timeout == null && ' · 默认值'}</p>
}

function ModelEfforts({ rows }) {
  return <ul>{rows.map(({ id, label, cardId, effort, source }) => <li key={id}>
    {label ?? id} · {cardId ?? '未绑定模型'} · {source ? effort ?? '提供方默认' : effort ?? '未解析'}
    {effortSources[source] && ` · ${effortSources[source]}`}
  </li>)}</ul>
}

function PendingBadge() {
  return <span className="v3-pending-badge"><Clock3 size={13} aria-hidden="true" />待审批</span>
}

function ThreadSummaries({ thread, error }) {
  return <details className="v3-node-options">
    <summary>{thread?.history_reference ? '历史接续与近期摘要' : '近期摘要'}</summary>
    {!error && thread?.handoff && <SessionData title="项目交接记录" value={thread.handoff.summary} />}
    {!error && thread?.history_reference && <div className="v3-thread-entries">
      <strong>历史接续 · {thread.history_reference.project} · 截至第 {thread.history_reference.line} 行</strong>
      <p className="muted">以下是历史摘录，后续工作台对话优先。{thread.history_reference.cid}</p>
      {thread.history_reference.excerpts.map((text, i) => <p key={i}>{text}</p>)}
    </div>}
    {error ? <p role="alert">{error}</p> : !thread ? <p className="muted" role="status">正在读取摘要…</p>
      : !thread.entries?.length ? (thread.history_reference || thread.handoff ? null : <p className="muted">暂无已保存的摘要。</p>)
      : <ul className="v3-thread-entries">{thread.entries.slice(0, 5).map((entry) => <li key={entry.entry_id}>
        <small className="muted">{[entry.flow_name || entry.flow_id, `第 ${entry.turn} 轮`, entry.harness].filter(Boolean).join(' · ')}</small>
        <p>{entry.summary}</p>
      </li>)}</ul>}
  </details>
}

function ProjectChoice({ value, onChange, busy }) {
  const [open, setOpen] = useState(false)
  const [projects, setProjects] = useState(null)
  const [error, setError] = useState('')
  useEffect(() => {
    if (!open) return
    const controller = new AbortController()
    setError('')
    archiveRequest('summary', {}, controller.signal).then(data => {
      if (!controller.signal.aborted) setProjects(data.projects.filter(name => name !== '未归类'))
    }).catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [open])
  return <details className="v3-node-options" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>引用项目记忆 · {value || '本轮不引用'}</summary>
    <label>记忆所属项目
      <select value={value} disabled={busy} onChange={e => onChange(e.target.value)}>
        <option value="">本轮不引用</option>
        {value && !projects?.includes(value) && <option disabled>{value}</option>}
        {projects?.map(name => <option key={name}>{name}</option>)}
      </select>
    </label>
    {error ? <small role="alert">{error}</small> : !projects && <small role="status">正在读取项目…</small>}
    <small>按本轮输入的相关性选取最多 5 条已确认记忆，可能作为背景发送给支持该功能的模型节点。每轮单独选择。</small>
  </details>
}

function SessionDetail({ session, models, busy, resume, retry, continueTurn, threadTitle, onRefresh, toolsVersion }) {
  const [feedback, setFeedback] = useState('')
  const [nextInput, setNextInput] = useState('')
  const [background, setBackground] = useState(false)
  const [memoryProject, setMemoryProject] = useState('')
  const [context, setContext] = useState(null)
  const nextContext = { context_selection: contextSelection(context), ...(memoryProject ? { memory_project: memoryProject } : {}) }
  function takeMode() {
    setBackground(false)
    return { background, harness: 'Workbench', ...(background ? { expected_revision: session.revision } : {}) }
  }
  const [overrides, setOverrides] = useState(() => (
    session.can_retry && session.failed_node?.node_id
      ? [{ key: 'retry-target', target: session.failed_node.node_id, cardId: '', effort: '' }]
      : []
  ))
  const gate = session.awaiting_gate ?? session.checkpoint?.awaiting_gate
  const checkpointId = session.checkpoint_id ?? gate?.checkpoint_id
  const pending = session.status === 'awaiting_human'
  const canRetry = Boolean(session.can_retry && ['failed', 'interrupted'].includes(session.status))
  const retryLabel = session.status === 'interrupted' ? '从中断节点重试' : '从失败节点重试'
  const revisionRequested = session.status === 'revision_requested'
  const canContinue = session.can_continue ?? (revisionRequested || ['completed', 'partial'].includes(session.status))
  const gateId = session.gate_id ?? gate?.gate_id ?? gate?.node_id
  const prompt = session.prompt_summary ?? gate?.prompt_summary
  const usage = session.usage_summary
  const now = useElapsedClock(session.status === 'running')
  const wallClock = elapsedMs(usage?.running > 0 ? 'running' : null, usage?.wall_clock_latency_ms, usage?.started_at, now)
  return <article id="session-detail" className="v3-card v3-session-detail" data-pending={pending || undefined} aria-busy={busy}>
    <div className="v3-section-heading"><div><h2>{session.workflow_snapshot?.name ?? session.flow_id ?? '流程会话'}</h2>
      <small className="v3-path" title={session.session_id}>{session.session_id}</small>
      {threadTitle && <small className="v3-thread-label muted">共享会话 · {threadTitle}</small>}</div>
      <RuntimeStatus status={session.status} /></div>
    <div className="v3-handoff">
      <small>{session.background ? '后台会话' : '流程会话'}{session.harness && ' · ' + session.harness}
        {session.status === 'running' && ' · 运行中，自动刷新进度'}
        {session.memory_project && ' · ' + session.memory_project + ' 已引用 ' + session.memory_count + ' / ' + session.memory_total + ' 条上下文'}
      </small>
      <SessionHandoff sessionId={session.session_id} />
    </div>
    <TaskReceipt value={session.context_reuse} running={pending || session.status === 'running'} />
    {session.workflow_snapshot && <RoundTimeout workflow={session.workflow_snapshot} />}
    {(pending || canRetry) && <Preflight key={toolsVersion} projectId={session.project_id} disabled={busy || !previewOverrides(overrides)} onRefresh={onRefresh}
      payload={{ session_id: session.session_id, user_input: feedback, model_overrides: previewOverrides(overrides) }} />}
    {(pending || canRetry) && <RunMode id="session-mode" background={background} onChange={setBackground} busy={busy} />}
    {pending && <section className="v3-gate" aria-label="人工审批">
      <div className="v3-gate-heading">
        <h3>人工审批{gateId && <> · <code>{gateId}</code></>}</h3>
        <PendingBadge />
      </div>
      {prompt && <p>{prompt}</p>}
      <SessionData title="待审批预览" value={session.preview ?? gate?.preview} />
      <label>审批意见<textarea rows={2} value={feedback} onChange={(event) => setFeedback(event.target.value)} placeholder="可留空" /></label>
      <ModelOverrides rows={overrides} setRows={setOverrides} models={models} workflow={session.workflow_snapshot} scope="resume" busy={busy} />
      <div className="v3-actions v3-gate-actions">
        <button type="button" className="primary-button" disabled={busy || !checkpointId} onClick={() => resume('approve', checkpointId, feedback, overrides, takeMode())}><Check size={15} />批准并继续</button>
        <button type="button" className="secondary-button" disabled={busy || !checkpointId} onClick={() => resume('revise', checkpointId, feedback, overrides, takeMode())}>要求修改</button>
        <button type="button" className="secondary-button danger-ghost" disabled={busy || !checkpointId} onClick={() => resume('reject', checkpointId, feedback, overrides, takeMode())}>拒绝</button>
      </div>
    </section>}
    {canRetry && <section className="v3-gate" aria-label={retryLabel}>
      <div className="v3-gate-heading">
        <h3>断点续跑 · <code>{session.failed_node?.label || session.failed_node?.node_id}</code></h3>
        <span className="trace-state failed">{session.status === 'interrupted' ? '已中断，可重试' : '失败可重试'}</span>
      </div>
      <p className="muted">已完成的前序节点产出已保留。重试前请核对本节点已经发出的请求和写入。你可以在下方临时更换模型或调整推理强度。</p>
      <label>补充说明（可选）<textarea rows={2} value={feedback} onChange={(event) => setFeedback(event.target.value)} placeholder="例如：请精简输出或换用其他思路继续" /></label>
      <ModelOverrides rows={overrides} setRows={setOverrides} models={models} workflow={session.workflow_snapshot} scope="retry" busy={busy} />
      <div className="v3-actions">
        <button type="button" className="primary-button" disabled={busy} onClick={() => retry(feedback, overrides.filter((row) => row.target.trim() && (row.cardId || row.effort)), takeMode())}>
          <RefreshCw size={15} />{retryLabel}
        </button>
      </div>
    </section>}
    {usage && (usage.calls > 0 || wallClock != null) && <div className="monitor-inline-strip">
      <span>总 Token <strong>{(usage.total_tokens ?? 0).toLocaleString('zh-CN')}</strong></span>
      <span>缓存命中 <strong>{(usage.cache_hit_rate ?? 0).toFixed(1)}%</strong></span>
      <span>节点调用 <strong>{usage.calls}</strong></span>
      <span>节点累计耗时 <strong>{formatLatency(usage.total_latency_ms)}</strong></span>
      <span title={modelWallClockDescription}>{modelWallClockLabel} <strong>{formatLatency(wallClock)}</strong></span>
    </div>}
    <SessionData title="输出" value={session.output} />
    <SessionData title="错误" value={session.error ?? session.error_message} />
    {session.active_bindings && Object.keys(session.active_bindings).length > 0 && <details className="v3-node-options">
      <summary>实际使用的模型和推理等级</summary>
      <ModelEfforts rows={Object.entries(session.active_bindings).map(([id, binding]) => ({
        id, label: session.workflow_snapshot?.nodes?.find((node) => node.id === id)?.label,
        cardId: binding.card_id, effort: binding.effort, source: binding.effort_source,
      }))} />
    </details>}
    {session.trace?.length > 0 && <details className="v3-node-options"><summary>执行记录</summary>
      {usage?.nodes?.map((node, index) => <div className="trace-run" key={`${node.node_id}:${index}`}>
        <div className="trace-run-title"><span>{node.node_label || node.node_id}</span><RuntimeStatus status={node.status} />
          <small>{formatLatency(elapsedMs(node.status, node.latency_ms, node.started_at ?? node.created_at, now))}</small></div>
      </div>)}
      <SessionData title="节点记录" value={session.trace} />
    </details>}
    {canContinue && <form className="v3-next-turn" onSubmit={async (event) => {
      event.preventDefault()
      if (!busy && nextInput.trim() && await continueTurn(nextInput, takeMode(), nextContext)) {
        setContext(null)
        setNextInput('')
        setMemoryProject('')
      }
    }}>
      {session.reuse_ref && <small className="muted">继续同一任务会自动带入上轮摘要。独立任务请用上方的「运行流程」新开会话。</small>}
      <label>下一轮输入<textarea rows={3} value={nextInput} onChange={(event) => setNextInput(event.target.value)} disabled={busy} required
        placeholder={revisionRequested ? '补充修改要求。上一轮的审批意见会自动带入。' : undefined} /></label>
      {session.project_id && session.workspace_mode ?
        <ProjectContext projectId={session.project_id} userInput={nextInput} value={context} onChange={setContext} disabled={busy} />
        : <ProjectChoice value={memoryProject} onChange={setMemoryProject} busy={busy} />}
      <Preflight key={toolsVersion} projectId={session.project_id} disabled={busy} onRefresh={onRefresh}
        payload={{ session_id: session.session_id, user_input: nextInput, ...nextContext }} />
      {!pending && !canRetry && <RunMode id="session-mode" background={background} onChange={setBackground} busy={busy} />}
      <div className="v3-actions"><button className="primary-button" disabled={busy || !nextInput.trim()}><Play size={15} />开始下一轮</button></div>
    </form>}
  </article>
}

const draftId = '__v3_draft__'

function approvalWorkdirField(flow) {
  if (!flow) return {}
  const workflow = flow.workflow
  if (!Array.isArray(workflow?.nodes)) return {
    placeholder: '填写本机项目目录',
    hint: '审批写入需要已存在的项目目录。请确认流程或写入节点已配置目录，或在此填写。',
  }

  const writerConfigs = workflow.nodes.flatMap((node) => {
    const config = { ...node, ...node.config }
    const preset = config.capability_preset || workflow.capability_preset || 'read_only'
    const gatedWorkspaceModel = node.type === 'model' && preset === 'workspace_edit' && Array.isArray(config.requires_gates) && config.requires_gates.length > 0
    const verifierTool = node.type === 'tool' && config.tool_name === 'run_verifier'
    const handoffWriter = (node.type === 'model' || node.type === 'tool') && config.approval_handoff === 'readonly_record_v1'
    return handoffWriter || gatedWorkspaceModel || verifierTool ? [config] : []
  })
  if (writerConfigs.length === 0) return {}

  const workflowWorkdir = workflow.workspace?.workdir || workflow.workdir
  const missingWorkdir = writerConfigs.some((config) => !(config.workdir || config.workspace?.workdir || workflowWorkdir))
  if (missingWorkdir) return {
    placeholder: '填写已存在的项目目录',
    hint: '此流程的审批写入需要工作目录。请在启动会话前填写本机已存在的项目目录。',
  }
  return {
    placeholder: '可留空，沿用已配置的目录',
    hint: '审批写入沿用流程或节点配置的目录。填写此处可为本次会话指定其他目录。目录须在本机存在。',
  }
}

function ExecutionTimer({ startedAt }) {
  const now = useElapsedClock(true)
  return <div className="v3-card monitor-inline-strip" role="status">
    <RuntimeStatus status="running" /><span>已耗时 <strong>{formatLatency(elapsedMs('running', null, startedAt, now))}</strong></span>
  </div>
}

export default function V3Sessions({ draft, onOpen, onRenameDraft, onBack, onProjects, entry }) {
  const [flows, setFlows] = useState([])
  const [groups, setGroups] = useState(null)
  const [catalogError, setCatalogError] = useState('')
  const [flowId, setFlowId] = useState(() => entry.preferDraft && draft ? draftId : entry.flowId ?? '')
  const [projectId, setProjectId] = useState(entry.projectId ?? '')
  const [toolsVersion, updateTools] = useState(0)
  const [projects, setProjects] = useState(null)
  const [workspace, setWorkspace] = useState(null)
  const [context, setContext] = useState(entry.context ?? null)
  const project = projects?.find(p => p.id === projectId)
  const [bindings, setBindings] = useState([])
  const [threads, setThreads] = useState(null)
  const [threadsError, setThreadsError] = useState('')
  const [threadId, setThreadId] = useState(entry.threadId ?? '')
  const [threadTitle, setThreadTitle] = useState('')
  const [threadInfo, setThreadInfo] = useState(null)
  const [input, setInput] = useState('')
  const [directory, setDirectory] = useState(entry.workdir ?? '')
  const workdir = project && project.mode !== 'worktree' ? project.workdir : directory
  const [background, setBackground] = useState(false)
  const [memoryProject, setMemoryProject] = useState('')
  const [sessionQuery, setSessionQuery] = useState(entry.sessionId ?? '')
  const [overrides, setOverrides] = useState([])
  const [sessions, setSessions] = useState(null)
  const [reuseFrom, setReuseFrom] = useState(null)
  const [session, setSession] = useState(null)
  const [registry, setRegistry] = useState(null)
  const models = registry?.workbench_cards ?? registryCards(registry)
  const [intent, setIntent] = useState(Boolean(entry.openIntent))
  const [cloneSourceId, setCloneSourceId] = useState(null)
  const [busy, setBusy] = useState(false)
  const [executionStartedAt, setExecutionStartedAt] = useState(null)
  const [error, setError] = useState('')
  const catalogVersion = useRef(0)
  const renameRequest = useRef(null)
  const draftOption = draft && {
    id: draftId, name: `当前草稿 · ${draft.workflow.name}`, workflow: draft.workflow, readOnlyHint: '在编辑器中修改草稿名称',
  }
  // Never substitute another flow for a missing tutorial target.
  const guideTarget = entry.fromGuide && entry.flowId && flowId === entry.flowId
  const matched = flowId === draftId ? draftOption : flows.find(flow => flow.id === flowId)
  const chosen = guideTarget ? matched : matched ?? flows[0]
  const { placeholder: workdirPlaceholder = '可留空，使用默认目录', hint: workdirHint } = approvalWorkdirField(chosen)
  const selectedSessionId = session?.session_id
  const term = sessionQuery.trim().toLowerCase()
  const inProject = row => !projectId || row.project_id === projectId
  const scopedSessions = useMemo(() => sessions?.filter(row => !projectId || row.project_id === projectId), [sessions, projectId])
  const canLinkTask = !threadId && chosen?.workflow?.format_version === 3 && !chosen.offline_demo
  const priorTasks = useMemo(() => canLinkTask ? taskSources(sessions, projectId, workdir) : [], [canLinkTask, sessions, projectId, workdir])
  const staleTask = !!reuseFrom && !priorTasks.some(row =>
    row.session_id === reuseFrom.session_id && row.revision === reuseFrom.revision)
  const scopedThreads = threads?.filter(t => (t.project_id ?? '') === projectId && (!t.workdir || t.workdir === workdir))
  const blocked = !!projectId && (!projects || (project?.mode === 'worktree' && !workspace?.worktrees?.some(t => t.path === workdir)))
  const visibleSessions = term ? scopedSessions?.filter(record =>
    [record.session_id, record.workflow_snapshot?.name, record.flow_id, record.harness, record.background && '后台']
      .some(value => typeof value === 'string' && value.toLowerCase().includes(term))) : scopedSessions
  const runningSessions = session?.status === 'running' || sessions?.some((record) => record.status === 'running')

  const refreshCatalog = useCallback(async (signal) => {
    const version = ++catalogVersion.current
    const [flowResult, groupResult] = await Promise.allSettled([api.v3Flows(signal), api.v3Groups(signal)])
    if (signal?.aborted || version !== catalogVersion.current) return
    if (flowResult.status === 'fulfilled') setFlows(flowResult.value.filter(isV3))
    if (groupResult.status === 'fulfilled') setGroups(groupResult.value)
    setCatalogError([
      flowResult.status === 'rejected' && `无法加载流程。 ${flowResult.reason.message}`,
      groupResult.status === 'rejected' && `无法加载分组。 ${groupResult.reason.message}`,
    ].filter(Boolean).join(' '))
  }, [])

  async function refreshThreads(signal) {
    try {
      const records = await api.threads(signal)
      if (signal?.aborted) return
      setThreads(records)
      setThreadsError('')
    } catch (err) {
      if (!signal?.aborted) setThreadsError(err.message)
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    refreshCatalog(controller.signal)
    refreshThreads(controller.signal)
    api.projects(controller.signal).then(data => {
      if (!controller.signal.aborted) setProjects(data.projects)
    }).catch(err => { if (!controller.signal.aborted) setError(err.message) })
    if (entry.sessionId) {
      api.session(entry.sessionId, controller.signal).then((record) => {
        if (!controller.signal.aborted) setSession(record)
      }).catch((err) => {
        if (!controller.signal.aborted) setError(err.message)
      })
    }
    api.sessions().then((records) => { if (!controller.signal.aborted) setSessions(records) }).catch((err) => {
      if (!controller.signal.aborted) {
        setSessions([])
        setError(err.message)
      }
    })
    api.projectFlows().then((records) => { if (!controller.signal.aborted) setBindings(records) }).catch((err) => {
      if (!controller.signal.aborted) setError(err.message)
    })
    api.registry(controller.signal).then(setRegistry).catch((err) => {
      if (!controller.signal.aborted) setError(err.message)
    })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    if (busy || !runningSessions) return
    const controller = new AbortController()
    let polling = false
    const timer = window.setInterval(async () => {
      if (polling || document.visibilityState !== 'visible') return
      polling = true
      try {
        const records = await api.sessions()
        if (controller.signal.aborted) return
        setSessions((previous) => previous?.length === records.length && records.every((record, index) =>
          record.session_id === previous[index].session_id && record.updated_at === previous[index].updated_at
          && record.status === previous[index].status) ? previous : records)
        const selected = records.find((record) => record.session_id === selectedSessionId)
        if (selected) setSession((current) => current?.session_id === selectedSessionId ? selected : current)
      } catch {
        // Keep the last snapshot until the next refresh.
      } finally {
        polling = false
      }
    }, 2500)
    return () => {
      controller.abort()
      window.clearInterval(timer)
    }
  }, [busy, runningSessions, selectedSessionId])

  useEffect(() => {
    setWorkspace(null)
    if (project?.mode !== 'worktree') return
    const controller = new AbortController()
    api.projectAction(projectId, 'workspace', { action: 'status' }, controller.signal).then(data => {
      if (!controller.signal.aborted) setWorkspace(data)
    }).catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [projectId, project])

  useEffect(() => {
    if (!threadId || threadId === newThreadId) return
    const controller = new AbortController()
    api.thread(threadId, controller.signal).then((thread) => {
      if (!controller.signal.aborted) setThreadInfo({ id: threadId, thread })
    }).catch((err) => {
      if (!controller.signal.aborted) setThreadInfo({ id: threadId, error: err.message })
    })
    return () => controller.abort()
  }, [threadId, sessions])

  useEffect(() => {
    if (entry.target === 'run-mode') focusRunMode()
    else if (entry.target) document.getElementById(entry.target)?.scrollIntoView({ block: 'start' })
  }, [entry, flows.length])

  useEffect(() => {
    if (entry.sessionId && entry.sessionId === selectedSessionId && sessions) {
      document.getElementById('session-detail')?.scrollIntoView({ block: 'start' })
    }
  }, [entry.sessionId, selectedSessionId, sessions === null])

  function changeDirectory(path) {
    setReuseFrom(null)
    setDirectory(path)
    setThreadId('')
    setThreadInfo(null)
    setThreadTitle('')
    setMemoryProject('')
    setContext(null)
    setBackground(false)
  }

  function changeProject(id) {
    if (id === projectId) return
    changeDirectory('')
    setProjectId(id)
    setInput('')
    setOverrides([])
    setSession(null)
    setSessionQuery('')
    setError('')
  }

  const selectFlow = useCallback((id, nextProject = project?.id ?? '') => {
    setReuseFrom(null)
    setFlowId(id)
    setBackground(false)
    changeProject(nextProject)
    setMemoryProject('')
    setOverrides([])
    document.getElementById('run-flow')?.scrollIntoView({ block: 'start' })
  }, [project?.id, projectId])
  const cloneFlow = useCallback(flow => setCloneSourceId(flow.id), [])

  async function renameFlow(flow, name) {
    const pending = api.renameTemplate(flow.id, name).then(async (template) => {
      setFlows((current) => current.map((item) => item.id === template.id ? { ...item, ...template } : item))
      onRenameDraft(flow, template)
      await refreshCatalog()
      return template
    })
    renameRequest.current = pending
    try { await pending }
    finally { renameRequest.current = null }
  }

  function openDraft() {
    const savedFlow = flows.find((flow) => flow.id === draft.templateId)
    const groupIds = draft.groupIdsChanged ? draft.groupIds : savedFlow?.group_ids ?? draft.groupIds
    onOpen(draft.workflow, draft.templateId, {
      groupIds: groups && !catalogError ? groupIds?.filter((id) => groups.some((group) => group.id === id)) : groupIds,
      groupIdsChanged: draft.groupIdsChanged,
    })
  }

  async function saveProjectBinding(data) {
    const binding = await api.bindProjectFlow(data)
    setBindings((current) => [...current.filter((record) => record.project_id !== binding.project_id), binding]
      .sort((left, right) => left.project_id.localeCompare(right.project_id)))
  }

  async function run(action, reload = false, executesFlow = false) {
    setBusy(true)
    if (executesFlow) setExecutionStartedAt(Date.now())
    setError('')
    try {
      const result = await action()
      if (result) setSession(result)
      return true
    } catch (err) {
      setError(err.message)
      return false
    } finally {
      if (executesFlow) setExecutionStartedAt(null)
      if (reload) await Promise.all([
        refreshThreads(),
        api.sessions().then(setSessions).catch((err) => setError((current) => current || err.message)),
      ])
      setBusy(false)
    }
  }

  const scope = {
    ...(workdir.trim() ? { workdir: workdir.trim() } : {}),
    ...(projectId ? { project_id: projectId } : {}),
  }
  const startPayload = {
    ...scope, flow_ref: chosen?.id === draftId ? chosen.workflow : chosen?.id,
    user_input: input, harness: 'Workbench',
    ...(reuseFrom && !staleTask ? { reuse_from: reuseFrom } : {}),
    ...(threadId && threadId !== newThreadId ? { thread_id: threadId } : {}),
    ...(background ? { background: true } : {}),
    ...(memoryProject ? { memory_project: memoryProject } : {}),
    context_selection: contextSelection(context),
  }
  const unavailableThread = threadId && threadId !== newThreadId && !scopedThreads?.some(t => t.thread_id === threadId)
  function start(event) {
    event.preventDefault()
    if (!chosen || busy || blocked || unavailableThread || staleTask) return
    setSessionQuery('')
    run(async () => {
      const renamed = await renameRequest.current?.catch(() => null)
      const flow = renamed?.id === chosen.id ? renamed : chosen
      const model_overrides = modelOverrides(overrides)
      let selectedThreadId = threadId
      if (selectedThreadId === newThreadId) {
        const created = await api.createThread({
          ...scope,
          title: threadTitle.trim() || flow.workflow?.name || flow.name || '新建共享会话',
        })
        selectedThreadId = created.thread_id
        setThreads((current) => [created, ...(current ?? []).filter((thread) => thread.thread_id !== selectedThreadId)])
        setThreadId(selectedThreadId)
        setThreadTitle('')
      }
      return api.startSession({
        ...startPayload, model_overrides,
        ...(selectedThreadId ? { thread_id: selectedThreadId } : {}),
      })
    }, true, true).then(ok => {
      setBackground(false)
      if (ok) { setMemoryProject(''); setContext(null); setReuseFrom(null) }
    })
  }

  function resume(decision, checkpointId, feedback, rows, mode) {
    run(() => api.resumeSession(session.session_id, {
      ...mode, decision, checkpoint_id: checkpointId, user_input: feedback,
      ...(decision === 'approve' ? { model_overrides: modelOverrides(rows) } : {}),
    }), true, decision === 'approve')
  }

  function retry(feedback, rows, mode) {
    run(() => api.retrySession(session.session_id, {
      ...mode,
      user_input: feedback,
      model_overrides: modelOverrides(rows),
    }), true, true)
  }

  function continueTurn(userInput, mode, nextContext) {
    return run(() => api.continueSession(session.session_id, {
      ...mode, user_input: userInput,
      harness: 'Workbench', ...nextContext,
    }), true, true)
  }

  function handleCloned(result) {
    if (result?.template) {
      setFlows((current) => [...current.filter((item) => item.id !== result.template.id), result.template])
      setFlowId(result.template.id)
    }
    onOpen(result.workflow, result.template_id ?? result.template?.id ?? null, {
      groupIds: result.template?.group_ids,
      notice: `已复制新建「${result.template?.name ?? result.workflow?.name ?? '新流程'}」，现在可以直接修改并保存。`,
    })
  }

  return <section className="v3-page flow-library-page">
    <header className="page-header">
      <button className="icon-button" title={entry.fromGuide ? '返回案例' : '返回对话'} onClick={onBack}><ArrowLeft size={20} /></button>
      <div className="page-title"><h1>流程库</h1></div>
      <button type="button" className="secondary-button mode-jump" onClick={() => focusRunMode()} title="定位到新会话的运行模式">运行模式</button>
      {draft && <button className="secondary-button" onClick={openDraft}><Pencil size={15} />打开草稿</button>}
      <button className="secondary-button" aria-haspopup="dialog" disabled={!flows.length || busy}
        onClick={() => setCloneSourceId(chosen && chosen.id !== draftId ? chosen.id : flows[0]?.id ?? '')}><Copy size={15} />复制新建</button>
      <button className="primary-button" aria-haspopup="dialog" onClick={() => setIntent(true)}><Sparkles size={15} />白话生成流程</button>
    </header>
    <nav className="flow-jumps" aria-label="流程库快捷定位">
      {[['flow-catalog', '流程分组'], ['run-flow', '运行流程'], ['flow-sessions', '会话记录'], ['tool-settings', '工具配置']].map(([id, label]) =>
        <button type="button" key={id} onClick={() => document.getElementById(id)?.scrollIntoView({ block: 'start' })}>{label}</button>)}
    </nav>
    <div className="v3-page-body v3-session-body">
      {error && <p className="error-text" role="alert">{error}</p>}
      <Catalog flows={flows} groups={groups} catalogError={catalogError} onRefresh={refreshCatalog} selectedId={chosen?.id} onChoose={selectFlow}
        onClone={cloneFlow} busy={busy} />
      {chosen && (
        <ModelMonitor
          flowId={chosen.id === draftId ? '' : chosen.id}
          flowName={chosen.id === draftId ? draft.workflow.name : chosen.name ?? chosen.workflow?.name ?? chosen.id}
          workflow={chosen.workflow}
        />
      )}
      <form className="v3-card" id="run-flow" aria-busy={busy} onSubmit={start}>
        <h2>运行流程</h2>
        {guideTarget && !chosen && (groups !== null || flows.length > 0) &&
          <p className="error-text" role="alert">案例对应的流程已经不可用，请重新选择流程。</p>}
        <RunFlowPicker chosen={chosen} options={draftOption ? [draftOption, ...flows] : flows} busy={busy}
          onRename={renameFlow} onSelect={id => selectFlow(id)}>
          <div className="v3-actions">
            <button type="button" className="secondary-button" disabled={!chosen || busy} onClick={() =>
              run(async () => {
                if (chosen.id === draftId) {
                  openDraft()
                  return
                }
                await renameRequest.current?.catch(() => {})
                const template = await api.template(chosen.id)
                onOpen(template.workflow, template.id, { groupIds: template.group_ids ?? chosen.group_ids })
              })
            }><Pencil size={15} />打开流程</button>
            <button type="button" className="secondary-button" aria-haspopup="dialog"
              disabled={!chosen || chosen.id === draftId || busy}
              onClick={async () => {
                await renameRequest.current?.catch(() => {})
                setCloneSourceId(chosen.id)
              }}><Copy size={15} />复制新建</button>
          </div>
        </RunFlowPicker>
        {chosen?.offline_demo === false && <p className="error-text" role="alert">
          这份演示模板已修改，启动后可能调用真实模型或工具。离线练习请到<a href="#guide">快速上手 &amp; 案例</a>选择「跑通第一次离线演示」。
        </p>}
        {chosen?.workflow && <RoundTimeout workflow={chosen.workflow} />}
        <label>使用项目绑定<select aria-label="使用项目绑定" value={projectId} disabled={busy} onChange={event => changeProject(event.target.value)}>
          <option value="">使用流程默认绑定</option>
          {projects?.map(p => <option key={p.id} value={p.id}>{p.name} · {p.id}</option>)}
          {bindings.filter(record => record.flow_id === chosen?.id && !projects?.some(p => p.id === record.project_id)).map((record) =>
            <option key={record.project_id} value={record.project_id}>{record.project_id}</option>)}
        </select></label>
        {project && <>
          <ProjectDirectory project={project} workspace={workspace} workdir={workdir} onChange={changeDirectory} disabled={busy} />
          <button type="button" className="pc-link" onClick={() => onProjects({ projectId })}>查看项目、记忆与工作区</button>
        </>}
        <label>共享会话<select aria-label="共享会话" value={threadId} disabled={busy} onChange={(event) => {
          setReuseFrom(null)
          setThreadId(event.target.value)
          setThreadInfo(null)
          setBackground(false)
        }}>
          <option value="">无共享会话</option>
          <option value={newThreadId}>新建共享会话</option>
          {unavailableThread
            && <option value={threadId} disabled>共享会话不可用</option>}
          {scopedThreads?.map((thread) => <option key={thread.thread_id} value={thread.thread_id}>{thread.title}</option>)}
        </select></label>
        {threadsError && <p className="error-text" role="alert">无法读取共享会话。{threadsError}</p>}
        {!threads && !threadsError && <p className="muted" role="status">正在读取共享会话…</p>}
        {threadId === newThreadId && <label>新会话名称<input value={threadTitle} disabled={busy}
          placeholder={chosen?.workflow?.name ?? chosen?.name ?? '选填'} onChange={(event) => setThreadTitle(event.target.value)} /></label>}
        {threadId && threadId !== newThreadId && <ThreadSummaries
          thread={threadInfo?.id === threadId ? threadInfo.thread : null}
          error={threadInfo?.id === threadId ? threadInfo.error : ''} />}
        <label>用户输入<textarea rows={3} value={input} onChange={(event) => setInput(event.target.value)} /></label>
        {!project && <div>
          <label>工作目录<input value={workdir} disabled={busy} onChange={(event) => changeDirectory(event.target.value)}
            placeholder={workdirPlaceholder} aria-describedby={workdirHint ? 'run-workdir-hint' : undefined} /></label>
          {workdirHint && <small id="run-workdir-hint">{workdirHint}</small>}
        </div>}
        {(canLinkTask || staleTask) && <TaskSource options={priorTasks} value={reuseFrom} onChange={setReuseFrom}
          workdir={workdir} disabled={busy} stale={staleTask} />}
        {registry && chosen?.workflow?.nodes?.some((node) => node.type === 'model') && <details className="v3-node-options">
          <summary>流程默认模型和推理等级</summary>
          <ModelEfforts rows={chosen.workflow.nodes.filter((node) => node.type === 'model').map((node) => ({
            id: node.id, label: node.label,
            ...resolveNodeModel({ ...node, ...node.config }, chosen.workflow, registry, models, projectId || undefined),
          }))} />
        </details>}
        <ModelOverrides rows={overrides} setRows={setOverrides} models={models} workflow={chosen?.workflow} scope="start" busy={busy} />
        {project ? <ProjectContext key={project.id + workdir} projectId={projectId} userInput={input} value={context}
          onChange={setContext} disabled={busy} /> : <ProjectChoice value={memoryProject} onChange={setMemoryProject} busy={busy} />}
        <Preflight key={toolsVersion} disabled={busy || !chosen || blocked || staleTask || !!unavailableThread || !previewOverrides(overrides)}
          payload={{ ...startPayload, model_overrides: previewOverrides(overrides) }} projectId={projectId} />
        <RunMode id="run-mode" background={background} onChange={setBackground} busy={busy} />
        <div className="v3-actions"><button className="primary-button" disabled={busy || !chosen
          || blocked || staleTask || !!unavailableThread}>
          <Play size={15} />启动会话
        </button></div>
      </form>
      {executionStartedAt != null && <ExecutionTimer startedAt={executionStartedAt} />}
      <section id="flow-sessions" className="v3-card" aria-label="会话记录">
        <div className="v3-section-heading"><h2>会话记录</h2><button className="secondary-button" disabled={busy} onClick={() =>
          run(() => session ? api.session(session.session_id) : undefined, true)
        }><RefreshCw size={15} />刷新</button></div>
        <input type="search" aria-label="筛选流程会话" placeholder="会话 ID、流程名称、客户端或“后台”"
          value={sessionQuery} onChange={e => setSessionQuery(e.target.value)} autoComplete="off" />
        {sessions === null ? <p className="muted panel-status panel-loading" role="status">正在读取会话…</p>
          : visibleSessions.length > 0 ? <div className="v3-session-list">{visibleSessions.map((record) => {
            const selected = record.session_id === session?.session_id
            const pending = record.status === 'awaiting_human'
            const name = record.workflow_snapshot?.name ?? record.flow_id ?? record.session_id
            return <button key={record.session_id} disabled={busy} type="button" className={`room-button v3-session-row ${selected ? 'active' : ''}`}
              data-pending={pending || undefined} aria-current={selected || undefined} onClick={() => run(() => api.session(record.session_id))}>
              <GitBranch size={15} aria-hidden="true" /><span title={name}>{record.background && <b className="v3-background-label">后台</b>}{name}</span>
              <span className="v3-status-stack">
                {pending && <PendingBadge />}
                <RuntimeStatus status={record.status} />
              </span>
            </button>
          })}</div> : <p className="muted panel-status panel-empty" role="status">{term ? '没有匹配的会话。' : '暂无会话。'}</p>}
      </section>
      {session && inProject(session) && <SessionDetail toolsVersion={toolsVersion} onRefresh={() => run(() => api.session(session.session_id), true)} key={`${session.session_id}:${session.revision}:${session.checkpoint_id ?? session.status}:${session.failed_node?.node_id ?? ''}`}
        session={session} models={models} busy={busy} resume={resume} retry={retry} continueTurn={continueTurn}
        threadTitle={session.thread_id && (threads?.find((thread) => thread.thread_id === session.thread_id)?.title ?? session.thread_id)} />}
      <ToolSettings onSave={() => updateTools(version => version + 1)} />
      <ProjectFlowBindings flows={flows} models={models} selectedFlow={chosen?.id} bindings={bindings} onSave={saveProjectBinding} onChoose={selectFlow} />
    </div>
    {intent && <IntentDialog close={() => setIntent(false)} openWorkflow={onOpen} />}
    {cloneSourceId !== null && flows.length > 0 && <CloneFlowDialog flows={flows} groups={groups} groupError={catalogError} initialSourceId={cloneSourceId}
      close={() => setCloneSourceId(null)} onCloned={handleCloned} />}
  </section>
}
