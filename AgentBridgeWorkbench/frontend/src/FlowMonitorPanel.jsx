import { useEffect, useState } from 'react'
import { Activity, CircleAlert, RefreshCw, Sparkles } from 'lucide-react'
import { api } from './api.js'
import { elapsedMs, formatLatency, formatTokens, metricNodeKey, metricStatus, RuntimeStatus, useElapsedClock } from './runtimeDisplay.jsx'

const SHOW_MONITOR_KEY = 'agentbridge.showFlowMonitor'
const LIVE_POLL_MS = 2500

function readShowPreference(defaultValue) {
  try {
    const saved = window.localStorage.getItem(SHOW_MONITOR_KEY)
    if (saved === '0') return false
    if (saved === '1') return true
  } catch {
    // Ignore restricted storage environments.
  }
  return defaultValue
}

function buildFlowNodeRows(workflow, byNode, activeRuns) {
  const declared = (workflow?.nodes ?? []).filter((node) => node.type === 'model')
  const records = new Map((byNode ?? []).map((item) => [metricNodeKey(item), { ...item, activeRuns: [] }]))
  for (const run of activeRuns) {
    const key = metricNodeKey(run)
    if (!records.has(key)) records.set(key, { ...run, calls: 0, activeRuns: [] })
    records.get(key).activeRuns.push(run)
  }
  const metricsByNode = new Map()
  for (const [key, item] of records) {
    const list = metricsByNode.get(item.node_id) ?? []
    list.push({ ...item, key, status: item.activeRuns.length ? 'running' : metricStatus(item) })
    metricsByNode.set(item.node_id, list)
  }

  const rows = []
  for (const node of declared) {
    const config = node.config ?? {}
    const recorded = metricsByNode.get(node.id)
    if (!recorded) {
      rows.push({
        key: `decl:${node.id}`,
        node_id: node.id,
        node_label: node.label || node.id,
        role: config.role || '',
        card_id: config.card_id || config.model_card_id || '默认绑定',
        effort: config.effort_override || '',
        status: 'idle',
        calls: 0,
        activeRuns: [],
      })
      continue
    }
    for (const item of recorded) {
      rows.push({
        ...item,
        node_label: item.node_label || node.label || node.id,
        role: item.role || config.role || '',
      })
    }
    metricsByNode.delete(node.id)
  }
  for (const recorded of metricsByNode.values()) rows.push(...recorded)
  return rows
}

