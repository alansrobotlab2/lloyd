// What the chat composer does with its text (#5032).
//
// Idle, Enter sends. While a turn runs, Enter holds the text as the next
// message (sent the moment the turn ends) — the default, and the old
// behaviour's natural continuation — and only the explicit Steer button or
// Ctrl/Cmd+Enter steers the running turn: the text reaches the model as a
// user message after the tool batch in flight. A slash command never steers
// and is not queued; it waits for the turn like it always has.

export type ComposerAction = 'send' | 'queue' | 'steer' | 'none'

export function composerAction(opts: {
  running: boolean
  text: string
  steer: boolean
  hasSession: boolean
}): ComposerAction {
  const text = opts.text.trim()
  if (!text) return 'none'
  if (!opts.running) return 'send'
  if (text.startsWith('/')) return 'none'
  if (opts.steer) return opts.hasSession ? 'steer' : 'queue'
  return 'queue'
}

/** Ctrl+Enter (Cmd+Enter on a Mac) is the steer shortcut. */
export function isSteerShortcut(e: {
  key: string
  ctrlKey?: boolean
  metaKey?: boolean
}): boolean {
  return e.key === 'Enter' && Boolean(e.ctrlKey || e.metaKey)
}

/** Text held for the next turn: a second Enter appends rather than replaces. */
export function appendQueued(prev: string | null, text: string): string {
  return prev ? `${prev}\n\n${text}` : text
}
