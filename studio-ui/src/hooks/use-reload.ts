import { useCallback, useEffect, useRef } from "react"

/** Refresh the current query even when a mutation started on a different page. */
export function useReload(load: (signal: AbortSignal) => Promise<void>) {
  const reload = useRef<(() => void) | null>(null)
  useEffect(() => {
    let pending: AbortController | undefined
    reload.current = () => {
      pending?.abort()
      pending = new AbortController()
      void load(pending.signal)
    }
    reload.current()
    return () => {
      pending?.abort()
      reload.current = null
    }
  }, [load])
  return useCallback(() => reload.current?.(), [])
}