export default function FlowMonitorPanel({ flowId, flowName, workflow, compact = false, defaultOpen = true }) {
  const [visible, setVisible] = useState(() => readShowPreference(defaultOpen))
  const [live, setLive] = useState(true)
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [updatedAt, setUpdatedAt] = useState('')

  function toggleVisible(next) {
    setVisible(next)
    try {
      window.localStorage.setItem(SHOW_MONITOR_KEY, next ? '1' : '0')
    } catch {
      // Ignore storage errors.
    }
  }

  async function fetchMetrics(signal, silent = false) {
    if (!flowId) {
      setData(null)
      return
    }
    if (!silent) setLoading(true)
    try {
      const report = await api.usageMetrics({ flowId, limit: 300 }, signal)
      if (signal?.aborted) return
      setData(report)
      setError('')
      setUpdatedAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }))
    } catch (err) {
      if (!signal?.aborted) setError(err.message)
    } finally {
      if (!signal?.aborted && !silent) setLoading(false)
    }
  }

  useEffect(() => {
    if (!visible || !flowId) return
    const controller = new AbortController()
    fetchMetrics(controller.signal, false)
    if (!live) return () => controller.abort()
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        fetchMetrics(controller.signal, true)
      }
    }, LIVE_POLL_MS)
    return () => {
      window.clearInterval(timer)
      controller.abort()
    }
  }, [flowId, visible, live])

  const totals = data?.totals ?? {
    calls: 0, running: 0, completed: 0, failed: 0,
    input_tokens: 0, cached_input_tokens: 0, uncached_input_tokens: 0,
    output_tokens: 0, reasoning_tokens: 0, total_tokens: 0,
    cache_hit_rate: 0, total_latency_ms: 0, avg_latency_ms: 0,
  }
  const activeRuns = data?.active_runs ?? []
  const now = useElapsedClock(visible && activeRuns.length > 0)
  const rows = buildFlowNodeRows(workflow, data?.by_node, activeRuns)
  const hints = data?.optimization_hints ?? []

  return (
    <section
      className={`v3-card flow-monitor-card ${compact ? 'compact' : ''}`}
      aria-label="当前流程模型监控"
    >
      <div className="flow-monitor-head">
        <div className="flow-monitor-title">
          <Activity size={16} aria-hidden="true" />
          <strong>流程模型监控{flowName ? ` · ${flowName}` : ''}</strong>
          {visible && live && (
            <span className={`monitor-live-pill ${activeRuns.length ? 'busy' : ''}`}>
              <span className="monitor-live-dot" aria-hidden="true" />
              {activeRuns.length ? `运行中 ${activeRuns.length}` : '实时'}
            </span>
          )}
          {visible && updatedAt && <small className="muted">更新于 {updatedAt}</small>}
        </div>
        <div className="flow-monitor-controls">
          <label className="flow-monitor-toggle">
            <input
              type="checkbox"
              checked={visible}
              onChange={(event) => toggleVisible(event.target.checked)}
            />
            <span>展示流程模型监控</span>
          </label>
          {visible && (
            <>
              <label className="flow-monitor-toggle">
                <input
                  type="checkbox"
                  checked={live}
                  onChange={(event) => setLive(event.target.checked)}
                />
                <span>实时刷新</span>
              </label>
              <button
                type="button"
                className="secondary-button"
                disabled={loading || !flowId}
                onClick={() => fetchMetrics(undefined, false)}
              >
                <RefreshCw size={13} className={loading ? 'spinning' : ''} />刷新
              </button>
            </>
          )}
        </div>
      </div>

      {visible && (
        <div className="flow-monitor-body">
          {error && <p className="error-text" role="alert">{error}</p>}
          {!flowId ? (
            <p className="muted">当前为未保存草稿，保存为流程模板后即可按流程自动聚合实时模型监控。</p>
          ) : (
            <>
              <div className="monitor-inline-strip">
                <span>总 Token <strong>{formatTokens(totals.total_tokens)}</strong></span>
                <span>未缓存输入 <strong>{formatTokens(totals.uncached_input_tokens)}</strong></span>
                <span>输出(思考) <strong>{formatTokens(totals.output_tokens)}{totals.reasoning_tokens ? ` (${formatTokens(totals.reasoning_tokens)})` : ''}</strong></span>
                <span>缓存命中 <strong>{totals.cache_hit_rate.toFixed(1)}%</strong></span>
                <span>调用 <strong>{totals.completed}/{totals.calls}</strong>{totals.running > 0 && <> · <em className="monitor-running-text">运行中 {totals.running}</em></>}</span>
                {totals.interrupted > 0 && <span>已中断 <strong>{totals.interrupted}</strong></span>}
                <span>节点累计耗时 <strong>{formatLatency(totals.total_latency_ms)}</strong></span>
              </div>

              {rows.length > 0 ? (
                <div className="monitor-table-wrap flow-monitor-table-wrap">
                  <table className="monitor-table">
                    <thead>
                      <tr>
                        <th scope="col">模型节点</th>
                        <th scope="col">状态</th>
                        <th scope="col">模型 / 强度</th>
                        <th scope="col" className="monitor-numeric">调用</th>
                        <th scope="col" className="monitor-numeric">未缓存输入</th>
                        <th scope="col" className="monitor-numeric">输出 (思考)</th>
                        <th scope="col" className="monitor-numeric">总 Token</th>
                        <th scope="col" className="monitor-numeric">缓存率</th>
                        <th scope="col" className="monitor-numeric">已结束节点均耗</th>
                        {activeRuns.length > 0 && <th scope="col" className="monitor-numeric">运行已耗时</th>}
                      </tr>
                    </thead>
                    <tbody>
                      {rows.map((row) => (
                        <tr key={row.key} className={row.status === 'running' ? 'monitor-row-running' : undefined}>
                          <td>
                            <strong>{row.node_label}</strong>
                            <small className="monitor-sub">{row.node_id}{row.role ? ` · ${row.role}` : ''}</small>
                          </td>
                          <td>
                            <RuntimeStatus status={row.status} />
                          </td>
                          <td>
                            {row.card_id || '默认'}
                            <small className="monitor-sub">{row.effort || '默认'}</small>
                          </td>
                          <td className="monitor-numeric">{row.calls ? `${row.completed}/${row.calls}` : '—'}</td>
                          <td className="monitor-numeric">{row.calls ? formatTokens(row.uncached_input_tokens) : '—'}</td>
                          <td className="monitor-numeric">
                            {row.calls ? `${formatTokens(row.output_tokens)}${row.reasoning_tokens ? ` (${formatTokens(row.reasoning_tokens)})` : ''}` : '—'}
                          </td>
                          <td className="monitor-numeric"><strong>{row.calls ? formatTokens(row.total_tokens) : '—'}</strong></td>
                          <td className="monitor-numeric">{row.calls ? `${row.cache_hit_rate.toFixed(1)}%` : '—'}</td>
                          <td className="monitor-numeric">{row.calls ? formatLatency(row.avg_latency_ms) : '—'}</td>
                          {activeRuns.length > 0 && <td className="monitor-numeric">{row.activeRuns.map((run) =>
                            formatLatency(elapsedMs('running', run.latency_ms, run.started_at ?? run.created_at, now)),
                          ).join(' / ') || '—'}</td>}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="muted">该流程暂无模型节点调用记录。</p>
              )}

              {hints.length > 0 && (
                <div className="flow-monitor-hint">
                  <Sparkles size={14} aria-hidden="true" />
                  <span><strong>{hints[0].title}</strong>：{hints[0].detail}</span>
                </div>
              )}
            </>
          )}
        </div>
      )}
    </section>
  )
}
