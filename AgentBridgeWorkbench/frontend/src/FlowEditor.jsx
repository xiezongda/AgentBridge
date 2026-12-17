import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  Background, BackgroundVariant, Controls, Handle, MiniMap, Position, ReactFlow,
  ReactFlowProvider, useReactFlow, useStore,
} from '@xyflow/react'
import {
  ArrowDown, ArrowLeft, ArrowUp, Box, Check, CircleAlert, Copy, Download, FileText, FolderCog, GitBranch, LibraryBig,
  MessageSquare, Play, Plus, Save, ShieldCheck, Sparkles, Terminal, Trash2, Wrench,
  Upload, Activity, ChevronDown, ChevronRight, Maximize2, Minimize2, SlidersHorizontal,
} from 'lucide-react'
import '@xyflow/react/dist/style.css'
import './canvas.css'
import { api } from './api.js'
import { FlowGroupChoices } from './FlowLibrary.jsx'
import { ExportDialog, ImportDialog } from './WorkflowTransfer.jsx'
import { DEFAULT_TURN_TIMEOUT_S, IntentDialog, resolveNodeModel, turnTimeoutDescription, V3NodeFields } from './V3Controls.jsx'
import FlowMonitorPanel from './FlowMonitorPanel.jsx'
import { editorDraft, makeId } from './editorDraft.js'
import { isV3, registryCards } from './v3Options.jsx'

const cardMime = 'application/x-agentbridge-model'
const efforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const sandboxes = ['read-only', 'workspace-write', 'danger-full-access']
const agyModes = ['plan', 'accept-edits', 'auto']
const contextMeta = { label: '上下文', icon: FileText, kind: 'context' }
const nodeMeta = {
  user_input: { label: '用户输入', icon: MessageSquare, kind: 'user-input' },
  context_input: contextMeta,
  context: contextMeta,
  model: { label: '模型', icon: Sparkles, kind: 'model' },
  tool: { label: '工具', icon: Wrench, kind: 'tool' },
  human_gate: { label: '人工审批', icon: ShieldCheck, kind: 'human-gate' },
  router: { label: '分支', icon: GitBranch, kind: 'router' },
  final_output: { label: '最终输出', icon: Terminal, kind: 'final-output' },
}
const unknownNodeMeta = { label: '节点', icon: Box, kind: 'unknown' }
const getNodeMeta = (type) => Object.hasOwn(nodeMeta, type) ? nodeMeta[type] : unknownNodeMeta
const minimapNodeClass = ({ data }) => `flow-minimap-node flow-minimap-node--${getNodeMeta(data.nodeType).kind}`
const firstNodeValue = (...values) => values.find((value) => typeof value === 'string' && value.trim())?.trim()
const scheduleFields = [
  ['max_concurrency', '并发', 1],
  ['max_calls_per_turn', '调用上限', 1],
  ['turn_timeout_s', '单轮总超时 (s)', 1],
  ['max_context_chars', '上下文 (字符)', 200],
  ['default_max_retries', '重试', 0],
]

function WorkbenchNode({ id, data, selected }) {
  const meta = getNodeMeta(data.nodeType)
  const Icon = meta.icon
  const typeClass = meta.kind === 'unknown' ? 'unknown' : data.nodeType
  const badges = [
    ['role', '角色', data.role],
    ['model-card', '模型卡片', data.cardId, data.cardName],
    ['effort', '推理强度', data.effort],
  ].filter(([, , value]) => value)
  return (
    <div data-flow-node={id} data-node-kind={meta.kind} className={`flow-node ${typeClass} ${selected ? 'selected' : ''}`}>
      {!['user_input', 'context_input'].includes(data.nodeType) && <Handle className="flow-handle" type="target" position={Position.Left} />}
      <div className="flow-node-head"><Icon size={15} aria-hidden="true" /><span>{meta.label}</span></div>
      <div className="flow-node-content">
        <strong title={data.title}>{data.title}</strong>
        {data.subtitle && <small title={data.subtitle}>{data.subtitle}</small>}
        {badges.length > 0 && <div className="flow-node-badges">
          {badges.map(([key, label, value, detail]) => (
            <span className="flow-node-badge" data-badge={key} key={key}
              title={detail && detail !== value ? `${label} · ${value} · ${detail}` : `${label} · ${value}`}>{value}</span>
          ))}
        </div>}
      </div>
      {data.nodeType !== 'final_output' && <Handle className="flow-handle" type="source" position={Position.Right} />}
    </div>
  )
}

const flowTypes = { workbench: WorkbenchNode }
function RoundTimeoutField({ value, onChange, explain }) {
  const invalid = value != null && (!Number.isSafeInteger(value) || value < 1)
  return <label title={turnTimeoutDescription}>单轮总超时 (s)
    <input type="number" min="1" step="1" placeholder={String(DEFAULT_TURN_TIMEOUT_S)} value={value ?? ''}
      aria-invalid={invalid || undefined} onChange={(event) => onChange(
        event.target.value === '' ? undefined : Number(event.target.value),
      )} />
    {explain && <small className="muted">{turnTimeoutDescription}</small>}
    {invalid && <small className="error-text" role="alert">请输入正整数，或留空使用默认值。</small>}
  </label>
}

