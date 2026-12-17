import { useEffect, useState } from 'react'
import { ArrowRight, Copy, Folder, GitBranch, Link2, LoaderCircle, Minus, Plus, RefreshCw, Save, Trash2 } from 'lucide-react'
import { api } from './api.js'
import { CardOptions, EffortOptions, registryRoles } from './v3Options.jsx'

const flowName = (flow) => flow.name ?? flow.workflow?.name ?? flow.id
const inGroup = (flow, id) => flow.group_ids?.includes(id)

export function FlowGroupChoices({ groups, value = [], onChange, disabled, error }) {
  return <fieldset className="flow-group-choices" disabled={disabled || Boolean(error)}>
    <legend>所属分组</legend>
    {error ? <p className="error-text" role="alert">{error}</p>
      : !groups ? <p className="muted panel-status panel-loading" role="status">正在读取分组…</p>
      : groups.length ? <div className="flow-group-options">{groups.map((group) =>
        <label key={group.id}>
          <input type="checkbox" checked={value.includes(group.id)} onChange={(event) => {
            const current = value.filter((id) => groups.some((option) => option.id === id))
            onChange(event.target.checked ? [...current, group.id] : current.filter((id) => id !== group.id))
          }} />
          {group.name}
        </label>
      )}</div> : <p className="muted panel-status panel-empty">暂无分组</p>}
  </fieldset>
}

function FlowGroupsDialog({ flow, groups, close, save, busy }) {
  const [groupIds, setGroupIds] = useState(flow.group_ids ?? [])
  const [error, setError] = useState('')
  return <div className="dialog-backdrop" onClick={busy ? undefined : close}>
    <form className="dialog flow-group-dialog" role="dialog" aria-modal="true" aria-label="管理流程所属分组" aria-busy={busy}
      onClick={(event) => event.stopPropagation()} onKeyDown={(event) => {
        if (event.key === 'Escape' && !busy) close()
      }} onSubmit={async (event) => {
        event.preventDefault()
        setError('')
        try { await save(groupIds) }
        catch (err) { setError(err.message) }
      }}>
      <h2>管理流程所属分组</h2>
      <p>{flowName(flow)}</p>
      <FlowGroupChoices groups={groups} value={groupIds} onChange={setGroupIds} disabled={busy} />
      {error && <p className="error-text" role="alert">{error}</p>}
      <div className="dialog-actions">
        <button type="button" className="secondary-button" autoFocus disabled={busy} onClick={close}>取消</button>
        <button className="primary-button" disabled={busy || !groups.length}><Save size={15} />保存分组</button>
      </div>
    </form>
  </div>
}

