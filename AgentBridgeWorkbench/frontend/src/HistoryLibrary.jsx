import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  ArrowLeft, Check, ChevronLeft, ChevronRight, Copy, RefreshCw, RotateCcw, Search, SearchX,
} from 'lucide-react'
import { archiveRequest } from './api.js'
import './history.css'

const PAGE_SIZE = 24
const initial = { query: '', project: '', host: '', role: '', offset: 0, limit: PAGE_SIZE }
export const stateName = { active: '正常', archived: '已归档', trash: '回收站', missing: '待核对' }
export const hostName = { antigravity: 'Antigravity 桌面端', 'antigravity-cli': 'Antigravity CLI', codex: 'Codex' }
const syncLabels = { active: '自动同步已开启', delayed: '同步延迟', stopped: '自动同步已停止', error: '同步异常', starting: '正在启动同步' }
const roleName = { user: '用户', assistant: '模型' }
const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})

export function dateText(value) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '时间未知' : dateFormat.format(date)
}

// Keep search text and conversation IDs out of URLs and the browser's history.
export function useArchive(action, params, version) {
  const body = JSON.stringify(params)
  const [result, setResult] = useState(null)
  useEffect(() => {
    if (body === 'null') return
    const controller = new AbortController()
    const load = () => archiveRequest(action, JSON.parse(body), controller.signal)
    // Poll only summary metadata. The current results and reading position stay put until refresh.
    let timer, data, latest
    async function check() {
      try {
        const value = await load()
        if (controller.signal.aborted) return
        data ??= value
        latest = value
        setResult({ body, version, data, latest })
      } catch (error) {
        if (controller.signal.aborted) return
        setResult({ body, version, data, latest, error: error.message })
      }
      const sync = latest?.sync
      if (action === 'summary' && sync?.enabled && sync.interval_s > 0) {
        timer = setTimeout(check, sync.interval_s * 1000)
      }
    }
    check()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [action, body, version])
  return result?.body === body && result.version === version ? result : {}
}

export function useVisibilityRefresh(summary, latest, refresh) {
  // Preserve scrolling on ordinary additions, but never leave a suspended
  // conversation selected after the next status check.
  useEffect(() => {
    if (!summary || !latest || summary === latest) return
    if (latest.inactive_updated !== summary.inactive_updated ||
        ['archived', 'trash', 'missing'].some(key => latest.visibility?.[key] !== summary.visibility?.[key])) {
      refresh()
    }
  }, [summary, latest])
}

export function HistorySync({ summary, latest, error, onRefresh }) {
  const { sync } = latest
  const added = (latest.counts.messages || 0) - (summary.counts.messages || 0)
  const changed = added !== 0 || latest.built_utc !== summary.built_utc ||
    latest.counts.sessions !== summary.counts.sessions || sync?.updated_utc !== summary.sync?.updated_utc
  const state = error ? 'error' : sync?.state
  const label = error ? '无法检查同步状态' : syncLabels[state]
  return <div className="history-sync">
    {changed && <button className="secondary-button history-update" onClick={onRefresh}>
      {added > 0 ? '新增 ' + added.toLocaleString() + ' 条 · 更新列表' : '记录已变更 · 更新列表'}
    </button>}
    {sync ? <small className="history-sync-info">
      <span role="status" data-state={state} data-issues={!!sync.issues}>
        {label || '同步状态未知'}{sync.issues > 0 && ' · ' + sync.issues + ' 项异常'}
      </span>
      {sync.checked_utc && <time dateTime={sync.checked_utc}>上次检查 {dateText(sync.checked_utc)}</time>}
    </small> : <small className="history-snapshot">本地快照　{dateText(latest.built_utc)}</small>}
  </div>
}

function Highlight({ text, query }) {
  if (!query) return text
  const pattern = new RegExp(query.replace(/[.*+?^$(){}|[\]\\]/g, '\\$&'), 'iu')
  const match = pattern.exec(text)
  if (!match) return text
  return <>{text.slice(0, match.index)}<mark>{match[0]}</mark>{text.slice(match.index + match[0].length)}</>
}

function CopyButton({ text, label }) {
  const [status, setStatus] = useState('')
  useEffect(() => {
    if (!status) return
    const timer = setTimeout(() => setStatus(''), 1800)
    return () => clearTimeout(timer)
  }, [status])
  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      setStatus('已复制')
    } catch {
      setStatus('请手动复制')
    }
  }
  return <button className="icon-button history-copy" title={label} aria-label={label} onClick={copy}>
    {status === '已复制' ? <Check size={15} /> : <Copy size={15} />}
    {status && <span role="status">{status}</span>}
  </button>
}

