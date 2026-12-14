import { useEffect, useState } from 'react'
import { ArrowLeft, Copy, RefreshCw, Save } from 'lucide-react'
import { api } from './api.js'
import { CardOptions, EffortOptions, registryCards, registryRoles } from './v3Options.jsx'
import { effectiveRoleBinding, effortSources } from './V3Controls.jsx'

function BindingRow({ role, scope, binding, effective, cards, busy, save }) {
  const [cardId, setCardId] = useState(binding?.card_id ?? effective.binding?.card_id ?? '')
  const [effort, setEffort] = useState(binding?.effort ?? '')
  const cardDefault = cards.find((card) => card.id === cardId)?.default_effort
  const effectiveCard = cards.find((card) => card.id === effective.binding?.card_id)
  const effectiveEffort = effective.binding?.effort ?? effectiveCard?.default_effort
  const effectiveSource = effective.binding?.effort ? effective.source : 'model_card'
  const changed = !binding || cardId !== binding.card_id || effort !== (binding.effort ?? '')
  return (
    <form className="registry-binding" onSubmit={(event) => {
      event.preventDefault()
      save({ role, card_id: cardId, ...(effort ? { effort } : {}) })
    }}>
      <div className="registry-role"><strong>{role}</strong>{effective.binding && <small>
        生效值 {effectiveEffort ?? '提供方默认'} · {effortSources[effectiveSource]}
      </small>}</div>
      <label>模型<select aria-label={`${scope} ${role} 模型`} value={cardId} required disabled={busy} onChange={(event) => setCardId(event.target.value)}>
        <option value="">选择模型</option><CardOptions cards={cards} current={cardId} />
      </select></label>
      <label>推理等级<select aria-label={`${scope} ${role} 推理等级`} value={effort} disabled={busy} onChange={(event) => setEffort(event.target.value)}>
        <option value="">继承模型卡（模型库）{cardDefault && ` · ${cardDefault}`}</option><EffortOptions current={effort} />
      </select></label>
      <button className="secondary-button" aria-label={`保存 ${scope} ${role}`} disabled={busy || !cardId || !changed}><Save size={14} />保存</button>
    </form>
  )
}

function RoleBindings({ snapshot, projectId, cards, busy, save }) {
  const [extraRoles, setExtraRoles] = useState([])
  const [role, setRole] = useState('')
  const bindings = projectId ? snapshot.project_overrides?.[projectId] ?? {} : snapshot.bindings ?? {}
  const activeBindings = snapshot.profiles?.[snapshot.active_profile] ?? {}
  const roles = [...new Set([...registryRoles, ...Object.keys(snapshot.bindings ?? {}), ...Object.keys(activeBindings), ...Object.keys(bindings), ...extraRoles])]
  return <>
    <div className="registry-bindings">
      {roles.map((name) => {
        const binding = bindings[name]
        const effective = effectiveRoleBinding(snapshot, name, projectId)
        return <BindingRow key={JSON.stringify([name, binding, effective])} role={name} scope={projectId || '全局'}
          cards={cards} binding={binding} effective={effective} busy={busy}
          save={(data) => save(projectId ? { ...data, project_id: projectId } : data)} />
      })}
    </div>
    <form className="v3-inline" onSubmit={(event) => {
      event.preventDefault()
      const name = role.trim()
      if (name && !roles.includes(name)) setExtraRoles((current) => [...current, name])
      setRole('')
    }}>
      <label>其他角色<input value={role} onChange={(event) => setRole(event.target.value)} placeholder="角色或项目节点 ID" /></label>
      <button className="secondary-button" disabled={busy || !role.trim()}>添加角色</button>
    </form>
  </>
}

