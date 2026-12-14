import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, extname, join, resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

// Run after `npm run build`. BROWSER_BIN can point to any Chromium executable.
// Pass --workflow-picker to exercise the workflow picker with a larger fixture catalog.
const pickerOnly = process.argv.includes('--workflow-picker')
const browser = process.env.BROWSER_BIN || 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'
const dist = new URL('../frontend/dist/', import.meta.url)
const mcpApp = new URL('../mcp_app/workbench_app.html', import.meta.url)
let finished = false
const startedAt = new Date(Date.now() - 4500).toISOString()
const metricIds = ['running', 'partial', 'skipped', 'future_state', 'interrupted']
const nodeLabels = ['直播节点', '分步节点', '跳过节点', '未来节点', '中断节点']
const flow = { id: 'offline-fixture', name: '离线流程', format_version: 3, group_ids: [] }
flow.workflow = {
  name: flow.name, format_version: 3, schedule: { turn_timeout_s: 3600 }, edges: [],
  nodes: metricIds.map((id, index) => ({
    id, type: 'model', label: nodeLabels[index],
    config: { card_id: 'card-active', ...(index === 0 ? { role: 'executor' } : {}) },
  })),
}
flow.model_nodes = flow.workflow.nodes
const pickerFixtures = Array.from({ length: 14 }, (_, index) => {
  const name = index === 13 ? `名称很长的流程${'用于验证窄屏布局'.repeat(16)}` : `候选流程 ${index + 1}`
  return { id: `picker-${index + 1}`, name, format_version: 3, group_ids: [], workflow: { ...flow.workflow, name } }
})
const pickerWrites = []
let pickerReads = 0
const registry = {
  cards: [{ id: 'card-active', name: 'Fixture card', default_effort: 'high', timeout_s: 1500 }],
  active_profile: 'fixture', profiles: { fixture: { executor: { card_id: 'card-active', effort: 'medium' } } },
  bindings: { executor: { card_id: 'card-active', effort: 'low' } },
}
const room = { id: 'fixture-room', title: '离线对话', workflow_version: 1, workflow: { nodes: [] } }
const terminalTurn = {
  id: 'fixture-turn', status: 'partial', final_response: '离线返回', user_message: '离线输入',
  node_runs: [{ node_id: 'terminal', status: 'partial', latency_ms: 2500, started_at: startedAt,
    attempt_log: [{ status: 'retried', latency_ms: 100 }, { status: 'partial', latency_ms: 2400 }] },
    { node_id: 'skip', status: 'skipped' }, { node_id: 'future', status: 'future_state' }],
}
const reviewCore = {
  comparisons: [{ id: 'C1', before: '原句一', after: '建议一' }, { id: 'C2', before: '原句二', after: '建议二' }],
  changes: [{ id: 'P1', before: '磁盘原句', after: '磁盘修订建议' }],
  review_notes: ['保留审阅意见'], final_text: '完整定稿末尾',
}
const fullCoreReview = { ...reviewCore, final_text: '终'.repeat(4200) + reviewCore.final_text }
let coreCheckpoint = 'core-checkpoint-initial'
const gateDecisions = []

function nodeRows() {
  return metricIds.map((id, index) => {
    const status = id === 'running' && finished ? 'completed' : id
    const calls = status === 'skipped' ? 0 : 1
    return {
      id, status, node_id: id, node_label: nodeLabels[index], flow_id: flow.id, flow_name: flow.name,
      session_id: 'model-bill', card_id: 'card-active', role: 'executor', effort: 'medium',
      calls, completed: Number(status === 'completed'), running: Number(status === 'running'),
      failed: Number(status === 'interrupted'), interrupted: Number(status === 'interrupted'),
      partial: Number(status === 'partial'), skipped: Number(status === 'skipped'),
      input_tokens: 10, cached_input_tokens: 0, uncached_input_tokens: 10, output_tokens: 10,
      reasoning_tokens: 0, total_tokens: 20, cache_hit_rate: 0, prompt_chars: 12345,
      avg_latency_ms: 2500, total_latency_ms: 2500, latency_ms: 2500, started_at: startedAt,
    }
  })
}

