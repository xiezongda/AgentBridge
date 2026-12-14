import { useEffect, useState } from 'react'
import {
  Archive, ArchiveRestore, ArrowLeft, BookOpen, Check, CircleHelp, FolderOpen, Inbox, RefreshCw,
  RotateCcw, Search, Trash2, Unlink,
} from 'lucide-react'
import { archiveRequest } from './api.js'
import {
  dateText, HistoryState, HistorySync, hostName, Pages, ProjectMemory, Reader, stateName, useArchive, useVisibilityRefresh,
} from './HistoryLibrary.jsx'
import './memory-center.css'

const categories = [
  ['active', '正常会话', Inbox], ['archived', '已归档', Archive],
  ['trash', '回收站', Trash2], ['missing', '待核对', CircleHelp],
]
const reasons = {
  client_active: '原客户端中可用', client_archive: '原客户端已归档', client_deleted: '原客户端已删除',
  source_removed: '原会话文件与对应记录已移除', first_miss: '未找到完整的会话记录，下次正常同步时复核',
  repeated_miss: '连续两轮缺少会话记录，已暂存至回收站', unavailable: '来源暂时不可读，恢复连接后会重新核对',
  duplicate_source: '找到两份同编号的日志，等待原客户端完成移动', metadata_mismatch: '会话文件与客户端目录不一致',
  root_changed: '同步目录发生变化，请核对原目录', log_unavailable: '原会话存在，暂时读不到日志',
}
const origin = { follow: '跟随客户端', archived: '本地归档', trash: '本地移入回收站', keep: '已在工作台恢复' }
const explanation = {
  active: '可在历史检索中查找，接续时可作为背景。项目记忆还需单独确认。',
  archived: '可在此手动查阅。自动接续、记忆提取和新一轮引用均已暂停。',
  trash: '保留本地记录，停止引用。不会定时清空。可恢复或单独确认永久删除。',
  missing: '记录已保留，暂不参与引用。请核对原客户端目录和同步状态。',
}
const blank = { action: 'list', state: 'active', query: '', host: '', project: '', offset: 0, limit: 24 }
const managedKey = row => ({ cid: row.cid, snapshot: row.snapshot, revision: row.revision })

