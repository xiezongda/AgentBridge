import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Check, FileCheck2, MessageSquare, Monitor, Moon, Palette, Sparkles, Sun, X } from 'lucide-react'

const darkScheme = window.matchMedia('(prefers-color-scheme: dark)')

function readPreference() {
  return stored('theme', themes)
}

function getSystemTheme() {
  return darkScheme.matches ? 'dark' : 'light'
}

function subscribeToSystemTheme(listener) {
  darkScheme.addEventListener('change', listener)
  return () => darkScheme.removeEventListener('change', listener)
}

export function initializeTheme() {
  const preference = readPreference()
  document.documentElement.dataset.accent = stored('accent', accents)
  document.documentElement.dataset.motion = stored('motion', motions)
  document.documentElement.dataset.theme = preference === 'system' ? getSystemTheme() : preference
}

export function useTheme() {
  const [preference, setPreference] = useState(readPreference)
  const systemTheme = useSyncExternalStore(subscribeToSystemTheme, getSystemTheme)
  const colorMode = preference === 'system' ? systemTheme : preference

  useLayoutEffect(() => {
    document.documentElement.dataset.theme = colorMode
  }, [colorMode])

  function changeTheme(value) {
    setPreference(value)
    try {
      window.localStorage.setItem('agentbridge.theme', value)
    } catch {
      // A blocked storage policy still allows switching in the current window.
    }
  }

  return { preference, colorMode, changeTheme }
}

const accents = { iris: '靛蓝', jade: '松绿', violet: '紫藤', berry: '莓红' }
const motions = { slide: '轻移', fade: '淡入', off: '关闭' }
const themes = { system: '跟随系统', light: '浅色', dark: '深色' }

function stored(key, choices) {
  try {
    const saved = window.localStorage.getItem('agentbridge.' + key)
    if (Object.hasOwn(choices, saved)) return saved
  } catch { /* Private windows can keep an in-memory preference. */ }
  return Object.keys(choices)[0]
}

function applyLook(key, value) {
  document.documentElement.dataset[key] = value
  try { window.localStorage.setItem('agentbridge.' + key, value) } catch { /* session only */ }
}

function Appearance({ preference, onChange, dialog }) {
  const [accent, setAccent] = useState(() => document.documentElement.dataset.accent)
  const [motion, setMotion] = useState(() => document.documentElement.dataset.motion)
  return <dialog ref={dialog} className="appearance-sheet" aria-labelledby="appearance-heading"
    onClick={e => { if (e.target === dialog.current) dialog.current.close() }}>
    <div>
      <header><h2 id="appearance-heading">外观与动效</h2>
        <button type="button" className="icon-button" onClick={() => dialog.current.close()} aria-label="关闭外观设置"><X size={19} /></button>
      </header>
      <div className="appearance-preview" aria-hidden="true">
        <span><MessageSquare size={18} /></span><i /><strong><Sparkles size={17} />模型节点</strong><i /><span><FileCheck2 size={18} /></span>
      </div>
      <fieldset><legend>外观主题</legend>
        <div className="appearance-options">{Object.entries(themes).map(([value, name]) => {
          const Glyph = { system: Monitor, dark: Moon, light: Sun }[value]
          return <button type="button" key={value} aria-pressed={preference === value} onClick={() => onChange(value)}>
            <Glyph size={16} />{name}
          </button>
        })}</div>
      </fieldset>
      <fieldset><legend>主题色</legend>
        <div className="accent-options">{Object.entries(accents).map(([value, name]) =>
          <button type="button" key={value} data-accent={value} aria-pressed={accent === value}
            onClick={() => { setAccent(value); applyLook('accent', value) }}>
            <span>{accent === value && <Check size={18} />}</span>{name}
          </button>)}</div>
      </fieldset>
      <fieldset><legend>切换动画</legend>
        <div className="appearance-options">{Object.entries(motions).map(([value, name]) =>
          <button type="button" key={value} aria-pressed={motion === value}
            onClick={() => { setMotion(value); applyLook('motion', value) }}>{name}</button>)}</div>
        <small>系统开启“减少动态效果”时，自动关闭动画。</small>
      </fieldset>
    </div>
  </dialog>
}

export default function ThemeToggle({ preference, onChange, compact }) {
  const dialog = useRef(null)
  const Icon = preference === 'dark' ? Moon : preference === 'light' ? Sun : Monitor
  return <>
    <div className="theme-toggle">
      <label hidden={compact}>
        <Icon size={16} aria-hidden="true" />
        <select aria-label="外观主题" value={preference} onChange={(event) => onChange(event.target.value)}>
          {Object.entries(themes).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
        </select>
      </label>
      <button type="button" className="icon-button" aria-label="外观与动效" title="外观与动效" aria-haspopup="dialog"
        onClick={() => dialog.current.showModal()}><Palette size={18} /></button>
    </div>
    <Appearance preference={preference} onChange={onChange} dialog={dialog} />
  </>
}
