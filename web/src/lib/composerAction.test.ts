import { describe, expect, it } from 'vitest'
import { appendQueued, composerAction, isSteerShortcut } from './composerAction'

// #5032: the composer's three outcomes. Enter while a turn runs keeps its
// queue-next-turn meaning; only the explicit Steer button / Ctrl+Enter steers.
describe('composerAction', () => {
  const base = { running: false, text: 'hi', steer: false, hasSession: true }

  it('sends when idle, whatever the key', () => {
    expect(composerAction(base)).toBe('send')
    expect(composerAction({ ...base, steer: true })).toBe('send')
  })

  it('queues on plain Enter while a turn runs', () => {
    expect(composerAction({ ...base, running: true })).toBe('queue')
  })

  it('steers only when asked explicitly while a turn runs', () => {
    expect(composerAction({ ...base, running: true, steer: true })).toBe('steer')
  })

  it('cannot steer without a session, so it queues', () => {
    expect(composerAction({ ...base, running: true, steer: true, hasSession: false })).toBe('queue')
  })

  it('never steers or queues a slash command, nor empty text', () => {
    expect(composerAction({ ...base, running: true, steer: true, text: '/compact' })).toBe('none')
    expect(composerAction({ ...base, running: true, text: '/compact' })).toBe('none')
    expect(composerAction({ ...base, running: true, text: '   ' })).toBe('none')
  })
})

describe('isSteerShortcut', () => {
  it('is Ctrl+Enter or Cmd+Enter, never plain Enter', () => {
    expect(isSteerShortcut({ key: 'Enter', ctrlKey: true })).toBe(true)
    expect(isSteerShortcut({ key: 'Enter', metaKey: true })).toBe(true)
    expect(isSteerShortcut({ key: 'Enter' })).toBe(false)
    expect(isSteerShortcut({ key: 'a', ctrlKey: true })).toBe(false)
  })
})

describe('appendQueued', () => {
  it('appends a second held message rather than replacing the first', () => {
    expect(appendQueued(null, 'a')).toBe('a')
    expect(appendQueued('a', 'b')).toBe('a\n\nb')
  })
})
