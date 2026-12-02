import { useEffect, useState } from 'react'
import { Activity, ArrowLeft, CircleAlert, LoaderCircle, RefreshCw, Sparkles, Trash2 } from 'lucide-react'
import { api } from './api.js'
import {
  elapsedMs, formatLatency, formatTokens, metricNodeKey, metricStatus, modelWallClockDescription,
  modelWallClockLabel, RuntimeStatus, useElapsedClock,
} from './runtimeDisplay.jsx'

export default function UsageMonitor({ onBack, onFlows }) {
  const [data, setData] = useState(null)
  const [flows, setFlows] = useState([])
  const [flowId, setFlowId] = useState('')
  const [cardId, setCardId] = useState('')
  const [live, setLive] = useState(true)
  const [updatedAt, setUpdatedAt] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState(null)

  async function load(signal, nextFlow = flowId, nextCard = cardId, silent = false) {
    if (!silent) {
      setBusy(true)
      setNotice(null)
    }
    try {
      const [metrics, flowList] = await Promise.all([
        api.usageMetrics({ flowId: nextFlow || undefined, cardId: nextCard || undefined }, signal),
        api.v3Flows().catch(() => []),
      ])
      if (signal?.aborted) return false
      setData(metrics)
      setFlows(flowList.filter((item) => (item.format_version ?? item.workflow?.format_version) === 3))
      setUpdatedAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }))
      return true
    } catch (error) {
      if (!signal?.aborted && !silent) setNotice({ error: true, text: error.message })
      return false
    } finally {
      if (!signal?.aborted && !silent) setBusy(false)
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal, flowId, cardId, false)
    if (!live) return () => controller.abort()
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        load(controller.signal, flowId, cardId, true)
      }
    }, 2500)
    return () => {
      window.clearInterval(timer)
      controller.abort()
    }
  }, [flowId, cardId, live])

  async function clearAll() {
    if (!window.confirm('清空全部历史节点消耗监控记录？（不会删除流程和会话记录）')) return
    setBusy(true)
    setNotice(null)
    try {
      await api.clearUsageMetrics()
      setData(null)
      const ok = await load(undefined, flowId, cardId)
      if (ok) setNotice({ text: '已清空节点消耗监控记录。' })
    } catch (error) {
      setNotice({ error: true, text: error.message })
    } finally {
      setBusy(false)
    }
  }

  const totals = data?.totals ?? {
    calls: 0, running: 0, completed: 0, failed: 0, input_tokens: 0, cached_input_tokens: 0,
    uncached_input_tokens: 0, output_tokens: 0, reasoning_tokens: 0, total_tokens: 0,
    cache_hit_rate: 0, total_latency_ms: 0, avg_latency_ms: 0,
  }
  const activeRuns = data?.active_runs ?? []
  const byModel = data?.by_model ?? []
  const byNode = data?.by_node ?? []
  const recentSessions = data?.recent_sessions ?? []
  const now = useElapsedClock(activeRuns.length > 0 || recentSessions.some((session) => metricStatus(session) === 'running'))
  const hints = data?.optimization_hints ?? []
  const modelOptions = [...new Set(byModel.map((item) => item.card_id).filter(Boolean))]
  const maxModelTokens = Math.max(1, ...byModel.map((item) => item.total_tokens || 0))

  return (
    <section className="v3-page monitor-page">
      <header className="page-header">
        <button className="icon-button" title="返回" onClick={onBack}><ArrowLeft size={20} /></button>
        <div className="page-title">
          <h1>消耗监控</h1>
          <small>按流程、节点与模型实时追踪 Token 消耗、缓存命中率与耗时{updatedAt ? ` · 更新于 ${updatedAt}` : ''}</small>
        </div>
        <label className="flow-monitor-toggle">
          <input type="checkbox" checked={live} onChange={(event) => setLive(event.target.checked)} />
          <span>实时刷新</span>
        </label>
        <button className="secondary-button" disabled={busy} onClick={() => load()}><RefreshCw size={15} />刷新</button>
        <button className="secondary-button danger-ghost" disabled={busy || !totals.calls} onClick={clearAll}><Trash2 size={15} />清空记录</button>
      </header>
      <div className="v3-page-body">
        {notice && <p className={notice.error ? 'error-text' : 'pass-text'} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
        {data?.truncated && <p className="muted">当前统计覆盖最近 {data.limit} 条节点调用记录。</p>}
        {activeRuns.length > 0 && (
          <section className="v3-card monitor-active-banner" aria-label="运行中的模型节点">
            <div className="flow-monitor-title">
              <span className="monitor-live-pill busy"><span className="monitor-live-dot" aria-hidden="true" />运行中 {activeRuns.length}</span>
              <strong>实时执行中的模型调用</strong>
            </div>
            <div className="monitor-active-list">
              {activeRuns.map((run) => (
                <div key={run.id || `${run.session_id}:${run.node_id}`} className="monitor-inline-strip">
                  <span>流程 <strong>{run.flow_name}</strong></span>
                  <span>节点 <strong>{run.node_label}</strong></span>
                  <span>模型 <strong>{run.card_id}{run.effort ? ` / ${run.effort}` : ''}</strong></span>
                  <span>已计 Token <strong>{formatTokens(run.total_tokens)}</strong></span>
                  <span>已耗时 <strong>{formatLatency(elapsedMs(run.status, run.latency_ms, run.started_at ?? run.created_at, now))}</strong></span>
                </div>
              ))}
            </div>
          </section>
        )}

        <div className="v3-card monitor-filters">
          <div className="monitor-filter-row">
            <label>按流程筛选<select value={flowId} disabled={busy} onChange={(event) => setFlowId(event.target.value)}>
              <option value="">全部流程</option>
              {flows.map((flow) => <option key={flow.id} value={flow.id}>{flow.name ?? flow.id}</option>)}
            </select></label>
            <label>按模型卡片筛选<select value={cardId} disabled={busy} onChange={(event) => setCardId(event.target.value)}>
              <option value="">全部模型</option>
              {[...new Set([cardId, ...modelOptions].filter(Boolean))].map((id) => <option key={id} value={id}>{id}</option>)}
            </select></label>
          </div>
        </div>

        {data && <div className="monitor-kpis" role="group" aria-label="总体指标" aria-busy={busy}>
          <div className="v3-card monitor-kpi">
            <small className="monitor-kpi-label">总 Token 消耗</small>
            <strong className="monitor-kpi-value" title={totals.total_tokens.toLocaleString('zh-CN')}>{formatTokens(totals.total_tokens)}</strong>
            <div className="monitor-kpi-submetrics muted">
              <span>输入 <strong>{formatTokens(totals.input_tokens)}</strong></span>
              <span>输出 <strong>{formatTokens(totals.output_tokens)}</strong></span>
            </div>
          </div>
          <div className="v3-card monitor-kpi">
            <small className="monitor-kpi-label">提示词缓存命中率</small>
            <strong className="monitor-kpi-value">{totals.cache_hit_rate.toFixed(1)}%</strong>
            <div className="monitor-kpi-submetrics muted">
              <span>未缓存 <strong>{formatTokens(totals.uncached_input_tokens)}</strong></span>
              <span>已缓存 <strong>{formatTokens(totals.cached_input_tokens)}</strong></span>
            </div>
          </div>
          <div className="v3-card monitor-kpi">
            <small className="monitor-kpi-label">节点调用次数</small>
            <strong className="monitor-kpi-value">{totals.calls.toLocaleString('zh-CN')}</strong>
            <div className="monitor-kpi-submetrics muted">
              <span>成功 <strong>{totals.completed.toLocaleString('zh-CN')}</strong></span>
              <span>失败 <strong>{(totals.failed - (totals.interrupted ?? 0)).toLocaleString('zh-CN')}</strong></span>
              {totals.interrupted > 0 && <span>已中断 <strong>{totals.interrupted}</strong></span>}
              {totals.partial > 0 && <span>部分完成 <strong>{totals.partial}</strong></span>}
              {totals.skipped > 0 && <span>已跳过 <strong>{totals.skipped}</strong></span>}
              {totals.unknown > 0 && <span>未知状态 <strong>{totals.unknown}</strong></span>}
              <span>思考 <strong>{formatTokens(totals.reasoning_tokens)}</strong></span>
            </div>
          </div>
          <div className="v3-card monitor-kpi">
            <small className="monitor-kpi-label">节点累计耗时</small>
            <strong className="monitor-kpi-value">{formatLatency(totals.total_latency_ms)}</strong>
            <div className="monitor-kpi-submetrics muted">
              <span>已结束节点均耗 <strong>{formatLatency(totals.avg_latency_ms)}</strong></span>
            </div>
          </div>
        </div>}

        {hints.length > 0 && (
          <section className="v3-card" aria-label="优化建议">
            <h2><Sparkles size={16} /> 消耗优化建议</h2>
            <div className="monitor-hints">
              {hints.map((hint, idx) => (
                <div key={idx} className={`monitor-hint ${hint.level}`}>
                  <strong><CircleAlert size={14} /> {hint.title}</strong>
                  <p>{hint.detail}</p>
                </div>
              ))}
            </div>
          </section>
        )}

        {!data && !notice && <p className="muted panel-status panel-loading" role="status">
          <LoaderCircle size={16} className="spinning" aria-hidden="true" />正在读取消耗监控数据…
        </p>}

        {data && totals.calls === 0 && !byNode.length && !recentSessions.length && (
          <div className="v3-card monitor-empty">
            <Activity size={26} aria-hidden="true" />
            <h2>暂无节点消耗记录</h2>
            <p className="muted">在流程库或 Antigravity / Codex 对话中运行任意 V3 流程后，每个模型节点的真实 Token 消耗、缓存命中率和耗时都会自动记录在这里。</p>
            <div><button className="primary-button" onClick={() => onFlows()}>前往流程库运行流程</button></div>
          </div>
        )}

        {byModel.length > 0 && (
          <section className="v3-card">
            <h2>按模型卡片统计</h2>
            <div className="monitor-bars">
              {byModel.map((item) => {
                const width = Math.max(4, Math.round((item.total_tokens / maxModelTokens) * 100))
                return (
                  <div className="monitor-bar-row" key={`${item.card_id}:${item.model_id}`}>
                    <div className="monitor-bar-head">
                      <span><strong>{item.card_id || '未知卡片'}</strong> <small>{item.model_id} · {item.provider}</small></span>
                      <span className="monitor-numeric">{formatTokens(item.total_tokens)} tokens · 缓存 {item.cache_hit_rate.toFixed(1)}% · {item.calls} 次 · 均耗 {formatLatency(item.avg_latency_ms)}</span>
                    </div>
                    <div className="monitor-bar-track"><div className="monitor-bar-fill" style={{ width: `${width}%` }} /></div>
                  </div>
                )
              })}
            </div>
          </section>
        )}

        {byNode.length > 0 && (
          <section className="v3-card">
            <h2 id="monitor-node-heading">逐节点消耗明细</h2>
            <div className="monitor-table-wrap" role="region" aria-labelledby="monitor-node-heading" tabIndex={0}>
              <table className="monitor-table" aria-labelledby="monitor-node-heading">
                <thead>
                  <tr>
                    <th scope="col">流程</th><th scope="col">节点</th><th scope="col">状态</th><th scope="col">模型 / 强度</th>
                    <th scope="col" className="monitor-numeric">调用</th>
                    <th scope="col" className="monitor-numeric">未缓存输入</th>
                    <th scope="col" className="monitor-numeric">输出 (思考)</th>
                    <th scope="col" className="monitor-numeric">总 Token</th>
                    <th scope="col" className="monitor-numeric">缓存率</th>
                    <th scope="col" className="monitor-numeric">已结束节点均耗</th>
                  </tr>
                </thead>
                <tbody>
                  {byNode.map((item) => (
                    <tr key={metricNodeKey(item)}>
                      <td>{item.flow_name}</td>
                      <td><strong>{item.node_label}</strong><small className="monitor-sub">{item.node_id} · {item.role}</small></td>
                      <td><RuntimeStatus status={metricStatus(item)} /></td>
                      <td>{item.card_id}<small className="monitor-sub">{item.effort || '默认'}</small></td>
                      <td className="monitor-numeric">{item.completed}/{item.calls}</td>
                      <td className="monitor-numeric">{formatTokens(item.uncached_input_tokens)}</td>
                      <td className="monitor-numeric">{formatTokens(item.output_tokens)}{item.reasoning_tokens ? ` (${formatTokens(item.reasoning_tokens)})` : ''}</td>
                      <td className="monitor-numeric"><strong>{formatTokens(item.total_tokens)}</strong></td>
                      <td className="monitor-numeric">{item.cache_hit_rate.toFixed(1)}%</td>
                      <td className="monitor-numeric">{formatLatency(item.avg_latency_ms)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )}

        {recentSessions.length > 0 && (
          <section className="v3-card">
            <h2>最近会话账单</h2>
            <div className="monitor-sessions">
              {recentSessions.slice(0, 15).map((sess) => (
                <details className="v3-node-options" key={sess.session_id}>
                  <summary className="monitor-session-summary">
                    <strong>{sess.flow_name}</strong>
                    <span className="muted">{sess.session_id.slice(0, 8)}</span>
                    <RuntimeStatus status={metricStatus(sess)} title="模型节点状态" />
                    <span className="monitor-session-metrics">
                      {formatTokens(sess.total_tokens)} tokens · 缓存 {sess.cache_hit_rate.toFixed(1)}% · {sess.calls} 次调用 · 节点累计耗时 {formatLatency(sess.total_latency_ms)}
                      {' · '}<span title={modelWallClockDescription}>{modelWallClockLabel} {formatLatency(elapsedMs(metricStatus(sess), sess.wall_clock_latency_ms, sess.started_at, now))}</span>
                    </span>
                  </summary>
                  <div className="monitor-table-wrap" role="region" aria-label={`${sess.flow_name} 的节点明细`} tabIndex={0}>
                    <table className="monitor-table" aria-label="会话节点明细">
                      <thead>
                        <tr>
                          <th scope="col">节点</th><th scope="col">模型 / 强度</th><th scope="col">状态</th>
                          <th scope="col" className="monitor-numeric">总 Token</th>
                          <th scope="col" className="monitor-numeric">提示字符</th>
                          <th scope="col" className="monitor-numeric">耗时</th>
                        </tr>
                      </thead>
                      <tbody>
                        {sess.nodes.map((node, idx) => (
                          <tr key={`${node.node_id}:${idx}`}>
                            <td>{node.node_label}</td>
                            <td>{node.card_id} · {node.effort || '默认'}</td>
                            <td><RuntimeStatus status={node.status} /></td>
                            <td className="monitor-numeric">{formatTokens(node.total_tokens)}</td>
                            <td className="monitor-numeric">{(node.prompt_chars ?? 0).toLocaleString('zh-CN')}</td>
                            <td className="monitor-numeric">{formatLatency(elapsedMs(node.status, node.latency_ms, node.started_at ?? node.created_at, now))}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </details>
              ))}
            </div>
          </section>
        )}
      </div>
    </section>
  )
}
