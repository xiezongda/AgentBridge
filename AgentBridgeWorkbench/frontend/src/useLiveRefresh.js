import { useEffect, useRef } from 'react'

// For read-only UI snapshots only. Run heartbeats and submissions have a separate lifecycle.
export function useLiveRefresh(read, interval, enabled, live, scope) {
  const latest = useRef(read)
  useEffect(() => { latest.current = read }, [read])
  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    let timer
    let pending = false
    let initial = true
    async function refresh() {
      clearTimeout(timer)
      if (controller.signal.aborted || pending || document.hidden) return
      pending = true
      try {
        await latest.current(controller.signal, !initial)
      } finally {
        pending = false
        initial = false
        if (live && !controller.signal.aborted && !document.hidden) timer = setTimeout(refresh, interval)
      }
    }
    function visibility() {
      if (document.hidden) clearTimeout(timer)
      else if (initial || live) refresh()
    }
    document.addEventListener('visibilitychange', visibility)
    refresh()
    return () => {
      document.removeEventListener('visibilitychange', visibility)
      controller.abort()
      clearTimeout(timer)
    }
  }, [enabled, interval, live, scope])
}
