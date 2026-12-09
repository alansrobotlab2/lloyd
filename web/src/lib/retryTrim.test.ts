import { describe, expect, it } from 'vitest'
import { trimTail } from './retryTrim'

describe('trimTail', () => {
  it('takes exactly the discarded characters off the end', () => {
    expect(trimTail('kept|discarded', 9)).toBe('kept|')
  })
  it('clamps at empty when the buffer holds less than was discarded', () => {
    expect(trimTail('abc', 10)).toBe('')
  })
  it('leaves the buffer alone for zero, missing or junk counts', () => {
    expect(trimTail('abc', 0)).toBe('abc')
    expect(trimTail('abc', undefined)).toBe('abc')
    expect(trimTail('abc', -4)).toBe('abc')
    expect(trimTail('abc', Number.NaN)).toBe('abc')
  })
})