function Conversation({ row, onBack, onChange, onMemory, refresh, query }) {
  const [reading, setReading] = useState(false)
  const [pending, setPending] = useState('')
  const [confirm, setConfirm] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const result = useArchive('center', { action: 'inspect', ...managedKey(row) }, row.revision)
  const impact = result.data?.impact
  const purge = pending === 'purge'
  const removed = row.state === 'trash'
  const localRestore = row.native === 'deleted' || (row.native === 'archived' && !removed)

  async function change(action) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await archiveRequest('center', { action, ...managedKey(row), ...(action === 'purge' ? { confirm, impact } : {}) })
      onChange(action)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  if (reading) return <Reader managed row={row} snapshot={row.snapshot} version={row.revision} query={query}
    backLabel="返回会话详情" onBack={() => setReading(false)} retry={refresh} />

  return <section className="history-reader mc-detail" aria-label="会话详情">
    <header className="history-reader-head">
      <button className="icon-button history-return" title="返回列表" onClick={onBack}><ArrowLeft size={17} /></button>
      <div><h2>{row.title}</h2><p>{hostName[row.host]} · {row.project}</p></div>
      <span className="mc-badge" data-state={row.state}>{stateName[row.state]}</span>
    </header>
    <div className="history-scroll memory-detail">
      <div className="mc-status" data-state={row.state}>
        <strong>{row.state === 'active' ? '可用于接续' : '已暂停引用'}</strong>
        <p>{explanation[row.state]}</p>
      </div>
      <dl className="mc-meta">
        <div><dt>原客户端</dt><dd>{reasons[row.reason] || (row.native === 'archived' ? '归档目录' : '本地历史快照')}</dd></div>
        <div><dt>工作台</dt><dd>{origin[row.local]}{row.changed_at && ' · ' + dateText(row.changed_at)}</dd></div>
        <div><dt>最后消息</dt><dd>{row.last_message ? dateText(row.last_message) : '无可见消息'}</dd></div>
        <div><dt>关联内容</dt><dd>{row.message_count} 条消息{impact && <> · {impact.memories} 条记忆 · {impact.shared + impact.handoffs} 份共享摘录或交接</>}</dd></div>
      </dl>
      {result.error && <p className="error-text" role="alert">{result.error} <button className="mc-link" onClick={refresh}>刷新</button></p>}
      {!pending && <div className="mc-row">
        <button className="secondary-button" disabled={!row.message_count || busy} onClick={() => setReading(true)}><BookOpen size={15} />查看原文</button>
        <button className="secondary-button" disabled={!impact?.memories || busy} onClick={() => onMemory(row)}>查看关联记忆</button>
      </div>}
      {pending ? <div className="mc-confirm" role="group" aria-label={purge ? '确认永久删除' : '确认移入回收站'}>
        <strong>{purge ? '永久删除这条会话的工作台副本？' : '移入工作台回收站？'}</strong>
        <p>「{row.title}」</p>
        {purge ? <>
          <p>将清理 {impact.messages} 条消息、{impact.exclusive} 条仅来自本会话的记忆，移除 {impact.shared} 份关联摘录和 {impact.handoffs} 份相关交接快照。此操作无法撤销。</p>
          <p>仍有其他来源的记忆、独立任务记录和既有备份会保留。原客户端不变。工作台保留会话 ID，防止下次同步重新导入。</p>
          <label>请输入「永久删除」确认
            <input autoFocus autoComplete="off" spellCheck={false} value={confirm} disabled={busy}
              aria-label="删除确认文字" onChange={e => setConfirm(e.target.value)} />
          </label>
        </> : <p>停止接续和引用，已有内容可恢复。此操作不会删除原客户端的聊天。</p>}
        <div className="mc-row">
          <button className="secondary-button" disabled={busy} onClick={() => { setPending(''); setConfirm(''); setError('') }}>取消</button>
          <button className="secondary-button mc-danger" disabled={busy || (purge && confirm !== '永久删除')}
            onClick={() => change(pending)}>{purge ? '确认永久删除' : '确认移入回收站'}</button>
        </div>
      </div> : <div className="memory-actions">
        {row.state === 'active' && <button className="secondary-button" disabled={busy} onClick={() => change('archive')}><Archive size={15} />本地归档</button>}
        {(removed || row.state === 'archived') && <button className="primary-button" disabled={busy}
          onClick={() => change('restore')}><ArchiveRestore size={15} />{localRestore ? '仅在工作台恢复' : removed && row.native === 'archived' ? '恢复到已归档' : removed && row.native === 'missing' ? '恢复到待核对' : '恢复会话'}</button>}
        {row.local === 'keep' && <button className="secondary-button" disabled={busy} onClick={() => change('follow')}><Unlink size={15} />重新跟随客户端</button>}
        <button className="danger-ghost" disabled={busy || (removed && !impact)} onClick={() => setPending(removed ? 'purge' : 'trash')}>
          <Trash2 size={15} />{removed ? '永久删除…' : '移入回收站'}</button>
      </div>}
      {error && <p className="error-text" role="alert">{error} <button className="mc-link" onClick={refresh}>刷新</button></p>}
      {!pending && <small>这里的操作只影响 AgentBridge，不会改动 Codex 或 Antigravity 中的原始聊天。</small>}
    </div>
    <footer className="history-source"><span title={row.cid}>会话 ID　{row.cid}</span></footer>
  </section>
}