function metrics() {
  const nodes = nodeRows()
  const previousCard = { ...nodes[0], card_id: 'card-old', status: 'completed', running: 0, completed: 1 }
  const totals = { ...nodes[0], calls: 4, total_latency_ms: 9000, cache_hit_rate: 10,
    failed: 1, interrupted: 1, partial: 1, skipped: 1, unknown: 1 }
  return {
    totals, active_runs: nodes.filter((row) => row.status === 'running'), by_model: [],
    by_node: [...nodes.map((row) => row.interrupted ? { ...row, status: undefined } : row), previousCard],
    recent_sessions: [{ ...totals, status: finished ? 'partial' : 'running', session_id: 'model-bill', wall_clock_latency_ms: 5000, nodes }],
  }
}

function sessions() {
  const ordinary = nodeRows().map((node) => ({
    session_id: node.node_id, flow_id: flow.id, workflow_snapshot: flow.workflow,
    flow_name: node.node_label, status: node.status, updated_at: node.status,
    usage_summary: { ...node, nodes: [node], wall_clock_latency_ms: 5000 },
    trace: [{ type: 'model', node_id: node.node_id, event: node.status }],
    active_bindings: { [node.node_id]: { card_id: 'card-active', effort: 'ultra', effort_source: 'run_override' } },
  }))
  const pending = [
    {
      session_id: 'baseline-review', checkpoint_id: 'baseline-checkpoint',
      preview: JSON.stringify(reviewCore, null, 2), preview_baseline_text_folded: true,
      preview_core_truncated: false,
    },
    {
      session_id: 'core-review', checkpoint_id: coreCheckpoint,
      preview: JSON.stringify(fullCoreReview, null, 2).slice(0, 4000) + '\n…',
      preview_core_truncated: true,
    },
  ].filter((session) => gateDecisions.every((decision) => decision.session_id !== session.session_id))
  return [...ordinary, ...pending.map((session) => ({
    ...session, flow_id: flow.id, flow_name: '离线审批', status: 'awaiting_human', gate_id: 'review',
  }))]
}

function snapshot(view) {
  return { view, metrics: metrics(), models: registry, flows: [flow], groups: [], sessions: sessions(), threads: [] }
}

const hostHtml = `<!doctype html><meta charset="utf-8"><script>
window.addEventListener('message', async ({ source, data }) => {
  if (data?.id == null) return;
  let result;
  if (data.method === 'ui/initialize') {
    result = { hostContext: { theme: 'dark' } };
  } else {
    const { name, arguments: args } = data.params;
    const response = name === 'get_session' ? await fetch('/mock-gate?session_id=' + encodeURIComponent(args.session_id))
      : name === 'resume_flow' ? await fetch('/mock-approval', { method: 'POST', body: JSON.stringify(args) })
      : await fetch('/mock-snapshot?tab=' + encodeURIComponent(args.tab));
    result = { structuredContent: await response.json() };
  }
  source.postMessage({ jsonrpc: '2.0', id: data.id, result }, '*');
});
</script><iframe id="mcp" src="/mcp" width="900" height="740"></iframe>`

