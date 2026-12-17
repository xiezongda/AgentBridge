import { useEffect, useState } from 'react'
import { ArrowLeft, Check, FlaskConical, Plus, RefreshCw, Save, Sparkles, Trash2, Plug, SlidersHorizontal } from 'lucide-react'
import { SafetyButton } from './RunSafety.jsx'
import { api } from './api.js'

const defaults = {
  name: '', provider: 'codex_cli', model_id: '', executable: '', effort: 'high', timeout_s: 600,
  sandbox_mode: 'read-only', workdir: '', base_url: '', api_key_env: '', api_key: '',
  has_api_key: false, temperature: '', max_tokens: '',
}
const providers = { codex_cli: 'Codex CLI', agy_cli: 'Antigravity CLI', openai_compat: 'OpenAI 兼容 API', ollama: 'Ollama' }
const isCliProvider = (provider) => provider === 'agy_cli' || provider === 'codex_cli'
const effortOptions = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const sandboxOptions = ['read-only', 'workspace-write', 'danger-full-access']

function cardDraft(card) {
  const probe = card?.cli_path
  const executable = probe?.mode === 'auto' ? '' : probe?.path ?? card?.executable ?? ''
  return { ...defaults, ...card, executable, api_key: '' }
}

function cliPathHint(info) {
  if (!info) return '留空保存后，每次启动前自动查找。'
  if (info.mode === 'desktop') {
    if (!info.available) return '请等待客户端更新完成，再重新检测。不会切换到其他安装。'
    const directory = info.path.split(/[\\/]/).at(-2)
    return <>版本目录 <code>{directory}</code> · {info.relocated
      ? '已找到新版程序，无需重新保存。'
      : '目录失效时自动查找同一桌面客户端的新版程序。'}</>
  }
  if (info.mode === 'fixed') {
    return info.available === false
      ? '指定程序不可用。请修正路径，或清空后保存以启用自动查找。'
      : '保留指定程序。清空后保存可恢复自动查找。'
  }
  return info.available === false ? '请检查本机安装或指定可执行文件。' : info.path
}

function CliPath({ draft, change, busy, detect }) {
  const info = draft.cli_path
  const status = info?.available === null ? '未检测网络位置' : info?.available ? '已找到' : '未找到'
  const source = { auto: '自动查找', desktop: '跟随 Codex 桌面端更新', fixed: '指定程序' }
  return <div className="library-cli-path">
    <label>CLI 可执行文件<input className="tech-input" value={draft.executable ?? ''} title={draft.executable || undefined} disabled={busy === 'detect'}
      onChange={event => change('executable', event.target.value)} placeholder="留空时每次启动前自动查找" /></label>
    {info && <div className="library-cli-line">
      <small className={info.available === false ? 'error-text' : 'muted'} role="status">
        {source[info.mode]} · {status}
      </small>
      <button type="button" disabled={Boolean(busy)} className="secondary-button" onClick={detect}
        title="只检查本机文件，不调用模型">
        <RefreshCw size={14} aria-hidden="true" />{busy === 'detect' ? '检测中…' : '重新检测'}
      </button>
    </div>}
    <small className="muted">{cliPathHint(info)}</small>
  </div>
}

function EnvironmentStatus({ models }) {
  const [environment, setEnvironment] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    api.environment(controller.signal).then(data => {
      setError('')
      setEnvironment(data)
    }).catch((err) => {
      if (!controller.signal.aborted) setError(err.message)
    })
    return () => controller.abort()
  }, [models])

  return (
    <section className="environment-status" aria-label="运行环境">
      <h2>运行环境</h2>
      <small className="muted">以下是自动查找结果。指定程序的卡片以卡片上方的路径为准。</small>
      {error ? <p className="error-text" role="alert">环境检测失败 · {error}</p> : environment ? (
        <>
          <p className="muted">{environment.platform} · Python {environment.python_version}</p>
          <ul className="environment-cli-list">
            {Object.entries(environment.detected_clis).map(([provider, cli]) => (
              <li key={provider}>
                <span>{providers[provider] ?? provider}</span>
                <span className={cli.available ? 'pass-text' : 'muted'}>{cli.available ? '已检测到' : 'PATH 中未找到'}</span>
                <code title={cli.command}>{cli.command}</code>
              </li>
            ))}
          </ul>
          <p className="muted">支持 {environment.supported_providers.map((provider) => providers[provider] ?? provider).join('、')}</p>
        </>
      ) : <p className="muted panel-status panel-loading" role="status">正在检测 CLI…</p>}
    </section>
  )
}

