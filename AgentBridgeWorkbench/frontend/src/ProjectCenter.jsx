import { useEffect, useState } from 'react'
import { ArrowLeft, BookOpen, Briefcase, FolderGit2, GitBranch, History, Layers, ListChecks, Pencil, Play, Plus, RefreshCw, Send } from 'lucide-react'
import { api } from './api.js'
import ProjectContext from './ProjectContext.jsx'
import ProjectHandoff from './ProjectHandoff.jsx'
import ProjectWorkspace, { modes, ProjectDirectory, WorkspaceInfo } from './ProjectWorkspace.jsx'
import { RuntimeStatus } from './runtimeDisplay.jsx'
import './projects.css'

const panels = [
  ['overview', '概览', Briefcase], ['tasks', '任务与成果', ListChecks], ['history', '历史与会话', History],
  ['memory', '项目记忆', Layers], ['workspace', '工作区', FolderGit2], ['handoff', '接管', Send],
]
const fields = { goal: '项目目标', progress: '已完成', next_step: '下一步', decisions: '要求与决策' }
const testStatus = { passed: '通过', failed: '失败', demo_only: '仅演示', unverified: '未验证' }
const when = date => date ? new Date(date).toLocaleString() : ''
const historySource = (row, snapshot) => ({
  label: row.title + ' · ' + row.host + ' · 截至第 ' + row.line + ' 行',
  params: { cid: row.cid, line: row.line, snapshot },
})

function Profile({ catalog, record, history, onClose, onSave }) {
  const [p, set] = useState(() => ({
    id: '', name: history?.project ?? '', history_project: history?.project ?? '', workdir: '', mode: 'read', flow_id: '',
    allowed_tools: catalog.tools.map(tool => tool.name), ...record, backups: record?.backups.join('\n') ?? '',
  }))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  function field(key) {
    return { value: p[key] ?? '', onChange: e => set({ ...p, [key]: e.target.value }) }
  }
  async function submit(e) {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      const result = await api.saveProject({ ...p, backups: p.backups.split('\n').map(s => s.trim()).filter(Boolean) })
      onSave(result.project)
    } catch (err) { setError(err.message) }
    finally { setBusy(false) }
  }
  return <form className="pc-box" onSubmit={submit}>
    <h2>{record ? '编辑项目档案' : '新建项目档案'}</h2>
    {catalog.history_error && <p className="pc-warning">{catalog.history_error}</p>}
    <small>项目 ID 和根目录保存后固定。新项目默认以只读方式运行。</small>
    <div className="pc-grid">
      <label>项目名称<input required {...field('name')} placeholder="例如，工作台文档" /></label>
      <label>项目 ID<input required {...field('id')} readOnly={!!record} placeholder="字母开头，可含数字、下划线、连字符" /></label>
    </div>
    <label>项目根目录<input required readOnly={!!record} {...field('workdir')} placeholder="已有本地文件夹的绝对路径" spellCheck={false} /></label>
    <div className="pc-grid">
      <label>绑定历史项目<select {...field('history_project')}>
        <option value="">使用当前项目 ID</option>
        {[...new Set([p.history_project, ...catalog.history_projects].filter(Boolean))].map(name => <option key={name}>{name}</option>)}
      </select></label>
      <label>默认流程<select {...field('flow_id')}>
        <option value="">运行时选择</option>
        {catalog.flows.map(flow => <option value={flow.id} key={flow.id}>{flow.name}</option>)}
      </select></label>
      {Object.entries(fields).map(([key, name]) => <label key={key}>{name}<textarea rows={2} {...field(key)} /></label>)}
      <label>目录权限<select {...field('mode')}>{Object.entries(modes).map(([k, label]) => <option key={k} value={k}>{label}</option>)}</select>
        <small>独占写入和独立工作树允许修改文件。独立工作树需在 Git 项目中创建。</small>
      </label>
      <label>核对与备份的文件<textarea {...field('backups')} rows={2} spellCheck={false} placeholder="项目内相对路径，每行一个" /></label>
    </div>
    <details className="pc-details">
      <summary>允许的流程工具 · {p.allowed_tools.length} / {catalog.tools.length}</summary>
      <div className="pc-grid">{catalog.tools.map(tool => <label key={tool.name} className="pc-check"><input type="checkbox"
        checked={p.allowed_tools.includes(tool.name)} onChange={e => set({ ...p, allowed_tools: e.target.checked ?
          [...p.allowed_tools, tool.name] : p.allowed_tools.filter(t => t !== tool.name) })} />
        {tool.name} · {tool.side_effect}</label>)}</div>
    </details>
    {error && <p className="error-text" role="alert">{error}</p>}
    <div className="pc-row">
      <button className="primary-button" disabled={busy}>保存项目</button>
      <button className="secondary-button" type="button" disabled={busy} onClick={onClose}>取消</button>
    </div>
  </form>
}