export function FlowCatalog({ flows, groups, catalogError, onRefresh, selectedId, onChoose, onClone, busy }) {
  const [filterId, setFilterId] = useState(null)
  const [newGroup, setNewGroup] = useState(false)
  const [groupName, setGroupName] = useState('')
  const [candidateId, setCandidateId] = useState('')
  const [editingFlow, setEditingFlow] = useState(null)
  const [groupBusy, setGroupBusy] = useState(false)
  const [error, setError] = useState('')
  const selectedGroup = groups?.find((group) => group.id === filterId)
  const ungrouped = flows.filter((flow) => !flow.group_ids?.length)
  const showUngrouped = filterId === '' && ungrouped.length > 0
  const visible = selectedGroup ? flows.filter((flow) => inGroup(flow, selectedGroup.id)) : showUngrouped ? ungrouped : flows
  const candidates = selectedGroup ? flows.filter((flow) => !inGroup(flow, selectedGroup.id)) : []
  const candidate = candidates.find((flow) => flow.id === candidateId)
  const disabled = busy || groupBusy || !groups || Boolean(catalogError)

  async function mutate(action) {
    setGroupBusy(true)
    setError('')
    try {
      await action?.()
      await onRefresh()
    } catch (err) { setError(err.message) }
    finally { setGroupBusy(false) }
  }

  function createGroup(event) {
    event.preventDefault()
    if (disabled || !groupName.trim()) return
    mutate(async () => {
      const { group } = await api.createFlowGroup(groupName.trim())
      setFilterId(group.id)
      setCandidateId('')
      setGroupName('')
      setNewGroup(false)
    })
  }

  function deleteGroup() {
    if (!window.confirm(`删除分组“${selectedGroup.name}”？分组中的流程会保留在流程库。`)) return
    mutate(async () => {
      await api.deleteFlowGroup(selectedGroup.id)
      setFilterId(null)
      setCandidateId('')
    })
  }

  function addFlow(event) {
    event.preventDefault()
    if (disabled || !candidate) return
    mutate(async () => {
      await api.addFlowToGroup(selectedGroup.id, candidate.id)
      setCandidateId('')
    })
  }

  async function saveFlowGroups(groupIds) {
    setGroupBusy(true)
    try {
      await api.updateFlowGroups(editingFlow.id, groupIds)
      setEditingFlow(null)
      await onRefresh()
    } finally { setGroupBusy(false) }
  }

  return <section id="flow-catalog" className="v3-card flow-catalog" aria-label="流程分组" aria-busy={groupBusy}>
    <div className="flow-group-header">
      <div className="v3-actions flow-groups" role="group" aria-label="按分组筛选">
        <button type="button" className="secondary-button" aria-pressed={!selectedGroup && !showUngrouped}
          disabled={groupBusy} onClick={() => setFilterId(null)}>全部 <span>{flows.length}</span></button>
        {groups?.map((group) => <button key={group.id} type="button" className="secondary-button"
          aria-pressed={selectedGroup?.id === group.id} disabled={groupBusy} onClick={() => {
            setFilterId(group.id)
            setCandidateId('')
          }}>{group.name} <span>{flows.filter((flow) => inGroup(flow, group.id)).length}</span></button>)}
        {ungrouped.length > 0 && <button type="button" className="secondary-button" aria-pressed={showUngrouped}
          disabled={groupBusy} onClick={() => setFilterId('')}>未分组 <span>{ungrouped.length}</span></button>}
      </div>
      <button type="button" className="secondary-button" disabled={disabled} aria-expanded={newGroup}
        onClick={() => setNewGroup((current) => !current)}><Plus size={15} />新建分组</button>
    </div>
    {newGroup && <form className="flow-group-toolbar" onSubmit={createGroup}>
      <label>分组名称<input autoFocus required value={groupName} disabled={disabled}
        onChange={(event) => setGroupName(event.target.value)} /></label>
      <button className="primary-button" disabled={disabled || !groupName.trim()}>创建分组</button>
      <button type="button" className="secondary-button" disabled={groupBusy} onClick={() => setNewGroup(false)}>取消</button>
    </form>}
    {selectedGroup && <div className="flow-group-toolbar">
      <form className="flow-group-add" onSubmit={addFlow}>
        <label>添加已有流程<select value={candidate?.id ?? ''} disabled={disabled || !candidates.length}
          onChange={(event) => setCandidateId(event.target.value)}>
          <option value="">{candidates.length ? '选择流程' : '没有可添加的流程'}</option>
          {candidates.map((flow) => <option key={flow.id} value={flow.id}>{flowName(flow)}</option>)}
        </select></label>
        <button className="secondary-button" disabled={disabled || !candidate}><Plus size={15} />添加流程到此分组</button>
      </form>
      <button type="button" className="secondary-button flow-group-delete danger-ghost" disabled={disabled}
        onClick={deleteGroup}><Trash2 size={15} />删除分组</button>
    </div>}
    {error && <p className="error-text" role="alert">{error}</p>}
    {catalogError && <div className="v3-actions">
      <p className="error-text" role="alert">{catalogError}</p>
      <button type="button" className="secondary-button" disabled={groupBusy}
        onClick={() => mutate()}><RefreshCw size={14} />重新加载</button>
    </div>}
    {!groups && !catalogError && <p className="muted panel-status panel-loading" role="status">
      <LoaderCircle size={16} className="spinning" aria-hidden="true" />正在读取分组…
    </p>}
    {visible.length ? <div className="flow-tiles">{visible.map((flow) => <div key={flow.id}
      className="flow-tile" data-selected={selectedId === flow.id ? 'true' : undefined}>
      <button type="button" className="flow-tile-main" aria-current={selectedId === flow.id ? 'true' : undefined} disabled={busy}
        onClick={() => onChoose(flow.id)}>
        <GitBranch size={17} aria-hidden="true" />
        <span><strong title={flowName(flow)}>{flowName(flow)}</strong><small>{flow.description || flow.workflow?.goal || flow.id}</small></span>
        <ArrowRight size={15} aria-hidden="true" />
      </button>
      {groups && <div className="flow-group-badges">
        {!flow.group_ids?.length && <span className="flow-group-badge muted">未分组</span>}
        {groups.filter((group) => inGroup(flow, group.id)).map((group) =>
          <span className="flow-group-badge" key={group.id}>{group.name}</span>)}
      </div>}
      <div className="flow-tile-actions">
        <button type="button" className="secondary-button" disabled={disabled} aria-haspopup="dialog"
          aria-label={`分组 ${flowName(flow)}`} onClick={() => setEditingFlow(flow)}><Folder size={14} />分组</button>
        {selectedGroup && <button type="button" className="secondary-button" disabled={disabled}
          aria-label={`移出分组 ${flowName(flow)}`}
          onClick={() => mutate(() => api.removeFlowFromGroup(selectedGroup.id, flow.id))}><Minus size={14} />移出分组</button>}
        {onClone && <button type="button" className="secondary-button" disabled={busy || groupBusy}
          aria-label={`复制新建 ${flowName(flow)}`}
          onClick={() => onClone(flow)}><Copy size={14} />复制新建</button>}
      </div>
    </div>)}</div> : groups && !catalogError && <p className="muted panel-status panel-empty">暂无流程。</p>}
    {editingFlow && <FlowGroupsDialog flow={editingFlow} groups={groups} busy={groupBusy}
      close={() => setEditingFlow(null)} save={saveFlowGroups} />}
  </section>
}