function ScheduleBar({ schedule, onChange }) {
  return (
    <section className="schedule-bar" aria-label="调度设置">
      {scheduleFields.map(([key, label, minimum]) => key === 'turn_timeout_s'
        ? <RoundTimeoutField key={key} value={schedule[key]} onChange={(value) => onChange(key, value)} />
        : <label key={key}>{label}
          <input type="number" min={minimum} step="1" value={schedule[key] ?? minimum}
            onChange={(event) => onChange(key, Number(event.target.value))} />
        </label>
      )}
      <label>错误策略
        <select value={schedule.failure_policy ?? 'stop_on_error'} onChange={(event) => onChange('failure_policy', event.target.value)}>
          <option value="stop_on_error">遇错停止</option>
          <option value="continue_on_error">遇错继续</option>
        </select>
      </label>
    </section>
  )
}

function ModelPalette({ models, addModel, onLibrary, v3 }) {
  return (
    <aside className="palette">
      <div className="panel-heading"><h2>节点</h2><button className="icon-button" title="打开模型库" onClick={onLibrary}><LibraryBig size={16} /></button></div>
      <div className="palette-list">
        {(v3 ? Object.keys(nodeMeta).filter((type) => type !== 'context_input') : ['user_input', 'context_input', 'final_output']).map((type) => {
          const { icon: Icon, kind, label } = nodeMeta[type]
          return <button className="palette-action" data-node-kind={kind} key={type} onClick={() => addModel(type)}><Icon size={15} />{label}<Plus size={13} /></button>
        })}
      </div>
      <div className="palette-section-heading">模型卡片</div>
      <div className="palette-list">
        {models.map((card) => (
          <button className="palette-card" key={card.id} draggable
            onDragStart={(event) => { event.dataTransfer.setData(cardMime, card.id); event.dataTransfer.effectAllowed = 'copy' }}
            onClick={() => addModel('model', card.id)}>
            <span className={`provider-icon ${card.provider}`}><Sparkles size={15} /></span>
            <span><strong>{card.name}</strong><small>{card.model_id}</small></span>
            <Plus size={13} className="palette-plus" />
          </button>
        ))}
      </div>
    </aside>
  )
}

function OptionalNumber({ label, minimum, value, onChange, placeholder = '继承默认值' }) {
  return (
    <label>{label}<input type="number" min={minimum} step="1" placeholder={placeholder} value={value ?? ''}
      onChange={(event) => onChange(event.target.value === '' ? undefined : Number(event.target.value))} /></label>
  )
}

function OptionalSelect({ label, field, options, value, onChange }) {
  return (
    <label>{label}<select name={field} value={value ?? ''} onChange={(event) => onChange(event.target.value || undefined)}>
      <option value="">继承</option>
      {options.map((option) => <option key={option}>{option}</option>)}
    </select></label>
  )
}

function OptionalFlag({ label, field, value, onChange }) {
  return (
    <label>{label}<select name={field} value={value == null ? '' : String(value)} onChange={(event) => {
      const next = event.target.value
      onChange(next === '' ? undefined : next === 'true')
    }}>
      <option value="">继承</option><option value="true">启用</option><option value="false">禁用</option>
    </select></label>
  )
}

function OptionalList({ label, field, value, placeholder, onChange }) {
  return (
    <div className="workspace-list-field">
      <label>{label}<select aria-label={`${label}设置来源`} value={value == null ? 'inherit' : 'override'}
        onChange={(event) => onChange(event.target.value === 'inherit' ? undefined : [])}>
        <option value="inherit">继承</option><option value="override">自定义</option>
      </select></label>
      {value != null && <textarea rows="2" name={field} aria-label={label} defaultValue={value.join('\n')} placeholder={placeholder}
        onChange={(event) => onChange(event.target.value.split('\n').map((line) => line.trim()).filter(Boolean))} />}
    </div>
  )
}

function WorkspaceFields({ settings, update, includeSandbox = false }) {
  return (
    <div className="workspace-fields">
      <label>工作目录<input name="workdir" className="tech-input" value={settings.workdir ?? ''} onChange={(event) => update('workdir', event.target.value || undefined)} placeholder="继承默认目录" /></label>
      <OptionalList label="额外目录" field="extra_dirs" value={settings.extra_dirs} placeholder="每行一个目录 · 留空表示无" onChange={(value) => update('extra_dirs', value)} />
      <label>AGY 项目<input name="agy_project" className="tech-input" value={settings.agy_project ?? ''} onChange={(event) => update('agy_project', event.target.value || undefined)} placeholder="继承默认项目" /></label>
      <OptionalSelect label="AGY 模式" field="agy_mode" options={agyModes} value={settings.agy_mode} onChange={(value) => update('agy_mode', value)} />
      <OptionalFlag label="AGY 插件与技能" field="enable_plugins_and_skills" value={settings.enable_plugins_and_skills} onChange={(value) => update('enable_plugins_and_skills', value)} />
      <label>AGY 智能体<input name="agy_agent" className="tech-input" value={settings.agy_agent ?? ''} onChange={(event) => update('agy_agent', event.target.value || undefined)} placeholder="继承默认智能体" /></label>
      {includeSandbox && <OptionalSelect label="Codex 沙箱模式" field="sandbox_mode" options={sandboxes} value={settings.sandbox_mode} onChange={(value) => update('sandbox_mode', value)} />}
      <label>Codex 配置档<input name="codex_profile" className="tech-input" value={settings.codex_profile ?? ''} onChange={(event) => update('codex_profile', event.target.value || undefined)} placeholder="继承默认配置档" /></label>
      <OptionalFlag label="Codex 信任工作区" field="codex_trust" value={settings.codex_trust} onChange={(value) => update('codex_trust', value)} />
      <OptionalList label="Codex 额外配置" field="extra_cli_config" value={settings.extra_cli_config} placeholder={'每行一条配置 · 如 plugins."pdf".enabled=true'} onChange={(value) => update('extra_cli_config', value)} />
    </div>
  )
}

