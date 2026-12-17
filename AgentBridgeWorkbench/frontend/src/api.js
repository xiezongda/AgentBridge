async function request(path, { method = 'GET', body, signal } = {}) {
  const response = await fetch(path, {
    method,
    signal,
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = payload?.error
    throw new Error(typeof detail === 'string' ? detail : `请求失败 (${response.status})`)
  }
  return payload
}

const item = (path, id) => `${path}/${encodeURIComponent(id)}`
const write = (path, method, body) => request(path, { method, body })

// The initiating document owns the heartbeat, even when the user changes workbench panels.
async function sessionWrite(path, data = {}) {
  if (data.background === true || typeof window === 'undefined') return write(path, 'POST', data)
  const client_token = crypto.randomUUID()
  const controller = new AbortController()
  const heartbeat = () => request('/api/tasks/heartbeat', {
    method: 'POST', body: { client_token }, signal: controller.signal,
  }).catch(() => {}) // The server enforces the configured loss threshold.
  const timer = window.setInterval(heartbeat, 5000)
  function stop() {
    window.clearInterval(timer)
    controller.abort()
    window.removeEventListener('pagehide', disconnect)
  }
  function disconnect() {
    stop()
    fetch('/api/tasks/disconnect', {
      method: 'POST', keepalive: true, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_token }),
    }).catch(() => {})
  }
  window.addEventListener('pagehide', disconnect)
  try {
    const result = write(path, 'POST', { ...data, client_token })
    heartbeat()
    return await result
  } finally {
    stop()
  }
}

async function list(path, key, signal) {
  const payload = await request(path, { signal })
  const records = Array.isArray(payload) ? payload : payload?.[key]
  if (!Array.isArray(records)) throw new Error('服务返回了无效的列表数据。')
  return records
}

export async function archiveRequest(action, params, signal) {
  const response = await fetch('/api/history/' + action, {
    method: 'POST', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json', 'X-AgentBridge-History': '1' },
    body: JSON.stringify(params),
  })
  const value = await response.json()
  if (!response.ok) throw new Error(value.error || '无法访问历史库。')
  return value
}