export function CloneFlowDialog({ flows, groups, groupError, initialSourceId, close, onCloned }) {
  const initialFlow = flows.find((flow) => flow.id === initialSourceId) ?? flows[0]
  const [sourceId, setSourceId] = useState(initialFlow?.id ?? '')
  const [name, setName] = useState(() => initialFlow ? `${flowName(initialFlow)}（副本）` : '')
  const [nameTouched, setNameTouched] = useState(false)
  const [groupIds, setGroupIds] = useState(null)
  const [description, setDescription] = useState(() => initialFlow?.description || initialFlow?.workflow?.goal || '')
  const [descTouched, setDescTouched] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const source = flows.find((flow) => flow.id === sourceId)

  function changeSource(nextId) {
    setSourceId(nextId)
    const nextFlow = flows.find((flow) => flow.id === nextId)
    if (!nextFlow) return
    if (!nameTouched) setName(`${flowName(nextFlow)}（副本）`)
    if (!descTouched) setDescription(nextFlow.description || nextFlow.workflow?.goal || '')
    setGroupIds(null)
  }

  async function submit(event) {
    event.preventDefault()
    if (!sourceId || !name.trim()) return
    setBusy(true)
    setError('')
    try {
      const result = await api.cloneFlow({
        source_flow_id: sourceId,
        name: name.trim(),
        ...(groupIds === null ? {} : { group_ids: groupIds }),
        description: description.trim(),
      })
      onCloned(result)
      close()
    } catch (err) { setError(err.message) }
    finally { setBusy(false) }
  }

  return <div className="dialog-backdrop" onClick={busy ? undefined : close}>
    <form className="dialog intent-dialog" role="dialog" aria-modal="true" aria-label="复制新建流程" aria-busy={busy} onSubmit={submit}
      onClick={(event) => event.stopPropagation()} onKeyDown={(event) => {
        if (event.key === 'Escape' && !busy) close()
      }}>
      <h2>复制新建流程</h2>
      <div className="intent-dialog-body">
        <label>来源流程<select value={sourceId} required disabled={busy} onChange={(event) => changeSource(event.target.value)}>
          {flows.map((flow) => <option key={flow.id} value={flow.id}>{flowName(flow)}</option>)}
        </select></label>
        <label>新流程名称<input required autoFocus value={name} disabled={busy}
          onChange={(event) => { setName(event.target.value); setNameTouched(true) }} /></label>
        <FlowGroupChoices groups={groups} value={groupIds ?? source?.group_ids ?? []}
          onChange={setGroupIds} disabled={busy} error={groupError} />
        <label>流程说明<textarea rows={3} value={description} disabled={busy} placeholder="简述该副本的用途或目标（可留空）"
          onChange={(event) => { setDescription(event.target.value); setDescTouched(true) }} /></label>
      </div>
      <div className="intent-dialog-footer">
        {error && <p className="error-text" role="alert">{error}</p>}
        <div className="dialog-actions">
          <button type="button" className="secondary-button" disabled={busy} onClick={close}>取消</button>
          <button className="primary-button" disabled={busy || !sourceId || !name.trim()}>
            <Copy size={15} />{busy ? '正在复制' : '复制并进入编辑'}
          </button>
        </div>
      </div>
    </form>
  </div>
}

