import { createContext, useContext, useEffect, useRef, useState } from 'react'
import { ArrowRight, Network, RefreshCw, Settings2, ShieldCheck, X } from 'lucide-react'
import { api } from './api.js'
import './run-safety.css'

const Safety = createContext(null)

export function focusRunMode(id = 'run-mode') {
  const group = document.getElementById(id) ?? document.getElementById('run-mode')
  if (!group) return
  group.scrollIntoView({ block: 'center' })
  group.querySelector('input:checked')?.focus({ preventScroll: true })
}

export function SafetyProvider({ page, onFlows, children }) {
  const [target, setTarget] = useState(() => window.location.hash === '#safety' ? 'run-mode' : null)
  const [summary, setSummary] = useState(null)

  useEffect(() => {
    function openLink() {
      if (window.location.hash === '#safety') setTarget('run-mode')
    }
    window.addEventListener('hashchange', openLink)
    return () => window.removeEventListener('hashchange', openLink)
  }, [])

  useEffect(() => {
    if (target || !['tasks', 'v3-sessions'].includes(page)) return
    let controller
    function read() {
      controller?.abort()
      controller = new AbortController()
      const { signal } = controller
      api.safetySummary(signal).then(data => {
        if (!signal.aborted) setSummary(data)
      }).catch(() => {
        if (!signal.aborted) setSummary({ unavailable: true })
      })
    }
    read()
    window.addEventListener('focus', read)
    return () => { controller.abort(); window.removeEventListener('focus', read) }
  }, [page, target])

  function close() {
    if (window.location.hash === '#safety') {
      const route = ['tasks', 'history', 'memory', 'projects', 'guide'].includes(page) ? '#' + page : ''
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search + route)
    }
    setTarget(null)
  }

  function chooseMode() {
    close()
    if (page === 'v3-sessions') {
      requestAnimationFrame(() => focusRunMode(target))
    } else {
      onFlows({ target: 'run-mode' })
    }
  }

  return <Safety.Provider value={{ summary, open: setTarget }}>
    {children}
    {target && <SafetyDialog close={close} onChoose={chooseMode} target={target} update={setSummary} />}
  </Safety.Provider>
}

export function SafetyButton({ className, children, target = 'run-mode', title = '安全模式与网络' }) {
  const { open } = useContext(Safety)
  return <button type="button" title={title} className={className} aria-haspopup="dialog" onClick={() => open(target)}>
    <ShieldCheck size={16} aria-hidden="true" /><span>{children || '安全模式与网络'}</span>
  </button>
}

function protectionLabel(data) {
  if (!data) return '读取中…'
  if (typeof data.enabled !== 'boolean' || !Number.isInteger(data.wait_s)) return '状态未知'
  if (!data.enabled) return '未开启'
  return data.wait_s ? '已开启 · ' + data.wait_s + ' 秒' : '已开启 · 断线即停'
}

export function NetworkButton({ target = 'run-mode' }) {
  const { summary, open } = useContext(Safety)
  return <button type="button" className="safety-network" data-enabled={summary?.enabled}
    aria-haspopup="dialog" onClick={() => open(target)} title="查看安全模式和网络保护设置">
    <Network size={14} aria-hidden="true" />网络保护 <strong>{protectionLabel(summary)}</strong>
    <Settings2 size={14} aria-hidden="true" />
  </button>
}

export function RunMode({ id, background, onChange, busy }) {
  const { summary } = useContext(Safety)
  const timeout = summary?.heartbeat_timeout_s
  const note = background ? '独立后台仅本次生效。关闭页面后任务仍会运行，可在后台任务中心终止。'
    : '请保留发起页，暂停时也要保持在线。' + (timeout ? '连续 ' + timeout + ' 秒无网页心跳也会中断。' : '')
  return <div id={id} className="v3-background" data-independent={background}>
    <div className="mode-heading">
      <strong id={id + '-title'}>本次运行模式</strong>
      <NetworkButton target={id} />
    </div>
    <div role="radiogroup" aria-labelledby={id + '-title'} aria-describedby={id + '-hint'} className="mode-options">
      {[false, true].map(independent => <label key={String(independent)} data-selected={background === independent}>
        <input type="radio" name={id} value={independent ? 'independent' : 'safe'}
          checked={background === independent} disabled={busy} onChange={() => onChange(independent)} />
        <span><strong>{independent ? '独立后台' : '安全模式'}</strong>{!independent && <em>默认</em>}
          <small>{independent ? '关闭页面后继续运行' : '关闭或刷新页面时中断'}</small>
        </span>
      </label>)}
    </div>
    <p className="mode-hint" id={id + '-hint'} role="status">{note}</p>
  </div>
}