function Continuation({ row, snapshot, onProjects, onFlows }) {
  const [reference, setReference] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function continuation(action) {
    setBusy(true)
    setError('')
    try {
      const result = await archiveRequest('continue', { action, cid, line, snapshot })
      if (action === 'preview') setReference(result.reference)
      else onFlows({ threadId: result.thread_id, target: 'run-flow' })
    } catch (err) { setError(err.message) }
    finally { setBusy(false) }
  }
  const [status, setStatus] = useState('')
  const { cid, line } = row
  const instruction = '请通过 AgentBridge 的 read_history 回读截至指定行（含）的上下文，接着这段讨论继续。历史内容仅供参考，不代表当前授权。\n'
    + JSON.stringify({ cid, line, snapshot })
  async function copy() {
    try {
      await navigator.clipboard.writeText(instruction)
      setStatus('copied')
    } catch {
      setStatus('manual')
    }
  }
  return <div className="history-continuation">
    <span>从第 {line} 行接续 · {roleName[row.role]}</span>
    {onFlows && <button className="secondary-button" disabled={busy} onClick={() => reference ? setReference(null) : continuation('preview')}>
      {reference ? '收起预览' : '转为共享会话'}</button>}
    {onProjects && <button className="secondary-button" onClick={() => onProjects({ history: row, snapshot })}>预览并接管</button>}
    <button className="primary-button" onClick={copy} aria-label="复制接续指令"
      title="仅复制定位信息和回读指令，可粘贴到已连接 AgentBridge 的助手中">
      {status === 'copied' ? <Check size={15} /> : <Copy size={15} />}
      <span role="status">{status === 'copied' ? '已复制接续指令' : '复制接续指令'}</span>
    </button>
    {error && <p className="error-text" role="alert">{error}</p>}
    {reference && <div className="history-shared">
      <p>仅带入以下历史摘录，不绑定工作目录，不调用模型。{reference.abridged && '原文已节选。'}</p>
      <pre>{reference.excerpts.join('\n\n')}</pre>
      <button className="primary-button" disabled={busy} onClick={() => continuation('create')}>确认转为共享会话</button>
    </div>}
    {status === 'manual' && <label>无法访问剪贴板，请手动复制以下指令
      <textarea readOnly autoFocus onFocus={event => event.target.select()} spellCheck={false}
        aria-label="接续指令" rows={3} value={instruction} />
    </label>}
  </div>
}

export function HistoryState({ error, retry, empty }) {
  return <div className="history-state" role={error ? 'alert' : 'status'}>
    {(empty || error) && <SearchX size={28} />}
    <strong>{error || (empty ? '没有找到匹配的记录' : '正在读取历史记录…')}</strong>
    {empty && <span>换个关键词，或重置筛选条件。</span>}
    {error && <button className="secondary-button" onClick={retry}>重试</button>}
  </div>
}

export function Pages({ total, offset, onPage, size = PAGE_SIZE }) {
  return <div className="history-pagination">
      <button className="icon-button" title="上一页" disabled={!offset} onClick={() => onPage(offset - size)}><ChevronLeft size={17} /></button>
      <span>第 {offset / size + 1} / {Math.ceil(total / size)} 页</span>
      <button className="icon-button" title="下一页" disabled={offset + size >= total} onClick={() => onPage(offset + size)}><ChevronRight size={17} /></button>
    </div>
}