function WorkspaceDialog({ workspace, close, apply }) {
  const [settings, setSettings] = useState({ ...workspace })

  function update(key, value) {
    setSettings((current) => {
      const next = { ...current, [key]: value }
      if (value === undefined) delete next[key]
      return next
    })
  }

  return (
    <div className="dialog-backdrop" onClick={close} onKeyDown={e => { if (e.key === 'Escape') close() }}>
      <form className="dialog workspace-dialog" role="dialog" aria-modal="true" aria-label="Workspace & Plugins"
        onClick={(event) => event.stopPropagation()} onSubmit={(event) => { event.preventDefault(); apply(settings); close() }}>
        <h2>工作区与插件</h2>
        <p className="muted">流程默认值优先于模型卡片，节点可单独覆盖。</p>
        <WorkspaceFields settings={settings} update={update} includeSandbox />
        <div className="dialog-actions">
          <button className="secondary-button" type="button" onClick={close}>取消</button>
          <button className="primary-button"><Check size={15} />应用默认值</button>
        </div>
      </form>
    </div>
  )
}

function InspectorHeading({ node, remove, back }) {
  return <div className="panel-heading">
    <button type="button" className="icon-button" title="返回节点列表" onClick={back}><ArrowLeft size={16} /></button>
    <h2>{nodeMeta[node.type]?.label ?? node.type}</h2>
    <button type="button" className="icon-button danger" title="删除节点" onClick={remove}><Trash2 size={16} /></button>
  </div>
}

function NodeInspector({ node, workflow, models, registry, update, remove, rename, preview, back }) {
  if (isV3(workflow)) return <aside className="inspector">
    <InspectorHeading node={node} remove={remove} back={back} />
    <V3NodeFields key={node.id} node={node} workflow={workflow} models={models} registry={registry} update={update} rename={rename} />
    {node.type === 'model' && <div className="inspector-fields">
      <OptionalFlag label="跨轮上下文" field="include_thread_context"
        value={node.config?.include_thread_context ?? node.include_thread_context}
        onChange={(value) => update('include_thread_context', value)} />
    </div>}
  </aside>
  const config = node.config ?? {}
  const modelCard = models.find((card) => card.id === config.model_card_id)
  const sources = workflow.edges.filter((edge) => edge.target === node.id).map((edge) => edge.source)
  const currentOrder = [...new Set([...(config.input_order ?? []).filter((id) => sources.includes(id)), ...sources])]
  const reorder = (index, delta) => {
    const next = [...currentOrder]
    const destination = index + delta
    const [id] = next.splice(index, 1)
    next.splice(destination, 0, id)
    update('input_order', next)
  }
  return (
    <aside className="inspector">
      <InspectorHeading node={node} remove={remove} back={back} />
      {node.type === 'context_input' && <div className="inspector-fields"><label>上下文内容<textarea rows="9" value={config.text ?? ''} onChange={(event) => update('text', event.target.value)} /></label></div>}
      {node.type === 'user_input' && <p className="panel-empty">读取本轮发送的用户消息。</p>}
      {node.type === 'final_output' && <p className="panel-empty">汇集上游结果并发送到对话。</p>}
      {node.type === 'model' && (
        <>
          <div className="inspector-fields">
            <h3 className="setting-caption"><Sparkles size={15} />模型与上下文</h3>
            <label>模型卡片
              <select value={config.model_card_id ?? ''} onChange={(event) => update('model_card_id', event.target.value)}>
                <option value="" disabled>选择模型</option>
                {config.model_card_id && !models.some((card) => card.id === config.model_card_id) && <option value={config.model_card_id}>{config.model_card_id} · 已移除</option>}
                {models.map((card) => <option key={card.id} value={card.id}>{card.name}</option>)}
              </select>
            </label>
            <label>系统提示词<textarea rows="4" value={config.system_prompt ?? ''} onChange={(event) => update('system_prompt', event.target.value)} /></label>
            <div className="form-pair">
              <label className="check-label history-toggle"><input type="checkbox" checked={Boolean(config.include_history)} onChange={(event) => update('include_history', event.target.checked)} />包含历史</label>
              <div className="history-count" inert={!config.include_history}>
                <label>历史轮数<input type="number" min="0" step="1" disabled={!config.include_history} value={config.history_turns ?? 0} onChange={(event) => update('history_turns', Number(event.target.value))} /></label>
              </div>
            </div>
            {currentOrder.length > 0 && <fieldset className="input-order"><legend>上游顺序</legend>{currentOrder.map((id, index) => (
              <div key={id}><span>{workflow.nodes.find((item) => item.id === id)?.label ?? id}</span>
                <button className="icon-button" disabled={index === 0} title="上移" onClick={() => reorder(index, -1)}><ArrowUp size={13} /></button>
                <button className="icon-button" disabled={index === currentOrder.length - 1} title="下移" onClick={() => reorder(index, 1)}><ArrowDown size={13} /></button>
              </div>
            ))}</fieldset>}
            <h3 className="setting-caption"><SlidersHorizontal size={15} />调用设置</h3>
            <div className="form-pair">
              <label>推理等级<select value={config.effort_override ?? ''} onChange={(event) => update('effort_override', event.target.value || undefined)}><option value="">继承模型卡（模型库）{modelCard ? ` · ${modelCard.effort ?? modelCard.default_effort}` : ''}</option>{efforts.map((effort) => <option key={effort}>{effort}</option>)}</select></label>
              <OptionalSelect label="沙箱模式" field="sandbox_mode_override" options={sandboxes} value={config.sandbox_mode_override} onChange={(value) => update('sandbox_mode_override', value)} />
            </div>
            <div className="form-pair">
              <OptionalNumber label="单次模型超时 (s)" minimum={1} value={config.timeout_s_override}
                placeholder={modelCard ? `模型卡 · ${modelCard.timeout_s} 秒` : '继承模型卡'}
                onChange={(value) => update('timeout_s_override', value)} />
              <OptionalNumber label="最大重试" minimum={0} value={config.max_retries_override} onChange={(value) => update('max_retries_override', value)} />
            </div>
          </div>
          <details className="node-workspace" key={`workspace:${node.id}`}>
            <summary><FolderCog size={15} />工作区与插件</summary>
            <WorkspaceFields settings={config} update={update} />
          </details>
          {preview}
        </>
      )}
    </aside>
  )
}

