import { useState } from 'react'
import { useLiveRefresh } from './useLiveRefresh.js'
import { ArrowLeft, ChevronRight, Pause, Play, RefreshCw, Square } from 'lucide-react'
import { api } from './api.js'
import { RuntimeStatus } from './runtimeDisplay.jsx'
import SessionHandoff from './SessionHandoff.jsx'
import { NetworkButton, SafetyButton } from './RunSafety.jsx'
import './task-center.css'

const filters = { active: '活动任务', human: '等待人工', ended: '已结束' }
const modes = { safe: '安全模式', independent: '独立后台', legacy: '旧版会话' }
const activity = { pausing: '等待暂停', paused: '已暂停', stopping: '终止中', network_wait: '网络重连中', model_wait: '等待模型响应' }
const actions = { pause: '暂停', resume: '继续', stop: '终止', stop_all: '紧急停止' }
const refreshInterval = 3000

function category(task) {
  if (['awaiting_human', 'revision_requested'].includes(task.status)) return 'human'
  return task.status === 'running' || Object.hasOwn(activity, task.state) ? 'active' : 'ended'
}

function Status({ task }) {
  return Object.hasOwn(activity, task.state)
    ? <span className={`trace-state ${task.state}`}>{activity[task.state]}</span>
    : <RuntimeStatus status={task.state || task.status} />
}

function updated(value) {
  const date = new Date(value)
  return value && Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN', { hour12: false }) : value || '—'
}

function confirmAction(action, task) {
  if (action === 'stop_all') {
    return window.confirm('紧急停止全部可控的活动任务？包括暂停中和等待网络恢复的任务。\n待审批会话保持原状。已发出的请求和写入无法撤回。')
  }
  const warning = {
    pause: '执行到安全位置后暂停，已完成的节点会保留。当前操作可能仍在执行。',
    resume: '从当前进度继续执行，遇到审批仍需人工确认。',
    stop: '已发出的请求和写入无法撤回。请先核对任务。',
  }
  return window.confirm(`确认${actions[action]}“${task.flow_name || task.flow_id}”？\n会话 ${task.session_id} · 版本 ${task.revision}\n${warning[action]}`)
}

function TaskDetail({ task, timeout, locked, onControl, onFlows, onBack }) {
  const active = category(task) === 'active'
  const link = task.status === 'awaiting_human' ? '前往流程库审批'
    : task.status === 'revision_requested' ? '前往流程库补充要求'
      : task.can_retry ? '前往流程库重试' : '查看流程会话'
  return <article className="task-detail" aria-label="任务详情">
    <button className="secondary-button task-back" onClick={onBack}><ArrowLeft size={15} />返回列表</button>
    <div className="task-heading"><h2>{task.flow_name || task.flow_id}</h2><Status task={task} /></div>
    <dl>
      <dt>最近模型</dt><dd>{task.model || '暂无记录'}</dd>
      <dt>发起客户端</dt><dd>{task.harness || '未记录'}</dd>
      <dt>运行模式</dt><dd>{modes[task.mode] || '未记录'}</dd>
      <dt>会话 ID</dt><dd><code>{task.session_id}</code></dd>
      <dt>会话版本</dt><dd>{task.revision}</dd>
      <dt>最后更新</dt><dd>{updated(task.updated_at)}</dd>
    </dl>
    {active && task.mode === 'safe' && <p className="task-hint">
      安全模式下，暂停后也要保持发起客户端在线。断开会中断本轮，保留已完成的节点。
      工作台页面连续 {timeout} 秒无心跳会被判定失联。打开任务中心不会接替原页面的心跳。
    </p>}
    {active && task.mode === 'independent' && <p className="task-hint attention">关闭客户端后仍会运行。需要停止时，请在这里终止任务。</p>}
    {task.state === 'pausing' && <p className="task-hint">已请求暂停。当前操作可能仍在执行，到达安全位置后才会暂停。</p>}
    {task.state === 'network_wait' && <p className="task-hint attention" role="status">
      正在通过原代理确认连接。重连等待计入节点和本轮时限，关闭代理或换节点会停止调用。
    </p>}
    {task.state === 'model_wait' && <p className="task-hint" role="status">
      网络已恢复。已通过原代理连通服务，正在等待模型响应。工作台没有重发请求，模型和本轮时限继续生效。
    </p>}
    {task.status === 'awaiting_human' && <p className="task-hint attention">流程已停在审批节点。请先在流程库核对预览，再决定是否继续。</p>}
    {task.status === 'revision_requested' && <p className="task-hint attention">上一轮已要求修改。请在流程库补充修改要求并开始下一轮。</p>}
    {task.error_message && <p className="task-failure">{task.error_message}</p>}
    {active && (task.can_pause || task.can_resume || task.can_stop) && <div className="task-actions">
      {task.can_pause && <button className="secondary-button" data-action="pause" disabled={locked} onClick={() => onControl('pause', task)}><Pause size={15} />暂停</button>}
      {task.can_resume && <button className="primary-button" data-action="resume" disabled={locked} onClick={() => onControl('resume', task)}><Play size={15} />继续</button>}
      {task.can_stop && <button className="secondary-button task-danger" data-action="stop" disabled={locked} onClick={() => onControl('stop', task)}><Square size={14} />终止</button>}
    </div>}
    <div className="task-actions task-links">
      <button className={category(task) === 'human' || task.can_retry ? 'primary-button' : 'secondary-button'}
        onClick={() => onFlows({ sessionId: task.session_id, flowId: task.flow_id })}>{link}<ChevronRight size={15} /></button>
      <SessionHandoff sessionId={task.session_id} />
    </div>
  </article>
}

