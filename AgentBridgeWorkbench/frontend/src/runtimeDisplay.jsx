import { useEffect, useState } from 'react'

const statusLabels = {
  running: '运行中', completed: '已完成', failed: '失败', partial: '部分完成', skipped: '已跳过',
  awaiting_human: '等待审批', rejected: '已拒绝', revision_requested: '已请求修改',
  timed_out: '已超时', cancelled: '已取消', interrupted: '已中断', retried: '已重试',
  idle: '待运行', unknown: '未知状态',
}

const statusAliases = {
  complete: 'completed', successful: 'completed', success: 'completed', succeeded: 'completed',
  ok: 'completed', error: 'failed', canceled: 'cancelled',
}

export function runtimeStatus(status) {
  const value = typeof status === 'string' ? status.trim() : ''
  const key = Object.hasOwn(statusAliases, value) ? statusAliases[value] : value
  if (Object.hasOwn(statusLabels, key)) return { key, label: statusLabels[key] }
  return { key: 'unknown', label: value ? `未知状态 · ${value}` : statusLabels.unknown }
}

export function RuntimeStatus({ status, title }) {
  const { key, label } = runtimeStatus(status)
  return <span className={`trace-state ${key}`} title={title}>{label}</span>
}

export function metricStatus(item) {
  if (!item) return 'idle'
  if (item.running > 0) return 'running'
  if (item.status) return item.status
  if (item.partial > 0 || (item.completed > 0 && item.failed > 0)) return 'partial'
  if (item.unknown > 0) return 'unknown'
  if (item.interrupted > 0 && item.interrupted === item.failed) return 'interrupted'
  if (item.failed > 0) return 'failed'
  if (item.completed > 0) return 'completed'
  if (item.skipped > 0) return 'skipped'
  return 'unknown'
}

export function metricNodeKey(item) {
  return JSON.stringify([item.flow_id, item.node_id, item.node_label, item.role, item.card_id, item.effort].map((value) => value ?? ''))
}

export function useElapsedClock(active) {
  const [, setNow] = useState(0)
  useEffect(() => {
    if (!active) return
    let timer
    function sync() {
      window.clearInterval(timer)
      if (document.hidden) return
      setNow(Date.now())
      timer = window.setInterval(() => setNow(Date.now()), 1000)
    }
    sync()
    document.addEventListener('visibilitychange', sync)
    return () => {
      document.removeEventListener('visibilitychange', sync)
      window.clearInterval(timer)
    }
  }, [active])
  return Date.now()
}

export function elapsedMs(status, recorded, startedAt, now) {
  const duration = recorded == null || !Number.isFinite(Number(recorded)) ? null : Math.max(0, Number(recorded))
  if (status !== 'running' || startedAt == null) return duration
  const start = typeof startedAt === 'number' ? startedAt : Date.parse(startedAt)
  return Number.isFinite(start) ? Math.max(duration ?? 0, now - start) : duration
}

export function formatLatency(ms) {
  if (ms == null || !Number.isFinite(Number(ms))) return '—'
  const num = Math.max(0, Number(ms))
  if (num >= 60_000) return `${(num / 60_000).toFixed(1)} min`
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)} s`
  return `${Math.round(num)} ms`
}

export function formatTokens(value) {
  const num = Number(value) || 0
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`
  if (num >= 10_000) return `${(num / 1_000).toFixed(1)}K`
  return num.toLocaleString('zh-CN')
}

export const modelWallClockLabel = '模型阶段墙钟耗时'
export const modelWallClockDescription = '从首个模型节点开始至最后一个模型节点结束，可能包括节点之间的等待。'
