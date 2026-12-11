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
async function list(path, key, signal) {
  const payload = await request(path, { signal })
  const records = Array.isArray(payload) ? payload : payload?.[key]
  if (!Array.isArray(records)) throw new Error('服务返回了无效的列表数据。')
  return records
}

export const api = {
  health: () => request('/api/health'),
  environment: (signal) => request('/api/environment', { signal }),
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
  sessions: () => list('/api/sessions', 'sessions'),
  session: (id, signal) => request(item('/api/sessions', id), { signal }),
  startSession: (data) => write('/api/sessions', 'POST', data),
  continueSession: (id, data) => write(`${item('/api/sessions', id)}/continue`, 'POST', data),
  resumeSession: (id, data) => write(`${item('/api/sessions', id)}/resume`, 'POST', data),
  retrySession: (id, data) => write(`${item('/api/sessions', id)}/retry`, 'POST', data ?? {}),
}