const server = createServer(async (request, response) => {
  const url = new URL(request.url, 'http://localhost')
  let payload
  switch (url.pathname) {
    case '/api/health': payload = {}; break
    case '/api/models': case '/api/templates': case '/api/v3/groups':
    case '/api/v3/threads': payload = []; break
    case '/api/v3/project-flows': payload = pickerOnly ? [{ flow_id: flow.id, project_id: 'picker-project' }] : []; break
    case '/api/projects': payload = { projects: [], bindings: [] }; break
    case '/api/tools': payload = { tools: [] }; break
    case '/api/registry': payload = { ...registry, workbench_cards: registry.cards }; break
    case '/api/conversations': payload = [room]; break
    case '/api/conversations/fixture-room': payload = { ...room, turns: [terminalTurn] }; break
    case '/api/conversations/fixture-room/messages':
      await delay(3000)
      payload = { ...terminalTurn, id: 'new-turn' }
      break
    case '/api/v3/flows':
      pickerReads += 1
      payload = pickerOnly ? [flow, ...pickerFixtures] : [flow]
      break
    case '/api/v3/validate': payload = { valid: true }; break
    case `/api/templates/${flow.id}`:
      if (request.method === 'PUT' || request.method === 'PATCH') {
        const chunks = []
        for await (const chunk of request) chunks.push(chunk)
        const data = JSON.parse(Buffer.concat(chunks))
        if (request.method === 'PATCH') {
          pickerWrites.push(data)
          if (data.name === '拒绝保存') {
            response.writeHead(500, { 'Content-Type': 'application/json' }).end(JSON.stringify({ error: '测试用的保存失败' }))
            return
          }
          await delay(150)
          flow.name = data.name
          flow.workflow = { ...flow.workflow, name: data.name }
        } else {
          flow.workflow = data.workflow
        }
      }
      payload = flow
      break
    case '/api/v3/metrics': payload = metrics(); break
    case '/api/sessions': payload = sessions(); break
    case '/mock-snapshot': payload = snapshot(url.searchParams.get('tab')); break
    case '/mock-gate': {
      const session = sessions().find((item) => item.session_id === url.searchParams.get('session_id'))
      payload = { ...session, preview: fullCoreReview, preview_core_truncated: false }
      break
    }
    case '/mock-approval': {
      const chunks = []
      for await (const chunk of request) chunks.push(chunk)
      gateDecisions.push(JSON.parse(Buffer.concat(chunks)))
      payload = { status: 'completed' }
      break
    }
    default:
      if (url.pathname.startsWith('/api/sessions/')) {
        payload = sessions().find((session) => session.session_id === url.pathname.split('/').at(-1))
      }
  }
  if (payload !== undefined) {
    response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(payload))
    return
  }
  const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css', '.svg': 'image/svg+xml' }
  const filename = url.pathname === '/' ? 'index.html' : url.pathname.slice(1)
  try {
    const contents = url.pathname === '/mcp-host' ? hostHtml : await readFile(url.pathname === '/mcp' ? mcpApp : new URL(filename, dist))
    response.writeHead(200, { 'Content-Type': types[extname(filename)] ?? 'text/html; charset=utf-8' }).end(contents)
  } catch {
    response.writeHead(404).end()
  }
})

async function waitFor(read, label, timeout = 10000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    const value = await read()
    if (value) return value
    await delay(100)
  }
  throw new Error(`Timed out waiting for ${label}`)
}

function runningBadge(doc) {
  const badge = doc.querySelector('.trace-state.running, .badge.running')
  return badge && { text: badge.textContent.trim(), color: doc.defaultView.getComputedStyle(badge).color }
}

function assertBlue(badge) {
  assert.equal(badge.text, '运行中')
  const [red, , blue] = badge.color.match(/\d+/g).map(Number)
  assert.ok(blue > red, `Expected blue running badge, got ${badge.color}`)
}

const profile = await mkdtemp(join(tmpdir(), 'agentbridge-ui-'))
server.listen(0, '127.0.0.1')
await once(server, 'listening')
const base = `http://127.0.0.1:${server.address().port}`
const chrome = spawn(browser, ['--headless=new', '--no-sandbox', '--disable-gpu', '--disable-background-networking',
  '--disable-component-update', '--no-first-run', `--user-data-dir=${profile}`, '--remote-debugging-port=0', `${base}/`], { windowsHide: true })
let browserError = ''
chrome.on('error', (error) => { browserError += error.message })
chrome.stderr.on('data', (data) => { browserError += data.toString() })
let socket