function PromptPreview({ conversationId, workflow, nodeId }) {
  const [sample, setSample] = useState('')
  const [state, setState] = useState(null)
  useEffect(() => {
    const controller = new AbortController()
    const timer = setTimeout(() => {
      api.previewPrompt({ conversation_id: conversationId, workflow, node_id: nodeId, sample_user_message: sample }, controller.signal)
        .then((result) => setState({ result }))
        .catch((error) => { if (!controller.signal.aborted) setState({ error: error.message }) })
    }, 250)
    return () => { clearTimeout(timer); controller.abort() }
  }, [conversationId, nodeId, sample, workflow])

  return (
    <section className="prompt-preview">
      <h3><Terminal size={15} />提示词预览</h3>
      <label>样例消息<textarea rows="2" value={sample} onChange={(event) => setSample(event.target.value)} placeholder="输入一条试用消息" /></label>
      {state?.error && <p className="error-text" role="alert">{state.error}</p>}
      {state?.result && <><small>{state.result.prompt.length} 字符{state.result.truncated ? ' · 已截断' : ''}</small><pre>{state.result.prompt || '此节点当前没有提示词内容。'}</pre></>}
    </section>
  )
}

function TemplatesDialog({ templates, workflow, close, apply, refresh }) {
  const [id, setId] = useState('')
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  function choose(nextId) {
    const current = templates.find((template) => template.id === nextId)
    setId(nextId)
    setName(current?.name ?? '')
    setDescription(current?.description ?? '')
    setError('')
  }

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const data = { name: name.trim(), description, workflow }
      const result = id ? await api.updateTemplate(id, data) : await api.createTemplate(data)
      await refresh()
      setId(result.id)
    } catch (err) { setError(err.message) }
    finally { setBusy(false) }
  }

  async function remove() {
    if (!window.confirm(`删除模板“${name}”？`)) return
    setBusy(true)
    setError('')
    try { await api.deleteTemplate(id); await refresh(); choose('') }
    catch (err) { setError(err.message) }
    finally { setBusy(false) }
  }

  return (
    <div className="dialog-backdrop" onClick={close}>
      <form className="dialog" onSubmit={save} onClick={(event) => event.stopPropagation()} role="dialog" aria-modal="true" aria-label="流程模板">
        <h2>流程模板</h2>
        <label>选择模板<select value={id} onChange={(event) => choose(event.target.value)}><option value="">新建模板</option>{templates.map((template) => <option value={template.id} key={template.id}>{template.name}</option>)}</select></label>
        <label>名称<input required value={name} onChange={(event) => setName(event.target.value)} /></label>
        <label>描述<textarea rows="3" value={description} onChange={(event) => setDescription(event.target.value)} /></label>
        {error && <p className="error-text" role="alert">{error}</p>}
        <div className="dialog-actions">
          {id && <><button type="button" title="删除模板" className="icon-button danger" disabled={busy} onClick={remove}><Trash2 size={16} /></button><button type="button" className="secondary-button" disabled={busy} onClick={() => { apply(templates.find((template) => template.id === id).workflow); close() }}>应用模板</button></>}
          <button className="secondary-button" type="button" onClick={close}>关闭</button>
          <button className="primary-button" disabled={busy || !name.trim()}><Save size={15} />保存模板</button>
        </div>
      </form>
    </div>
  )
}

function SaveAsV3Dialog({ workflow, groups, groupIds: initialGroupIds, groupError, close, onSaveAs }) {
  const [name, setName] = useState(`${workflow.name ?? '未命名流程'}（副本）`)
  const [groupIds, setGroupIds] = useState(initialGroupIds)
  const [description, setDescription] = useState(workflow.goal ?? '')
  const [busy, setBusy] = useState(false)

  async function submit(event) {
    event.preventDefault()
    if (!name.trim()) return
    setBusy(true)
    try {
      if (await onSaveAs({ name: name.trim(), groupIds, description: description.trim() })) close()
    } finally { setBusy(false) }
  }

  return (
    <div className="dialog-backdrop" onClick={busy ? undefined : close}>
      <form className="dialog flow-group-dialog" role="dialog" aria-modal="true" aria-label="另存为新流程" onSubmit={submit}
        onClick={(event) => event.stopPropagation()} onKeyDown={(event) => {
          if (event.key === 'Escape' && !busy) close()
        }}>
        <h2>另存为新流程</h2>
        <label>新流程名称<input required autoFocus value={name} disabled={busy} onChange={(event) => setName(event.target.value)} /></label>
        <FlowGroupChoices groups={groups} value={groupIds} onChange={setGroupIds} disabled={busy} error={groupError} />
        <label>流程说明<textarea rows={2} value={description} disabled={busy} placeholder="可留空" onChange={(event) => setDescription(event.target.value)} /></label>
        <div className="dialog-actions">
          <button type="button" className="secondary-button" disabled={busy} onClick={close}>取消</button>
          <button className="primary-button" disabled={busy || !name.trim()}><Copy size={15} />{busy ? '保存中' : '另存为新流程'}</button>
        </div>
      </form>
    </div>
  )
}

