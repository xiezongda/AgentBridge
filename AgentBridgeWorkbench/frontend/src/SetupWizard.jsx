import { useEffect, useState } from 'react'
import { ArrowLeft, ArrowRight, Check, CircleCheck, Copy, Database, History, Network, Plug, Terminal } from 'lucide-react'
import { api } from './api.js'
import './setup.css'

const steps = ['本机环境', '数据与网络', '连接客户端']
const providers = { codex_cli: 'Codex CLI', agy_cli: 'Antigravity CLI', ollama: 'Ollama', openai_compat: 'OpenAI 兼容 API' }
const maxSeconds = 2147483647

function seconds(value, minimum) {
  return String(value).trim() && Number.isInteger(Number(value)) && Number(value) >= minimum && Number(value) <= maxSeconds
}

function utcInput(iso) {
  const date = iso ? new Date(iso) : new Date()
  return Number.isFinite(date.valueOf()) ? date.toISOString().slice(0, 19) : ''
}

function editable(history) {
  return history.available && (!history.configured || history.managed)
}

function Environment({ info, ids, setIds }) {
  return <>
    <div className="setup-intro"><h2>在这台电脑上使用 AgentBridge</h2>
      <p>检查本机环境，再选择要连接的客户端。已有的设置可以保留，以后可从「快速上手 &amp; 案例」重新打开向导。</p>
    </div>
    <div className="setup-environment">
      <div className="setup-runtime"><Database size={17} /><span>Python {info.python}</span><span>SQLite {info.sqlite}</span></div>
      {['codex_cli', 'agy_cli'].map(id => {
        const cli = info.cli[id]
        return <div className="setup-tool" key={id}>
          <Terminal size={17} /><strong>{providers[id]}</strong>
          <span className={cli.available ? 'pass-text' : 'muted'}>{cli.available ? '已检测到' : '未检测到'}</span>
          {cli.command && <code>{cli.command}</code>}
        </div>
      })}
    </div>
    <p className="setup-note">检测到命令后，还需在对应客户端登录。缺少 CLI 时可以先浏览流程，稍后在「模型库」里指定可执行文件并测试。</p>
    <details className="setup-card setup-models" open={info.models.some((model, i) => ids[i] !== model.model_id) || undefined}>
      <summary>调整模型 ID · {info.models.length} 张模型卡</summary>
      <p className="setup-note">请填写账号可以使用的模型 ID，切勿输入密钥。卡片名称和角色绑定会保留。</p>
      {info.models.map((model, i) => <label key={model.id}>
        <span><strong>{model.name}</strong> · {providers[model.provider] || model.provider}</span>
        <input name={'model_' + model.id} value={ids[i]} autoComplete="off" spellCheck={false}
          onChange={event => setIds(ids.map((id, j) => i === j ? event.target.value : id))} />
      </label>)}
    </details>
  </>
}

function HistoryOptions({ history, change }) {
  return <section className="setup-card">
    <h2><History size={18} />聊天历史</h2>
    {history.error && <p className="setup-warning" role="alert">{history.error}</p>}
    {!editable(history)
      ? <p className="setup-note">{history.configured && !history.managed
        ? '已有同步由原配置管理，向导不会更改它。'
        : '当前安装未提供历史同步组件，其他功能可照常使用。'}</p>
      : <>
        <p className="setup-note">仅在你授权并完成设置后，工作台才会在服务运行时定期读取选中的客户端日志。同步只读，不回写客户端，会在本机保存未加密的可读副本。关闭同步不会删除旧数据。</p>
        <label className="setup-check"><input type="checkbox" name="history_enabled" checked={history.enabled}
          onChange={e => change({ enabled: e.target.checked })} />允许在本机同步聊天历史</label>
        {history.enabled && <div className="setup-options">
          <label className="setup-check"><input type="checkbox" name="import_antigravity" checked={history.import_antigravity}
            onChange={e => change({ import_antigravity: e.target.checked })} />Antigravity · 导入可读取的现有记录及新增聊天</label>
          {history.import_antigravity && <label>Antigravity 数据根目录
            <input name="gemini_root" autoComplete="off" spellCheck={false} value={history.gemini_root}
              onChange={e => change({ gemini_root: e.target.value })} /></label>}
          <label className="setup-check"><input type="checkbox" name="import_codex" checked={history.import_codex}
            onChange={e => change({ import_codex: e.target.checked })} />Codex · 从指定时间开始同步</label>
          {history.import_codex && <>
            <label>Codex 数据根目录<input name="codex_root" autoComplete="off" spellCheck={false} value={history.codex_root}
              onChange={e => change({ codex_root: e.target.value })} /></label>
            <label>Codex 起始时间（UTC）<input type="datetime-local" step="1" name="codex_since" value={history.since}
              onChange={e => change({ since: e.target.value })} /></label>
          </>}
          <label>同步间隔（秒）<input type="number" name="interval_s" min="1" max={maxSeconds} step="1"
            value={history.interval_s} onChange={e => change({ interval_s: e.target.value })} /></label>
          <label className="setup-check"><input type="checkbox" name="memory_enabled" checked={history.memory_enabled}
            onChange={e => change({ memory_enabled: e.target.checked })} />自动提取候选项目记忆</label>
          <p className="setup-note">候选记忆可在「历史检索」核对，确认后才可在流程中选择引用。</p>
        </div>}
      </>}
  </section>
}