function SafetyDialog({ close, onChoose, target, update }) {
  const dialog = useRef(null)
  const [settings, setSettings] = useState(null)
  const [draft, setDraft] = useState(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [loading, setLoading] = useState(true)
  const [saved, setSaved] = useState(false)
  const [refresh, setRefresh] = useState(0)

  useEffect(() => {
    const element = dialog.current
    element.showModal()
    return () => element.close()
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError('')
    setSaved(false)
    api.networkRecovery(controller.signal).then(data => {
      if (!controller.signal.aborted) {
        setSettings(data)
        update(data)
      }
    }).catch(err => {
      if (!controller.signal.aborted) setError(err.message)
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false)
    })
    return () => controller.abort()
  }, [refresh, update])

  const values = draft ?? settings
  const route = settings?.route
  const busy = saving || loading
  const seconds = Number(values?.wait_s)
  const valid = values?.wait_s !== '' && Number.isInteger(seconds) && seconds >= 0 && seconds <= 2147483647
  const dirty = draft && (draft.enabled !== settings.enabled || seconds !== settings.wait_s || !valid)

  function change(field, value) {
    setDraft({ ...values, [field]: value })
    setSaved(false)
    setError('')
  }

  async function save(event) {
    event.preventDefault()
    if (!valid || !dirty || busy) return
    setSaving(true)
    setError('')
    try {
      const data = await api.saveNetworkRecovery({ enabled: values.enabled, wait_s: seconds })
      setSettings(data)
      update(data)
      setDraft(null)
      setSaved(true)
    } catch (err) { setError(err.message) }
    finally { setSaving(false) }
  }

  return (
    <dialog ref={dialog} className="dialog recovery-dialog" aria-labelledby="recovery-title"
      onCancel={event => { event.preventDefault(); if (!saving) close() }}>
      <form onSubmit={save} aria-busy={busy}>
        <header className="safety-title">
          <ShieldCheck size={20} aria-hidden="true" />
          <h2 id="recovery-title">安全模式与网络</h2>
          <button className="icon-button" type="button" aria-label="关闭安全设置" onClick={close} disabled={saving}><X size={18} /></button>
        </header>
        <div className="safety-content">
          <section aria-labelledby="safe-mode-title">
            <div className="mode-heading">
              <h3 id="safe-mode-title">关闭页面或客户端后</h3>
              <button type="button" className="mode-link" disabled={saving || !!dirty} onClick={onChoose}>
                {target === 'session-mode' ? '返回本次选择' : '去流程库选择'}<ArrowRight size={14} aria-hidden="true" />
              </button>
            </div>
            <dl className="safety-explain">
              <dt>安全模式 <em>默认</em></dt><dd>发起端断开时中断本轮。
                {settings?.heartbeat_timeout_s && <>网页失联判定时间为 {settings.heartbeat_timeout_s} 秒。</>}</dd>
              <dt>独立后台</dt><dd>关闭后继续运行。每次提交前单独选择。</dd>
            </dl>
            <p className="muted">Antigravity 和 Codex 通过 MCP 委托时默认使用安全模式。关窗口后客户端可能仍在运行，关闭 VPN 前请在<a href="#tasks" target="_blank" rel="noopener noreferrer" title="在新标签页查看活动任务">后台任务中心</a>确认活动任务为 0。</p>
          </section>
          <section aria-labelledby="safe-network-title">
            <div className="mode-heading">
              <h3 id="safe-network-title">网络保护</h3>
              <small>工作台共用 · 对新发起的调用生效</small>
            </div>
            {values && <>
              <div className="recovery-fields">
                <label className="recovery-enable">
                  <input name="enabled" type="checkbox" checked={values.enabled} disabled={busy}
                    onChange={e => change('enabled', e.target.checked)} />启用代理重连保护
                </label>
                <label>重连等待时间（秒）
                  <input type="number" name="wait_s" required min="0" max="2147483647" step="1" value={values.wait_s}
                    disabled={busy} onChange={e => change('wait_s', e.target.value)} aria-describedby="recovery-budget" />
                </label>
              </div>
              <p id="recovery-budget" className={valid ? 'muted' : 'error-text'}>
                {!valid ? '请填写 0 到 2147483647 之间的整数。' : !values.enabled ? '保护关闭时，不会按这里的等待时间检查代理。'
                  : seconds === 0 ? '断线后不等待重连，仍会检查代理与节点。'
                    : '断线后最多等 ' + seconds + ' 秒。原代理恢复后继续等待模型。模型思考不占重连时间。'}
              </p>
            </>}
            <div className="recovery-route" data-warning={!!route && (!route.available || route.automatic)}>
              <div role="status">
                {loading ? '正在核对代理和节点…' : route ? <>
                  <strong>{route.available ? '可核对本机代理和节点' : '无法核对本机代理或节点'}</strong>
                  {route.message && <p>{route.message}</p>}
                  {route.automatic && <p>当前启用了自动选路，超时后可能切换节点。</p>}
                </> : '未取得代理状态'}
              </div>
              <button type="button" className="secondary-button" disabled={busy} onClick={() => setRefresh(n => n + 1)}>
                <RefreshCw size={14} aria-hidden="true" />重新检测
              </button>
            </div>
            <details>
              <summary>保护范围与限制</summary>
              <p>适用于 Windows 上使用 Clash Verge Rev 的工作台。启用后，Codex CLI、Antigravity CLI 和远程 HTTP 模型都会核对代理。本机地址 127.0.0.1、localhost 和 ::1 仍直连。独立启动的客户端不受此设置控制。</p>
              <p>检测到代理关闭或节点改变会停止调用。同一节点的公网 IP 仍可能变化。连通性检查不发送正文或密钥，等待时间计入节点和整轮时限。填 0 表示断线即停。</p>
            </details>
          </section>
        </div>
        <div className="dialog-actions">
          {error && <p role="alert" className="error-text">{error}</p>}
          {saved && <p role="status" className="pass-text">网络保护设置已保存</p>}
          {dirty && !error && <small>更改尚未保存</small>}
          <button type="button" className="secondary-button" disabled={saving} onClick={close}>{dirty ? '取消' : '关闭'}</button>
          <button className="primary-button" disabled={!dirty || !valid || busy}>{saving ? '保存中…' : '保存设置'}</button>
        </div>
      </form>
    </dialog>
  )
}