function Sources({ summary, narrow, version, refresh, onMemory }) {
  const [params, setParams] = useState(blank)
  const [draft, setDraft] = useState('')
  const [id, select] = useState(null)
  const [notice, setNotice] = useState('')
  const { data, error } = useArchive('center', params, version)
  const selected = data?.rows.find(item => item.cid === id) || (!narrow && data?.rows[0])
  const counts = data?.counts || summary.visibility || {}

  function filter(fields) {
    select(null)
    setNotice('')
    setParams(p => ({ ...p, offset: 0, ...fields }))
  }
  useEffect(() => {
    if (draft === params.query) return
    const timer = setTimeout(() => filter({ query: draft }), 300)
    return () => clearTimeout(timer)
  }, [draft, params.query])
  function change(action) {
    const messages = { trash: '已移入回收站，可随时恢复', purge: '已清理工作台副本，不会再次导入',
      restore: '已恢复，请查看会话的当前状态', follow: '已重新跟随原客户端', archive: '已归档，停止自动引用' }
    setNotice(messages[action])
    select(null)
    if (data.rows.length === 1 && params.offset) setParams(p => ({ ...p, offset: p.offset - p.limit }))
    refresh()
  }
  return <>
    <div className="mc-states" role="group" aria-label="会话状态">
      {categories.map(([key, label, Icon]) => <button key={key} aria-pressed={params.state === key}
        data-state={key} onClick={() => filter({ state: key })}>
        <Icon size={17} /><span>{label}</span><strong>{counts[key] ?? 0}</strong>
      </button>)}
    </div>
    <form className="history-filters mc-filters" role="search" onSubmit={e => { e.preventDefault(); filter({ query: draft }) }}>
      <div><Search size={17} /><input type="search" value={draft} autoComplete="off" spellCheck={false}
        placeholder="搜索会话标题或原文" aria-label="搜索会话" onChange={e => setDraft(e.target.value)} /></div>
      <select value={params.project} aria-label="项目" onChange={e => filter({ project: e.target.value })}>
        <option value="">全部项目</option>
        {[...new Set([params.project, ...(data?.projects || [])].filter(Boolean))].map(p => <option key={p}>{p}</option>)}
      </select>
      <select value={params.host} aria-label="来源" onChange={e => filter({ host: e.target.value })}>
        <option value="">全部来源</option>
        {Object.entries(hostName).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
      </select>
      <button type="button" className="secondary-button" onClick={() => { setDraft(''); filter({ ...blank, state: params.state }) }}>
        <RotateCcw size={14}/>重置</button>
    </form>
    {notice && <p className="memory-notice" role="status"><Check size={15} /> {notice}</p>}
    {!data ? <HistoryState error={error} retry={refresh} /> : !data.rows.length ?
      <div className="history-state" role="status">
        <Inbox size={30} />
        <strong>{params.host || params.project || params.query ? '当前筛选下没有会话' : ({
          active: '暂无正常会话', archived: '暂无归档会话', trash: '回收站是空的', missing: '暂无待核对的来源',
        })[params.state]}</strong>
        <span>{explanation[params.state]}</span>
      </div> :
      <div className="history-panes" data-reading={!!selected}>
        <section className="history-results" aria-label="会话来源列表">
          <div className="history-results-title"><strong>会话来源</strong><span>{data.total} 个会话</span></div>
          <div className="history-scroll" key={params.state + params.offset}>
            {data.rows.map(row => <button key={row.cid} className="history-row" onClick={() => select(row.cid)}
              aria-current={selected?.cid === row.cid ? 'true' : undefined}>
              <span className="history-row-meta"><span>{row.project}</span><time>{row.last_message && dateText(row.last_message).slice(5)}</time></span>
              <strong title={row.title}>{row.title}</strong>
              <small>{hostName[row.host]} · {row.message_count} 条消息{row.local !== 'follow' && ' · ' + origin[row.local]}</small>
            </button>)}
          </div>
          {data.total > params.limit && <Pages total={data.total} offset={params.offset} size={params.limit} onPage={offset => filter({ offset })} />}
        </section>
        {selected && <Conversation key={selected.cid + ':' + selected.revision} row={{...selected, snapshot: data.snapshot}}
          refresh={refresh} onBack={() => select(null)} onMemory={onMemory} query={params.query} onChange={change} />}
      </div>}
  </>
}

const noteLayers = { global: '全局偏好', knowledge: '项目知识', decision: '项目决策', state: '当前状态' }
const noteStates = { expired: '已过期', retired: '已停用', superseded: '已替换' }

function Notes({ version, onProjects, refresh }) {
  const { data, error } = useArchive('center', { action: 'notes' }, version)
  const [project, setProject] = useState('')
  const [query, setQuery] = useState('')
  if (!data) return <HistoryState error={error} retry={refresh} />
  const rows = data.items.filter(row => (!project || row.layer === 'global' || row.project_id === project)
    && row.text.toLowerCase().includes(query.trim().toLowerCase()))
  const open = id => onProjects({ projectId: id, panel: 'memory' })
  return <>
    <div className="mc-note-filter"><span>手工填写的档案和偏好独立保存。归档或删除聊天不会改动这些内容。</span></div>
    <div className="history-filters mc-filters mc-notes-filters">
      <div><Search size={17} /><input type="search" aria-label="搜索手工记忆" value={query} placeholder="搜索手工记忆"
        autoComplete="off" onChange={e => setQuery(e.target.value)} /></div>
      <select value={project} aria-label="项目" onChange={e => setProject(e.target.value)}>
        <option value="">全部项目</option>{data.projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
      </select>
      <button className="secondary-button" onClick={() => open(project || data.projects[0]?.id)}>
        <FolderOpen size={15} />前往项目中心</button>
    </div>
    {!rows.length ? <div className="history-state" role="status">
      <strong>暂无匹配的手工记忆</strong><span>在项目中心的「项目记忆」中可添加、编辑或停用记录。</span>
    </div> : <div className="history-scroll mc-notes">
      {rows.map(row => <article key={row.key}>
        <div className="mc-row"><strong>{row.layer === 'global' ? '全部项目' : row.project}</strong>
          <small>{row.kind || noteLayers[row.layer]} · {dateText(row.updated_at)}</small>
          <span className="mc-badge" data-state={row.status === 'active' && !row.conflicts.length ? 'active' : 'missing'}>
            {noteStates[row.status] || (row.conflicts.length ? '冲突待核对' : '可按需引用')}
          </span>
          <button className="mc-link" onClick={() => open(project || row.project_id)}>管理记录</button>
        </div><p>{row.text}</p>
      </article>)}
    </div>}
  </>
}

export default function MemoryCenter({ onBack, onProjects, onSetup }) {
  const [view, setView] = useState('sources')
  const [source, setSource] = useState(null)
  const [version, setVersion] = useState(0)
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 900px)').matches)
  const { data: summary, latest, error } = useArchive('summary', {}, version)
  useEffect(() => {
    const media = window.matchMedia('(max-width: 900px)')
    const update = () => setNarrow(media.matches)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])
  function refresh() { setVersion(n => n + 1) }
  useVisibilityRefresh(summary, latest, refresh)
  function memory(row) { setSource(row); setView('memories') }
  return <section className="history-page mc-page">
    <header className="page-header">
      <button className="icon-button" title="返回对话" onClick={onBack}><ArrowLeft size={18} /></button>
      <div className="page-title"><h1>记忆管理中心</h1><small>管理本地副本，原客户端不变</small></div>
      {summary && <HistorySync summary={summary} latest={latest} error={error} onRefresh={refresh} />}
      <button className="icon-button" title="刷新记忆管理中心" onClick={refresh}><RefreshCw size={16} /></button>
    </header>
    <nav className="history-tabs" aria-label="记忆管理">
      {[['sources', '会话管理'], ['memories', '提取的记忆'], ['notes', '手工记忆']].map(([key, label]) =>
        <button key={key} aria-pressed={view === key} onClick={() => { setView(key); setSource(null) }}>{label}</button>)}
    </nav>
    {view === 'notes' ? <Notes version={version} onProjects={onProjects} refresh={refresh} /> :
      !summary && error ? <div className="history-state" role="alert"><strong>{error}</strong>
        <div className="mc-row"><button className="secondary-button" onClick={refresh}>重试</button>
          <button className="primary-button" onClick={onSetup}>设置历史同步</button></div>
      </div> : view === 'memories' ?
        <ProjectMemory key={source?.cid ?? 'all'} manage narrow={narrow} version={version} sourceRow={source} clearSource={() => setSource(null)} /> :
        <Sources summary={summary || {}} version={version} refresh={refresh} narrow={narrow} onMemory={memory} />}
  </section>
}