function ProxyOptions({ proxy, change }) {
  return <section className="setup-card">
    <h2><Network size={18} />代理保护</h2>
    {!proxy.supported ? <p className="setup-note">此功能仅支持 Windows 上的 Clash Verge。</p> : <>
      <p className="setup-note">{proxy.message || '使用 Clash Verge 核对系统代理和所选节点。'}</p>
      <label className="setup-check"><input type="checkbox" name="proxy_enabled" checked={proxy.enabled}
        onChange={e => change({ enabled: e.target.checked })} />启用代理重连保护</label>
      {proxy.enabled && <>
        {proxy.automatic && <p className="setup-warning">当前启用了自动选路，超时后可能切换节点。</p>}
        {!proxy.available && <p className="setup-warning">当前无法核对代理或节点，启用后会阻止受保护的调用。</p>}
        <label>重连等待时间（秒）<input name="wait_s" type="number" min="0" max={maxSeconds} step="1"
          value={proxy.wait_s} onChange={e => change({ wait_s: e.target.value })} /></label>
        <p className="setup-note">填 0 表示不等待。等待计入节点与整轮限时。系统代理关闭或节点改变时停止恢复，同一节点的公网 IP 仍可能变化。</p>
      </>}
      <p className="setup-note">保护范围包括 Codex CLI、Antigravity CLI 和远程 HTTP 模型。本机地址仍直连。</p>
    </>}
  </section>
}

function ClientSettings({ mcp }) {
  const [client, setClient] = useState('codex')
  const [status, setStatus] = useState('')
  const text = mcp[client]
  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      setStatus('已复制')
    } catch {
      setStatus('剪贴板不可用，请手动选择并复制上方配置。')
    }
  }
  return <section className="setup-card">
    <h2><Plug size={18} />通过 MCP 接入客户端（可选）</h2>
    <p className="setup-note">把下面的条目合并到客户端的 MCP 设置，保留原有配置，再重新加载客户端。向导不会写入客户端配置文件。</p>
    <div className="setup-tabs">
      {Object.entries({ codex: 'Codex · TOML', antigravity: 'Antigravity · JSON' }).map(([id, label]) =>
        <button className="secondary-button" type="button" aria-pressed={client === id} key={id}
          onClick={() => { setClient(id); setStatus('') }}>{label}</button>)}
      <button className="secondary-button setup-copy" type="button" disabled={!text} onClick={copy}>
        <Copy size={14} />复制配置</button>
    </div>
    <pre tabIndex={0}>{text || '未生成配置。'}</pre>
    {status && <p role="status" className="setup-note">{status}</p>}
  </section>
}