async function checkWorkflowPicker({ dom, text, click, command }) {
  const name = '#run-flow input[aria-label="流程名称"]'
  const toggle = '#run-flow button[aria-label="选择流程"]'
  const list = '#run-flow [role="listbox"]'
  const cloneDialog = '[role="dialog"][aria-label="复制新建流程"]'
  const project = '#run-flow select'
  const value = () => dom((selector) => document.querySelector(selector)?.value, name)
  const projectValue = () => dom((selector) => document.querySelector(selector)?.value, project)
  const editable = () => dom((selector) => document.querySelector(selector)?.readOnly === false, name)
  const expanded = () => dom((selector) => document.querySelector(selector)?.getAttribute('aria-expanded') === 'true', toggle)
  const typeName = (next) => dom((selector, inputValue) => {
    const input = document.querySelector(selector)
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, inputValue)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  }, name, next)
  async function pointerClick(selector) {
    const point = await dom((locator) => {
      const element = document.querySelector(locator)
      element.scrollIntoView({ block: 'nearest' })
      const rect = element.getBoundingClientRect()
      return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 }
    }, selector)
    await command('Input.dispatchMouseEvent', { ...point, type: 'mousePressed', button: 'left', clickCount: 1 })
    await command('Input.dispatchMouseEvent', { ...point, type: 'mouseReleased', button: 'left', clickCount: 1 })
  }
  async function key(key) {
    const keyCode = { Enter: 13, Escape: 27, ArrowDown: 40 }[key]
    await command('Input.dispatchKeyEvent', { type: 'rawKeyDown', key, code: key, windowsVirtualKeyCode: keyCode })
    await command('Input.dispatchKeyEvent', { type: 'keyUp', key, code: key, windowsVirtualKeyCode: keyCode })
  }

  await waitFor(() => text('button[title="流程库"]'), 'workflow library navigation')
  await click('button[title="流程库"]')
  const originalName = flow.name
  await waitFor(async () => await value() === originalName, 'initial workflow name')
  assert.match(await text('#run-flow'), /单轮总超时\s*3600 秒/)
  await pointerClick(name)
  assert.equal(await expanded(), false)
  await typeName('放弃修改')
  await key('Escape')
  assert.equal(await value(), originalName)
  await pointerClick(name)
  await typeName('   ')
  await key('Enter')
  assert.equal(await value(), originalName)
  await pointerClick(name)
  await key('Enter')
  assert.deepEqual(pickerWrites, [])

  await pointerClick(name)
  await typeName('  键盘保存名称  ')
  const initialReads = pickerReads
  await key('Enter')
  await waitFor(async () => pickerReads > initialReads && await value() === '键盘保存名称' && await editable(), 'rename and catalog reload')
  assert.deepEqual(pickerWrites, [{ name: '键盘保存名称' }])
  await pointerClick(name)
  await typeName('失焦保存名称')
  await pointerClick('#run-flow .v3-actions button[aria-haspopup="dialog"]')
  await waitFor(() => text(cloneDialog), 'clone dialog after rename on blur')
  await waitFor(async () => pickerWrites.length === 2 && await value() === '失焦保存名称' && await editable(), 'rename on blur')
  assert.deepEqual(pickerWrites[1], { name: '失焦保存名称' })
  assert.deepEqual(await dom((selector) => {
    const dialog = document.querySelector(selector)
    return [dialog.querySelector('select').value, dialog.querySelector('input').value]
  }, cloneDialog), [flow.id, '失焦保存名称（副本）'])
  await key('Escape')
  await waitFor(async () => !await text(cloneDialog), 'clone dialog closes')

  await pointerClick(name)
  await typeName('拒绝保存')
  await key('Enter')
  await waitFor(async () => (await text('#run-flow')).includes('测试用的保存失败'), 'rename error feedback')
  assert.equal(await value(), '失焦保存名称')
  assert.equal(pickerWrites.length, 3)

  await pointerClick(toggle)
  await waitFor(expanded, 'expanded workflow list')
  assert.equal(await text(`${list} [aria-selected="true"]`), '失焦保存名称')
  await key('Escape')
  await waitFor(async () => !await expanded(), 'Escape closes the workflow list')
  await pointerClick(toggle)
  await waitFor(expanded, 'workflow list reopens')
  await pointerClick(toggle)
  await waitFor(async () => !await expanded(), 'toggle click closes the workflow list')
  await pointerClick(toggle)
  await waitFor(expanded, 'workflow list opens for outside click')
  await pointerClick('.flow-library-page .page-title h1')
  await waitFor(async () => !await expanded(), 'outside click closes the workflow list')
  assert.equal(await value(), '失焦保存名称')

  await dom((selector) => {
    const select = document.querySelector(selector)
    select.value = 'picker-project'
    select.dispatchEvent(new Event('change', { bubbles: true }))
  }, project)
  assert.equal(await projectValue(), 'picker-project')
  await pointerClick(toggle)
  await waitFor(expanded, 'workflow list opens on the current workflow')
  await key('Enter')
  await waitFor(async () => !await expanded(), 'current workflow confirmation closes the list')
  assert.equal(await value(), '失焦保存名称')
  assert.equal(await projectValue(), 'picker-project')

  await pointerClick(toggle)
  await waitFor(expanded, 'workflow list opens for keyboard navigation')
  assert.equal(await dom(() => document.activeElement?.getAttribute('role')), 'listbox')
  const nextWorkflow = await dom((selector) => {
    const options = [...document.querySelectorAll(`${selector} [role="option"]`)]
    const active = options.findIndex((option) => option.dataset.active === 'true')
    return options[(active + 1) % options.length]?.textContent
  }, list)
  await key('ArrowDown')
  assert.equal(await text(`${list} [data-active="true"]`), nextWorkflow)
  await key('Enter')
  await waitFor(async () => await value() === nextWorkflow, 'keyboard selection of another workflow')
  await waitFor(async () => !await expanded(), 'workflow selection closes the list')
  assert.equal(await projectValue(), '')
  assert.equal(pickerWrites.length, 3)

  await command('Emulation.setDeviceMetricsOverride', { width: 640, height: 720, deviceScaleFactor: 1, mobile: false })
  const backgrounds = []
  for (const theme of ['light', 'dark']) {
    await dom((next) => {
      const select = document.querySelector('.theme-toggle select')
      select.value = next
      select.dispatchEvent(new Event('change', { bubbles: true }))
    }, theme)
    assert.equal(await dom(() => document.documentElement.dataset.theme), theme)
    await pointerClick(toggle)
    await waitFor(expanded, `${theme} narrow workflow list`)
    const layout = await dom((selector) => {
      const menu = document.querySelector(selector)
      menu.scrollTop = 0
      const rect = menu.getBoundingClientRect()
      const options = [...menu.querySelectorAll('[role="option"]')]
      const firstOption = options[0].getBoundingClientRect()
      const lastOption = options.at(-1).getBoundingClientRect()
      return {
        fullyVisible: rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight + 1,
        scrollable: lastOption.bottom > rect.bottom && firstOption.top >= rect.top,
        horizontalOverflow: menu.scrollWidth > menu.clientWidth,
        background: getComputedStyle(menu).backgroundColor,
      }
    }, list)
    assert.ok(layout.fullyVisible, `${theme} menu fits in the viewport`)
    assert.ok(layout.scrollable, `${theme} menu limits the height of long catalogs`)
    assert.equal(layout.horizontalOverflow, false, `${theme} menu accommodates long names`)
    backgrounds.push(layout.background)
    await pointerClick(`${list} [role="option"]:last-child`)
    await waitFor(async () => await value() === pickerFixtures.at(-1).name, `${theme} scrolled option selection`)
    await waitFor(async () => !await expanded(), `${theme} workflow selection closes the list`)
  }
  assert.notEqual(...backgrounds)

  await pointerClick(toggle)
  await waitFor(expanded, 'workflow list before opening saved workflow')
  const savedOption = await dom((selector, expectedName) => {
    const options = [...document.querySelectorAll(`${selector} [role="option"]`)]
    return `#${CSS.escape(options.find((option) => option.textContent === expectedName).id)}`
  }, list, flow.name)
  await pointerClick(savedOption)
  await waitFor(async () => await value() === flow.name, 'saved workflow selection')
  await pointerClick(name)
  await typeName('编辑器读取新名称')
  await pointerClick('#run-flow .v3-actions button:first-child')
  const editorName = '.v3-flow-settings input[type="text"], .v3-flow-settings input:not([type])'
  await waitFor(async () => await dom((selector) => document.querySelector(selector)?.value, editorName) === '编辑器读取新名称', 'editor loads freshly renamed workflow')
  assert.deepEqual(pickerWrites.at(-1), { name: '编辑器读取新名称' })
  await click('button[title="运行流程"]')
  await waitFor(async () => await value() === '当前草稿 · 编辑器读取新名称', 'draft selected on return to the Run Workflow form')
  assert.equal(await editable(), false)
  assert.match(await text('#run-flow'), /单轮总超时\s*3600 秒/)
  assert.equal(await dom(() => document.querySelector('#run-flow .v3-actions button[aria-haspopup="dialog"]').disabled), true)
  console.log('Workflow picker rename, selection, and narrow light and dark theme checks passed.')
}

