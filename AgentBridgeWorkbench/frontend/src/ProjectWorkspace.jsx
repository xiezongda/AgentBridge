import { useEffect, useState } from 'react'
import { Archive, Check, FolderGit2, GitBranch, GitMerge, RefreshCw, ScanSearch } from 'lucide-react'
import { api } from './api.js'
import { TaskReceipt } from './TaskReuse.jsx'
import './projects.css'

export const modes = { read: '共享只读', write: '独占写入', worktree: '独立工作树' }

export function WorkspaceInfo({ workspace }) {
  if (!workspace) return null
  const { branch, head, changes = [], git, active = [], workdir, mode, changed } = workspace
  return <div className="pc-stack">
    <div className="pc-row">
      {mode && <span className="pc-badge">{modes[mode]}</span>}
      <code>{workdir || '未指定工作目录'}</code>
      {git ? <small><GitBranch size={14} /> {branch || '分离的 HEAD'} · {head || '尚未提交'}</small> : <small>普通目录</small>}
      {git && !changes.length && <span className="pc-ok"><Check size={13} /> 无未提交变更</span>}
    </div>
    {!!changes.length && <details open={changed || undefined} className="pc-details">
      <summary>{changes.length} 项文件变更</summary>
      <pre>{changes.join('\n')}</pre>
    </details>}
    {changed && <p className="pc-warning">自上次运行后目录状态已改变，请核对分支和文件变更。</p>}
    {changed && workspace.previous && <details open className="pc-details">
      <summary>上次运行的 Git 基线</summary>
      <WorkspaceInfo workspace={workspace.previous} />
    </details>}
    {active.map((lock, i) => <p key={i} className="pc-warning">使用中 · {lock.owner} · {modes[lock.mode]} · {lock.path}</p>)}
    {workspace.error && <p className="error-text">{workspace.error}</p>}
  </div>
}

export function ProjectDirectory({ project, workspace, workdir, onChange, disabled }) {
  if (project?.mode !== 'worktree') return <label>项目工作目录<input readOnly value={project?.workdir ?? ''} /></label>
  const trees = workspace?.worktrees ?? []
  return <label>本次工作树<select required value={workdir} disabled={disabled || !trees.length} onChange={e => onChange(e.target.value)}>
    <option value="">请选择独立工作树</option>
    {trees.map(tree => <option key={tree.path} value={tree.path}>{tree.branch} · {tree.path}</option>)}
  </select>
    {!trees.length && <small>请先在项目中心的「工作区」创建工作树。</small>}
  </label>
}

export function Preflight({ payload, disabled, projectId, onRefresh }) {
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const requestKey = JSON.stringify(payload)
  useEffect(() => { setResult(null); setError('') }, [requestKey])
  const preview = result?.key === requestKey ? result.data : null
  async function check(acknowledge = false) {
    if (acknowledge && !window.confirm('确认已核对当前分支、提交与文件变更？将以当前状态为新基线，本次不执行流程。')) return
    setPending(true)
    setError('')
    try {
      if (acknowledge) {
        await api.projectAction(projectId, 'workspace', { action: 'acknowledge', session_id: payload.session_id, confirm: true, review_id: preview.workspace.review_id })
        onRefresh?.()
      }
      setResult({ data: await api.preflight(payload), key: requestKey })
    } catch (err) {
      setResult(null)
      setError(err.message)
    } finally { setPending(false) }
  }
  return <div className="pc-stack pc-inset">
    <div className="pc-row">
      <button type="button" disabled={disabled || pending} className="secondary-button" onClick={() => check()}><ScanSearch size={15} />{pending ? '正在核对…' : '运行前预览'}</button>
      <small>查看实际目录、权限、模型、工具命令与引用，不调用模型。</small>
    </div>
    {error && <p className="error-text" role="alert">{error}</p>}
    {preview && <>
      <WorkspaceInfo workspace={preview.workspace} />
      {preview.workspace?.requires_write && <p className="pc-warning">流程包含写入操作</p>}
      {preview.workspace?.changed && preview.workspace.review_id && projectId && payload.session_id && <button type="button" className="secondary-button"
        disabled={disabled || pending} onClick={() => check(true)}>确认当前目录状态</button>}
      {preview.warnings?.map((warning, index) => <p key={index} className="pc-warning">{warning}</p>)}
      {preview.models?.map((model, index) => <p key={index}>{model.node_id} · {model.name} · {model.provider} · {model.model_id} · {model.effort}</p>)}
      {preview.tools?.map((tool, index) => <div key={index} className="pc-stack">
        <p>{tool.name} · {({ live: '真实', demo: '演示' })[tool.mode] ?? tool.mode} · {tool.side_effect}</p>
        {tool.command && <><small>{tool.mode === 'demo' ? '仅演示，不会执行以下命令' : '实际执行命令'}</small><pre>{tool.command}</pre></>}
      </div>)}
      <TaskReceipt value={preview.context_reuse} preview />
      {[['references', '本轮引用'], ['thread_context', preview.context_reuse ? '任务摘要预览' : '共享会话摘要']].map(([field, label]) => preview[field]?.length > 0 &&
        <details className="pc-details" key={field}><summary>{label} · {preview[field].length} 条</summary>
          <pre>{preview[field].join('\n\n')}</pre></details>)}
    </>}
  </div>
}