function SetupForm({ info, onDone, onClose }) {
  const [step, setStep] = useState(0)
  const [ids, setIds] = useState(() => info.models.map(model => model.model_id))
  const [history, setHistory] = useState(() => ({ ...info.history, since: utcInput(info.history.codex_since) }))
  const [proxy, setProxy] = useState(info.proxy)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const models = info.models.flatMap((model, i) => ids[i].trim() !== model.model_id
    ? [{ id: model.id, model_id: ids[i].trim() }] : [])
  const sync = editable(history) && history.enabled
  let warning = ''
  if (models.some(model => !model.model_id)) warning = '修改后的模型 ID 不能为空。'
  else if (step === 0) warning = ''
  else if (sync && !history.import_codex && !history.import_antigravity) warning = '请至少选择一个同步来源，或关闭历史同步。'
  else if (sync && history.import_antigravity && !history.gemini_root.trim()) warning = '请填写 Antigravity 数据根目录。'
  else if (sync && history.import_codex && !history.codex_root.trim()) warning = '请填写 Codex 数据根目录。'
  else if (sync && history.import_codex && !Number.isFinite(Date.parse(history.since + 'Z'))) warning = '请填写有效的 Codex 起始时间。'
  else if (sync && !seconds(history.interval_s, 1)) warning = '同步间隔须为 1 到 2147483647 之间的整数。'
  else if (proxy.supported && proxy.enabled && !seconds(proxy.wait_s, 0)) warning = '重连等待时间须为 0 到 2147483647 之间的整数。'

  function changes() {
    const data = {}
    if (models.length) data.models = models
    if (sync) {
      const fields = {
        enabled: true, memory_enabled: history.memory_enabled, interval_s: Number(history.interval_s),
        import_codex: history.import_codex, import_antigravity: history.import_antigravity,
      }
      if (history.import_antigravity) fields.gemini_root = history.gemini_root.trim()
      if (history.import_codex) {
        fields.codex_root = history.codex_root.trim()
        fields.codex_since = history.since === utcInput(info.history.codex_since) && info.history.codex_since
          ? info.history.codex_since : new Date(history.since + 'Z').toISOString()
      }
      if (Object.keys(fields).some(key => fields[key] !== info.history[key])) data.history = fields
    } else if (editable(history) && info.history.enabled) data.history = { enabled: false }
    if (proxy.supported && (proxy.enabled !== info.proxy.enabled || (proxy.enabled && Number(proxy.wait_s) !== info.proxy.wait_s))) {
      data.proxy = { enabled: proxy.enabled, wait_s: Number(proxy.enabled ? proxy.wait_s : info.proxy.wait_s) }
    }
    return data
  }

  function go(next) {
    setError('')
    setStep(next)
  }

  async function finish(patch) {
    setSaving(true)
    setError('')
    try {
      await api.saveSetup(patch)
      onDone(patch)
    } catch (err) {
      setError(err.message)
      setSaving(false)
    }
  }

  return <section className="setup-page">
    <header className="page-header"><div className="page-title"><h1>设置向导</h1></div>
      <button className="secondary-button" disabled={saving} onClick={onClose}>{info.first_run ? '稍后设置' : '取消'}</button>
    </header>
    <ol className="setup-steps">{steps.map((title, i) => <li key={title} aria-current={step === i ? 'step' : undefined}>
      <span>{step > i ? <Check size={14} /> : i + 1}</span>{title}
    </li>)}</ol>
    <div className="setup-scroll" key={step}>
      <div className="setup-content">
        {step === 0 && <Environment info={info} ids={ids} setIds={setIds} />}
        {step === 1 && <>
          <HistoryOptions history={history} change={patch => setHistory({ ...history, ...patch })} />
          <ProxyOptions proxy={proxy} change={patch => setProxy({ ...proxy, ...patch })} />
        </>}
        {step === 2 && <>
          <section className="setup-card setup-summary">
            <h2><CircleCheck size={18} />确认本次设置</h2>
            <p>{models.length ? `修改 ${models.length} 张模型卡的 ID` : '保留原模型卡'} · {proxy.supported && proxy.enabled ? `代理保护已选，等待 ${proxy.wait_s} 秒` : '不启用代理保护'}</p>
            <p>{!editable(history) ? '历史配置保持不变' : !sync ? '历史同步关闭' :
              `本机同步 ${[history.import_antigravity && 'Antigravity（含现有记录）', history.import_codex && 'Codex'].filter(Boolean).join('、')} · ${history.memory_enabled ? '提取候选记忆' : '不提取候选记忆'}`}</p>
          </section>
          <ClientSettings mcp={info.mcp} />
        </>}
      </div>
    </div>
    <div className="setup-footer">
      {(error || warning) && <p role="alert" className="setup-warning">{error || warning}</p>}
      <div className="setup-actions">
        {step === 0 && <button className="secondary-button" disabled={saving || models.length > 0}
          onClick={() => finish({})}>保留现状并完成</button>}
        {step > 0 && <button className="secondary-button" disabled={saving} onClick={() => go(step - 1)}><ArrowLeft size={15} />上一步</button>}
        <button className="primary-button" disabled={saving || !!warning} onClick={() => step < 2 ? go(step + 1) : finish(changes())}>
          {saving ? '保存中…' : step === 2 ? '完成设置' : '下一步'}{step < 2 && <ArrowRight size={15} />}</button>
      </div>
    </div>
  </section>
}

export default function SetupWizard({ initial, onClose, onDone }) {
  const [info, setInfo] = useState(initial)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    if (initial) return
    const controller = new AbortController()
    setError('')
    api.setup(controller.signal).then(data => {
      if (!controller.signal.aborted) setInfo(data)
    }).catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [initial, retry])
  if (info) return <SetupForm info={info} onDone={onDone} onClose={onClose} />
  return <section className="setup-page">
    <header className="page-header"><div className="page-title"><h1>设置向导</h1></div>
      <button className="secondary-button" onClick={onClose}>返回</button></header>
    <div className="setup-content">{error ? <>
      <p role="alert" className="setup-warning">{error}</p>
      <button className="secondary-button" onClick={() => setRetry(n => n + 1)}>重试</button>
    </> : <p role="status">正在检测本机环境…</p>}</div>
  </section>
}
