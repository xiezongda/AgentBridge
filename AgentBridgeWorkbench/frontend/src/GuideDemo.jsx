import { useEffect, useRef, useState } from 'react'
import { ArrowLeft, ArrowUpRight, Check, CheckCircle2, FileText, FlaskConical, Play, RotateCcw } from 'lucide-react'
import { api } from './api.js'

export const demoFlow = 'zotero_v3_gated'
const steps = ['输入主题', '确认候选', '核对摘录', '查看回执']

// Keep the current exercise when readers briefly switch topics. Nothing is
// started on navigation and only the two checkpoints from our own run are used.
export default function GuideDemo({ visible, close, openSession }) {
  const [topic, setTopic] = useState('城市绿地与夏季气温')
  const [session, setSession] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const heading = useRef(null)
  const page = useRef(null)
  const waiting = session?.status === 'awaiting_human' && session.checkpoint_id
  const candidate = waiting && session.gate_id === 'gate_confirm_extract' && session.preview?.offline_demo === true
    ? session.preview.candidates?.[0] : null
  const excerpt = waiting && session.gate_id === 'gate_confirm_write' && session.preview?.preview?.offline_demo === true
    ? session.preview.preview.excerpts?.[0] : null
  const completed = session?.status === 'completed' && session.output?.offline_demo === true && session.output?.applied === false
  const rejected = session?.status === 'rejected'
  const step = !session ? 0 : candidate ? 1 : excerpt ? 2 : 3

  useEffect(() => {
    if (!visible) return
    page.current.scrollTop = 0
    heading.current.focus({ preventScroll: true })
  }, [visible, step])

  async function submit(decision) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const next = session
        ? await api.resumeSession(session.session_id, {
            decision, checkpoint_id: session.checkpoint_id, harness: 'Workbench',
          })
        : await api.startSession({
            user_input: topic.trim(), harness: 'Workbench', require_offline_demo: true,
          })
      setSession(next)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  if (!visible) return null
  return <article className="guide-detail guide-demo" ref={page} aria-labelledby="practice-title" aria-busy={busy}>
    <div className="guide-intro">
      <div className="guide-tag"><FlaskConical size={16} />离线练习</div>
      <h2 id="practice-title">Zotero 审批演示</h2>
      <p>本次使用内置样例。你可以在任一审批步骤拒绝，整个练习不会调用真实模型、访问文献库或写入笔记。</p>
    </div>
    <div className="guide-instructions">
      <div className="practice-progress" aria-label="练习进度" role="list">
        {steps.map((title, index) => <span key={title} role="listitem" aria-current={index === step ? 'step' : undefined}>
          {index < step && !rejected ? <Check size={15} /> : index + 1} {title}
        </span>)}
      </div>
      <section key={step} className="practice-step" aria-labelledby="practice-step">
        <h3 tabIndex={-1} ref={heading} id="practice-step">
          {!session ? '准备一个检索主题' : candidate ? '人工审批 · 是否提取这篇文献？'
            : excerpt ? '人工审批 · 确认这条摘录吗？' : completed ? '已完成' : rejected ? '已拒绝' : '请核对当前会话'}
        </h3>
        {!session ? <>
          <p>可直接使用预填主题。练习始终返回同一份示例，方便对照操作步骤。</p>
          <label>用户输入<input value={topic} onChange={event => setTopic(event.target.value)} disabled={busy} /></label>
          <button type="button" className="primary-button" disabled={busy || !topic.trim()} onClick={() => submit()}>
            <Play size={15} />启动会话
          </button>
        </> : candidate || excerpt ? <>
          <div className="practice-preview">
            <FileText size={21} aria-hidden="true" />
            {candidate ? <div><strong>{candidate.title}</strong><p>模拟候选文献 · {topic}</p></div>
              : <div><strong>第 {excerpt.page} 页</strong><p>{excerpt.text}</p></div>}
          </div>
          <p>{candidate ? '确认候选后，工作台会生成摘录预览，再次等待你的决定。' : '核对页码和摘录原文。批准后会生成模拟回执。'}</p>
          <details><summary>查看完整预览</summary><pre>{JSON.stringify(session.preview, null, 2)}</pre></details>
          <div className="guide-actions">
            <button type="button" className="primary-button" disabled={busy} onClick={() => submit('approve')}><Check size={15} />批准并继续</button>
            <button type="button" className="secondary-button" disabled={busy} onClick={() => submit('reject')}>拒绝</button>
          </div>
        </> : <>
          {completed ? <div className="guide-result"><CheckCircle2 size={18} /><div>
            <h3>两次审批都已完成</h3><p>这份回执说明流程已经跑通，没有写入真实笔记。</p>
          </div></div> : <p>{rejected ? '流程已按你的决定停止，未写入笔记。' : session.error_message || '请打开会话记录查看实际状态。'}</p>}
          {session.output != null && <pre>{JSON.stringify(session.output, null, 2)}</pre>}
          {(completed || rejected) && <button type="button" className="secondary-button" onClick={() => setSession(null)}>
            <RotateCcw size={15} />重新练习
          </button>}
        </>}
        {error && <p className="guide-warning" role="alert">{error} 请先核对会话记录，再决定是否重试。</p>}
      </section>
      <div className="practice-footer">
        <button type="button" className="guide-next" onClick={close} disabled={busy}><ArrowLeft size={15} />返回案例</button>
        {(session || error) && <button type="button" className="guide-next" disabled={busy} onClick={() => openSession(session?.session_id)}>
          查看会话记录<ArrowUpRight size={15} />
        </button>}
      </div>
    </div>
  </article>
}