// Keep the same world coordinate under the center through resizing, side panel
// toggles and device rotation. Do not reset a user's zoom/pan to the initial fit.
function CanvasViewport({ target, setTarget }) {
  const width = useStore(state => state.width)
  const height = useStore(state => state.height)
  const nodeHeight = useStore(state => state.nodeLookup.get(target)?.measured.height)
  const previous = useRef(null)
  const { getViewport, setViewport, fitView } = useReactFlow()
  useLayoutEffect(() => {
    if (!width || !height) return
    const prior = previous.current
    previous.current = { width, height }
    if (target) {
      // Opening the inspector on a phone also resizes the graph. Wait for the
      // new bounds and restart only if node measurements change during the fit.
      if (!nodeHeight) return
      let cancelled = false
      const frame = requestAnimationFrame(async () => {
        const animate = document.documentElement.dataset.motion === 'slide'
          && !window.matchMedia('(prefers-reduced-motion: reduce)').matches
        await fitView({ nodes: [{ id: target }], maxZoom: 1, padding: .35, duration: animate ? 240 : 0 })
        if (!cancelled) setTarget(null)
      })
      return () => { cancelled = true; cancelAnimationFrame(frame) }
    }
    if (!prior || (width === prior.width && height === prior.height)) return
    const { x, y, zoom } = getViewport()
    setViewport({ x: x + (width - prior.width) / 2, y: y + (height - prior.height) / 2, zoom })
  }, [width, height, getViewport, setViewport, fitView, target, nodeHeight, setTarget])
  return null
}
const deleteKeys = ['Backspace', 'Delete']
function allowDrop(event) {
  event.preventDefault()
  event.dataTransfer.dropEffect = 'copy'
}

// React Flow emits a final position with dragging=false. Keep pointer frames local
// so they never restart validation, re-render the inspector or replace the draft.
function InteractiveGraph({ nodes, onNodesChange, ...props }) {
  // Start at a readable scale on long horizontal pipelines. The fit control
  // always frames the complete graph, including nodes outside this first view.
  const [viewOptions] = useState(() => {
    const ordered = [...nodes].sort((a, b) => a.position.x - b.position.x || a.position.y - b.position.y)
    const wide = ordered.length && ordered.at(-1).position.x - ordered[0].position.x > 550
    return { padding: .12, maxZoom: 1.12, nodes: wide ? ordered.slice(0, window.innerWidth < 600 ? 2 : 3) : undefined }
  })
  const [moving, setMoving] = useState(null)
  const display = useMemo(() => moving
    ? nodes.map(node => moving.has(node.id) ? { ...node, position: moving.get(node.id), dragging: true } : node)
    : nodes, [nodes, moving])
  const change = useCallback(changes => {
    const positions = changes.filter(item => item.type === 'position')
    if (positions.length) {
      const active = positions.filter(item => item.dragging && item.position)
      setMoving(active.length ? new Map(active.map(item => [item.id, item.position])) : null)
    }
    const committed = changes.filter(item => item.type !== 'position' || !item.dragging)
    if (committed.length) onNodesChange(committed)
  }, [onNodesChange])
  return <ReactFlow {...props} nodes={display} onNodesChange={change} nodeTypes={flowTypes}
    fitView fitViewOptions={viewOptions} minZoom={0.12} deleteKeyCode={deleteKeys} onDragOver={allowDrop} />
}

function NodeIndex({ nodes, select }) {
  return <aside className="inspector">
    <div className="panel-heading"><h2>节点设置</h2><small>{nodes.length} 个节点</small></div>
    <p className="panel-empty">选择节点，定位并编辑设置。</p>
    <div className="node-index">
      {nodes.map(({ id, data }) => {
        const { icon: Icon, label, kind } = getNodeMeta(data.nodeType)
        return <button key={id} type="button" data-node-kind={kind} title={data.title} onClick={() => select(id)}>
          <Icon size={17} /><span><strong>{data.title}</strong><small>{[label, data.cardName, data.effort].filter(Boolean).join(' · ')}</small></span>
          <ChevronRight size={15} />
        </button>
      })}
    </div>
  </aside>
}

