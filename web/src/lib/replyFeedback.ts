// Pure rules for the thumbs under an assistant reply (ReplyFeedback.tsx).
//
// Which rows carry thumbs: a FINAL assistant reply — role `assistant`, no
// `tool_calls`, some text. A tool-call row is plumbing, not something Alan was
// told, and an empty row has nothing to rate. Provisional rows the browser shows
// while a turn streams carry ids the transcript does not hold; they are still
// rateable here, and the route answers 409 until the next poll swaps in the
// persisted id (`ReplyNotSavedYet`).
import type { MessageEntry, ReplyRating } from '../api'

export function isRateable(msg: Pick<MessageEntry, 'role' | 'tool_calls' | 'content'>): boolean {
  if (msg.role !== 'assistant') return false
  if (msg.tool_calls && msg.tool_calls.length > 0) return false
  return (msg.content ?? []).some(c => (c.text ?? '').trim().length > 0)
}

/** Clicking the thumb that is already lit clears it; the other one replaces it. */
export function nextRating(current: ReplyRating | null, clicked: ReplyRating): ReplyRating | null {
  return current === clicked ? null : clicked
}

/** A thumbs-down opens the note box; a thumbs-up or a clear does not. */
export function wantsNote(rating: ReplyRating | null): boolean {
  return rating === 'down'
}

export const NOTE_MAX = 500

export function cleanNote(note: string): string {
  return note.trim().slice(0, NOTE_MAX)
}
