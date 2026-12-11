import type { LiveState } from '../live'

/** "Live" while the WebSocket is up; otherwise says the page is polling. */
export function LiveIndicator({ state }: { state: LiveState }) {
  const live = state === 'live'
  return (
    <span
      className={`live-indicator ${live ? 'is-live' : ''}`}
      title={live ? 'Updates arrive over WebSocket' : 'Live connection down; refreshing every few seconds'}
    >
      <span className="live-dot" aria-hidden="true" />
      {live ? 'Live' : state === 'connecting' ? 'Connecting…' : 'Polling'}
    </span>
  )
}
