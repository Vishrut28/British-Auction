import { describe, expect, it } from 'vitest'
import { liveUrl, pollInterval, reconnectDelay } from './live'

describe('liveUrl', () => {
  it('uses ws on http and wss on https, on the page origin', () => {
    expect(liveUrl('/api/ws/rfqs', { protocol: 'http:', host: 'localhost:5173' })).toBe(
      'ws://localhost:5173/api/ws/rfqs',
    )
    expect(liveUrl('/api/ws/rfqs/7', { protocol: 'https:', host: 'rfq.example.com' })).toBe(
      'wss://rfq.example.com/api/ws/rfqs/7',
    )
  })
})

describe('reconnectDelay', () => {
  it('doubles from 1 s and caps at 15 s', () => {
    expect([0, 1, 2, 3, 4, 5, 10].map(reconnectDelay)).toEqual([1000, 2000, 4000, 8000, 15000, 15000, 15000])
  })
})

describe('pollInterval', () => {
  it('polls slowly while live and fast otherwise', () => {
    expect(pollInterval('live', 2000)).toBe(30000)
    expect(pollInterval('offline', 2000)).toBe(2000)
    expect(pollInterval('connecting', 5000)).toBe(5000)
  })
})
