import { useState } from 'react'
import { ArrowRight, Copy, ExternalLink, RefreshCw } from 'lucide-react'
import { api } from './api.js'
import ProjectContext, { contextSelection } from './ProjectContext.jsx'

function Instruction({ packet, onRun, canRun }) {
  const [copied, setCopied] = useState(false)
  async function copy() {
    try {
      await navigator.clipboard.writeText(packet.instruction)
      setCopied(true)
    } catch { setCopied(false) }
  }
  return <section className="pc-stack">
    <small>在目标客户端打开相同目录，连接 AgentBridge MCP，然后在新聊天中粘贴下方指令。</small>
    <textarea readOnly rows={4} aria-label="接管指令" value={packet.instruction} onFocus={e => e.target.select()} />
    <div className="pc-row">
      <button type="button" className="secondary-button" onClick={copy}><Copy size={14} />{copied ? '已复制接管指令' : '复制接管指令'}</button>
      <button type="button" className="secondary-button" disabled={!canRun} onClick={() => onRun(packet.thread_id)}>在工作台接续 <ArrowRight size={14} /></button>
    </div>
  </section>
}

export default function ProjectHandoff({ source, clearSource, latest, onSource, detail, value, onChange, workdir, onRun, onRefresh, canRun }) {
  const [target, setTarget] = useState('Codex')
  const [packet, setPacket] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const { project, threads, handoffs } = detail
  const data = { target, workdir, ...source?.params, context_selection: contextSelection(value) }
  const key = JSON.stringify([data, project.revision])
  const result = packet?.key === key ? packet.result : null
  async function run(action) {
    if (action === 'launch' && !window.confirm('将通过本机 ' + target + ' CLI 发起真实模型请求。外部客户端不会随工作台自动停止，也不受工作台网络保护和目录锁管理。确认启动？')) return
    setBusy(true)
    setError('')
    try {
      const response = await api.projectAction(project.id, 'handoff', {
        action, ...data, ...(action === 'preview' ? {} : { preview_id: result.preview_id }),
        ...(action === 'launch' ? { confirm: true } : {}),
      })
      setPacket({ key, result: response })
      if (response.thread_id) onRefresh()
    } catch (err) {
      setPacket(null)
      setError(err.message)
      if (action === 'launch') onRefresh()
    } finally { setBusy(false) }
  }
  return <div className="pc-stack">
    <section className="pc-box">
      <div className="pc-row"><h2>接管项目</h2><small>预览不会创建会话或调用模型。</small></div>
      <div className="pc-row">
        {['Codex', 'Antigravity', 'Workbench'].map(name => <button key={name} className="secondary-button"
          aria-pressed={target === name} disabled={busy} onClick={() => { setTarget(name); setPacket(null); setError('') }}>
          {name === 'Workbench' ? '工作台' : name}
        </button>)}
      </div>
      <div className="pc-inset pc-stack">
        <div className="pc-row">
          <strong>{source?.label ?? '项目档案与该目录最近任务'}</strong>
          {source && <button className="pc-link" disabled={busy} onClick={() => { clearSource(); setPacket(null) }}>取消指定来源</button>}
        </div>
        {!source && latest && <div className="pc-row">
          <small>最近一次 · {latest.label}</small>
          <button className="pc-link" disabled={busy} onClick={() => { onSource(latest); setPacket(null) }}>引用最近一次对话</button>
        </div>}
        <code>{workdir || '请先选择工作树'}</code>
        <small>合并档案、成果与当前文件状态。待审批的任务仍需回原会话处理。</small>
      </div>
      <ProjectContext projectId={project.id} value={value} disabled={busy} onChange={next => { onChange(next); setPacket(null) }} />
      <div className="pc-row">
        <button className="primary-button" disabled={busy || !workdir} onClick={() => run('preview')}><RefreshCw size={15} />{busy ? '正在处理…' : '预览接管内容'}</button>
      </div>
      {error && <p className="error-text" role="alert">{error}</p>}
      {result && <div className="pc-stack" aria-label="接管预览">
        <h3>交接内容 · {result.target}</h3>
        <pre>{result.summary}</pre>
        {result.excerpts && <details className="pc-details"><summary>工作台实际引用的摘录</summary><pre>{result.excerpts.join('\n\n')}</pre></details>}
        {result.warnings.map((warning, i) => <p className="pc-warning" key={i}>{warning}</p>)}
        {result.thread_id ? <>
          <p role="status" className="pc-ok">{result.launched ? '已请求启动外部客户端，交接记录已保存。' : '已生成交接记录，尚未发起模型请求。'}</p>
          <Instruction key={result.thread_id} packet={result} onRun={onRun} canRun={canRun} />
        </> : <>
          {target !== 'Workbench' && <details className="pc-details"><summary>原生客户端将收到的指令</summary><pre>{result.instruction}</pre></details>}
          <div className="pc-row">
            <button className="primary-button" disabled={busy} onClick={() => run('create')}>仅创建交接记录</button>
            {target !== 'Workbench' && <button className="secondary-button" disabled={!result.can_launch || busy}
              onClick={() => run('launch')}><ExternalLink size={15} />创建并启动 {target} CLI</button>}
          </div>
        </>}
      </div>}
    </section>
    <section className="pc-box">
      <h2>交接记录</h2>
      {!handoffs.length && <p className="pc-empty">暂无已保存的交接记录。</p>}
      {handoffs.map(item => {
        const thread = threads.find(t => t.thread_id === item.thread_id)
        return <details key={item.id} className="pc-details">
          <summary>{item.target} · {new Date(item.created_at).toLocaleString()}</summary>
          <pre>{item.summary}</pre>
          <Instruction packet={item} onRun={onRun} canRun={canRun && thread?.workdir === workdir} />
        </details>
      })}
    </section>
  </div>
}