function Dashboard({ detail, catalog, source, initialPanel, onEdit, onHistory, onFlows, onRegistry, onRefresh }) {
  const { project, sessions, threads, history, workspace, results, verification, bindings } = detail
  const [panel, setPanel] = useState(source ? 'handoff' : initialPanel === 'memory' ? 'memory' : 'overview')
  const [origin, setOrigin] = useState(source)
  const [directory, setDirectory] = useState('')
  const [context, setContext] = useState(null)
  const [flowId, setFlowId] = useState(project.flow_id)
  const workdir = project.mode === 'worktree' ? workspace.worktrees.find(t => t.path === directory)?.path ?? '' : project.workdir
  const scoped = row => !row.workdir || row.workdir === workdir
  const canRun = !!workdir && !!flowId && catalog.flows.some(flow => flow.id === flowId)
  const flowName = id => catalog.flows.find(f => f.id === id)?.name ?? id
  const entry = { projectId: project.id, flowId, workdir, target: 'run-flow' }
  function switchDirectory(path) {
    setOrigin(old => old?.params.cid ? old : null)
    setContext(null)
    setDirectory(path)
  }
  function transfer(next) {
    setOrigin(next)
    setPanel('handoff')
  }
  function openSession(row) {
    onFlows({ ...entry, workdir: row.workdir, flowId: row.flow_id, sessionId: row.session_id, target: 'session-detail' })
  }
  return <>
    <section className="pc-box pc-hero">
      <div className="pc-row">
        <h2>{project.name}</h2><span className="pc-badge">{project.id}</span>
        <button className="secondary-button pc-right" onClick={onEdit}><Pencil size={14} />编辑档案</button>
      </div>
      <WorkspaceInfo workspace={{ ...workspace, mode: project.mode }} />
      {project.mode === 'worktree' && <ProjectDirectory project={project} workspace={workspace} workdir={workdir} onChange={switchDirectory} />}
      <div className="pc-row">
        <select aria-label="运行项目流程" className="pc-flex" value={flowId} onChange={e => setFlowId(e.target.value)}>
          <option value="">选择本次运行的流程</option>
          {catalog.flows.map(flow => <option key={flow.id} value={flow.id}>{flow.name}</option>)}
        </select>
        <button className="secondary-button" disabled={!canRun} onClick={() => onFlows({ ...entry, context })}><Play size={15} />去运行流程</button>
        <button className="primary-button" onClick={() => setPanel('handoff')}><Send size={15} />接管项目</button>
      </div>
      {panel === 'overview' && <details className="pc-details">
        <summary>只想换个客户端继续聊？无需运行流程</summary>
        <p>在已连接 AgentBridge MCP 的 Codex 中打开原目录，说「接续之前在 Antigravity 的工作」。换回 Antigravity 时，把来源改成 Codex。</p>
        <p>按目录查找已同步的聊天，无需登记每个项目。想指定某条消息、任务或成果时，点「接管项目」。</p>
      </details>}
      {project.mode === 'worktree' && !workdir && <button className="pc-link" onClick={() => setPanel('workspace')}>管理工作树</button>}
      {!catalog.flows.length && <button className="pc-link" onClick={() => onFlows({ openIntent: true })}>尚无可运行流程，前往流程库创建</button>}
      {!!context?.keys.length && <small>已选 {context.keys.length} 条本轮记忆，去运行时可以再次核对。</small>}
    </section>
    <nav className="pc-tabs" aria-label="项目内容">{panels.map(([key, label, Icon]) =>
      <button key={key} aria-pressed={panel === key} onClick={() => setPanel(key)}><Icon size={15} />{label}</button>)}</nav>
    {panel === 'overview' && <div className="pc-grid">
      <section className="pc-box">
        <h2><BookOpen size={17} /> 项目档案</h2>
        {Object.entries(fields).map(([key, label]) => <div key={key} className="pc-text">
          <small>{label}</small><p>{project[key] || '未填写'}</p>
        </div>)}
        <small>更新于 {when(project.updated_at)}</small>
      </section>
      <section className="pc-box">
        <h2>最近动态</h2>
        <div className="pc-stats">
          {[[detail.total, '任务', 'tasks'], [detail.history_total, '历史', 'history'], [threads.length, '共享会话', 'history']].map(([count, name, key]) =>
            <button key={name} onClick={() => setPanel(key)}><strong>{count ?? 0}</strong>{name}</button>)}
        </div>
        {sessions[0] && <div className="pc-row"><RuntimeStatus status={sessions[0].status} />
          <button className="pc-link" onClick={() => openSession(sessions[0])}>{flowName(sessions[0].flow_id) || '最近任务'}</button></div>}
        {sessions[0] && <small>{sessions[0].harness} · {when(sessions[0].updated_at)}</small>}
        {Object.entries(sessions[0]?.active_bindings ?? {}).map(([node, model]) =>
          <small key={node}>{node} · {model.card_id} {model.effort}</small>)}
        {results[0] && <p className="pc-text">{results[0].summary}</p>}
        <hr />
        <div className="pc-row"><h3><GitBranch size={15} /> 默认绑定</h3>
          <button className="pc-link pc-right" onClick={() => onRegistry(project.id)}>设置项目角色</button></div>
        <small>流程 · {flowName(project.flow_id) || '运行时选择'}</small>
        <small>历史 · {project.history_project}</small>
        {Object.entries(bindings).map(([role, item]) => <small key={role}>{role} · {item.card_id} {item.effort}</small>)}
        {!Object.keys(bindings).length && <small>模型沿用流程与全局设置</small>}
        <details className="pc-details"><summary>已允许 {project.allowed_tools.length} 个工具</summary><pre>{project.allowed_tools.join('\n') || '已全部关闭'}</pre></details>
      </section>
    </div>}
    {panel === 'tasks' && <>
      <section className="pc-box"><h2>项目任务 · {sessions.length} / {detail.total}</h2>
        {!sessions.length && <p className="pc-empty">尚无任务，选择流程后即可准备第一轮输入。</p>}
        {sessions.map(row => <div key={row.session_id} className="pc-list-row">
          <div className="pc-flex"><strong>{flowName(row.flow_id) || row.session_id}</strong>
            <small>{row.harness} · {when(row.updated_at)} · {row.workdir}</small></div>
          <RuntimeStatus status={row.status} />
          <button className="pc-link" onClick={() => openSession(row)}>查看任务</button>
          <button className="pc-link" disabled={!scoped(row)} onClick={() => transfer({ label: row.session_id, params: { session_id: row.session_id } })}>接管</button>
        </div>)}
      </section>
      <div className="pc-grid">
        <section className="pc-box"><h2>最近成果</h2>
          {!results.length && <p className="pc-empty">暂无可查看成果。</p>}
          {results.map(row => <div className="pc-stack" key={row.session_id}>
            <small>{when(row.updated_at)} · {row.session_id}</small><p>{row.summary}</p>
            {row.files.map(file => <code key={file}>{file}</code>)}</div>)}
        </section>
        <section className="pc-box"><h2>工程验收</h2>
          {!verification.length && <p className="pc-empty">暂无验收记录。</p>}
          {verification.map(row => <div className="pc-stack" key={row.session_id + row.node_id}>
            <small>{when(row.updated_at)} · {row.session_id}</small>
            <p><span className={row.status === 'passed' ? 'pc-ok' : 'pc-warning'}>{testStatus[row.status] ?? row.status}</span> {row.summary}</p>
          </div>)}
        </section>
      </div>
    </>}
    {panel === 'history' && <>
      <section className="pc-box">
        <div className="pc-row"><h2>最近历史 · {history.length} / {detail.history_total}</h2>
          <button className="pc-link pc-right" onClick={() => onHistory(project.history_project)}>检索全部历史</button>
        </div>
        {detail.history_error && <p className="pc-warning">{detail.history_error}</p>}
        {!history.length && <p className="pc-empty">没有找到「{project.history_project}」的聊天。可编辑档案绑定历史项目。</p>}
        {history.map(row => <div key={row.mid || row.cid} className="pc-list-row">
          <div className="pc-flex"><strong>{row.title}</strong><small>{row.host} · {when(row.created_at)} · 第 {row.line} 行</small>
            <p>{row.snippet}</p></div>
          <button className="secondary-button" onClick={() => transfer(historySource(row, detail.snapshot))}>预览并接管</button>
        </div>)}
      </section>
      <section className="pc-box"><h2>共享会话</h2>
        {!threads.length && <p className="pc-empty">尚无共享会话。接管时创建的交接记录也会显示在这里。</p>}
        {threads.map(t => <div key={t.thread_id} className="pc-list-row">
          <div className="pc-flex"><strong>{t.title}</strong><small>{t.workdir} · {when(t.updated_at)}</small></div>
          <button className="pc-link" disabled={!scoped(t) || !canRun} onClick={() => onFlows({ ...entry, threadId: t.thread_id, context })}>去接续</button>
          <button className="pc-link" disabled={!scoped(t)} onClick={() => transfer({ label: t.title, params: { thread_id: t.thread_id } })}>接管</button>
        </div>)}
      </section>
    </>}
    {panel === 'memory' && <section className="pc-box">
      <ProjectContext manage projectId={project.id} value={context} onChange={setContext} />
      <button className="pc-link" onClick={() => onHistory(project.history_project)}>在历史检索中审核候选记忆</button>
    </section>}
    {panel === 'workspace' && <ProjectWorkspace project={project} state={workspace} directory={workdir} onDirectory={switchDirectory} onRefresh={onRefresh} />}
    {panel === 'handoff' && <ProjectHandoff detail={detail} source={origin} latest={history[0] && historySource(history[0], detail.snapshot)} onSource={setOrigin} clearSource={() => setOrigin(null)}
      value={context} onChange={setContext} workdir={workdir} canRun={canRun}
      onRun={threadId => onFlows({ ...entry, threadId })} onRefresh={onRefresh} />}
  </>
}