async function checkRuntimeStatus({ dom, text, click, evaluate }) {
  await waitFor(() => text('.turn-trace'), 'chat trace')
  const trace = await text('.turn-trace')
  for (const label of ['部分完成', '已跳过', '未知状态 · future_state', '已重试', '2.5 s']) assert.ok(trace.includes(label), label)
  await dom(() => {
    const input = document.querySelector('textarea[aria-label="消息"]')
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(input, '离线运行请求')
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.form.requestSubmit()
  })
  await waitFor(() => text('.run-pending'), 'pending chat')
  assertBlue(await evaluate(`(${runningBadge})(document)`))
  const chatTime = await text('.run-pending')
  await waitFor(async () => {
    const current = await text('.run-pending')
    return current && current !== chatTime
  }, 'chat elapsed to grow')

  await click('button[title="消耗监控"]')
  await waitFor(() => text('.monitor-session-summary'), 'React billing')
  await click('.monitor-session-summary')
  assertBlue(await evaluate(`(${runningBadge})(document)`))
  const reactBill = await text('table[aria-label="会话节点明细"]')
  for (const label of ['运行中', '部分完成', '已跳过', '未知状态 · future_state', '已中断']) assert.ok(reactBill.includes(label), label)
  assert.match(await text('.monitor-kpis'), /失败 0已中断 1/)
  const interruptedBadge = '.monitor-table[aria-labelledby="monitor-node-heading"] .trace-state.interrupted'
  assert.equal(await text(interruptedBadge), '已中断')
  const interruptedElapsed = 'table[aria-label="会话节点明细"] tbody tr:last-child td:last-child'
  assert.equal(await text(interruptedElapsed), '2.5 s')
  const reactRun = '.monitor-active-list .monitor-inline-strip span:last-child'
  await click('.monitor-page input[type="checkbox"]')
  const reactStart = await text(reactRun)
  await waitFor(async () => parseFloat((await text(reactRun))?.replace('已耗时', '')) > parseFloat(reactStart.replace('已耗时', '')), 'React model elapsed to grow between refreshes')
  assert.equal(await text(interruptedElapsed), '2.5 s')
  assert.match(await text('.monitor-session-summary'), /节点累计耗时 9\.0 s.*模型阶段墙钟耗时/)

  await click('button[title="流程库"]')
  await waitFor(() => text('.flow-monitor-table-wrap .trace-state.running'), 'React flow running row')
  assert.equal(await text('.flow-monitor-table-wrap .trace-state.completed'), '已完成')
  assert.equal(await text('.flow-monitor-table-wrap .trace-state.partial'), '部分完成')
  assert.equal(await text('.flow-monitor-table-wrap .trace-state.interrupted'), '已中断')
  const [interruptedColor, idleColor] = await dom(() => ['interrupted', 'skipped'].map((status) =>
    getComputedStyle(document.querySelector(`.flow-monitor-table-wrap .trace-state.${status}`)).color))
  assert.notEqual(interruptedColor, idleColor)
  assert.match(await text('.flow-monitor-body .monitor-inline-strip'), /已中断 1/)
  assert.equal(await text('.v3-session-list .trace-state.skipped'), '已跳过')
  assert.equal(await text('.v3-session-list .trace-state.interrupted'), '已中断')
  await click('.v3-session-list button:first-child')
  await waitFor(() => text('.v3-session-detail .trace-state.running'), 'React V3 session running badge')
  assert.match(await text('.v3-session-detail .monitor-inline-strip'), /节点累计耗时.*模型阶段墙钟耗时/)
  assert.match(await text('.v3-session-detail'), /单轮总超时\s*3600 秒/)
  assert.match(await text('.v3-session-detail'), /ultra · 本轮临时覆盖/)
  finished = true
  await waitFor(() => text('.v3-session-detail .trace-state.completed'), 'React V3 session completion')
  await click('button[title="流程库"]')
  await dom(() => [...document.querySelectorAll('button')].find((button) => button.textContent.includes('打开流程'))?.click())
  await waitFor(() => text('.v3-flow-settings'), 'V3 flow editor')
  const seconds = '.v3-flow-settings input[type="number"]'
  assert.equal(await dom((selector) => document.querySelector(selector).value, seconds), '3600')
  const changeSeconds = (value) => dom((selector, next) => {
    const input = document.querySelector(selector)
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, next)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  }, seconds, value)
  for (const invalid of ['0', '-3', '1.5']) {
    await changeSeconds(invalid)
    assert.equal(await dom((selector) => document.querySelector(selector).getAttribute('aria-invalid'), seconds), 'true')
  }
  await click('[data-id="running"]')
  await waitFor(async () => (await text('.inspector'))?.includes('medium · 模型总开关 · 当前配置档'), 'role-based effort in editor')
  await click('[data-id="partial"]')
  await waitFor(async () => (await text('.inspector'))?.includes('high · 模型库 · 模型卡默认值'), 'card-based effort in editor')
  await changeSeconds('')
  await dom(() => [...document.querySelectorAll('button')].find((button) => button.textContent.includes('保存模板'))?.click())
  await waitFor(() => !Object.hasOwn(flow.workflow.schedule, 'turn_timeout_s'), 'cleared turn timeout to save')
  await click('button[title="运行流程"]')
  await waitFor(async () => (await text('#run-flow'))?.includes('1800 秒'), 'default timeout in run page')
  await click('button[title="消耗监控"]')
  await waitFor(() => text('.monitor-session-summary .trace-state.partial'), 'React terminal bill')
  assert.match(await text('.monitor-session-summary'), /节点累计耗时 9\.0 s.*模型阶段墙钟耗时 5\.0 s/)
  const reactTerminal = 'table[aria-label="会话节点明细"] tbody tr:first-child td:last-child'
  assert.equal(await text(reactTerminal), '2.5 s')
  await delay(1100)
  assert.equal(await text(reactTerminal), '2.5 s')

  // Switch to the MCP host, keeping the production app inside an actual iframe.
  finished = false
  await evaluate(`location.href = ${JSON.stringify(base + '/mcp-host')}; true`)
  const mcp = (fn, ...args) => evaluate(`document.querySelector('#mcp')?.contentDocument && (${fn})(document.querySelector('#mcp').contentDocument,${args.map(JSON.stringify).join(',')})`)
  const mcpText = (selector) => mcp((doc, sel) => doc.querySelector(sel)?.textContent.trim(), selector)
  const mcpClick = (selector) => mcp((doc, sel) => doc.querySelector(sel)?.click(), selector)
  await waitFor(() => mcpText('.session-bill summary'), 'MCP billing')
  await mcpClick('.session-bill summary')
  assertBlue(await mcp(runningBadge))
  const mcpRun = '.session-bill tbody tr:first-child [data-elapsed-start]'
  const mcpStart = await mcpText(mcpRun)
  await waitFor(async () => (await mcpText(mcpRun)) !== mcpStart, 'MCP model elapsed to grow')
  finished = true
  await waitFor(() => mcpText('.session-bill tbody tr:first-child .badge.completed'), 'MCP model completion')
  assert.equal(await mcpText('.session-bill[open] tbody tr:first-child td:last-child'), '2.5 s')
  assert.match(await mcpText('.session-bill summary'), /节点累计耗时 9\.0 s\s+· 模型阶段墙钟耗时 5\.0 s/)
  await delay(1100)
  assert.equal(await mcpText('.session-bill tbody tr:first-child td:last-child'), '2.5 s')
  assert.equal(await mcpText('.session-bill .badge.skipped'), '已跳过')
  assert.equal(await mcpText('.session-bill .badge.unknown'), '未知状态 · future_state')
  assert.equal(await mcpText('.session-bill .badge.interrupted'), '已中断')
  assert.equal(await mcpText('.card:not(:has(.session-bill)) tbody .badge.interrupted'), '已中断')
  assert.match(await mcpText('.kpis'), /失败 0 · 已中断 1/)
  await mcpClick('[data-tab="flows"]')
  await waitFor(() => mcpText('tbody .badge.skipped'), 'MCP flow statuses')
  assert.equal(await mcpText('tbody .badge.interrupted'), '已中断')
  const [mcpInterruptedColor, mcpSkippedColor] = await mcp((doc) => ['interrupted', 'skipped'].map((status) =>
    doc.defaultView.getComputedStyle(doc.querySelector(`tbody .badge.${status}`)).color))
  assert.notEqual(mcpInterruptedColor, mcpSkippedColor)
  await mcpClick('[data-tab="sessions"]')
  await waitFor(() => mcpText('.card-head .badge.partial'), 'MCP session statuses')
  assert.equal(await mcpText('.card-head .badge.interrupted'), '已中断')
  assert.match(await mcpText('.card details'), /ultra\s*· 本轮临时覆盖/)

  await mcpClick('#chk-live')
  const gateButton = (id, action) => `[data-sid="${id}"][data-gate-action="${action}"]`
  const disabled = (selector) => mcp((doc, sel) => doc.querySelector(sel)?.disabled, selector)
  const baselineApprove = gateButton('baseline-review', 'approve')
  const preview = (id, label) => mcpText(`.card:has([data-sid="${id}"]) pre[aria-label="${label}"]`)
  const foldedPreview = await preview('baseline-review', '审批预览')
  for (const text of ['C1', 'C2', 'P1', '建议一', '建议二', '磁盘修订建议', '保留审阅意见', '完整定稿末尾']) {
    assert.ok(foldedPreview.includes(text), text)
  }
  assert.equal(await disabled(baselineApprove), false)
  await mcpClick(baselineApprove)
  await waitFor(() => gateDecisions.length === 1, 'MCP approval of folded baseline')
  assert.equal(gateDecisions[0].full_preview_sha256, undefined)
  await waitFor(async () => await disabled(baselineApprove) === undefined, 'completed gate to leave the snapshot')

  const coreApprove = gateButton('core-review', 'approve')
  const fullButton = '[data-full-gate-preview][data-sid="core-review"]'
  assert.equal(await disabled(coreApprove), true)
  for (const action of ['revise', 'reject']) assert.equal(await disabled(gateButton('core-review', action)), false)
  assert.match(await mcpText('.card:has([data-sid="core-review"]) [role="status"]'), /核心内容已截断/)
  await mcpClick(coreApprove)
  assert.equal(gateDecisions.length, 1)
  coreCheckpoint = 'core-checkpoint-replacement'
  await mcpClick(fullButton)
  await waitFor(async () => (await mcpText('.notice.err'))?.includes('检查点已更新'), 'stale full preview to be rejected')
  assert.equal(await disabled(coreApprove), true)
  await mcpClick(fullButton)
  await waitFor(async () => await disabled(coreApprove) === false, 'MCP approval after full preview')
  assert.match(await preview('core-review', '完整审批预览'), /完整定稿末尾/)
  await mcpClick(coreApprove)
  await waitFor(() => gateDecisions.length === 2, 'MCP approval with the current checkpoint after full preview')
  assert.equal(gateDecisions[1].checkpoint_id, coreCheckpoint)
  assert.equal(gateDecisions[1].full_preview_sha256, undefined)
  console.log('Production React and MCP App status, timing and model setting checks passed.')
}

