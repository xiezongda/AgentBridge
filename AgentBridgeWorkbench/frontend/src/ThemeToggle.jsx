import { useLayoutEffect, useState, useSyncExternalStore } from 'react'
import { Monitor, Moon, Sun } from 'lucide-react'

const preferenceKey = 'agentbridge.theme'
const darkScheme = window.matchMedia('(prefers-color-scheme: dark)')

function readPreference() {
  try {
    const saved = window.localStorage.getItem(preferenceKey)
    return saved === 'dark' || saved === 'light' ? saved : 'system'
  } catch {
    return 'system'
  }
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
      window.localStorage.setItem(preferenceKey, value)
    } catch {
      // A blocked storage policy still allows switching in the current window.
    }
  }

  return { preference, colorMode, changeTheme }
}

export default function ThemeToggle({ preference, onChange }) {
  const Icon = preference === 'dark' ? Moon : preference === 'light' ? Sun : Monitor
  return (
    <label className="theme-toggle">
      <span className="theme-toggle-label"><Icon size={15} aria-hidden="true" />外观主题</span>
      <select value={preference} onChange={(event) => onChange(event.target.value)}>
        <option value="system">跟随系统</option>
        <option value="dark">深色</option>
        <option value="light">浅色</option>
      </select>
    </label>
  )
}