export default function ProjectCenter({ entry, onBack, onFlows, onHistory, onRegistry }) {
  const [catalog, setCatalog] = useState(null)
  const [id, setId] = useState(entry.projectId ?? '')
  const [detail, setDetail] = useState(null)
  const [editing, setEditing] = useState('')
  const [history, setHistory] = useState(entry.history)
  const [error, setError] = useState('')
  const [version, refresh] = useState(0)
  const reload = () => refresh(v => v + 1)
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    setError('')
    api.projects(signal).then(async data => {
      if (signal.aborted) return
      setCatalog(data)
      const match = history ? data.projects.find(p => p.history_project === history.project) : data.projects[0]
      const key = id || match?.id
      if (!key) return
      const response = await api.project(key, signal)
      if (!signal.aborted) setDetail(response)
    }).catch(err => { if (!signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [version, id, history])
  function choose(key) {
    setEditing('')
    setHistory(null)
    setDetail(null)
    setId(key)
  }
  const active = detail?.project
  return <section className="pc-page">
    <header className="page-header">
      <button className="icon-button" title="返回对话" onClick={onBack}><ArrowLeft size={19} /></button>
      <div className="page-title"><h1>项目中心</h1></div>
      <button className="icon-button" title="刷新项目" disabled={!!editing} onClick={reload}><RefreshCw size={16} /></button>
      <button className="primary-button" disabled={!!editing || !catalog} onClick={() => setEditing('new')}><Plus size={15} />新建项目</button>
    </header>
    <div className="pc-viewport" key={editing || active?.id}><div className="pc-body">
      {error && <p role="alert" className="error-text">{error}</p>}
      {catalog && !editing && !!catalog.projects.length && <select aria-label="切换项目" value={active?.id ?? ''} onChange={e => choose(e.target.value)}>
        {!active && <option value="" disabled>选择项目</option>}
        {catalog.projects.map(p => <option value={p.id} key={p.id}>{p.name} · {p.id}</option>)}
      </select>}
      {history && !active && catalog && !catalog.projects.some(p => p.history_project === history.project) &&
        <p className="pc-warning">「{history.project}」尚未绑定项目。要预览项目交接，请先登记。只想继续聊，可回到历史检索复制接续指令。</p>}
      {editing ? <Profile record={editing === 'edit' ? active : null} catalog={catalog} history={!active ? history : null}
        onClose={() => setEditing('')} onSave={project => {
          if (history?.project !== project.history_project) setHistory(null)
          setDetail(null)
          setId(project.id)
          setEditing('')
          reload()
        }} /> : active ? <Dashboard key={active.id + ':' + active.revision} detail={detail} catalog={catalog} initialPanel={entry.panel}
        source={history && history.project === active.history_project ? historySource(history, entry.snapshot) : null}
        onEdit={() => setEditing('edit')} onRegistry={onRegistry} onFlows={onFlows} onHistory={onHistory} onRefresh={reload} />
        : catalog && (!catalog.projects.length || (history && !catalog.projects.some(p => p.history_project === history.project))) ?
          <section className="pc-box pc-welcome"><FolderGit2 size={38} /><h2>从一个本地项目开始</h2>
            <p>只想继续聊，无需登记项目。在已连接 AgentBridge MCP 的客户端打开原目录，说「接续之前在 Antigravity 的工作」即可查找已同步的聊天。</p>
            <p>需要保存项目进度、固定流程或管理工具权限时，再登记常用项目。</p>
            <button className="primary-button" onClick={() => setEditing('new')}><Plus size={15} />登记项目</button>
          </section>
          : !error && <p role="status" className="pc-empty">正在读取项目…</p>}
    </div></div>
  </section>
}
