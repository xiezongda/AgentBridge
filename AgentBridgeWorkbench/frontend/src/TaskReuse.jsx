import { FileCheck2, History } from 'lucide-react'

const labels = {
  during: '上次执行期间变动', changed: '上次完成后变动', added: '新出现', removed: '已移除',
  missing: '未找到', unknown: '需核对', stable: '元数据相同',
}

function directory(path = '') {
  const name = path.trim().replaceAll('\\', '/').replace(/\/+$/, '')
  return /^[a-z]:\//i.test(name) ? name.toLowerCase() : name
}

export function taskSources(records, projectId, workdir) {
  const root = directory(workdir)
  return root ? (records ?? []).filter(row =>
    row.reuse_ref && row.status === 'completed' && (row.project_id ?? '') === projectId &&
    directory(row.reuse_workdir) === root) : []
}

export function TaskSource({ options, value, onChange, disabled, stale, workdir }) {
  const selected = options.find(row => row.session_id === value?.session_id && row.revision === value.revision)
  const hint = !workdir.trim() ? '选择项目或填写工作目录后，可从同一目录的已完成记录中选择。'
    : !options.length ? '该目录暂时没有可复用的已完成任务。已有共享会话可在上方选择。'
    : '换流程继续同一件事时再选择。只写新增要求，点「运行前预览」核对将带入的内容。'
  return <div className="v3-reuse">
    <label><span><History size={16} aria-hidden="true" />复用上次任务</span>
      <select aria-label="复用上次任务" value={stale ? 'changed' : selected?.session_id ?? ''}
        disabled={disabled || (!options.length && !stale)} onChange={e => {
          onChange(options.find(row => row.session_id === e.target.value)?.reuse_ref ?? null)
        }}>
        <option value="">新任务，不带上次记录</option>
        {stale && <option value="changed" disabled>上次所选记录已变化</option>}
        {options.map(row => <option key={row.session_id} value={row.session_id}>
          {row.workflow_snapshot?.name ?? row.flow_id} · {row.harness || 'Workbench'} 发起 · {new Date(row.updated_at).toLocaleString()} · {row.session_id.slice(0, 8)}
        </option>)}
      </select>
    </label>
    {stale ? <small className="error-text" role="alert">来源已变化。请重新选择，或切回新任务。</small>
      : <small>{selected ? '将带入结果摘要和相关文件的变化线索。旧审批不生效。请在「运行前预览」里核对。' : hint}</small>}
  </div>
}

export function TaskReceipt({ value, preview = false, running = false }) {
  if (!value) return null
  const { nodes = [], files = {}, harness, kind, turn, session_id: id } = value
  const origin = ({ thread: '共享会话', turn: '上一轮', linked: '关联任务' })[kind]
  const sent = nodes.filter(n => n.entries)
  const delivery = preview ? '待发送的背景' : sent.length ? '已带入上次任务'
    : running ? '等待模型节点' : '本轮未带入上次任务'
  return <div className="v3-reuse v3-reuse-receipt">
    <strong><FileCheck2 size={16} aria-hidden="true" />{delivery}</strong>
    <small>{origin} · {harness} 发起 · 第 {turn} 轮 · <code title={id}>{id.slice(0, 8)}</code></small>
    {!preview && !!nodes.length && <p>{nodes.map(n =>
      n.node_id + (n.entries ? ' 收到 ' + n.entries + '/' + value.entries + ' 条' : ' 输入预算不足，未带入')
    ).join('，')}</p>}
    {Object.keys(files).length ? <details className="v3-reuse-files">
      <summary>文件变化线索 · {Object.values(files).flat().length} 个文件</summary>
      {Object.entries(labels).map(([key, label]) => files[key]?.length > 0 &&
        <p key={key}><b>{label}</b>　{files[key].join('、')}</p>)}
      <small>只核对上次提过的文件。大小、文件标识和时间戳相同，内容仍需按任务要求验证。</small>
    </details> : <small>上次没有可对比的文件记录，需核对实际文件。</small>}
    {value.files_limited && <small>已达到本次文件跟踪上限（{value.file_limit} 个）。</small>}
    {value.summary_compacted && <small>上次结果已提取要点，完整内容请查看原会话。</small>}
    {value.limited && <small>背景超过摘要预算，部分条目已缩短或省略。</small>}
  </div>
}
