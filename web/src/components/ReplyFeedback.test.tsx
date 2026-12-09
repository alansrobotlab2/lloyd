import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { ReplyFeedback } from './ReplyFeedback'
import { isRateable, nextRating, wantsNote, cleanNote, NOTE_MAX } from '@/lib/replyFeedback'
import { replyFeedbackApi, ReplyNotSavedYet, type ReplyFeedbackRow } from '../api'

// vitest runs in the node environment (no jsdom): markup for what is shown, the
// pure rules and the API client (with a stubbed fetch) for what it does.

const text = (t: string) => [{ type: 'text' as const, text: t }]

describe('which replies carry thumbs', () => {
  it('rates a final assistant reply only', () => {
    expect(isRateable({ role: 'assistant', content: text('Here are the highlights') })).toBe(true)
    expect(isRateable({ role: 'assistant', content: text('   ') })).toBe(false)
    expect(isRateable({ role: 'user', content: text('hi') })).toBe(false)
    expect(isRateable({ role: 'tool', content: text('result') })).toBe(false)
    expect(isRateable({
      role: 'assistant', content: text(''),
      tool_calls: [{ id: 'c', call_id: 'c', type: 'function', function: { name: 'Read', arguments: '{}' } }],
    })).toBe(false)
  })
})

describe('the toggle', () => {
  it('clears the lit thumb and replaces the other', () => {
    expect(nextRating(null, 'up')).toBe('up')
    expect(nextRating('up', 'up')).toBe(null)
    expect(nextRating('up', 'down')).toBe('down')
    expect(wantsNote('down')).toBe(true)
    expect(wantsNote('up')).toBe(false)
    expect(wantsNote(null)).toBe(false)
    expect(cleanNote('  x  ')).toBe('x')
    expect(cleanNote('y'.repeat(NOTE_MAX + 10))).toHaveLength(NOTE_MAX)
  })
})

describe('ReplyFeedback markup', () => {
  it('shows two unpressed thumbs with no rating', () => {
    const html = renderToStaticMarkup(<ReplyFeedback sessionId="s" messageId="m1" />)
    expect(html).toContain('aria-label="Good reply"')
    expect(html).toContain('aria-label="Bad reply"')
    expect(html.match(/aria-pressed="false"/g)).toHaveLength(2)
  })

  it('lights the stored rating and shows a stored note', () => {
    const row: ReplyFeedbackRow = {
      session_id: 's', message_id: 'm1', rating: 'down', note: 'missed the passcode',
      created_at: '2026-12-09T10:00:00', updated_at: '2026-12-09T10:00:00',
    }
    const html = renderToStaticMarkup(<ReplyFeedback sessionId="s" messageId="m1" feedback={row} />)
    expect(html.match(/aria-pressed="true"/g)).toHaveLength(1)
    expect(html).toContain('missed the passcode')
  })
})

describe('replyFeedbackApi', () => {
  afterEach(() => { vi.unstubAllGlobals() })

  it('posts the message id, rating and note to the session route', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true, status: 200,
      json: async () => ({ feedback: { message_id: 'm1', rating: 'up' } }),
    })
    vi.stubGlobal('fetch', fetchMock)
    const row = await replyFeedbackApi.set('20261209_101010_ivabcd', 'm1', 'up')
    expect(row?.rating).toBe('up')
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/sessions/20261209_101010_ivabcd/feedback')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({ message_id: 'm1', rating: 'up', note: null })
  })

  it('turns a 409 into ReplyNotSavedYet', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 409, json: async () => ({}) }))
    await expect(replyFeedbackApi.set('s', 'live-id', 'down', 'x')).rejects.toBeInstanceOf(ReplyNotSavedYet)
  })

  it('lists a session as a map keyed by message id', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true, status: 200, json: async () => ({ feedback: { m1: { rating: 'up' } } }),
    }))
    const map = await replyFeedbackApi.list('s')
    expect(Object.keys(map)).toEqual(['m1'])
  })
})
