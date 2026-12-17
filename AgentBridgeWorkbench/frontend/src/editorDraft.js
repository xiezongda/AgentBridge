import { isV3 } from './v3Options.jsx'

export const makeId = (prefix) => `${prefix}_${globalThis.crypto?.randomUUID?.() ?? `${Date.now()}_${Math.random().toString(36).slice(2, 10)}`}`

export function editorDraft(workflow) {
  const draft = structuredClone(workflow)
  draft.edges.forEach((edge) => { if (!edge.id) edge.id = makeId('edge') })
  if (isV3(draft)) {
    const graph = new Map(draft.nodes.map((node) => [node.id, { incoming: 0, level: 0, targets: [] }]))
    for (const { source, target } of draft.edges) {
      graph.get(source).targets.push(target)
      graph.get(target).incoming += 1
    }
    const queue = draft.nodes.filter((node) => graph.get(node.id).incoming === 0)
    const columns = new Map()
    const nodes = new Map(draft.nodes.map((node) => [node.id, node]))
    for (const { id } of queue) {
      const { level, targets } = graph.get(id)
      const node = nodes.get(id)
      const row = columns.get(level) ?? 0
      if (!node.position) node.position = { x: 55 + level * 218, y: 100 + row * 125 }
      columns.set(level, row + 1)
      for (const target of targets) {
        const entry = graph.get(target)
        entry.level = Math.max(entry.level, level + 1)
        entry.incoming -= 1
        if (entry.incoming === 0) queue.push(nodes.get(target))
      }
    }
    return draft
  }
  if (draft.workspace) {
    const { sandbox_mode_override, ...workspace } = draft.workspace
    if (sandbox_mode_override != null) workspace.sandbox_mode = sandbox_mode_override
    draft.workspace = workspace
  }
  for (const node of draft.nodes) {
    if (node.type !== 'model') continue
    const config = node.config ?? (node.config = {})
    const settings = { ...node, ...config }
    const sandbox = settings.sandbox_mode_override ?? settings.sandbox_mode
    delete node.sandbox_mode_override
    delete node.sandbox_mode
    delete config.sandbox_mode
    if (sandbox != null) config.sandbox_mode_override = sandbox
  }
  return draft
}
