import { useEffect, useRef, useState } from 'react'
import {
  ArrowRight, ArrowUpRight, BookOpen, Check, CheckCircle2, ChevronRight, Copy, Info,
  Search, SlidersHorizontal, X,
} from 'lucide-react'
import { api } from './api.js'
import { SafetyButton } from './RunSafety.jsx'
import { scenarios } from './guideTopics.js'
import GuideDemo, { demoFlow } from './GuideDemo.jsx'
import './guide.css'

const topics = scenarios.flatMap(group => group.cases)
const actions = {
  demo: { label: '打开离线演示', flow: demoFlow },
  literature: { label: '打开文献素材流', flow: 'zotero_obsidian_live' },
  engineering: { label: '打开工程流程', flow: 'engineering_build_flow' },
  research: { label: '打开科研流程', flow: 'research_project_flow' },
  tools: { label: '本地工具配置', entry: { target: 'tool-settings' } },
  intent: { label: '白话生成流程', entry: { openIntent: true } },
  parallel: { label: '新建并行对话', template: 'parallel_synth' },
  blank: { label: '打开空白对话模板', template: 'blank' },
  setup: { label: '设置向导' },
  projects: { label: '项目中心' },
  models: { label: '打开模型库' },
  registry: { label: '模型总开关 & MCP' },
  tasks: { label: '后台任务中心' },
  usage: { label: '消耗监控' },
  flows: { label: '打开流程库' },
  history: { label: '历史检索' },
  memory: { label: '记忆管理中心' },
}

function findTopics(query) {
  const words = query.toLowerCase().trim().split(/\s+/)
  return scenarios.map(group => ({
    ...group,
    cases: group.cases.filter(item => {
      const text = [group.group, item.title, item.keywords, item.intro, item.tag, ...item.steps.flat()].join(' ').toLowerCase()
      return words.every(word => text.includes(word))
    }),
  })).filter(group => group.cases.length)
}

function ExampleText({ prompts }) {
  const [which, setWhich] = useState(0)
  const [notice, setNotice] = useState('')
  const [, text] = prompts[which]
  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      setNotice('已复制')
    } catch {
      setNotice('请选中文字手动复制')
    }
  }
  return <section className="guide-sample" aria-label="可复制的示例">
    <div className="guide-sample-bar">
      {prompts.length === 1 ? <strong>{prompts[0][0]}</strong> :
        <div className="guide-variants" role="group" aria-label="选择示例">
          {prompts.map(([title], index) =>
            <button type="button" key={title} aria-pressed={which === index} onClick={() => {
              setWhich(index)
              setNotice('')
            }}>{title}</button>)}
        </div>}
      <button type="button" className="guide-copy" onClick={copy}>
        {notice === '已复制' ? <Check size={14} /> : <Copy size={14} />}
        <span role="status">{notice || '复制示例'}</span>
      </button>
    </div>
    <p tabIndex={0}>{text}</p>
  </section>
}

function OpenActions({ item, navigate, templates, catalog, openDemo }) {
  const controls = item.actions.map(id => {
    if (id === 'safety') return { id }
    const { label, template, flow, entry } = actions[id]
    const action = { id, label, open: () => navigate(id) }
    if (entry) action.open = () => navigate('flows', entry)
    if (template) {
      action.open = () => navigate('new', template)
      if (!templates.some(row => row.id === template)) action.note = '当前没有找到对应的对话模板，请先核对模板列表。'
    }
    if (flow) {
      const found = catalog.rows?.find(row => row.id === flow && row.format_version === 3)
      const demo = id === 'demo'
      if (catalog.failed) action.note = '无法读取本机流程库，请检查服务后重试。'
      else if (!catalog.rows) action.note = '正在核对本机流程…'
      else if (!found && !demo) action.note = '当前流程库没有对应的模板，请手动选择其他流程。'
      else if (demo && !found) action.info = '流程库中没有这份模板。练习使用内置样例，不会新增模板。'
      else if (demo && found.offline_demo === false) {
        action.info = '你的「' + found.name + '」已改动。练习会使用内置原版，保留你的流程和模型绑定。'
      } else if (demo && found.offline_demo !== true) {
        action.note = '当前服务无法确认离线演示。请重启更新后的工作台服务再试。'
      }
      if (found && !demo) action.label = '打开「' + found.name + '」'
      action.open = demo ? openDemo : () => navigate('flows', { flowId: flow, target: 'run-flow' })
    }
    return action
  })
  return <>
    <div className="guide-actions">
      {controls.map(({ id, label, open, note }, index) => {
        const className = index ? 'secondary-button' : 'primary-button'
        return id === 'safety' ? <SafetyButton key={id} className={className} /> :
          <button type="button" className={className} key={id} disabled={!!note} onClick={open}>
            {label}<ArrowUpRight size={15} aria-hidden="true" />
          </button>
      })}
    </div>
    {controls.map(({ id, note, info }) => (note || info) &&
      <p key={id} className={note ? 'guide-warning' : 'guide-info'} role="status">{note || info}</p>)}
  </>
}

