// The `retry` stream frame (`iteration_retry`, app/harness/events.py): the loop
// threw away the iteration whose deltas were just painted and is requesting it
// again — or, for `runaway_repetition` (#5027), ending the turn. The counts say how
// many characters of each kind the discarded attempt streamed; the live bubble
// takes exactly that many back off its tail, the way the router's
// `trim_discarded` does on the server's buffers. Clamped: a buffer that already
// flushed part of the attempt (a thinking phase that reached `thinking_done`)
// ends at empty, never negative.

export function trimTail(text: string, n: number | undefined): string {
  const k = Math.max(0, Math.floor(Number(n) || 0))
  if (!k) return text
  return text.slice(0, Math.max(0, text.length - k))
}
