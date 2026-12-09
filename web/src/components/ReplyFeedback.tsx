// Thumbs up/down (+ an optional short note on a thumbs-down) under one assistant
// reply. Posts to `POST /api/sessions/{id}/feedback`; the store is usage.db
// `reply_feedback`, read by `eval/assistant_signals.py` (fitness bench
// `reply_approval`). Rendered by ChatPanel's MessageRow, so the Mission Control
// chat and the Chrome side panel both carry it.
import { useCallback, useEffect, useState } from 'react'
import { ThumbsDown, ThumbsUp } from 'lucide-react'
import { replyFeedbackApi, ReplyNotSavedYet, type ReplyFeedbackRow, type ReplyRating } from '../api'
import { cleanNote, NOTE_MAX, nextRating, wantsNote } from '@/lib/replyFeedback'
import { cn } from '@/lib/utils'

/** One session's ratings, loaded once per session and updated as Alan rates. */
export function useReplyFeedback(sessionId: string | null | undefined) {
  const [map, setMap] = useState<Record<string, ReplyFeedbackRow>>({})
  useEffect(() => {
    setMap({})
    if (!sessionId) return
    let live = true
    replyFeedbackApi.list(sessionId).then(m => { if (live) setMap(m) }).catch(() => { /* thumbs start blank */ })
    return () => { live = false }
  }, [sessionId])
  const update = useCallback((messageId: string, row: ReplyFeedbackRow | null) => {
    setMap(prev => {
      const next = { ...prev }
      if (row) next[messageId] = row
      else delete next[messageId]
      return next
    })
  }, [])
  return { map, update }
}

export interface ReplyFeedbackProps {
  sessionId: string
  messageId: string
  feedback?: ReplyFeedbackRow | null
  onSaved?: (messageId: string, row: ReplyFeedbackRow | null) => void
}

export function ReplyFeedback({ sessionId, messageId, feedback, onSaved }: ReplyFeedbackProps) {
  const [rating, setRating] = useState<ReplyRating | null>(feedback?.rating ?? null)
  const [note, setNote] = useState<string>(feedback?.note ?? '')
  const [noteOpen, setNoteOpen] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    setRating(feedback?.rating ?? null)
    setNote(feedback?.note ?? '')
  }, [feedback?.rating, feedback?.note])

  const save = async (value: ReplyRating | null, text: string) => {
    setBusy(true)
    setError(null)
    try {
      const row = await replyFeedbackApi.set(sessionId, messageId, value, value ? cleanNote(text) : undefined)
      setRating(value)
      onSaved?.(messageId, row)
      return true
    } catch (e) {
      setError(e instanceof ReplyNotSavedYet ? 'not saved yet, try again in a moment' : 'could not save')
      return false
    } finally {
      setBusy(false)
    }
  }

  const click = async (clicked: ReplyRating) => {
    const value = nextRating(rating, clicked)
    const ok = await save(value, value === 'down' ? note : '')
    if (ok) setNoteOpen(wantsNote(value))
  }

  const btn = (kind: ReplyRating) => {
    const lit = rating === kind
    const Icon = kind === 'up' ? ThumbsUp : ThumbsDown
    return (
      <button
        type="button"
        disabled={busy}
        aria-pressed={lit}
        aria-label={kind === 'up' ? 'Good reply' : 'Bad reply'}
        title={kind === 'up' ? 'Good reply' : 'Bad reply (add a note)'}
        onClick={() => { void click(kind) }}
        className={cn(
          'p-0.5 rounded transition-colors disabled:opacity-50',
          lit ? (kind === 'up' ? 'text-emerald-500' : 'text-destructive')
              : 'text-muted-foreground/60 hover:text-foreground',
        )}
      >
        <Icon className="w-3 h-3" />
      </button>
    )
  }

  return (
    <span className="inline-flex items-center gap-1" data-reply-feedback={messageId}>
      {btn('up')}
      {btn('down')}
      {noteOpen && rating === 'down' && (
        <form
          className="inline-flex items-center gap-1"
          onSubmit={e => { e.preventDefault(); void save('down', note).then(ok => { if (ok) setNoteOpen(false) }) }}
        >
          <input
            value={note}
            maxLength={NOTE_MAX}
            onChange={e => setNote(e.target.value)}
            placeholder="what was wrong? (optional)"
            aria-label="Note on this reply"
            className="h-5 w-48 rounded border border-border bg-background px-1 text-[10px] font-sans"
          />
          <button type="submit" disabled={busy} className="text-[10px] underline">save</button>
        </form>
      )}
      {!noteOpen && rating === 'down' && feedback?.note && (
        <span className="font-sans italic truncate max-w-[16rem]" title={feedback.note}>“{feedback.note}”</span>
      )}
      {error && <span className="text-destructive font-sans">{error}</span>}
    </span>
  )
}

export default ReplyFeedback