export const api = {
  health: () => request('/api/health'),
  setup: (signal) => request('/api/setup', { signal }),
  saveSetup: (data) => write('/api/setup', 'POST', data),
  environment: (signal) => request('/api/environment', { signal }),
  safetySummary: (signal) => request('/api/network-recovery/summary', { signal }),
  networkRecovery: (signal) => request('/api/network-recovery', { signal }),
  saveNetworkRecovery: (data) => write('/api/network-recovery', 'PUT', data),
  models: () => list('/api/models', 'models'),
  createModel: (model) => write('/api/models', 'POST', model),
  updateModel: (id, model) => write(item('/api/models', id), 'PUT', model),
  deleteModel: (id) => write(item('/api/models', id), 'DELETE'),
  testModel: (id) => write(`${item('/api/models', id)}/test`, 'POST', {}),
  templates: ({ includeV3 = false } = {}) => list(includeV3 ? '/api/templates?include_v3=1' : '/api/templates', 'templates'),
  template: (id) => request(item('/api/templates', id)),
  createTemplate: (template) => write('/api/templates', 'POST', template),
  updateTemplate: (id, template) => write(item('/api/templates', id), 'PUT', template),
  renameTemplate: (id, name) => write(item('/api/templates', id), 'PATCH', { name }),
  deleteTemplate: (id) => write(item('/api/templates', id), 'DELETE'),
  conversations: () => list('/api/conversations', 'conversations'),
  conversation: (id, signal) => request(item('/api/conversations', id), { signal }),
  createConversation: (data) => write('/api/conversations', 'POST', data),
  updateConversation: (id, data) => write(item('/api/conversations', id), 'PUT', data),
  deleteConversation: (id) => write(item('/api/conversations', id), 'DELETE'),
  updateWorkflow: (id, data) => write(`${item('/api/conversations', id)}/workflow`, 'PUT', data),
  sendMessage: (id, message) => write(`${item('/api/conversations', id)}/messages`, 'POST', { message }),
  restoreWorkflow: (id, turnId) => write(`${item('/api/conversations', id)}/restore-turn-workflow/${encodeURIComponent(turnId)}`, 'POST', {}),
  validate: (workflow, requireExecutable, signal) => request('/api/workflows/validate', {
    method: 'POST', body: { workflow, require_executable: requireExecutable }, signal,
  }),
  previewPrompt: (data, signal) => request('/api/workflows/preview-prompt', { method: 'POST', body: data, signal }),
  exportWorkflow: (data) => write('/api/workflows/export', 'POST', data),
  importWorkflow: (data) => write('/api/workflows/import', 'POST', data),
  registry: (signal) => request('/api/registry', { signal }),
  bindRegistryRole: (data) => write('/api/registry/binding', 'PUT', data),
  registryProfile: (data) => write('/api/registry/profile', 'POST', data),
  syncRegistryCards: () => write('/api/registry/sync-cards', 'POST', {}),
  tools: (signal) => request('/api/tools', { signal }),
  updateToolSettings: (data) => write('/api/tools/settings', 'PUT', data),
  v3Flows: (signal) => list('/api/v3/flows', 'flows', signal),
  usageMetrics: ({ sessionId, flowId, cardId, limit } = {}, signal) => {
    const params = new URLSearchParams()
    if (sessionId) params.set('session_id', sessionId)
    if (flowId) params.set('flow_id', flowId)
    if (cardId) params.set('card_id', cardId)
    if (limit) params.set('limit', String(limit))
    const suffix = params.toString() ? `?${params.toString()}` : ''
    return request(`/api/v3/metrics${suffix}`, { signal })
  },
  clearUsageMetrics: (sessionId) => request(
    sessionId ? `/api/v3/metrics?session_id=${encodeURIComponent(sessionId)}` : '/api/v3/metrics',
    { method: 'DELETE' },
  ),
  v3Groups: (signal) => list('/api/v3/groups', 'groups', signal),
  createFlowGroup: (name) => write('/api/v3/groups', 'POST', { name }),
  deleteFlowGroup: (groupId) => write(item('/api/v3/groups', groupId), 'DELETE'),
  addFlowToGroup: (groupId, flowId) => write(`${item('/api/v3/groups', groupId)}/flows`, 'POST', { flow_id: flowId }),
  removeFlowFromGroup: (groupId, flowId) => write(item(`${item('/api/v3/groups', groupId)}/flows`, flowId), 'DELETE'),
  updateFlowGroups: (flowId, groupIds) => write(`${item('/api/v3/flows', flowId)}/groups`, 'PUT', { group_ids: groupIds }),
  cloneFlow: (data) => write('/api/v3/clone-flow', 'POST', data),
  projects: (signal) => request('/api/projects', { signal }),
  project: (id, signal) => request(item('/api/projects', id), { signal }),
  saveProject: (data) => write('/api/projects', 'POST', data),
  projectAction: (id, action, body, signal) => request(`${item('/api/projects', id)}/${action}`, { method: 'POST', body, signal }),
  preflight: (body, signal) => request('/api/projects/preflight', { method: 'POST', body, signal }),
  projectFlows: () => list('/api/v3/project-flows'),
  bindProjectFlow: (data) => write('/api/v3/project-flows', 'POST', data),
  compileIntent: (intent, saveAsTemplate) => write('/api/v3/compile-intent', 'POST', {
    intent, save_as_template: saveAsTemplate,
  }),
  convertV2: (data) => write('/api/v3/convert-v2', 'POST', data),
  validateV3: (workflow, signal) => request('/api/v3/validate', {
    method: 'POST', body: { workflow }, signal,
  }),
  threads: (signal) => list('/api/v3/threads', 'threads', signal),
  thread: async (id, signal) => (await request(item('/api/v3/threads', id), { signal })).thread,
  createThread: async (data) => (await write('/api/v3/threads', 'POST', data)).thread,
  tasks: (signal) => request('/api/tasks', { signal }),
  controlTask: (data) => write('/api/tasks/control', 'POST', data),
  sessions: () => list('/api/sessions', 'sessions'),
  session: (id, signal) => request(item('/api/sessions', id), { signal }),
  startSession: (data) => sessionWrite('/api/sessions', data),
  continueSession: (id, data) => sessionWrite(`${item('/api/sessions', id)}/continue`, data),
  resumeSession: (id, data) => sessionWrite(`${item('/api/sessions', id)}/resume`, data),
  retrySession: (id, data) => sessionWrite(`${item('/api/sessions', id)}/retry`, data ?? {}),
}
