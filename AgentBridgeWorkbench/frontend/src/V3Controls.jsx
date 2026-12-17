import { useState } from 'react'
import { FolderCog, Plus, Sparkles, Trash2 } from 'lucide-react'
import { api } from './api.js'
import { CardOptions, EffortOptions, registryRoles } from './v3Options.jsx'

export const DEFAULT_TURN_TIMEOUT_S = 1800
export const turnTimeoutDescription = '本轮连续调用所有模型的累计时间上限，留空使用默认值。'

export const effortSources = {
  run_override: '本轮临时覆盖',
  node_override: '画布节点自设',
  project_override: '模型总开关 · 项目角色覆盖',
  profile: '模型总开关 · 当前配置档',
  global: '模型总开关 · 全局角色绑定',
  model_card: '模型库 · 模型卡默认值',
}

export function effectiveRoleBinding(registry, role, projectId, profile) {
  if (!role) return {}
  const activeProfile = profile ?? registry?.active_profile
  for (const [source, bindings] of [
    ['project_override', registry?.project_overrides?.[projectId]],
    ['profile', registry?.profiles?.[activeProfile]],
    ['global', registry?.bindings],
  ]) {
    if (bindings && Object.hasOwn(bindings, role)) return { binding: bindings[role], source }
  }
  return {}
}

export function resolveNodeModel(config, workflow, registry, cards, projectId) {
  const { binding, source } = effectiveRoleBinding(
    registry, config.role, projectId ?? config.project_id ?? workflow.project_id, config.profile ?? workflow.profile,
  )
  const cardId = config.card_id ?? config.model_card_id ?? binding?.card_id
  const card = cards.find((item) => item.id === cardId)
  if (config.effort_override) return { cardId, card, effort: config.effort_override, source: 'node_override' }
  if (binding?.effort) return { cardId, card, effort: binding.effort, source }
  return { cardId, card, effort: card?.default_effort ?? card?.effort, source: card ? 'model_card' : undefined }
}

const capabilityOptions = [
  ['read_only', '只读 read_only'],
  ['workspace_edit', '可改当前项目 workspace_edit'],
  ['local_tool_access', '可调本地工具 local_tool_access'],
]

const kindLabels = { model: '模型', human_gate: '人工审批', tool: '本地工具' }
const defaults = { model: '生成方案', human_gate: '审阅方案', tool: '调用工具' }

function CapabilitySelect({ value, onChange }) {
  return <label>权限预设<select value={value ?? 'read_only'} onChange={(event) => onChange(event.target.value)}>
    {capabilityOptions.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
  </select></label>
}

function RoleInput({ value, onChange, listId, optional = false }) {
  return <label>模型角色<input list={listId} required={!optional} value={value ?? ''}
    placeholder={optional ? '可留空，直接使用固定模型卡' : undefined} onChange={(event) => onChange(event.target.value)} />
    <datalist id={listId}>{registryRoles.map((role) => <option key={role} value={role} />)}</datalist>
  </label>
}

const intentStep = (kind) => ({
  key: globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36),
  kind, label: defaults[kind], role: 'executor', capability_preset: 'read_only', tool_name: '', prompt: '',
})