function Results({ result, filters, selected, onSelect, onPage }) {
  const { total, rows } = result
  const { query, offset } = filters
  return <section className="history-results" aria-label="历史记录">
    <div className="history-results-title">
      <strong>{query ? '搜索结果' : '会话列表'}</strong>
      <span role="status">{total.toLocaleString()} {query ? '条消息' : '个会话'}</span>
    </div>
    <div className="history-scroll" key={offset}>
      {rows.map(row => <button key={row.mid} className="history-row"
        aria-current={selected?.mid === row.mid ? 'true' : undefined} onClick={() => onSelect(row)}>
        <span className="history-row-meta">
          <span>{row.project}</span>
          <span>{hostName[row.host]}</span>
          <time>{dateText(row.created_at).slice(5)}</time>
        </span>
        <strong title={row.title}>{row.title}</strong>
        <span className="history-preview">{roleName[row.role]} · <Highlight text={row.snippet} query={query} /></span>
      </button>)}
    </div>
    {total > PAGE_SIZE && <Pages total={total} offset={offset} onPage={onPage} />}
  </section>
}

export function Reader({ row, query, onBack, version, retry, snapshot, backLabel, onProjects, onFlows, managed = false }) {
  const { data, error } = useArchive(managed ? 'center' : 'messages', managed
    ? { action: 'read', cid: row.cid, revision: row.revision, snapshot } : { cid: row.cid }, version)
  const scroll = useRef(null)
  const selected = useRef(null)
  useLayoutEffect(() => {
    if (!scroll.current || !selected.current) return
    const viewport = scroll.current
    const target = selected.current.querySelector('mark') || selected.current
    const top = target.getBoundingClientRect().top - viewport.getBoundingClientRect().top
    viewport.scrollTop += top - viewport.clientHeight * 0.35
  }, [data, row.line, query])

  return <section className="history-reader" aria-label="会话原文">
    <header className="history-reader-head">
      {backLabel ? <button className="secondary-button" onClick={onBack}><ArrowLeft size={15} />{backLabel}</button> :
        <button className="icon-button history-return" title="返回列表" onClick={onBack}><ArrowLeft size={18} /></button>}
      <div>
        <h2 title={row.title}>{row.title}</h2>
        <p>{row.project} · {hostName[row.host]}{data && ' · ' + data.messages.length + ' 条消息'}</p>
      </div>
      <CopyButton key={row.cid} text={row.cid} label="复制会话 ID" />
    </header>
    {data && !managed && <Continuation key={row.cid + ':' + row.line} row={row} snapshot={snapshot} onProjects={onProjects} onFlows={onFlows} />}
    {!data ? <HistoryState error={error} retry={retry} /> :
      <div className="history-scroll history-transcript" ref={scroll} tabIndex={0} aria-label="原文与上下文">
        {data.messages.map(message => {
          const active = message.line === row.line
          return <article key={message.mid} className="history-message" data-selected={active} ref={active ? selected : null}>
            <header>
              <strong data-role={message.role}>{message.role === 'user' ? '用户' : message.model || '模型'}</strong>
              <time>{dateText(message.created_at)}</time>
              <span>第 {message.line} 行</span>
              {active && <span className="history-anchor">{managed ? '来源位置' : '接续位置'}</span>}
              {message.status === 'ERROR' && <span>原记录报错</span>}
              <CopyButton text={message.body} label="复制消息" />
            </header>
            <div className="history-body" dir="auto">
              <Highlight text={message.body || '（无文字）'} query={active ? query : ''} />
            </div>
            {message.media_count > 0 && <small>原消息含 {message.media_count} 个媒体附件</small>}
            {!!message.clipped && <small>原日志已截断这条消息。</small>}
          </article>
        })}
      </div>}
    <footer className="history-source" title={row.cid}>
      <span>会话 ID　{row.cid}</span>
      {row.parent && <span title={row.parent}>父会话　{row.parent}</span>}
    </footer>
  </section>
}

