import { useState } from 'react'
import { Check, Copy } from 'lucide-react'

export default function SessionHandoff({ sessionId }) {
  const [status, setStatus] = useState('')
  const instruction = '请通过 AgentBridge 的 get_session 查看这个会话，先报告当前进度和待处理事项。不要重新启动流程，也不要代为审批、重试或写入。\n'
    + JSON.stringify({ session_id: sessionId })
  async function copy() {
    try {
      await navigator.clipboard.writeText(instruction)
      setStatus('copied')
    } catch {
      setStatus('manual')
    }
  }
  return <>
    <button type="button" className="secondary-button" aria-label="复制接管指令" onClick={copy}>
      {status === 'copied' ? <Check size={15} /> : <Copy size={15} />}
      {status === 'copied' ? '已复制接管指令' : '复制接管指令'}
    </button>
    {status === 'manual' && <label>请手动复制接管指令
      <textarea rows={3} readOnly value={instruction} autoFocus onFocus={e => e.target.select()} spellCheck={false} />
    </label>}
  </>
}