export function ToolSettings({ onSave }) {
  const [settings, setSettings] = useState(null)
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    api.tools(controller.signal).then((result) => setSettings(result.settings)).catch((err) => {
      if (!controller.signal.aborted) setNotice({ error: true, text: err.message })
    })
    return () => controller.abort()
  }, [])

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setNotice(null)
    try {
      const result = await api.updateToolSettings(settings)
      setSettings(result.settings)
      onSave?.()
      setNotice({ text: '本地工具配置已保存。' })
    } catch (err) { setNotice({ error: true, text: err.message }) }
    finally { setBusy(false) }
  }

  return <form className="v3-card" id="tool-settings" aria-busy={busy} onSubmit={save}>
    <h2>本地工具配置</h2>
    {settings ? <>
      <label>Zotero 工具模式<select value={settings.zotero_mode} disabled={busy} onChange={(event) =>
        setSettings({ ...settings, zotero_mode: event.target.value })}>
        <option value="demo">演示</option><option value="live">真实</option>
      </select></label>
      <label>工程验收模式<select value={settings.verification_mode ?? 'demo'} disabled={busy} onChange={(event) =>
        setSettings({ ...settings, verification_mode: event.target.value })}>
        <option value="demo">演示</option><option value="live">真实</option>
      </select></label>
      <small>两项设置独立生效。真实验收会在工作目录执行命令。演示模式只模拟对应工具，模型仍可能联网。</small>
      <label>ZoteroIntroLib 目录<input className="tech-input" spellCheck={false}
        value={settings.zotero_lib_dir} disabled={busy} placeholder="包含 cli.py 的本地目录"
        onChange={(event) => setSettings({ ...settings, zotero_lib_dir: event.target.value })} /></label>
      <div className="v3-actions"><button className="secondary-button" disabled={busy}><Save size={15} />保存工具配置</button></div>
    </> : !notice && <p className="muted panel-status panel-loading" role="status">正在读取工具配置…</p>}
    {notice && <p className={notice.error ? 'error-text' : 'pass-text'} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
  </form>
}