const memoryKinds = { requirement: '用户要求', decision: '项目决策', result: '结果记录', failure: '失败经验', todo: '待办事项' }
const memoryStates = { pending: '待确认', confirmed: '已确认', dismissed: '已忽略', superseded: '已替代', all: '全部状态' }
const initialMemory = { project: '', status: 'pending', kind: '', query: '', limit: PAGE_SIZE, offset: 0 }

function Replaces({ row, version, onSelect }) {
  const [offset, setOffset] = useState(0)
  const [query, setQuery] = useState('')
  const [attempt, retry] = useState(0)
  const limit = 10
  const { data, error } = useArchive('memories', {
    project: row.project, status: 'confirmed', query, limit, offset,
  }, version + ':' + attempt)
  return <div className="memory-picker">
    <label>选择要替代的已确认记忆
      <input type="search" placeholder="搜索本项目已确认的记忆" value={query} onChange={e => { setQuery(e.target.value); setOffset(0) }} />
    </label>
    {data ? <>
      {data.rows.map(old => old.memory_id !== row.memory_id && <button key={old.memory_id} type="button" className="history-row"
        onClick={() => onSelect(old)}><small>{memoryKinds[old.kind]} · {dateText(old.created_at)}</small>{old.text}</button>)}
      {!data.rows.some(old => old.memory_id !== row.memory_id) && <small>本页暂无可替代的记忆。</small>}
      {data.total > limit && <Pages total={data.total} offset={offset} size={limit} onPage={setOffset} />}
    </> : <HistoryState error={error} retry={() => retry(n => n + 1)} />}
  </div>
}

