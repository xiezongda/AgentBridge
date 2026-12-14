import { useEffect, useState } from 'react'
import { BookOpen, Check, CirclePlus, Pencil, Search, Star, X } from 'lucide-react'
import { api } from './api.js'
import './projects.css'

const layers = { global: '全局偏好', knowledge: '项目知识', decision: '项目决策', state: '当前进展', history: '历史消息' }
const states = { expired: '已过期', retired: '已停用', superseded: '已替换' }
const emptyFilters = { query: '', since: '', until: '', host: '', include_history: false, history_limit: '20', budget_chars: '6000' }
const blankNote = { layer: 'knowledge', text: '', pinned: false, expires_at: '' }

export function contextSelection(value) {
  if (!value?.keys?.length) return undefined
  return {
    ...value.preview.selection,
    items: value.preview.rows.filter(row => value.keys.includes(row.key)).map(({ key, revision }) => ({ key, revision })),
  }
}

function localTime(iso) {
  if (!iso) return ''
  const date = new Date(iso)
  return new Date(+date - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function NoteEditor({ row, busy, onSave, onCancel }) {
  const [note, setNote] = useState(() => ({
    ...blankNote, layer: row.layer, text: row.text, pinned: row.pinned, expires_at: localTime(row.expires_at),
  }))
  const set = patch => setNote(old => ({ ...old, ...patch }))
  return <section className="pc-box pc-inset" aria-label="编辑记忆">
    <div className="pc-grid">
      <label>记忆层级<select value={note.layer} disabled={!!row.key} onChange={e => set({ layer: e.target.value })}>
        {Object.entries(layers).filter(([key]) => key !== 'history').map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      <label>失效时间（本地，可留空）<input type="datetime-local" value={note.expires_at} onChange={e => set({ expires_at: e.target.value })} /></label>
    </div>
    {row.replace && <p className="pc-warning">保存后，原条目将标为已替换。</p>}
    {note.layer === 'global' && <p className="pc-warning">这条偏好会出现在所有项目的候选列表中。请勿填写项目私有信息。</p>}
    <label>记忆内容（单行，最多 600 字）<textarea rows={3} value={note.text} onChange={e => set({ text: e.target.value })} /></label>
    <div className="pc-row">
      <label className="pc-check"><input type="checkbox" checked={note.pinned} onChange={e => set({ pinned: e.target.checked })} />置顶</label>
      <button type="button" className="secondary-button" disabled={busy} onClick={onCancel}>取消</button>
      <button type="button" className="primary-button" disabled={busy || !note.text.trim()} onClick={() => onSave({
        action: 'save', ...note, expires_at: note.expires_at ? new Date(note.expires_at).toISOString() : '',
        ...(row.replace ? { supersedes: { key: row.key, revision: row.revision } } : row.key ? { key: row.key, revision: row.revision } : {}),
      })}>{row.replace ? '确认替换' : '保存记忆'}</button>
    </div>
  </section>
}

export default function ProjectContext({ projectId, userInput = '', value, onChange, manage = false, disabled = false }) {
  const [filters, setFilters] = useState(value?.filters ?? emptyFilters)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [editor, setEditor] = useState(null)
  const [source, setSource] = useState(null)
  const busy = disabled || pending
  const { preview, keys = [] } = value ?? {}
  const rows = preview?.rows ?? []
  const chosen = rows.filter(row => keys.includes(row.key))
  const chars = chosen.reduce((sum, row) => sum + row.cost_chars, 0)
  const tokens = chosen.reduce((sum, row) => sum + row.tokens, 0)
  function filter(patch) {
    setFilters(current => ({ ...current, ...patch }))
    onChange(null)
    setSource(null)
    setError('')
  }

  async function run(action, signal) {
    setPending(true)
    setError('')
    try {
      const call = body => api.projectAction(projectId, 'context', body, signal)
      if (action?.action === 'read') {
        const result = await call(action)
        setSource({ ...result, key: action.key })
        return
      }
      if (action) {
        await call(action)
        setEditor(null)
      }
      onChange(null)
      setSource(null)
      const result = await call({
        action: 'preview', user_input: userInput, query: filters.query.trim(),
        budget_chars: Number(filters.budget_chars), include_history: filters.include_history,
        ...(filters.include_history ? { history_limit: Number(filters.history_limit) } : {}),
        ...(filters.host ? { hosts: [filters.host] } : {}),
        ...(filters.since ? { since: new Date(filters.since).toISOString() } : {}),
        ...(filters.until ? { until: new Date(filters.until).toISOString() } : {}),
      })
      if (!signal?.aborted) onChange({ preview: result, keys: result.rows.filter(r => r.selected).map(r => r.key), filters })
    } catch (err) {
      if (!signal?.aborted) setError(err.message)
    } finally {
      if (!signal?.aborted) setPending(false)
    }
  }

  useEffect(() => {
    if (!manage || value) return
    const controller = new AbortController()
    run(null, controller.signal)
    return () => controller.abort()
  }, [projectId])

  function toggle(row) {
    const next = keys.includes(row.key) ? keys.filter(k => k !== row.key) : [...keys, row.key]
    onChange({ ...value, keys: next })
  }

  return <div className="pc-context">
    <div className="pc-row">
      <strong>本轮上下文</strong>
      {preview ? <span className="pc-badge" role="status">{keys.length} 条 · {chars} / {preview.budget_chars} 字符 · 约 {tokens} tokens</span>
        : <small>预览后可逐条选择，默认不发送。</small>}
      {manage && !editor && <button type="button" className="secondary-button pc-right" disabled={busy} onClick={() => setEditor(blankNote)}><CirclePlus size={15} />添加记忆</button>}
    </div>
    {editor && <NoteEditor key={editor.key + String(editor.replace)} row={editor} busy={busy} onSave={run} onCancel={() => setEditor(null)} />}
    <div className="pc-query" onKeyDown={event => {
      if (event.key === 'Enter' && event.target.tagName === 'INPUT' && !event.nativeEvent.isComposing) {
        event.preventDefault()
        if (!busy && Number(filters.budget_chars) > 0) run()
      }
    }}>
      <label>筛选上下文<input type="search" aria-label="筛选上下文" value={filters.query} placeholder="关键词，可留空" disabled={busy} onChange={e => filter({ query: e.target.value })} /></label>
      <label>字符预算<input type="number" aria-label="字符预算" title="字符预算" placeholder="字符预算" value={filters.budget_chars} min="1" disabled={busy} onChange={e => filter({ budget_chars: e.target.value })} /></label>
      <button type="button" className="secondary-button" disabled={busy || !(Number(filters.budget_chars) > 0)} onClick={() => run()}><Search size={15} />预览上下文</button>
    </div>
    <div className="pc-row">
      <label className="pc-check"><input type="checkbox" disabled={busy} checked={filters.include_history} onChange={e => filter({ include_history: e.target.checked })} />检索历史消息</label>
      <details className="pc-filter">
        <summary>来源、时间与条数</summary>
        <div className="pc-grid">
          <label>历史消息最多显示（条）<input type="number" min="1" disabled={busy || !filters.include_history}
            value={filters.history_limit} onChange={e => filter({ history_limit: e.target.value })} /></label>
          <label>来源<select disabled={busy} value={filters.host} onChange={e => filter({ host: e.target.value })}>
            <option value="">全部来源</option><option value="codex">Codex</option><option value="antigravity">Antigravity</option><option value="antigravity-cli">Antigravity CLI</option>
          </select></label>
          {[['since', '开始时间'], ['until', '截止时间']].map(([field, label]) => <label key={field}>{label}
            <input type="datetime-local" disabled={busy} value={filters[field]} onChange={e => filter({ [field]: e.target.value })} />
          </label>)}
        </div>
      </details>
      {preview && <button type="button" className="pc-link pc-right" disabled={busy || !keys.length} onClick={() => onChange({ ...value, keys: [] })}>清空选择</button>}
    </div>
    {error && <p role="alert" className="error-text">{error}</p>}
    {pending && <small role="status">正在读取项目上下文…</small>}
    {preview && <>
      <progress value={chars} max={preview.budget_chars} aria-label="已用字符预算" />
      {preview.notices?.map((notice, i) => <small key={i}>{notice}</small>)}
      {!rows.length && <p className="pc-empty">暂无匹配内容。可添加项目记忆或调整筛选条件。</p>}
      <div className="pc-context-rows">
        {Object.entries(layers).map(([layer, label]) => {
          const items = rows.filter(row => row.layer === layer)
          return items.length > 0 && <section key={layer}>
            <h3>{label} <small>{items.filter(row => keys.includes(row.key)).length} / {items.length}</small></h3>
            {items.map(row => {
              const checked = keys.includes(row.key)
              const unavailable = states[row.status] || (!checked && (row.conflicts?.some(k => keys.includes(k)) ? '与已选项冲突' :
                chars + row.cost_chars > preview.budget_chars ? '超出预算' : ''))
              return <article className="pc-note" key={row.key} data-selected={checked}>
                <label className="pc-check">
                  <input type="checkbox" checked={checked} disabled={busy || !!unavailable || row.status !== 'active'} onChange={() => toggle(row)} />
                  <span>{row.pinned && <Star size={14} />} {row.text}</span>
                </label>
                <div className="pc-row">
                  <small>{row.source ? row.source.host + ' · ' : ''}{row.updated_at && new Date(row.updated_at).toLocaleString() + ' · '}
                    {row.cost_chars} 字符 · {row.reason}{row.expires_at && ' · ' + new Date(row.expires_at).toLocaleString() + ' 失效'}</small>
                  {unavailable && <small className="pc-warning">{unavailable}</small>}
                  {row.source?.cid && <button type="button" className="pc-link" disabled={busy} onClick={() => run({ action: 'read', key: row.key, revision: row.revision })}>
                    <BookOpen size={14} />回读原文 · 第 {row.source.line} 行</button>}
                  {manage && row.editable && <><button type="button" className="pc-link" disabled={busy} onClick={() => setEditor(row)}><Pencil size={13} />编辑</button>
                    {row.status === 'active' && <button type="button" className="pc-link" disabled={busy} onClick={() => setEditor({ ...row, replace: true })}>替换</button>}
                    <button type="button" className="pc-link" disabled={busy} onClick={() => window.confirm('停用此条记忆？') && run({ action: 'retire', key: row.key, revision: row.revision })}>停用</button></>}
                </div>
                {source?.key === row.key && <div className="pc-evidence">
                  <div className="pc-row"><small>{row.source.cid} · {row.source.snapshot}</small>
                    <button type="button" className="icon-button" title="收起原文" onClick={() => setSource(null)}><X size={15} /></button>
                  </div><pre>{source.text}</pre>
                </div>}
              </article>
            })}
          </section>
        })}
      </div>
      {keys.length > 0 && <small><Check size={14} /> 仅本次发送勾选内容，接管前还可核对完整交接信息。</small>}
    </>}
  </div>
}