export function IntentDialog({ close, openWorkflow }) {
  const [name, setName] = useState('')
  const [goal, setGoal] = useState('')
  const [steps, setSteps] = useState(() => [intentStep('model')])
  const [save, setSave] = useState(true)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  function update(key, patch) {
    setSteps((current) => current.map((step) => step.key === key ? { ...step, ...patch } : step))
  }

  async function submit(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const intent = {
        name: name.trim(),
        goal: goal.trim(),
        steps: steps.map(({ kind, label, role, tool_name, capability_preset, prompt }) => ({
          kind, label: label.trim(),
          ...(kind === 'model' ? { role: role.trim(), capability_preset } : {}),
          ...(kind === 'tool' ? { tool_name: tool_name.trim(), capability_preset } : {}),
          ...(prompt.trim() ? { prompt: prompt.trim(), ...(kind === 'model' ? { system_prompt: prompt.trim() } : {}) } : {}),
        })),
      }
      const result = await api.compileIntent(intent, save)
      openWorkflow(result.workflow, result.template?.id ?? result.template_id ?? null, {
        groupIds: result.template?.group_ids ?? [],
      })
      close()
    } catch (err) { setError(err.message) }
    finally { setBusy(false) }
  }

  return <div className="dialog-backdrop" onClick={busy ? undefined : close}>
    <form className="dialog intent-dialog" role="dialog" aria-modal="true" aria-label="白话生成流程" aria-busy={busy} onSubmit={submit}
      onClick={(event) => event.stopPropagation()} onKeyDown={(event) => {
        if (event.key === 'Escape' && !busy) close()
      }}>
      <h2>白话生成流程</h2>
      <div className="intent-dialog-body">
        <label>流程名称<input required autoFocus value={name} onChange={(event) => setName(event.target.value)} /></label>
        <label>想完成什么？<textarea required rows={3} value={goal} onChange={(event) => setGoal(event.target.value)} /></label>
        {steps.map((step) => <fieldset className="intent-step" data-kind={step.kind} key={step.key}>
          <legend>{kindLabels[step.kind]}</legend>
          <div className="v3-inline">
            <label>步骤名称<input value={step.label} required onChange={(event) => update(step.key, { label: event.target.value })} /></label>
            <button type="button" className="icon-button danger" aria-label={`移除 ${step.label}`} disabled={steps.length === 1 || busy}
              onClick={() => setSteps((current) => current.filter((item) => item.key !== step.key))}><Trash2 size={15} /></button>
          </div>
          {step.kind === 'model' && <RoleInput value={step.role} onChange={(role) => update(step.key, { role })} listId={`role-${step.key}`} />}
          {step.kind === 'tool' && <label>工具名称<input required value={step.tool_name} onChange={(event) => update(step.key, { tool_name: event.target.value })} /></label>}
          {step.kind !== 'human_gate' && <CapabilitySelect value={step.capability_preset} onChange={(capability_preset) => update(step.key, { capability_preset })} />}
          {step.kind !== 'tool' && <label>{step.kind === 'human_gate' ? '审批提示' : '步骤提示词'}
            <textarea rows={2} value={step.prompt} onChange={(event) => update(step.key, { prompt: event.target.value })} placeholder="可留空" />
          </label>}
        </fieldset>)}
        <div className="v3-actions intent-step-actions" role="group" aria-label="添加步骤">{Object.entries(kindLabels).map(([kind, label]) => <button key={kind} type="button"
          className="secondary-button" disabled={busy} onClick={() => setSteps((current) => [...current, intentStep(kind)])}><Plus size={15} />{label}</button>)}</div>
        <label className="check-label"><input type="checkbox" checked={save} onChange={(event) => setSave(event.target.checked)} />自动保存到流程库</label>
      </div>
      <div className="intent-dialog-footer">
        {error && <p className="error-text" role="alert">{error}</p>}
        <div className="dialog-actions">
          <button type="button" className="secondary-button" disabled={busy} onClick={close}>取消</button>
          <button className="primary-button" disabled={busy || !name.trim() || !goal.trim()}><Sparkles size={15} />{busy ? '正在生成' : '生成流程'}</button>
        </div>
      </div>
    </form>
  </div>
}

function CapabilityFields({ config, update }) {
  const capability = config.capability_preset ?? 'read_only'
  const expert = config.expert_overrides ?? {}
  function setProvider(provider, field, value) {
    const settings = { ...expert[provider] }
    if (value === undefined) delete settings[field]
    else settings[field] = value
    const next = { ...expert }
    if (Object.keys(settings).length) next[provider] = settings
    else delete next[provider]
    update('expert_overrides', Object.keys(next).length ? next : undefined)
  }
  const agy = expert.agy_cli?.agy_mode ?? ''
  const codex = expert.codex_cli?.sandbox_mode ?? ''
  return <>
    <CapabilitySelect value={capability} onChange={(value) => update('capability_preset', value)} />
    <details className="v3-node-options capability-options">
      <summary><FolderCog size={15} aria-hidden="true" />工作区高级设置</summary>
      <label>AGY 模式<select value={agy} onChange={(event) => setProvider('agy_cli', 'agy_mode', event.target.value || undefined)}>
        <option value="">使用预设</option><option value="plan">plan</option>
        {(capability === 'workspace_edit' || agy === 'accept-edits') && <option value="accept-edits">accept-edits</option>}
      </select></label>
      <label>Codex 沙箱模式<select value={codex} onChange={(event) => setProvider('codex_cli', 'sandbox_mode', event.target.value || undefined)}>
        <option value="">使用预设</option><option value="read-only">read-only</option>
        {(capability === 'workspace_edit' || codex === 'workspace-write') && <option value="workspace-write">workspace-write</option>}
      </select></label>
    </details>
  </>
}

function JsonObjectInput({ label, value, update }) {
  const [text, setText] = useState(() => value === undefined ? '' : JSON.stringify(value, null, 2))
  const [error, setError] = useState('')
  function change(next) {
    setText(next)
    try {
      const object = next.trim() ? JSON.parse(next) : undefined
      if (object !== undefined && (object === null || Array.isArray(object) || typeof object !== 'object')) throw new Error()
      update(object)
      setError('')
    } catch { setError('请输入 JSON 对象。') }
  }
  return <label>{label}<textarea className="tech-input" aria-invalid={Boolean(error)} spellCheck={false} rows={4} value={text} onChange={(event) => change(event.target.value)} />
    {error && <span className="error-text" role="alert">{error}</span>}
  </label>
}