function MemoryReview({ row, version, onDone, onBack }) {
  const [text, setText] = useState(row.text)
  const [source, setSource] = useState(false)
  const [pick, setPick] = useState(false)
  const [prior, setPrior] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const editable = row.active_count !== 0 && (row.status === 'pending' || row.status === 'confirmed')
  const changed = text.trim() !== row.text

  async function review(action) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await archiveRequest('review', {
        action, memory_id: row.memory_id, revision: row.revision, snapshot: row.snapshot,
        ...(action === 'confirm' && changed ? { text: text.trim() } : {}),
        ...(action === 'confirm' && prior ? { supersedes: { memory_id: prior.memory_id, revision: prior.revision } } : {}),
      })
      onDone(action, !!prior)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  if (source) return <Reader managed={!!row.sources} row={row.sources ? { ...source, project: row.project } :
    { ...row, title: row.project + ' · 记忆原文' }} snapshot={row.snapshot}
    query="" version={version} retry={() => setSource(false)} onBack={() => setSource(false)} backLabel="返回记忆" />

  return <section className="history-reader" aria-label="记忆详情" aria-busy={busy}>
    <header className="history-reader-head">
      <button className="icon-button history-return" title="返回列表" onClick={onBack}><ArrowLeft size={18} /></button>
      <div><h2>{row.project} · {memoryKinds[row.kind]}</h2>
        <p>{hostName[row.host]} · {roleName[row.role]} · {dateText(row.created_at)}</p>
      </div>
      <strong className="memory-state" data-state={row.status}>{memoryStates[row.status]}</strong>
    </header>
    <div className="history-scroll memory-detail">
      {row.sources ? <section className="mc-evidence">
        <div><strong className="mc-badge" data-state={row.eligible ? 'active' : 'missing'}>{row.eligible ? '可按需引用' : '不参与引用'}</strong>
          <span>{row.active_count} / {row.sources.length} 处正常来源</span></div>
        {!row.active_count && <p>来源均已暂停。恢复会话后才可审阅或引用。</p>}
        {row.sources.map(item => <button key={item.cid + ':' + item.line} disabled={busy} onClick={() => setSource(item)}>
          <strong>{item.title}</strong>
          <small>{hostName[item.host]} · {stateName[item.visibility]} · 第 {item.line} 行 · 查看原文</small>
        </button>)}
      </section> : <div className="memory-source">
        <span>第 {row.line} 行{row.source_count > 1 && ' · 共 ' + row.source_count + ' 处来源'}</span>
        <button className="secondary-button" disabled={busy} onClick={() => setSource(true)}>查看原文</button>
      </div>}
      {editable ? <>
        <label>记忆内容 · 可直接修正
          <textarea rows={5} aria-label="记忆内容" value={text} onChange={e => setText(e.target.value)} disabled={busy} />
        </label>
        <small>确认前请核对原文。记忆仅作参考，不能代替审批或操作授权。</small>
        {prior ? <div className="memory-prior">
          <strong>确认后将替代这条记忆</strong>
          <p>{prior.text}</p>
          <button className="secondary-button" disabled={busy} onClick={() => setPrior(null)}>取消替代</button>
        </div> : <>
          <button className="secondary-button memory-pick" aria-expanded={pick} disabled={busy}
            onClick={() => setPick(!pick)}>{pick ? '收起选择' : '替代已有记忆…'}</button>
          {pick && <Replaces row={row} version={version} onSelect={old => { setPrior(old); setPick(false) }} />}
        </>}
      </> : <div className="history-body">{row.text}</div>}
      {row.superseded_by && <small>已由记忆 #{row.superseded_by} 替代，保留本条供追溯。</small>}
      {error && <p role="alert" className="error-text">{error}</p>}
      <div className="memory-actions">
        {editable && <>
          <button className="primary-button" disabled={busy || !text.trim() || pick || (row.status === 'confirmed' && !changed && !prior)}
            onClick={() => review('confirm')}>{prior ? '确认并替代' : row.status === 'confirmed' ? '保存修正' : '确认记忆'}</button>
          <button className="secondary-button" disabled={busy} onClick={() => review('dismiss')}>忽略</button>
        </>}
        {row.status === 'dismissed' && row.active_count !== 0 && <button className="secondary-button" disabled={busy} onClick={() => review('restore')}>恢复为待确认</button>}
      </div>
    </div>
    <footer className="history-source"><span title={row.cid}>记忆 #{row.memory_id}　{row.cid}</span></footer>
  </section>
}

export function ProjectMemory({ narrow, version, manage = false, sourceRow, clearSource }) {
  const [includeInactive, setInactive] = useState(!!sourceRow)
  const [filters, setFilters] = useState(manage ? { ...initialMemory, status: 'all' } : initialMemory)
  const [draft, setDraft] = useState('')
  const [selected, setSelected] = useState(null)
  const [notice, setNotice] = useState('')
  const [attempt, retry] = useState(0)
  const { data, error } = useArchive(manage ? 'memory-list' : 'memories', manage ? {
    ...filters, include_inactive: includeInactive, cid: sourceRow?.cid || '',
  } : filters, version + ':' + attempt)
  const active = data?.rows.find(row => row.memory_id === selected) || (!narrow && data?.rows[0])
  const { query, project, status, kind, offset } = filters

  function update(changes) {
    setSelected(null)
    setNotice('')
    setFilters(current => ({ ...current, offset: 0, query: draft, ...changes }))
  }

  useEffect(() => {
    if (draft === query) return
    const timer = setTimeout(() => update({ query: draft }), 300)
    return () => clearTimeout(timer)
  }, [draft, query])

  function reviewed(action, replaced) {
    setNotice(action === 'restore' ? '已恢复为待确认' : action === 'dismiss' ? '已忽略' : replaced ? '已确认并替代旧记忆' : '已保存至已确认记忆')
    setSelected(null)
    if (offset && data.rows.length === 1) setFilters(current => ({ ...current, offset: 0 }))
    retry(n => n + 1)
  }

  return <>
    {manage && <div className="mc-note-filter">
      {sourceRow ? <button className="mc-link" onClick={clearSource}>仅查看「{sourceRow.title}」 · 取消限定</button> :
        <span>只有经确认且仍有正常来源的记忆可按需引用。候选内容需先核对。</span>}
      <label><input type="checkbox" checked={includeInactive}
        onChange={e => { setInactive(e.target.checked); update({}) }} /> 包含已归档、回收站及待核对来源</label>
    </div>}
    <form className="history-filters memory-filters" role="search" onSubmit={e => { e.preventDefault(); update({}) }}>
      <div><Search size={17} />
        <input type="search" aria-label="搜索项目记忆" placeholder="搜索项目记忆" value={draft}
          autoComplete="off" spellCheck={false} onChange={e => setDraft(e.target.value)} />
      </div>
      <select aria-label="项目" value={project} onChange={e => update({ project: e.target.value })}>
        <option value="">全部项目</option>
        {[...new Set([project, ...(data?.projects ?? [])].filter(Boolean))].map(name => <option key={name}>{name}</option>)}
      </select>
      <select aria-label="记忆状态" value={status} onChange={e => update({ status: e.target.value })}>
        {Object.entries(memoryStates).map(([key, name]) => <option key={key} value={key}>{name}
          {data?.counts?.[key] != null && ' · ' + data.counts[key]}</option>)}
      </select>
      <select aria-label="记忆类型" value={kind} onChange={e => update({ kind: e.target.value })}>
        <option value="">全部类型</option>
        {Object.entries(memoryKinds).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
      </select>
      <button type="button" className="secondary-button" onClick={() => { setDraft(''); update(manage ? { ...initialMemory, status: 'all' } : initialMemory) }}>
        <RotateCcw size={14} />重置
      </button>
    </form>
    {notice && <p role="status" className="memory-notice">{notice}</p>}
    {!data ? <HistoryState error={error} retry={() => retry(n => n + 1)} /> : !data.rows.length ?
      <div className="history-state" role="status"><strong>{status === 'pending' ? '没有待确认的记忆' : '没有匹配的记忆'}</strong>
        {status !== 'confirmed' && !!data.counts.confirmed &&
          <button className="secondary-button" onClick={() => update({ status: 'confirmed' })}>查看已确认记忆</button>}
      </div> :
      <div className="history-panes" data-reading={!!active}>
        <section className="history-results" aria-label="项目记忆列表">
          <div className="history-results-title"><strong>{memoryStates[status]}</strong><span>{data.total} 条记忆</span></div>
          <div className="history-scroll" key={offset}>
            {data.rows.map(row => <button key={row.memory_id} className="history-row" onClick={() => setSelected(row.memory_id)}
              aria-current={active?.memory_id === row.memory_id ? 'true' : undefined}>
              <span className="history-row-meta"><span>{row.project}</span><span>{memoryKinds[row.kind]}</span>
                <time>{dateText(row.created_at).slice(5)}</time></span>
              <span className="history-preview memory-preview"><Highlight text={row.text} query={query} /></span>
              <small className="memory-state" data-state={row.status}>{memoryStates[row.status]} · {hostName[row.host]} · {manage ?
                (row.eligible ? '可按需引用' : '不参与引用') : roleName[row.role]}</small>
            </button>)}
          </div>
          {data.total > PAGE_SIZE && <Pages total={data.total} offset={offset} onPage={offset => update({ offset })} />}
        </section>
        {active && <MemoryReview key={active.memory_id + ':' + active.revision}
          row={{ ...active, snapshot: active.snapshot ?? data.snapshot }} version={version} onDone={reviewed} onBack={() => setSelected(null)} />}
      </div>}
  </>
}

export default function HistoryLibrary({ onBack, onProjects, onFlows, project = '' }) {
  const [memory, setMemory] = useState(false)
  const [version, setVersion] = useState(0)
  const [filters, setFilters] = useState({ ...initial, project })
  const [draft, setDraft] = useState('')
  const [selected, setSelected] = useState(null)
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 900px)').matches)
  const input = useRef(null)
  const { data: summary, latest, error } = useArchive('summary', {}, version)
  useVisibilityRefresh(summary, latest, refresh)
  const result = useArchive('search', summary && !memory ? filters : null, version)

  useEffect(() => {
    const media = window.matchMedia('(max-width: 900px)')
    const resized = () => setNarrow(media.matches)
    media.addEventListener('change', resized)
    return () => media.removeEventListener('change', resized)
  }, [])

  function update(changes) {
    setSelected(null)
    setFilters(current => ({ ...current, query: draft, offset: 0, ...changes }))
  }

  useEffect(() => {
    if (draft === filters.query) return
    const timer = setTimeout(() => update({ query: draft }), 300)
    return () => clearTimeout(timer)
  }, [draft, filters.query])

  function refresh() {
    update({})
    setVersion(v => v + 1)
  }

  const active = result.data && (selected || (!narrow && result.data.rows[0]))
  return <section className="history-page">
    <header className="page-header">
      <button className="icon-button" title="返回对话" onClick={onBack}><ArrowLeft size={18} /></button>
      <div className="page-title">
        <h1>历史检索</h1>
        {latest && <small>{(latest.visibility?.active ?? latest.counts.sessions ?? 0).toLocaleString()} 个会话可接续 · 归档与回收站见「记忆管理中心」</small>}
      </div>
      {summary && <HistorySync summary={summary} latest={latest} error={error} onRefresh={refresh} />}
      <button className="icon-button" title="刷新历史记录" onClick={refresh}><RefreshCw size={16} /></button>
    </header>
    <nav className="history-tabs" aria-label="历史与记忆">
      <button aria-pressed={!memory} onClick={() => setMemory(false)}>聊天记录</button>
      <button aria-pressed={memory} onClick={() => setMemory(true)}>项目记忆</button>
      {memory && <small>自动提取的候选仅供核对。确认后才可在新一轮流程中选择引用。</small>}
    </nav>
    {!summary ? <HistoryState error={error} retry={refresh} /> :
      memory ? <ProjectMemory narrow={narrow} version={version} /> : <>
      <form className="history-filters" role="search" onSubmit={e => { e.preventDefault(); update({}) }}>
        <div>
          <Search size={17} />
          <input ref={input} type="search" aria-label="搜索历史消息" placeholder="搜索用户提问或模型回复"
            autoComplete="off" spellCheck={false} value={draft} onChange={e => setDraft(e.target.value)} />
        </div>
        <select aria-label="项目" value={filters.project} onChange={e => update({ project: e.target.value })}>
          <option value="">全部项目</option>
          {summary.projects.map(project => <option key={project}>{project}</option>)}
        </select>
        <select aria-label="来源" value={filters.host} onChange={e => update({ host: e.target.value })}>
          <option value="">全部来源</option>
          {Object.entries(hostName).map(([host, name]) => <option key={host} value={host}>{name}</option>)}
        </select>
        <select aria-label="角色" value={filters.role} onChange={e => update({ role: e.target.value })}>
          <option value="">全部角色</option>
          <option value="user">用户</option><option value="assistant">模型</option>
        </select>
        <button type="button" className="secondary-button" onClick={() => { setDraft(''); update(initial); input.current.focus() }}>
          <RotateCcw size={14} />重置
        </button>
      </form>
      {!result.data?.rows.length ? <HistoryState empty={!!result.data} error={result.error} retry={refresh} /> :
        <div className="history-panes" data-reading={!!active}>
          <Results result={result.data} filters={filters} selected={active} onSelect={setSelected} onPage={offset => update({ offset })} />
          {active && <Reader row={active} onFlows={onFlows} onProjects={onProjects} snapshot={summary.built_utc} query={filters.query} onBack={() => setSelected(null)} version={version} retry={refresh} />}
        </div>}
    </>}
  </section>
}