export default function ModelLibrary({ models, refresh, onBack }) {
  const [id, setId] = useState(models[0]?.id ?? '')
  const [draft, setDraft] = useState(() => cardDraft(models[0]))
  const [busy, setBusy] = useState('')
  const [message, setMessage] = useState(null)
  const isCli = isCliProvider(draft.provider)

  function select(card) {
    setId(card?.id ?? '')
    setDraft(cardDraft(card))
    setMessage(null)
  }

  function change(field, value) {
    setDraft((current) => ({ ...current, [field]: value, ...(field === 'executable' ? { cli_path: null } : {}) }))
    setMessage(null)
  }

  async function detect() {
    setBusy('detect')
    setMessage(null)
    try {
      const card = (await refresh()).find(row => row.id === id)
      if (!card || card.provider !== draft.provider) throw new Error('卡片已变化，请重新选择。')
      const { executable, cli_path } = cardDraft(card)
      setDraft(current => current.provider === card.provider ? { ...current, executable, cli_path } : current)
      setMessage(cli_path?.available === false
        ? { ok: false, text: '未找到可执行文件。本次只检查了本机路径，未调用模型。' }
        : { ok: true, text: '已检查本机路径，未调用模型。' })
    } catch (err) {
      setMessage({ ok: false, text: err.message })
    } finally { setBusy('') }
  }

  async function save(event) {
    event.preventDefault()
    setBusy('save')
    setMessage(null)
    try {
      const data = {
        name: draft.name.trim(), provider: draft.provider, model_id: draft.model_id.trim(),
        timeout_s: Number(draft.timeout_s), effort: draft.effort,
      }
      if (isCli) {
        Object.assign(data, {
          executable: draft.executable?.trim() || null,
          sandbox_mode: draft.sandbox_mode, workdir: draft.workdir?.trim() || null,
        })
      } else {
        Object.assign(data, {
          executable: null, base_url: draft.base_url?.trim(), api_key_env: draft.api_key_env?.trim() || null,
          temperature: draft.temperature == null || draft.temperature === '' ? null : Number(draft.temperature),
          max_tokens: draft.max_tokens == null || draft.max_tokens === '' ? null : Number(draft.max_tokens),
        })
        if (draft.api_key) data.api_key = draft.api_key
      }
      const card = id ? await api.updateModel(id, data) : await api.createModel(data)
      await refresh()
      select(card)
      setMessage({ ok: true, text: '模型卡片已保存并同步到模型总开关' })
    } catch (error) { setMessage({ ok: false, text: error.message }) }
    finally { setBusy('') }
  }

  async function remove() {
    if (!window.confirm(`删除模型卡片“${draft.name}”？`)) return
    setBusy('delete')
    setMessage(null)
    try {
      await api.deleteModel(id)
      const cards = await refresh()
      select(cards[0])
    } catch (error) { setMessage({ ok: false, text: error.message }) }
    finally { setBusy('') }
  }

  async function test() {
    setBusy('test')
    setMessage(null)
    try {
      const result = await api.testModel(id)
      setMessage({ ok: result.ok, text: result.ok ? `${result.message || '连接成功'} · ${result.latency_ms} ms` : result.error || result.message || '连接失败' })
    } catch (error) { setMessage({ ok: false, text: error.message }) }
    finally { setBusy('') }
  }

  return (
    <section className="library-page">
      <header className="page-header">
        <button className="icon-button" title="返回" onClick={onBack}><ArrowLeft size={20} /></button>
        <div className="page-title"><h1>模型库</h1><small>{models.length} 张模型卡片</small></div>
        <SafetyButton className="secondary-button recovery-open" title="代理重连">代理重连</SafetyButton>
        <button className="primary-button" disabled={Boolean(busy)} onClick={() => select()}><Plus size={17} />添加模型</button>
      </header>
      <div className="library-layout">
        <aside className="library-list" aria-label="模型卡片">
          {models.map((card) => (
            <button key={card.id} className={`library-card ${id === card.id ? 'active' : ''}`} aria-current={id === card.id || undefined}
              onClick={() => select(card)} disabled={Boolean(busy)}>
              <span className={`provider-icon ${card.provider}`}><Sparkles size={18} aria-hidden="true" /></span>
              <span><strong title={card.name}>{card.name}</strong><small title={card.model_id}>{card.model_id}</small></span>
            </button>
          ))}
          {models.length === 0 && <p className="muted panel-status panel-empty">暂无模型卡片。</p>}
        </aside>
        <form className="library-form" aria-busy={Boolean(busy)} onSubmit={save}>
          <div className="library-form-title" key={id}><span className={`provider-icon ${draft.provider}`}><Sparkles size={21} aria-hidden="true" /></span><h2>{id ? draft.name : '新模型卡片'}</h2></div>
          <div className="form-pair">
            <label>显示名称<input required value={draft.name} onChange={(event) => change('name', event.target.value)} /></label>
            <label>提供方<select value={draft.provider} onChange={(event) => {
              const provider = event.target.value
              setDraft((current) => ({ ...current, provider, executable: '', cli_path: null, api_key: '' }))
              setMessage(null)
            }}>{Object.entries(providers).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
          </div>
          <label>模型 ID<input required className="tech-input" value={draft.model_id} onChange={(event) => change('model_id', event.target.value)} /></label>
          <section className="model-section">
            <h3><Plug size={16} />{isCli ? '本地连接' : '服务连接'}</h3>
          {isCli ? <>
            <CliPath draft={draft} change={change} busy={busy} detect={detect} />
            <label>工作目录<input className="tech-input" value={draft.workdir ?? ''} onChange={(event) => change('workdir', event.target.value)} placeholder="默认工作目录" /></label>
          </> : <>
            <label>API 基础地址<input required type="url" name="base_url" className="tech-input" value={draft.base_url ?? ''} onChange={(event) => change('base_url', event.target.value)} placeholder={draft.provider === 'ollama' ? 'http://127.0.0.1:11434' : 'https://api.openai.com/v1'} /></label>
            <div className="form-pair">
              <label>API 密钥环境变量<input name="api_key_env" className="tech-input" value={draft.api_key_env ?? ''} onChange={(event) => change('api_key_env', event.target.value)} placeholder="例如 OPENAI_API_KEY" /></label>
              <label>API 密钥<input type="password" name="api_key" autoComplete="new-password" value={draft.api_key} onChange={(event) => change('api_key', event.target.value)} placeholder={draft.has_api_key ? '留空保留已有密钥' : '可选'} />{draft.has_api_key && <small className="pass-text">已保存本地密钥</small>}</label>
            </div>
          </>}
          </section>
          <section className="model-section">
            <h3><SlidersHorizontal size={16} />调用设置</h3>
          <div className="form-pair form-triple">
            <label>单次模型超时 (s)<input required type="number" min="1" step="1" value={draft.timeout_s} onChange={(event) => change('timeout_s', event.target.value)} /></label>
            <label>默认推理等级<select value={draft.effort} onChange={(event) => change('effort', event.target.value)}>{effortOptions.map((effort) => <option key={effort}>{effort}</option>)}</select></label>
            {isCli ? <>
              <label>沙箱模式<select value={draft.sandbox_mode} onChange={(event) => change('sandbox_mode', event.target.value)}>{sandboxOptions.map((mode) => <option key={mode}>{mode}</option>)}</select></label>
            </> : <>
              <label>采样温度<input name="temperature" type="number" min="0" step="any" value={draft.temperature ?? ''} onChange={(event) => change('temperature', event.target.value)} placeholder="提供方默认值" /></label>
              <label>最大生成 token<input name="max_tokens" type="number" min="1" step="1" value={draft.max_tokens ?? ''} onChange={(event) => change('max_tokens', event.target.value)} placeholder="提供方默认值" /></label>
            </>}
          </div>
          <small className="muted">节点未指定单次超时时使用卡片超时，调用仍受单轮总超时约束。推理等级按本轮临时覆盖、画布节点自设、有效角色绑定、模型卡默认值的顺序取值。</small>
          </section>
          {message && <p role={message.ok ? 'status' : 'alert'} className={`message-inline ${message.ok ? 'pass-text' : 'error-text'}`}>{message.ok && <Check size={15} aria-hidden="true" />}{message.text}</p>}
          <div className="library-actions">
            {id && <><button className="icon-button danger" type="button" disabled={Boolean(busy)} onClick={remove} title="删除模型"><Trash2 size={17} /></button><button className="secondary-button" type="button" disabled={Boolean(busy)} onClick={test}><FlaskConical size={16} />{busy === 'test' ? '测试中' : '测试连接'}</button></>}
            <button className="primary-button" disabled={Boolean(busy) || !draft.name.trim() || !draft.model_id.trim()}><Save size={16} />{busy === 'save' ? '保存中' : '保存卡片'}</button>
          </div>
          <EnvironmentStatus models={models} />
        </form>
      </div>
    </section>
  )
}
