import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, extname, join, resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

// Run after `npm run build`. BROWSER_BIN can point to any Chromium executable.
const browser = process.env.BROWSER_BIN || 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'
const dist = new URL('../frontend/dist/', import.meta.url)
const mcpApp = new URL('../mcp_app/workbench_app.html', import.meta.url)
let finished = false
const startedAt = new Date(Date.now() - 4500).toISOString()
const metricIds = ['running', 'partial', 'skipped', 'future_state']
const nodeLabels = ['直播节点', '分步节点', '跳过节点', '未来节点']
const flow = { id: 'offline-fixture', name: '离线流程', format_version: 3, group_ids: [] }
flow.workflow = {
  name: flow.name, format_version: 3, schedule: { turn_timeout_s: 3600 }, edges: [],
  nodes: metricIds.map((id, index) => ({
    id, type: 'model', label: nodeLabels[index],
    config: { card_id: 'card-active', ...(index === 0 ? { role: 'executor' } : {}) },
  })),
}
flow.model_nodes = flow.workflow.nodes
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

function nodeRows() {
  return metricIds.map((id, index) => {
    const status = id === 'running' && finished ? 'completed' : id
    const calls = status === 'skipped' ? 0 : 1
    return {
      id, status, node_id: id, node_label: nodeLabels[index], flow_id: flow.id, flow_name: flow.name,
      session_id: 'model-bill', card_id: 'card-active', role: 'executor', effort: 'medium',
      calls, completed: Number(status === 'completed'), running: Number(status === 'running'),
      failed: 0, partial: Number(status === 'partial'), skipped: Number(status === 'skipped'),
      input_tokens: 10, cached_input_tokens: 0, uncached_input_tokens: 10, output_tokens: 10,
      reasoning_tokens: 0, total_tokens: 20, cache_hit_rate: 0, prompt_chars: 12345,
      avg_latency_ms: 2500, total_latency_ms: 2500, latency_ms: 2500, started_at: startedAt,
    }
  })
}

function metrics() {
  const nodes = nodeRows()
  const previousCard = { ...nodes[0], card_id: 'card-old', status: 'completed', running: 0, completed: 1 }
  const totals = { ...nodes[0], calls: 3, total_latency_ms: 9000, cache_hit_rate: 10, partial: 1, skipped: 1, unknown: 1 }
  return {
    totals, active_runs: nodes.filter((row) => row.status === 'running'), by_model: [], by_node: [...nodes, previousCard],
    recent_sessions: [{ ...totals, status: finished ? 'partial' : 'running', session_id: 'model-bill', wall_clock_latency_ms: 5000, nodes }],
  }
}

function sessions() {
  return nodeRows().map((node) => ({
    session_id: node.node_id, flow_id: flow.id, workflow_snapshot: flow.workflow,
    flow_name: node.node_label, status: node.status, updated_at: node.status,
    usage_summary: { ...node, nodes: [node], wall_clock_latency_ms: 5000 },
    trace: [{ type: 'model', node_id: node.node_id, event: node.status }],
    active_bindings: { [node.node_id]: { card_id: 'card-active', effort: 'ultra', effort_source: 'run_override' } },
  }))
}

function snapshot(view) {
  return { view, metrics: metrics(), models: registry, flows: [flow], groups: [], sessions: sessions(), threads: [] }
}

const hostHtml = `<!doctype html><meta charset="utf-8"><script>
window.addEventListener('message', async ({ source, data }) => {
  if (data?.id == null) return;
  const result = data.method === 'ui/initialize' ? { hostContext: { theme: 'dark' } } : {
    structuredContent: await (await fetch('/mock-snapshot?tab=' + encodeURIComponent(data.params.arguments.tab))).json(),
  };
  source.postMessage({ jsonrpc: '2.0', id: data.id, result }, '*');
});
</script><iframe id="mcp" src="/mcp" width="900" height="740"></iframe>`

const server = createServer(async (request, response) => {
  const url = new URL(request.url, 'http://localhost')
  let payload
  switch (url.pathname) {
    case '/api/health': payload = {}; break
    case '/api/models': case '/api/templates': case '/api/v3/groups': case '/api/v3/project-flows':
    case '/api/v3/threads': payload = []; break
    case '/api/tools': payload = { tools: [] }; break
    case '/api/registry': payload = { ...registry, workbench_cards: registry.cards }; break
    case '/api/conversations': payload = [room]; break
    case '/api/conversations/fixture-room': payload = { ...room, turns: [terminalTurn] }; break
    case '/api/conversations/fixture-room/messages':
      await delay(3000)
      payload = { ...terminalTurn, id: 'new-turn' }
      break
    case '/api/v3/flows': payload = [flow]; break
    case '/api/v3/validate': payload = { valid: true }; break
    case `/api/templates/${flow.id}`:
      if (request.method === 'PUT') {
        const chunks = []
        for await (const chunk of request) chunks.push(chunk)
        flow.workflow = JSON.parse(Buffer.concat(chunks)).workflow
      }
      payload = flow
      break
    case '/api/v3/metrics': payload = metrics(); break
    case '/api/sessions': payload = sessions(); break
    case '/mock-snapshot': payload = snapshot(url.searchParams.get('tab')); break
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
  async function evaluate(expression) {
    const id = ++messageId
    return new Promise((resolveValue, rejectValue) => {
      const receive = ({ data }) => {
        const message = JSON.parse(data)
        if (message.id !== id) return
        socket.removeEventListener('message', receive)
        if (message.error || message.result.exceptionDetails) rejectValue(new Error(JSON.stringify(message)))
        else resolveValue(message.result.result.value)
      }
      socket.addEventListener('message', receive)
      socket.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, awaitPromise: true, returnByValue: true } }))
    })
  }
  const dom = (fn, ...args) => evaluate(`(${fn})(${args.map((arg) => JSON.stringify(arg)).join(',')})`)
  const text = (selector) => dom((sel) => document.querySelector(sel)?.textContent.trim(), selector)
  const click = (selector) => dom((sel) => document.querySelector(sel)?.click(), selector)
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
  for (const label of ['运行中', '部分完成', '已跳过', '未知状态 · future_state']) assert.ok(reactBill.includes(label), label)
  const reactRun = '.monitor-active-list .monitor-inline-strip span:last-child'
  await click('.monitor-page input[type="checkbox"]')
  const reactStart = await text(reactRun)
  await waitFor(async () => parseFloat((await text(reactRun))?.replace('已耗时', '')) > parseFloat(reactStart.replace('已耗时', '')), 'React model elapsed to grow between refreshes')
  assert.match(await text('.monitor-session-summary'), /节点累计耗时 9\.0 s.*模型阶段墙钟耗时/)

  await click('button[title="流程库"]')
  await waitFor(() => text('.flow-monitor-table-wrap .trace-state.running'), 'React flow running row')
  assert.equal(await text('.flow-monitor-table-wrap .trace-state.completed'), '已完成')
  assert.equal(await text('.flow-monitor-table-wrap .trace-state.partial'), '部分完成')
  assert.equal(await text('.v3-session-list .trace-state.skipped'), '已跳过')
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
  await mcpClick('[data-tab="flows"]')
  await waitFor(() => mcpText('tbody .badge.skipped'), 'MCP flow statuses')
  await mcpClick('[data-tab="sessions"]')
  await waitFor(() => mcpText('.card-head .badge.partial'), 'MCP session statuses')
  assert.match(await mcpText('.card details'), /ultra\s*· 本轮临时覆盖/)
  console.log('Production React and MCP App status, timing and model setting checks passed.')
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