export default function ProjectWorkspace({ project, state, directory, onDirectory, onRefresh }) {
  const [name, setName] = useState('')
  const [review, setReview] = useState(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState(null)
  async function run(action, data = {}) {
    setBusy(true)
    setNotice(null)
    setReview(null)
    try {
      const result = await api.projectAction(project.id, 'workspace', { action, ...data })
      if (action === 'review') {
        setReview({ ...result, path: data.worktree })
        return
      }
      onRefresh()
      if (action === 'create') {
        setNotice({ text: '已创建工作树 · ' + result.worktree.path })
        if (project.mode === 'worktree') onDirectory(result.worktree.path)
        setName('')
      }
      if (action === 'merge') setNotice({ text: '已将审核过的工作树提交合入主工作区。' })
      if (action === 'backup') setNotice({ text: '文件备份已保存至 ' + result.backup_dir })
    } catch (err) { setNotice({ error: true, text: err.message }) }
    finally { setBusy(false) }
  }
  return <section className="pc-box">
    <div className="pc-row"><h2>工作区</h2>
      <button className="secondary-button pc-right" disabled={busy} onClick={() => run('status')}><RefreshCw size={14} />刷新状态</button>
    </div>
    <WorkspaceInfo workspace={{ ...state, mode: project.mode }} />
    {notice && <p className={notice.error ? 'error-text' : 'pc-ok'} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
    {state?.git ? <>
      <hr />
      <h3><FolderGit2 size={16} /> 独立工作树</h3>
      <small>基于当前提交创建独立目录与 codex/ 分支。项目权限设为「独立工作树」后，可选择下方目录运行流程。</small>
      <div className="pc-row">
        <input className="pc-flex" aria-label="工作树名称" placeholder="任务名，如 docs-review" value={name} onChange={e => setName(e.target.value)} />
        <button className="secondary-button" disabled={busy || !name.trim() || project.mode !== 'worktree'} onClick={() => run('create', { name: name.trim() })}>创建工作树</button>
      </div>
      {state.worktrees?.map(tree => <div className="pc-list-row" key={tree.path}>
        <div className="pc-flex"><strong>{tree.branch}</strong><small>{tree.path}</small><small>{tree.head}</small></div>
        {project.mode === 'worktree' && <button className="secondary-button" disabled={busy || tree.path === directory}
          onClick={() => onDirectory(tree.path)}>{tree.path === directory ? '已选用' : '选用'}</button>}
        <button className="secondary-button" disabled={busy} onClick={() => run('review', { worktree: tree.path })}>审阅差异</button>
      </div>)}
      {review && <article className="pc-inset pc-stack">
        <strong>合并预览 · {review.path}</strong>
        {review.commits?.map((commit, i) => <code key={i}>{commit}</code>)}
        <pre>{review.diff || '无差异'}</pre>
        {review.reason && <p className="pc-warning">{review.reason}</p>}
        <button className="primary-button" disabled={busy || project.mode !== 'worktree' || !review.can_merge || !review.review_id}
          onClick={() => window.confirm('将已审阅的提交合入 ' + state.branch + '？') && run('merge', {
            confirm: true, worktree: review.path, review_id: review.review_id,
          })}><GitMerge size={15} />确认合并</button>
      </article>}
    </> : <>
      <hr />
      <h3>文件备份</h3>
      {project.backups?.length ? <pre>{project.backups.join('\n')}</pre> : <small>请在项目档案里指定需要备份的相对路径。仅复制列出的文件。</small>}
      <div><button className="secondary-button" disabled={busy || !project.backups?.length} onClick={() =>
        window.confirm('备份以上文件到本地备份目录？') && run('backup', { confirm: true })}><Archive size={15} />备份所列文件</button></div>
    </>}
  </section>
}