export default function GuidePanel({ topic, changeTopic, navigate, templates }) {
  const [query, setQuery] = useState('')
  const [practice, setPractice] = useState(false)
  const [catalog, setCatalog] = useState({})
  const groups = findTopics(query)
  const matches = groups.flatMap(group => group.cases)
  const current = matches.find(item => item.id === topic) ?? matches[0]
  const demoVisible = practice && current?.id === 'demo'
  const next = topics.find(item => item.id === current?.next)
  const selected = useRef(null)
  const article = useRef(null)
  const search = useRef(null)

  useEffect(() => {
    const controller = new AbortController()
    api.v3Flows(controller.signal).then(rows => {
      if (!controller.signal.aborted) setCatalog({ rows })
    }).catch(() => {
      if (!controller.signal.aborted) setCatalog({ failed: true })
    })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    selected.current?.scrollIntoView({ block: 'nearest' })
    if (article.current) article.current.scrollTop = 0
  }, [current?.id, demoVisible])

  function clear() {
    setQuery('')
    search.current?.focus()
  }

  return <section className="v3-page guide-page">
    <header className="page-header">
      <div className="page-title"><h1>快速上手 &amp; 案例</h1></div>
      <button type="button" className="secondary-button" onClick={() => navigate('setup')}><SlidersHorizontal size={15} />设置向导</button>
      <button type="button" className="secondary-button" onClick={() => navigate('flows')}><ArrowUpRight size={15} />打开流程库</button>
    </header>
    <div className="guide-layout">
      <nav className="guide-index" aria-label="案例目录">
        <div className="guide-search">
          <Search size={16} aria-hidden="true" />
          <input ref={search} type="search" aria-label="搜索案例" placeholder="搜索案例，如 VPN、记忆" value={query}
            onChange={e => setQuery(e.target.value)} onKeyDown={e => {
              if (e.nativeEvent.isComposing) return
              if (e.key === 'Escape') clear()
              if (e.key === 'Enter' && current) { changeTopic(current.id); article.current?.focus() }
            }} />
          {query && <button type="button" className="icon-button" aria-label="清空搜索" onClick={clear}><X size={14} /></button>}
        </div>
        <div className="guide-list">
          {groups.map(group => <section key={group.group}>
            <h2>{group.group}</h2>
            {group.cases.map(item => {
              const active = item.id === current?.id
              return <button type="button" key={item.id} data-topic={item.id} aria-current={active ? 'page' : undefined}
                ref={active ? selected : undefined} onClick={() => changeTopic(item.id)}>
                <item.icon size={16} aria-hidden="true" /><span>{item.title}</span>
                {active && <ChevronRight size={14} aria-hidden="true" />}
              </button>
            })}
          </section>)}
        </div>
        {current && <select className="guide-select" aria-label="选择案例" value={current.id} onChange={e => changeTopic(e.target.value)}>
          {groups.map(group => <optgroup label={group.group} key={group.group}>
            {group.cases.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
          </optgroup>)}
        </select>}
      </nav>
      <GuideDemo visible={demoVisible} close={() => setPractice(false)}
        openSession={sessionId => navigate('flows', { sessionId, flowId: demoFlow, target: sessionId ? undefined : 'run-flow' })} />
      {demoVisible ? null : current ? <article className="guide-detail" key={current.id} ref={article} tabIndex={-1} aria-labelledby="guide-title">
        <div className="guide-intro">
          <div className="guide-tag"><current.icon size={16} aria-hidden="true" />{current.tag}</div>
          <h2 id="guide-title">{current.title}</h2>
          <p>{current.intro}</p>
          <OpenActions item={current} navigate={navigate} templates={templates} catalog={catalog} openDemo={() => setPractice(true)} />
        </div>
        <div className="guide-instructions">
          <ol>{current.steps.map(([heading, step], index) =>
            <li key={heading}>
              <span className="guide-count" aria-hidden="true">{index + 1}</span>
              <div><h3>{heading}</h3><p>{step}</p></div>
            </li>)}</ol>
          {current.prompts && <ExampleText prompts={current.prompts} />}
          <div className="guide-result">
            <CheckCircle2 size={17} aria-hidden="true" />
            <div><h3>完成后你会看到</h3><p>{current.result}</p></div>
          </div>
          {current.tip && <aside className="guide-tip"><Info size={16} aria-hidden="true" /><p>{current.tip}</p></aside>}
          {next && <button type="button" className="guide-next" onClick={() => { setQuery(''); changeTopic(next.id) }}>
            <span>接着看</span>{next.title}<ArrowRight size={15} aria-hidden="true" />
          </button>}
        </div>
      </article> : <div className="guide-empty" role="status">
        <BookOpen size={27} aria-hidden="true" /><h2>没有匹配的案例</h2>
        <p>试试「换模型」「重连」或「项目」。</p>
        <button type="button" className="secondary-button" onClick={clear}>显示全部案例</button>
      </div>}
    </div>
  </section>
}