export default function RegistryPanel({ onBack, refreshModels, initialProject = '' }) {
  const [snapshot, setSnapshot] = useState(null)
  const [projectId, setProjectId] = useState(initialProject)
  const [projectDraft, setProjectDraft] = useState(initialProject)
  useEffect(() => {
    if (initialProject && snapshot) document.getElementById('project-roles')?.scrollIntoView({ block: 'start' })
  }, [initialProject, !!snapshot])
  const [profileName, setProfileName] = useState('')
  const [newProfile, setNewProfile] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState(null)

  useEffect(() => {
    const controller = new AbortController()
    api.registry(controller.signal).then((result) => {
      setSnapshot(result)
      setProfileName(result.active_profile ?? '')
    }).catch((error) => {
      if (!controller.signal.aborted) setNotice({ error: true, text: error.message })
    })
    return () => controller.abort()
  }, [])

  async function apply(action, success) {
    setBusy(true)
    setNotice(null)
    try {
      const next = await action()
      setSnapshot(next)
      setProfileName(next.active_profile ?? '')
      setNotice({ text: success })
    } catch (error) { setNotice({ error: true, text: error.message }) }
    finally { setBusy(false) }
  }

  const defaultsById = new Map(snapshot?.workbench_cards?.map((card) => [card.id, card]))
  const cards = registryCards(snapshot).map((card) => defaultsById.get(card.id) ?? card)
  const snippet = typeof snapshot?.mcp_config_snippet === 'string' ? snapshot.mcp_config_snippet
    : JSON.stringify(snapshot?.mcp_config_snippet ?? {}, null, 2)
  const save = (data) => apply(() => api.bindRegistryRole(data), '角色绑定已保存。')
  async function copy() {
    try { await navigator.clipboard.writeText(snippet); setNotice({ text: 'MCP 配置已复制。' }) }
    catch { setNotice({ error: true, text: '剪贴板不可用，请从配置文本框复制。' }) }
  }

  return (
    <section className="v3-page registry-page">
      <header className="page-header">
        <button className="icon-button" title="返回" onClick={onBack}><ArrowLeft size={20} /></button>
        <div className="page-title"><h1>模型总开关 &amp; MCP</h1>{snapshot?.registry_path && <small className="v3-path" title={snapshot.registry_path}>{snapshot.registry_path}</small>}</div>
        <button className="secondary-button" disabled={busy} onClick={() => apply(() => api.registry(), '注册表已刷新。')}><RefreshCw size={15} />刷新</button>
        <button className="secondary-button" disabled={busy} onClick={() => apply(async () => {
          const next = await api.syncRegistryCards()
          await refreshModels()
          return next
        }, '模型卡片已同步。')}>同步模型卡片</button>
      </header>
      <div className="v3-page-body registry-body" aria-busy={busy}>
        {notice && <p className={notice.error ? 'error-text' : 'pass-text'} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
        {!snapshot && !notice && <p className="muted panel-status panel-loading" role="status">正在读取共享注册表…</p>}
        {snapshot && <>
          <section className="v3-card">
            <h2>全局角色绑定</h2>
            <p className="muted">角色按项目覆盖、当前配置档、全局绑定的顺序选中一项。该绑定留空时，推理等级继承最终选择的模型卡。</p>
            <RoleBindings snapshot={snapshot} cards={cards} busy={busy} save={save} />
          </section>
          <section className="v3-card" id="project-roles">
            <h2>项目覆盖</h2>
            <form className="v3-inline" onSubmit={(event) => { event.preventDefault(); setProjectId(projectDraft.trim()) }}>
              <label>项目 ID<input list="registry-projects" placeholder="例如 my_project" value={projectDraft} onChange={(event) => setProjectDraft(event.target.value)} required />
                <datalist id="registry-projects">{Object.keys(snapshot.project_overrides ?? {}).map((id) => <option key={id} value={id} />)}</datalist>
              </label>
              <button className="secondary-button" disabled={busy || !projectDraft.trim()}>打开项目</button>
            </form>
            {projectId && <><h3>{projectId}</h3><RoleBindings key={projectId} snapshot={snapshot} projectId={projectId} cards={cards} busy={busy} save={save} /></>}
          </section>
          <section className="v3-card">
            <h2>模型配置档</h2>
            <p className="muted">当前配置档 {snapshot.active_profile || '未选用'}</p>
            <form className="v3-inline" onSubmit={(event) => { event.preventDefault(); apply(() => api.registryProfile({ name: profileName }), '配置档已应用。') }}>
              <label>选择配置档<select value={profileName} onChange={(event) => setProfileName(event.target.value)}>
                <option value="">选择配置档</option>{Object.keys(snapshot.profiles ?? {}).map((name) => <option key={name}>{name}</option>)}
              </select></label>
              <button className="secondary-button" disabled={busy || !profileName}>应用配置档</button>
            </form>
            <form className="v3-inline" onSubmit={(event) => {
              event.preventDefault()
              apply(async () => {
                const next = await api.registryProfile({ name: newProfile.trim(), bindings: snapshot.bindings ?? {} })
                setNewProfile('')
                return next
              }, '全局绑定已保存到配置档并应用。')
            }}>
              <label>配置档名称<input value={newProfile} onChange={(event) => setNewProfile(event.target.value)} placeholder="当前全局绑定" required /></label>
              <button className="secondary-button" disabled={busy || !newProfile.trim()}>保存为配置档</button>
            </form>
          </section>
          <section className="v3-card">
            <div className="v3-section-heading"><h2>全局 MCP 配置</h2><button className="secondary-button" onClick={copy}><Copy size={15} />复制配置</button></div>
            <p className="muted">Antigravity、Codex、Claude Code、Cursor 使用同一个 stdio 服务。替换配置中的 Workbench 路径占位符，并按客户端的配置格式注册。</p>
            <textarea className="tech-input" aria-label="全局 MCP 配置 JSON" rows={8} value={snippet} readOnly />
          </section>
        </>}
      </div>
    </section>
  )
}