function RouterFields({ config, targets, update }) {
  return <>
    <label>判断字段<input placeholder="例如 result.category" value={config.field ?? ''} onChange={(event) => update('field', event.target.value)} /></label>
    <label>字段类型<select value={config.field_type ?? ''} onChange={(event) => update('field_type', event.target.value || undefined)}>
      <option value="">自动判断</option><option value="string">文本</option><option value="boolean">布尔值</option>
      <option value="number">数字</option><option value="null">空值</option>
    </select></label>
    <JsonObjectInput label="分支映射（匹配值 → 目标节点 ID）" value={config.routes} update={(value) => update('routes', value ?? {})} />
    <label>默认分支<select value={config.default ?? ''} onChange={(event) => update('default', event.target.value || undefined)}>
      <option value="">无默认分支</option>{targets.map((target) => <option key={target.id} value={target.id}>{target.label ?? target.id} · {target.id}</option>)}
    </select></label>
  </>
}

export function V3NodeFields({ node, workflow, models, registry, update, rename }) {
  const config = { ...node, ...node.config }
  const fixedCard = config.card_id ?? config.model_card_id
  const { card, effort, source } = resolveNodeModel(config, workflow, registry, models)
  const gates = workflow.nodes.filter((candidate) => candidate.type === 'human_gate')
  const targets = workflow.edges.filter((edge) => edge.source === node.id).map((edge) => workflow.nodes.find((candidate) => candidate.id === edge.target)).filter(Boolean)
  return <div className="inspector-fields">
    <label>节点名称<input value={node.label ?? ''} onChange={(event) => rename(event.target.value)} /></label>
    <small className="v3-path" title={node.id}>ID {node.id}</small>
    {node.type === 'model' && <>
      <h3 className="setting-caption"><Sparkles size={15} />模型与推理</h3>
      <RoleInput value={config.role} listId="v3-role-options" optional={Boolean(fixedCard)}
        onChange={(value) => update('role', value || undefined)} />
      <label>固定模型卡片<select value={fixedCard ?? ''} onChange={(event) => update('card_id', event.target.value || undefined)}>
        <option value="">使用角色绑定</option><CardOptions cards={models} current={fixedCard} />
      </select></label>
      <label>推理等级<select value={config.effort_override ?? ''} onChange={(event) => update('effort_override', event.target.value || undefined)}>
        <option value="">{config.role ? '继承角色绑定（模型总开关）' : '继承模型卡（模型库）'}</option>
        <EffortOptions current={config.effort_override} />
      </select><small className="muted">{source ? `生效值 ${effort ?? '提供方默认'} · ${effortSources[source]}` : '请选择模型卡或绑定角色。'}</small>
      {config.role && !config.effort_override && <small className="muted">角色绑定留空时，使用最终模型卡的默认推理等级。</small>}</label>
      <h3 className="setting-caption"><FolderCog size={15} />执行设置</h3>
      <label>单次模型超时 (s)<input type="number" min="1" step="1" value={config.timeout_s_override ?? ''}
        placeholder={card?.timeout_s == null ? '继承模型卡' : `继承模型卡 · ${card.timeout_s} 秒`}
        onChange={(event) => update('timeout_s_override', event.target.value === '' ? undefined : Number(event.target.value))} /></label>
      <label>系统提示词<textarea rows={4} value={config.system_prompt ?? ''} onChange={(event) => update('system_prompt', event.target.value)} /></label>
    </>}
    {node.type === 'context' && <>
      <label>上下文内容<textarea rows={5} value={config.text ?? ''} onChange={(event) => update('text', event.target.value || undefined)} /></label>
      <JsonObjectInput label="结构化上下文（可选）" value={config.data} update={(value) => update('data', value)} />
    </>}
    {node.type === 'tool' && <>
      <label>工具名称<input value={config.tool_name ?? ''} onChange={(event) => update('tool_name', event.target.value)} /></label>
      {gates.length > 0 && <fieldset className="v3-gate-fields"><legend>需要审批</legend>
        {gates.map((gate) => <label className="check-label" key={gate.id}>
          <input type="checkbox" checked={config.requires_gates?.includes(gate.id) ?? false} onChange={(event) => {
            const current = config.requires_gates ?? []
            update('requires_gates', event.target.checked ? [...current, gate.id] : current.filter((id) => id !== gate.id))
          }} />{gate.label ?? gate.id}
        </label>)}
      </fieldset>}
    </>}
    {node.type === 'human_gate' && <label>审批提示<textarea rows={5} value={config.prompt ?? ''} onChange={(event) => update('prompt', event.target.value)} /></label>}
    {node.type === 'router' && <RouterFields config={config} targets={targets} update={update} />}
    {['model', 'tool'].includes(node.type) && <CapabilityFields config={config} update={update} />}
    {!['user_input', 'human_gate'].includes(node.type) && <JsonObjectInput label="输入映射（名称 → 上游节点 ID）" value={config.inputs} update={(value) => update('inputs', value)} />}
  </div>
}