export default function TaskCenter({ onFlows, onBack }) {
  const [data, setData] = useState(null)
  const [filter, setFilter] = useState('')
  const [selection, setSelection] = useState('')
  const [reload, setReload] = useState(0)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState(null)

  useLiveRefresh(async signal => {
    try {
      const result = await api.tasks(signal)
      if (signal.aborted) return
      if (!Array.isArray(result?.tasks)) throw new Error('无法读取任务列表。')
      setData(result)
      setFilter(current => current || Object.keys(filters).find(key => result.tasks.some(task => category(task) === key)) || 'active')
      setError('')
    } catch (err) {
      if (!signal.aborted) setError(err.message)
    } finally {
      if (!signal.aborted) setLoading(false)
    }
  }, refreshInterval, !busy, true, reload)

  function refresh() {
    setLoading(true)
    setReload(value => value + 1)
  }

  async function control(action, task) {
    if (busy || !confirmAction(action, task)) return
    setBusy(true)
    setNotice(null)
    try {
      const result = await api.controlTask(task ? { action, session_id: task.session_id, revision: task.revision } : { action })
      setNotice({ text: `已对 ${result.count} 个任务提交${actions[action]}请求。` })
    } catch (err) {
      setNotice({ text: err.message, failed: true })
    } finally {
      setBusy(false)
      refresh()
    }
  }

  const groups = { active: [], human: [], ended: [] }
  for (const task of data?.tasks ?? []) groups[category(task)].push(task)
  const independent = groups.active.filter(task => task.mode === 'independent').length
  const tasks = groups[filter] ?? []
  const focused = tasks.find(task => task.session_id === selection)
  const selected = focused || tasks[0]
  const locked = busy || loading || Boolean(error)
  return <section className="task-center">
    <header className="page-header">
      <button className="icon-button" aria-label="返回对话" onClick={onBack}><ArrowLeft size={18} /></button>
      <div className="page-title"><h1>后台任务中心</h1><small>流程会话 · 每 {refreshInterval / 1000} 秒自动刷新</small></div>
      <button className="icon-button" title="刷新任务" aria-label="刷新任务" disabled={busy} onClick={refresh}><RefreshCw size={16} /></button>
      <button className="secondary-button task-danger" data-action="stop_all" disabled={locked || !groups.active.some(task => task.can_stop)}
        title={groups.active.some(task => task.can_stop) ? '紧急停止全部可控活动任务' : '当前没有可终止的活动任务'}
        onClick={() => control('stop_all')}><Square size={14} />紧急停止</button>
    </header>
    <div className="task-body">
      <div className="task-safety">
        <SafetyButton className="task-settings" />
        {independent > 0 && <button type="button" className="independent-alert"
          onClick={() => { setFilter('active'); setSelection(groups.active.find(task => task.mode === 'independent').session_id) }}>
          {independent} 个独立后台任务，关闭客户端后仍会运行 <ChevronRight size={14} aria-hidden="true" />
        </button>}
        <NetworkButton />
      </div>
      <div className="task-filters" role="group" aria-label="筛选任务">
        {Object.entries(filters).map(([key, label]) => <button key={key} data-filter={key} aria-pressed={filter === key}
          onClick={() => { setFilter(key); setSelection(''); setNotice(null) }}>
          {label}<strong>{data ? groups[key].length : '—'}</strong>
        </button>)}
      </div>
      {error && <p className="task-failure" role="alert">{error}{data && ' 当前显示上次读取的任务，正在重试。'}</p>}
      {notice && <p className={notice.failed ? 'task-failure' : 'task-hint'} role={notice.failed ? 'alert' : 'status'}>{notice.text}</p>}
      {selected ? <div className="task-layout" data-detail={Boolean(focused)}>
        <nav className="task-list" aria-label="任务列表">
          {tasks.map(task => <button key={task.session_id} className="task-row" aria-current={task === selected}
            onClick={() => { setSelection(task.session_id); setNotice(null) }}>
            <span className="task-heading"><strong>{task.flow_name || task.flow_id}</strong><Status task={task} /></span>
            <small>{[task.harness, modes[task.mode], task.model && `最近模型 ${task.model}`].filter(Boolean).join(' · ')}</small>
            <small>{updated(task.updated_at)}</small>
          </button>)}
        </nav>
        <TaskDetail key={selected.session_id} task={selected} timeout={data.heartbeat_timeout_s ?? 30}
          locked={locked} onControl={control} onFlows={onFlows} onBack={() => setSelection('')} />
      </div> : data ? <p className="task-empty">{{ active: '暂无活动任务。', human: '暂无需要审批或补充修改要求的会话。', ended: '暂无已结束的任务。' }[filter]}</p>
        : loading && <p role="status" className="task-empty">正在读取任务…</p>}
    </div>
  </section>
}
