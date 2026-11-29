export const isV3 = (record) => (record?.format_version ?? record?.workflow?.format_version) === 3
export const registryRoles = ['coordinator', 'executor', 'scientist', 'planner', 'extractor', 'screen', 'reviewer']
const registryEfforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']

export function registryCards(snapshot) {
  const cards = snapshot?.cards
  return Array.isArray(cards) ? cards : Object.entries(cards ?? {}).map(([id, card]) => ({ id, ...card }))
}

export function CardOptions({ cards, current }) {
  return <>
    {current && !cards.some((card) => card.id === current) && <option value={current}>{current}</option>}
    {cards.map((card) => <option key={card.id} value={card.id}>{card.name || card.model_id || card.id}</option>)}
  </>
}

export function EffortOptions({ current }) {
  return <>
    {current && !registryEfforts.includes(current) && <option value={current}>{current}</option>}
    {registryEfforts.map((effort) => <option key={effort}>{effort}</option>)}
  </>
}
