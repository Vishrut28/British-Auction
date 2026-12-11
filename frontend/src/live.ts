import { useEffect, useRef, useState } from 'react'

// Live updates over WebSocket. The server only says "RFQ n changed"; the page
// then refetches over REST, so what it shows always comes from one place.
// See backend/app/live.py.

export type LiveState = 'connecting' | 'live' | 'offline'

export function liveUrl(path: string, loc: Pick<Location, 'protocol' | 'host'> = window.location) {
  return `${loc.protocol === 'https:' ? 'wss:' : 'ws:'}//${loc.host}${path}`
}

/** Wait before reconnect attempt `n` (0-based): 1 s, 2 s, 4 s … capped at 15 s. */
export function reconnectDelay(attempt: number): number {
  return Math.min(1000 * 2 ** attempt, 15_000)
}

/**
 * Subscribes to `path` (null = don't connect) and calls `onChange` whenever
 * the server reports a change. Reconnects with backoff after a drop.
 */
export function useLiveUpdates(path: string | null, onChange: () => void): LiveState {
  const [state, setState] = useState<LiveState>('connecting')
  const onChangeRef = useRef(onChange)
  useEffect(() => {
    onChangeRef.current = onChange
  })

  useEffect(() => {
    if (path === null) return
    let ws: WebSocket | null = null
    let timer: ReturnType<typeof setTimeout> | undefined
    let attempt = 0
    let stopped = false

    const connect = () => {
      ws = new WebSocket(liveUrl(path))
      ws.onmessage = (ev: MessageEvent<string>) => {
        let msg: { type?: string }
        try {
          msg = JSON.parse(ev.data) as { type?: string }
        } catch {
          return
        }
        if (msg.type === 'ready') {
          attempt = 0
          setState('live')
        } else if (msg.type === 'rfq_changed') {
          onChangeRef.current()
        }
      }
      ws.onclose = () => {
        if (stopped) return
        setState('offline')
        timer = setTimeout(connect, reconnectDelay(attempt++))
      }
    }

    connect()
    return () => {
      stopped = true
      clearTimeout(timer)
      ws?.close()
    }
  }, [path])

  return path === null ? 'offline' : state
}

/** Poll fast while live updates are down; slowly, as a safety net, while they work. */
export function pollInterval(state: LiveState, fallbackMs: number): number {
  return state === 'live' ? 30_000 : fallbackMs
}