export function ProjectFlowBindings({ flows, models, selectedFlow, bindings, onSave, onChoose }) {
  const [projectId, setProjectId] = useState('')
  const [flowId, setFlowId] = useState('')
  const [roles, setRoles] = useState([])
  const [notice, setNotice] = useState(null)
  const [busy, setBusy] = useState(false)
  const selected = flows.find((flow) => flow.id === (flowId || selectedFlow)) ?? flows[0]
  const suggestions = [...new Set([
    ...registryRoles,
    ...(selected?.workflow?.nodes ?? []).map((node) => node.config?.role).filter(Boolean),
  ])]

  function changeRole(key, patch) {
    setRoles((current) => current.map((row) => row.key === key ? { ...row, ...patch } : row))
  }

  async function save(event) {
    event.preventDefault()
    if (!selected || !projectId.trim()) return
    setBusy(true)
    setNotice(null)
    try {
      const entries = roles.map(({ role, cardId, effort }) => [
        role.trim(), { card_id: cardId, ...(effort ? { effort } : {}) },
      ])
      if (entries.some(([role, binding]) => !role || !binding.card_id)) throw new Error('请为每项覆盖填写角色并选择模型。')
      if (new Set(entries.map(([role]) => role)).size !== entries.length) throw new Error('每个角色只需设置一次。')
      await onSave({
        project_id: projectId.trim(), flow_id: selected.id,
        ...(entries.length ? { role_overrides: Object.fromEntries(entries) } : {}),
      })
      setRoles([])
      setNotice({ text: '项目流程绑定已保存。' })
    } catch (err) { setNotice({ error: true, text: err.message }) }
    finally { setBusy(false) }
  }

  return <form className="v3-card" id="project-flow-binding" aria-busy={busy} onSubmit={save}>
    <h2>新建项目绑定流程</h2>
    <label>项目 ID<input required value={projectId} disabled={busy} placeholder="例如 my_project"
      onChange={(event) => setProjectId(event.target.value)} /></label>
    <label>绑定流程<select required value={selected?.id ?? ''} disabled={busy || !flows.length} onChange={(event) => setFlowId(event.target.value)}>
      {!flows.length && <option value="">暂无可绑定流程</option>}
      {flows.map((flow) => <option key={flow.id} value={flow.id}>{flow.name}</option>)}
    </select></label>
    <datalist id="project-binding-roles">{suggestions.map((role) => <option value={role} key={role} />)}</datalist>
    {roles.map(({ key, role, cardId, effort }) => <div className="project-binding-role" key={key}>
      <label>角色<input list="project-binding-roles" value={role} required disabled={busy} onChange={(event) => changeRole(key, { role: event.target.value })} /></label>
      <label>模型<select value={cardId} required disabled={busy} onChange={(event) => changeRole(key, { cardId: event.target.value })}>
        <option value="">选择模型</option><CardOptions cards={models} current={cardId} />
      </select></label>
      <label>推理强度<select value={effort} disabled={busy} onChange={(event) => changeRole(key, { effort: event.target.value })}>
        <option value="">使用模型默认值</option><EffortOptions current={effort} />
      </select></label>
      <button type="button" className="icon-button danger" aria-label="移除角色覆盖" disabled={busy}
        onClick={() => setRoles((current) => current.filter((row) => row.key !== key))}><Trash2 size={15} /></button>
    </div>)}
    <div className="v3-actions">
      <button type="button" className="secondary-button" disabled={busy} onClick={() => setRoles((current) => [...current, {
        key: globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36), role: '', cardId: '', effort: '',
      }])}><Plus size={15} />添加角色覆盖</button>
      <button className="secondary-button" disabled={busy || !projectId.trim() || !selected}><Link2 size={15} />保存项目绑定</button>
    </div>
    {notice && <p className={notice.error ? 'error-text' : 'pass-text'} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
    {bindings.length > 0 && <ul className="project-flow-list">{bindings.map((binding) => <li key={binding.project_id}>
      <span><strong>{binding.project_id}</strong><small>{flows.find((flow) => flow.id === binding.flow_id)?.name ?? binding.flow_id}</small></span>
      <button type="button" className="secondary-button" onClick={() => onChoose(binding.flow_id, binding.project_id)}
        disabled={busy || !flows.some((flow) => flow.id === binding.flow_id)}>使用此绑定</button>
    </li>)}</ul>}
  </form>
}
