import { useState, useEffect, useRef, useCallback, useMemo } from 'react'
import { MessageCircle, Clock, Globe, Loader2 } from 'lucide-react'
import { api, type BrowserMetadata } from '../api'
import { useSessionActivity } from '../hooks/useSessionActivity'
import RunningAgentsPanel from './RunningAgentsPanel'
import { cn } from '@/lib/utils'
import { sessionLabel, hasSessionTitle, browserPageLabel } from '@/lib/sessionLabel'
import { Button } from '@/components/ui/button'
import { Separator } from '@/components/ui/separator'

interface Session {
  id: string
  session_key: string
  last_active: string
  // Few-word label from the secondary model; empty until the session has
  // been titled, in which case the preview is what gets rendered.
  title?: string
  preview: string
  platform?: string
  model?: string
  // The tab a chrome side-panel session was launched from, merged in by
  // PATCH /api/sessions/{id}/metadata. Only SessionRow reads it, through
  // browserPageLabel below.
  browser_metadata?: BrowserMetadata | null
}

interface SessionsPanelProps {
  onSwitchSession: (key: string) => void
  currentSessionKey: string | null
  refreshTrigger?: number | string
  activeSessions?: Set<string>
}

export interface SessionRowProps {
  session: Session
  isSelected: boolean
  isActive: boolean
  hasNewActivity: boolean
  onOpen: (key: string) => void
}

/**
 * One row of the chat history list.
 *
 * Exported because the row is what carries the page label, and vitest runs in
 * the node environment here (no jsdom), where `renderToStaticMarkup` never
 * runs an effect — so the panel's own fetch-then-render cycle cannot be
 * driven from a test. The row takes its session by prop and is rendered
 * directly by `SessionsPanel.test.tsx`.
 */
export function SessionRow({ session, isSelected, isActive, hasNewActivity, onOpen }: SessionRowProps) {
  const key = session.session_key || session.id
  const pageLabel = browserPageLabel(session)

  return (
    <button
      data-selected={isSelected ? 'true' : undefined}
      onClick={() => onOpen(key)}
      className={cn(
        'w-full text-left p-2 rounded-md transition-colors',
        isSelected
          ? 'bg-primary/15 hover:bg-primary/20'
          : 'hover:bg-accent',
      )}
    >
      <div className="text-[11px] text-foreground truncate mb-0.5">
        {sessionLabel(session, key)}
      </div>
      {/* Which page this session was opened about. A side-panel session's
          title and preview are both about the kickoff text, so nothing else
          on the row says what tab it started from — the reason
          PATCH .../metadata writes browser_metadata at all (#4688). Rendered
          only when the field carries something: a mission-control row has no
          page, and an empty line here would read as a truncated one. */}
      {pageLabel && (
        <div
          data-browser-page="true"
          title={pageLabel}
          className="flex items-center gap-1 text-[10px] text-muted-foreground/80 truncate mb-0.5"
        >
          <Globe className="w-2.5 h-2.5 flex-shrink-0" aria-hidden="true" />
          <span className="truncate">{pageLabel}</span>
        </div>
      )}
      {/* Once a session is titled, the preview stops being the
          name and becomes context under it. Untitled sessions
          already show the preview above, so don't repeat it. */}
      {hasSessionTitle(session) && session.preview && (
        <div className="text-[10px] text-muted-foreground truncate mb-1">
          {session.preview}
        </div>
      )}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-1 text-[10px] text-muted-foreground/70">
          <Clock className="w-2.5 h-2.5" />
          <span>{session.last_active}</span>
        </div>
        {isActive && (
          <span
            className="w-1.5 h-1.5 rounded-full bg-primary animate-pulse flex-shrink-0"
            aria-label="streaming"
          />
        )}
        {hasNewActivity && !isActive && (
          <span
            className="w-2 h-2 rounded-full bg-emerald-400 flex-shrink-0"
            aria-label="unread activity"
          />
        )}
      </div>
    </button>
  )
}

export default function SessionsPanel({ onSwitchSession, currentSessionKey, refreshTrigger, activeSessions }: SessionsPanelProps) {
  const [sessions, setSessions] = useState<Session[]>([])
  const [loading, setLoading] = useState(true)
  const sessionListRef = useRef<HTMLDivElement>(null)

  const activitySessions = useMemo(
    () => sessions.map(s => ({ sessionKey: s.session_key || s.id, lastActivity: s.last_active })),
    [sessions],
  )
  const { hasActivity, markSeen } = useSessionActivity(activitySessions, true, currentSessionKey)

  useEffect(() => {
    if (currentSessionKey) {
      markSeen(currentSessionKey)
      if (sessionListRef.current) {
        const selectedEl = sessionListRef.current.querySelector('[data-selected="true"]')
        if (selectedEl) {
          selectedEl.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
        }
      }
    }
  }, [currentSessionKey, sessions])

  const loadSessions = useCallback(async () => {
    try {
      const result = await api.listSessions()
      if (result.sessions) {
        setSessions(result.sessions as unknown as Session[])
      }
    } catch (err) {
      console.error('Failed to load sessions:', err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadSessions()
    const interval = setInterval(loadSessions, 30000)
    return () => clearInterval(interval)
  }, [loadSessions])

  useEffect(() => {
    if (refreshTrigger) loadSessions()
  }, [refreshTrigger, loadSessions])

  return (
    <div className="flex flex-col h-full bg-card text-card-foreground w-64">
      {/* Header */}
      <div className="p-3 border-b border-border">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <MessageCircle className="w-4 h-4 text-primary" />
            <span className="text-sm font-semibold text-foreground">Sessions</span>
          </div>
          <Button
            variant="ghost"
            size="icon"
            onClick={loadSessions}
            title="Refresh"
            className="h-6 w-6 text-muted-foreground hover:text-foreground"
          >
            <Loader2 className={cn('w-3 h-3', loading && 'animate-spin')} />
          </Button>
        </div>
      </div>

      {/* Session list */}
      <div className="flex-1 overflow-y-auto p-2">
        {loading ? (
          <div className="flex items-center justify-center h-full">
            <Loader2 className="w-5 h-5 animate-spin text-muted-foreground" />
          </div>
        ) : sessions.length === 0 ? (
          <div className="text-center text-muted-foreground p-4">
            <p className="text-sm">No sessions found</p>
          </div>
        ) : (
          <div className="divide-y divide-border" ref={sessionListRef}>
            {sessions.map((session) => {
              const key = session.session_key || session.id
              return (
                <SessionRow
                  key={key}
                  session={session}
                  isSelected={currentSessionKey === key}
                  isActive={activeSessions?.has(key) ?? false}
                  hasNewActivity={hasActivity(key)}
                  onOpen={(k) => { markSeen(k); onSwitchSession(k) }}
                />
              )
            })}
          </div>
        )}
      </div>

      {/* Footer */}
      <Separator />
      <div className="p-2">
        <div className="text-[10px] text-muted-foreground/70 text-center">
          {sessions.length} session{sessions.length !== 1 ? 's' : ''}
        </div>
      </div>

      {/* Running pipelines / subagents */}
      <RunningAgentsPanel />
    </div>
  )
}