try {
  const port = await waitFor(async () => (await readFile(join(profile, 'DevToolsActivePort'), 'utf8').catch(() => '')).split('\n')[0], 'Chromium DevTools port', 20000)
  const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()
  const page = targets.find((target) => target.type === 'page' && target.url.startsWith(base))
  assert.ok(page, 'Expected local fixture page')
  socket = new WebSocket(page.webSocketDebuggerUrl)
  await new Promise((resolveSocket, rejectSocket) => {
    socket.addEventListener('open', resolveSocket, { once: true })
    socket.addEventListener('error', rejectSocket, { once: true })
  })
  let messageId = 0
  async function command(method, params) {
    const id = ++messageId
    return new Promise((resolveValue, rejectValue) => {
      const receive = ({ data }) => {
        const message = JSON.parse(data)
        if (message.id !== id) return
        socket.removeEventListener('message', receive)
        if (message.error || message.result.exceptionDetails) rejectValue(new Error(JSON.stringify(message)))
        else resolveValue(message.result)
      }
      socket.addEventListener('message', receive)
      socket.send(JSON.stringify({ id, method, params }))
    })
  }
  const evaluate = async (expression) => (await command('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })).result.value
  const dom = (fn, ...args) => evaluate(`(${fn})(${args.map((arg) => JSON.stringify(arg)).join(',')})`)
  const text = (selector) => dom((sel) => document.querySelector(sel)?.textContent.trim(), selector)
  const click = (selector) => dom((sel) => document.querySelector(sel)?.click(), selector)
  if (pickerOnly) {
    await checkWorkflowPicker({ dom, text, click, command })
  } else {
    await checkRuntimeStatus({ dom, text, click, evaluate })
  }
} catch (error) {
  if (browserError) console.error(browserError)
  throw error
} finally {
  socket?.close()
  if (chrome.exitCode === null && chrome.signalCode === null) {
    chrome.kill()
    await Promise.race([once(chrome, 'exit'), delay(2000)])
  }
  server.closeAllConnections()
  await new Promise((done) => server.close(done))
  if (dirname(resolve(profile)) === resolve(tmpdir())) await rm(profile, { recursive: true, force: true, maxRetries: 3 }).catch(() => {})
}
