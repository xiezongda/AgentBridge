import { useEffect, useId, useRef, useState } from 'react'
import { ChevronDown } from 'lucide-react'

function positionList(field, list) {
  const anchor = field.getBoundingClientRect()
  const viewportHeight = document.documentElement.clientHeight
  const gap = 4
  const below = Math.max(0, viewportHeight - anchor.bottom - gap)
  const above = Math.max(0, anchor.top - gap)
  list.style.left = `${anchor.left}px`
  list.style.width = `${anchor.width}px`
  const openAbove = below < Math.min(list.scrollHeight, above)
  list.style.top = openAbove ? 'auto' : `${anchor.bottom + gap}px`
  list.style.bottom = openAbove ? `${viewportHeight - anchor.top + gap}px` : 'auto'
  list.style.setProperty('--run-flow-list-space', `${openAbove ? above : below}px`)
}

export default function RunFlowPicker({ chosen, options, busy, onSelect, onRename, children }) {
  const id = useId()
  const field = useRef(null)
  const trigger = useRef(null)
  const list = useRef(null)
  const [expanded, setExpanded] = useState(false)
  const [activeId, setActiveId] = useState(null)
  const [edit, setEdit] = useState(null)
  const [saving, setSaving] = useState(null)
  const [error, setError] = useState(null)
  const name = chosen?.name ?? ''
  const edited = edit ?? saving
  const value = edited?.id === chosen?.id ? edited?.value ?? name : name
  const choice = options.findIndex((flow) => flow.id === activeId)
  const readOnlyHint = !chosen ? '暂无可运行模板' : chosen.readOnlyHint
  const canChoose = !busy && options.length > 0
  const feedback = error?.id === chosen?.id ? error?.text : null

  useEffect(() => {
    if (!expanded) return
    const popup = list.current
    if (!canChoose) {
      popup.hidePopover()
      return
    }
    const reposition = (event) => {
      if (event.target !== popup) positionList(field.current, popup)
    }
    window.addEventListener('resize', reposition)
    window.addEventListener('scroll', reposition, true)
    return () => {
      window.removeEventListener('resize', reposition)
      window.removeEventListener('scroll', reposition, true)
    }
  }, [expanded, canChoose])

  useEffect(() => {
    if (expanded && choice >= 0) list.current.children[choice]?.scrollIntoView({ block: 'nearest' })
  }, [expanded, choice])

  async function saveName() {
    if (busy || saving || readOnlyHint || !edit) return
    setEdit(null)
    if (edit.id !== chosen.id) return
    const nextName = edit.value.trim()
    if (nextName === name) return
    if (!nextName) {
      setError({ id: chosen.id, text: '流程名称不能为空。' })
      return
    }
    setSaving({ id: chosen.id, value: nextName })
    try {
      await onRename(chosen, nextName)
    } catch (err) {
      setError({ id: chosen.id, text: `重命名失败：${err.message}` })
    } finally {
      setSaving(null)
    }
  }

  function openList(key) {
    const selected = options.find((flow) => flow.id === chosen?.id)
    setActiveId((selected ?? (key === 'ArrowUp' ? options.at(-1) : options[0])).id)
    list.current.showPopover()
    positionList(field.current, list.current)
    list.current.focus()
  }

  function choose(flow) {
    if (flow.id !== chosen?.id) {
      onSelect(flow.id)
      setError(null)
    }
    list.current.hidePopover()
    trigger.current.focus()
  }

  function listKeys(event) {
    if (event.key === 'Tab') {
      list.current.hidePopover()
      return
    }
    if (event.key === 'Escape' || event.key === 'Enter') {
      event.preventDefault()
      if (event.key === 'Enter' && choice >= 0) choose(options[choice])
      else {
        list.current.hidePopover()
        trigger.current.focus()
      }
      return
    }
    const step = { ArrowUp: -1, ArrowDown: 1 }[event.key]
    if (!step) return
    event.preventDefault()
    const next = choice < 0 ? (step < 0 ? options.length - 1 : 0) : (choice + step + options.length) % options.length
    setActiveId(options[next].id)
  }

  return <>
    <div className="v3-inline">
      <div className="run-flow-picker">
        <label htmlFor={`${id}-name`}>流程</label>
        <div ref={field} className="run-flow-field">
          <input id={`${id}-name`} aria-label="流程名称" aria-describedby={feedback ? `${id}-feedback` : undefined}
            aria-invalid={Boolean(feedback) || undefined} value={value} placeholder={readOnlyHint}
            title={readOnlyHint ?? name} readOnly={Boolean(readOnlyHint || saving)} disabled={busy}
            onChange={(event) => {
              setEdit({ id: chosen.id, value: event.target.value })
              setError(null)
            }}
            onBlur={saveName}
            onKeyDown={(event) => {
              if (event.nativeEvent.isComposing || event.keyCode === 229) return
              if (event.key === 'Enter') {
                event.preventDefault()
                saveName()
              } else if (event.key === 'Escape') {
                setEdit(null)
                setError(null)
              }
            }} />
          <button ref={trigger} type="button" className="run-flow-trigger" aria-label="选择流程" title="选择流程"
            disabled={!canChoose} aria-haspopup="listbox" aria-expanded={expanded} aria-controls={`${id}-list`}
            popoverTarget={`${id}-list`} onClick={(event) => {
              event.preventDefault()
              if (list.current.matches(':popover-open')) list.current.hidePopover()
              else openList()
            }}
            onKeyDown={(event) => {
              if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
              event.preventDefault()
              openList(event.key)
            }}><ChevronDown size={16} aria-hidden="true" /></button>
        </div>
        <div ref={list} id={`${id}-list`} className="run-flow-list" popover="auto" role="listbox" tabIndex={-1}
          aria-label="选择流程" aria-activedescendant={choice >= 0 ? `${id}-option-${choice}` : undefined}
          onToggle={(event) => setExpanded(event.newState === 'open')} onKeyDown={listKeys}>
          {options.map((flow, index) => <div key={flow.id} id={`${id}-option-${index}`} role="option"
            aria-selected={flow.id === chosen?.id} data-active={flow.id === activeId || undefined}
            onClick={() => choose(flow)}>{flow.name}</div>)}
        </div>
      </div>
      {children}
    </div>
    {saving && <small className="run-flow-feedback" role="status">正在保存名称…</small>}
    {feedback && <small className="run-flow-feedback error-text" id={`${id}-feedback`} role="alert">{feedback}</small>}
  </>
}