function Editor({ conversation, flowId, workflow, setWorkflow, models: modelCards, templates, refreshTemplates, onSave, onSaveAs, saving, onBack, onLibrary, openV3, onRun, onError, groupIds, onGroupsChange, colorMode = 'dark' }) {
  const { screenToFlowPosition } = useReactFlow()
  const [panel, setPanel] = useState(null)
  const [focus, setFocus] = useState(false)
  const [target, setTarget] = useState(null)
  function selectNode(id, center = false) {
    setSelectedNode(id)
    setTarget(center ? id : null)
    setFocus(false)
  }
  const [selectedNode, setSelectedNode] = useState(null)
  const [selectedEdges, setSelectedEdges] = useState([])
  const [nodeMeasurements, setNodeMeasurements] = useState(() => new Map())
  const [dialog, setDialog] = useState(null)
  const [validation, setValidation] = useState(null)
  const [converting, setConverting] = useState(false)
  const [groups, setGroups] = useState(null)
  const [groupError, setGroupError] = useState('')
  const [registry, setRegistry] = useState(null)
  const v3 = isV3(workflow)
  const models = useMemo(() => v3 ? registry?.workbench_cards ?? registryCards(registry) : modelCards, [v3, registry, modelCards])
  const turnTimeout = workflow.schedule?.turn_timeout_s
  const invalidTurnTimeout = turnTimeout != null && (!Number.isSafeInteger(turnTimeout) || turnTimeout < 1)
  const selected = workflow.nodes.find((node) => node.id === selectedNode)
  const cards = useMemo(() => new Map(models.map((card) => [card.id, card])), [models])

  useEffect(() => {
    if (!v3) return
    const controller = new AbortController()
    api.v3Groups(controller.signal).then((records) => {
      if (!controller.signal.aborted) setGroups(records)
    }).catch((error) => {
      if (!controller.signal.aborted) setGroupError(`无法加载分组。 ${error.message}`)
    })
    api.registry(controller.signal).then(setRegistry).catch((error) => {
      if (!controller.signal.aborted) onError?.(error.message)
    })
    return () => controller.abort()
  }, [v3])

  useEffect(() => {
    const controller = new AbortController()
    const timer = setTimeout(() => {
      const validate = v3 ? api.validateV3(workflow, controller.signal) : api.validate(workflow, false, controller.signal)
      validate.then(setValidation)
        .catch((error) => { if (!controller.signal.aborted) setValidation({ valid: false, errors: [error.message] }) })
    }, 250)
    return () => { clearTimeout(timer); controller.abort() }
  }, [workflow, v3])

  const flowNodes = useMemo(() => workflow.nodes.map((node) => {
    const config = { ...node, ...node.config }
    const { cardId, card, effort } = v3
      ? resolveNodeModel(config, workflow, registry, models)
      : { cardId: config.model_card_id, card: cards.get(config.model_card_id),
        effort: config.effort_override || cards.get(config.model_card_id)?.effort }
    return {
      id: node.id, type: 'workbench', position: node.position ?? { x: 0, y: 0 }, selected: selectedNode === node.id,
      measured: nodeMeasurements.get(node.id),
      data: {
        nodeType: node.type,
        title: (v3 ? node.label ?? card?.name : card?.name ?? node.label) ?? nodeMeta[node.type]?.label ?? node.type,
        subtitle: card?.model_id ?? config.tool_name ?? firstNodeValue(config.text),
        role: firstNodeValue(config.role, node.role),
        cardId,
        cardName: card?.name,
        effort,
      },
    }
  }), [workflow.nodes, workflow.project_id, workflow.profile, v3, registry, models, cards, selectedNode, nodeMeasurements])
  const flowEdges = useMemo(() => workflow.edges.map((edge) => ({
    ...edge, selected: selectedEdges.includes(edge.id), type: 'smoothstep',
    className: ['flow-edge', edge.className].filter(Boolean).join(' '),
  })), [workflow.edges, selectedEdges])

  function isValidConnection({ source, target }) {
    if (!source || !target || source === target || workflow.edges.some((edge) => edge.source === source && edge.target === target)) return false
    const reachable = new Set()
    const queue = [target]
    while (queue.length) {
      const id = queue.pop()
      if (id === source) return false
      if (reachable.has(id)) continue
      reachable.add(id)
      workflow.edges.forEach((edge) => { if (edge.source === id) queue.push(edge.target) })
    }
    return true
  }

  function onConnect(connection) {
    if (!isValidConnection(connection)) return
    const { source, target } = connection
    setWorkflow((current) => ({ ...current, edges: [...current.edges, { id: makeId('edge'), source, target }] }))
  }

  function addNode(type, modelId, position) {
    const id = makeId(type)
    const v3Defaults = {
      model: { ...(modelId ? { card_id: modelId } : { role: 'executor' }), capability_preset: 'read_only' },
      tool: { tool_name: '', capability_preset: 'read_only', requires_gates: [] },
      human_gate: { prompt: '是否批准继续执行？' },
      router: { field: '', routes: {} },
    }
    let config = v3Defaults[type] ?? {}
    if (!v3) {
      config = type === 'model' ? { model_card_id: modelId, system_prompt: '', include_history: true, history_turns: 4, input_order: [] } : {}
      if (type === 'context_input') config.text = ''
    }
    setWorkflow((current) => ({
      ...current,
      nodes: [...current.nodes, {
        id, type, config, label: cards.get(modelId)?.name ?? nodeMeta[type].label,
        position: position ?? { x: 100 + current.nodes.length * 30, y: 120 + current.nodes.length * 27 },
      }],
    }))
    selectNode(id)
  }

  function removeGraphParts(current, nodeIds, edgeIds) {
    const removed = current.edges.filter((edge) => edgeIds.has(edge.id) || nodeIds.has(edge.source) || nodeIds.has(edge.target))
    return {
      ...current,
      edges: current.edges.filter((edge) => !removed.includes(edge)),
      nodes: current.nodes.filter((node) => !nodeIds.has(node.id)).map((node) => {
        if (!node.config?.input_order?.length) return node
        const lostSources = new Set(removed.filter((edge) => edge.target === node.id).map((edge) => edge.source))
        if (!lostSources.size) return node
        return { ...node, config: { ...node.config, input_order: node.config.input_order.filter((id) => !lostSources.has(id)) } }
      }),
    }
  }

  function onNodesChange(changes) {
    const positions = new Map(changes.filter((change) => change.type === 'position' && change.position).map((change) => [change.id, change.position]))
    const removed = new Set(changes.filter((change) => change.type === 'remove').map((change) => change.id))
    const measured = changes.filter((change) => change.type === 'dimensions' && change.dimensions)
    if (measured.length || removed.size) {
      // MiniMap reads dimensions from the controlled React Flow nodes.
      setNodeMeasurements((current) => {
        const next = new Map(current)
        for (const { id, dimensions } of measured) next.set(id, dimensions)
        for (const id of removed) next.delete(id)
        return next
      })
    }
    if (removed.size) setWorkflow((current) => removeGraphParts(current, removed, new Set()))
    if (positions.size) setWorkflow((current) => ({ ...current, nodes: current.nodes.map((node) => positions.has(node.id) ? { ...node, position: positions.get(node.id) } : node) }))
  }

  function onEdgesChange(changes) {
    const removed = new Set(changes.filter((change) => change.type === 'remove').map((change) => change.id))
    if (removed.size) setWorkflow((current) => removeGraphParts(current, new Set(), removed))
    const selections = changes.filter((change) => change.type === 'select')
    if (selections.length) setSelectedEdges((current) => {
      const next = new Set(current)
      selections.forEach(({ id, selected: isSelected }) => { if (isSelected) next.add(id); else next.delete(id) })
      return [...next]
    })
  }

  function onDrop(event) {
    event.preventDefault()
    const card = cards.get(event.dataTransfer.getData(cardMime))
    if (!card) return
    const targetId = event.target.closest('[data-flow-node]')?.dataset.flowNode
    const target = workflow.nodes.find((node) => node.id === targetId)
    if (target?.type === 'model') {
      setWorkflow((current) => ({ ...current, nodes: current.nodes.map((node) => node.id === targetId ? {
        ...node, label: v3 ? node.label : card.name, config: { ...node.config, [v3 ? 'card_id' : 'model_card_id']: card.id },
      } : node) }))
      selectNode(targetId)
    } else if (!target) {
      addNode('model', card.id, screenToFlowPosition({ x: event.clientX, y: event.clientY }))
    }
  }

  function updateConfig(key, value) {
    setWorkflow((current) => ({ ...current, nodes: current.nodes.map((node) => {
      if (node.id !== selectedNode) return node
      const config = { ...node.config, [key]: value }
      if (value === undefined) delete config[key]
      const next = { ...node, config, label: key === 'model_card_id' ? cards.get(value)?.name ?? node.label : node.label }
      if (v3) {
        delete next[key]
        if (key === 'card_id') {
          delete config.model_card_id
          delete next.model_card_id
        }
      }
      return next
    }) }))
  }

  function updateSchedule(key, value) {
    setWorkflow((current) => {
      const schedule = { ...current.schedule, [key]: value }
      if (value === undefined) delete schedule[key]
      return { ...current, schedule }
    })
  }

  function renameNode(label) {
    setWorkflow((current) => ({ ...current, nodes: current.nodes.map((node) => node.id === selectedNode ? { ...node, label } : node) }))
  }

  async function convert() {
    setConverting(true)
    try {
      const result = await api.convertV2({ workflow, name: conversation.title })
      openV3(result.workflow)
    } catch (error) { onError(error.message) }
    finally { setConverting(false) }
  }

  function applyWorkflow(next) {
    setNodeMeasurements(new Map())
    setWorkflow(editorDraft(next))
    setSelectedNode(null)
    setSelectedEdges([])
  }

  function applyWorkspace(settings) {
    setWorkflow((current) => {
      const next = { ...current }
      if (Object.keys(settings).length) next.workspace = settings
      else delete next.workspace
      return next
    })
  }

  const messages = [...(validation?.errors ?? []), ...(validation?.warnings ?? [])]
  return (
    <section className="editor-page" data-focus={focus} data-selected={Boolean(selected)}>
      <header className="page-header editor-header">
        <button className="icon-button" title={v3 ? '返回流程库' : '返回对话'} onClick={onBack}><ArrowLeft size={20} /></button>
        <div className="page-title"><h1>{v3 ? '编辑流程 v3' : '编辑流程'}</h1>
          <small>{v3 ? workflow.name : `${conversation.title} · v${conversation.workflow_version}`}</small></div>
        <div className="editor-tools" aria-label="流程操作">
          <button className="secondary-button" onClick={() => setDialog('intent')} title="白话生成流程" aria-haspopup="dialog"><Sparkles size={16} /><span>白话生成流程</span></button>
          {v3 ? <>
            <button className="secondary-button" disabled={invalidTurnTimeout} onClick={onRun} title="运行流程"><Play size={16} /><span>运行流程</span></button>
            {onSaveAs && <button className="secondary-button" aria-haspopup="dialog" disabled={saving || invalidTurnTimeout || validation?.valid === false}
              onClick={() => setDialog('save-as')} title="另存为新流程"><Copy size={16} /><span>另存为新流程</span></button>}
          </> : <>
            <button className="secondary-button" disabled={converting} onClick={convert} title="转换为 v3"><GitBranch size={16} /><span>转换为 v3</span></button>
            <button className="secondary-button" onClick={() => setDialog('workspace')} title="工作区与插件"><FolderCog size={16} /><span>工作区与插件</span></button>
            <button className="secondary-button" onClick={() => setDialog('export')} title="导出流程"><Download size={16} /><span>导出</span></button>
            <button className="secondary-button" onClick={() => setDialog('import')} title="导入流程"><Upload size={16} /><span>导入</span></button>
            <button className="secondary-button" onClick={() => setDialog('templates')} title="流程模板"><LibraryBig size={16} /><span>流程模板</span></button>
          </>}
          <button className="primary-button" disabled={saving || invalidTurnTimeout || (v3 && validation?.valid === false)} onClick={onSave}><Save size={16} />{saving ? '保存中' : v3 ? '保存模板' : '保存流程'}</button>
        </div>
      </header>
      <div className="canvas-tools">
        {[[ 'settings', v3 ? '流程设置' : '调度设置', SlidersHorizontal ], ...(v3 ? [['monitor', '模型监控', Activity]] : [])].map(([id, label, Icon]) =>
          <button key={id} type="button" aria-expanded={panel === id} aria-controls={'editor-' + id}
            className={id === 'settings' && invalidTurnTimeout ? 'error-text' : undefined}
            onClick={() => setPanel(panel === id ? null : id)}>
            <Icon size={15} />{label}<ChevronDown size={14} />
          </button>)}
        <button className="focus-graph" type="button" aria-pressed={focus} onClick={() => { setFocus(!focus); setPanel(null) }}>
          {focus ? <Minimize2 size={15} /> : <Maximize2 size={15} />}{focus ? '退出专注' : '专注画布'}
        </button>
      </div>
      <div className="editor-settings" id="editor-settings" hidden={panel !== 'settings'}>
      {v3 ? <div className="v3-flow-settings">
        <label>流程名称<input value={workflow.name ?? ''} onChange={(event) => {
          const name = event.target.value
          setWorkflow((current) => ({ ...current, name }))
        }} /></label>
        <FlowGroupChoices groups={groups} value={groupIds} onChange={onGroupsChange}
          disabled={saving || !onGroupsChange} error={groupError} />
        <div>
          <label>项目 ID<input value={workflow.project_id ?? ''} onChange={(event) => {
            const value = event.target.value
            setWorkflow((current) => {
              const next = { ...current }
              if (value) next.project_id = value
              else delete next.project_id
              return next
            })
          }} placeholder="使用当前配置档或全局绑定" /></label>
          <RoundTimeoutField value={turnTimeout} onChange={(value) => updateSchedule('turn_timeout_s', value)} explain />
        </div>
      </div> : <ScheduleBar schedule={workflow.schedule ?? {}} onChange={updateSchedule} />}
      </div>
      {v3 && <div className="editor-settings" id="editor-monitor" hidden={panel !== 'monitor'}>
        <FlowMonitorPanel
          suspended={panel !== 'monitor'}
          flowId={flowId || ''}
          flowName={workflow.name || flowId || ''}
          workflow={workflow}
          compact
        />
      </div>}
      <div className="editor-workspace">
        <ModelPalette models={models} addModel={addNode} onLibrary={onLibrary} v3={v3} />
        <div className="canvas">
          <InteractiveGraph nodes={flowNodes} edges={flowEdges} onNodesChange={onNodesChange} onEdgesChange={onEdgesChange}
            onNodeClick={(_, node) => selectNode(node.id)} onPaneClick={() => setSelectedNode(null)}
            onConnect={onConnect} isValidConnection={isValidConnection} onDrop={onDrop} colorMode={colorMode}>
            <CanvasViewport target={selected?.id === target ? target : null} setTarget={setTarget} />
            <Background variant={BackgroundVariant.Dots} gap={24} size={1.4} color="var(--ab-canvas-dot, var(--xy-background-pattern-dots-color-default))" />
            <MiniMap nodeClassName={minimapNodeClass}
              bgColor="var(--ab-canvas-minimap-bg, var(--xy-minimap-background-color-default))"
              maskColor="var(--ab-canvas-minimap-mask, var(--xy-minimap-mask-background-color-default))" pannable zoomable />
            <Controls />
          </InteractiveGraph>
        </div>
        {!selected ? <NodeIndex nodes={flowNodes} select={id => selectNode(id, true)} /> :
        <NodeInspector key={selected.id} back={() => setSelectedNode(null)} node={selected} workflow={workflow} models={models} registry={registry} update={updateConfig} rename={renameNode}
          remove={() => { onNodesChange([{ id: selectedNode, type: 'remove' }]); setSelectedNode(null) }}
          preview={!v3 && selected?.type === 'model' && <PromptPreview key={`preview:${selected.id}`} conversationId={conversation.id} workflow={workflow} nodeId={selected.id} />} />}
      </div>
      <footer className="canvas-status">
        <span><GitBranch size={14} />{workflow.nodes.length} 个节点 · {workflow.edges.length} 条连线</span>
        {invalidTurnTimeout ? <button type="button" className="error-text" onClick={() => setPanel('settings')}>请检查单轮总超时</button> : validation && <span className={validation.valid ? 'pass-text' : 'error-text'} title={messages.join('\n')}>
          {validation.valid ? <Check size={14} /> : <CircleAlert size={14} />}{messages[0] ?? '流程结构有效'}
        </span>}
      </footer>
      {dialog === 'workspace' && <WorkspaceDialog workspace={workflow.workspace} close={() => setDialog(null)} apply={applyWorkspace} />}
      {dialog === 'export' && <ExportDialog workflow={workflow} title={conversation.title} close={() => setDialog(null)} />}
      {dialog === 'import' && <ImportDialog models={models} close={() => setDialog(null)} apply={applyWorkflow} refreshTemplates={refreshTemplates} />}
      {dialog === 'templates' && <TemplatesDialog templates={templates} workflow={workflow} close={() => setDialog(null)} refresh={refreshTemplates} apply={applyWorkflow} />}
      {dialog === 'intent' && <IntentDialog close={() => setDialog(null)} openWorkflow={openV3} />}
      {dialog === 'save-as' && onSaveAs && <SaveAsV3Dialog workflow={workflow} groups={groups} groupIds={groupIds}
        groupError={groupError} close={() => setDialog(null)} onSaveAs={onSaveAs} />}
    </section>
  )
}

export default function FlowEditor(props) {
  return <ReactFlowProvider><Editor {...props} /></ReactFlowProvider>
}
