// #4688 clause 2: a chat-history row for a browser session shows the page it
// was opened about, and a row without that field is untouched.
//
// vitest runs in the node environment here (no jsdom), and
// `renderToStaticMarkup` never runs an effect — so the panel's own
// `loadSessions` fetch cannot be driven from a test, and every row would be
// behind the spinner. The row is therefore an exported component that takes
// its session by prop, which is the part the clause is about;
// `tests/test_sidepanel_browser_metadata_label.py` pins that this file is the
// module the endpoint prose names and that it reads the label helper.
import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { SessionRow, type SessionRowProps } from './SessionsPanel'

type Row = SessionRowProps['session']

function rowMarkup(over: Partial<Row> & Pick<Row, 'id'>) {
  const session = {
    session_key: over.id,
    last_active: '5m ago',
    preview: 'hey can you look at this tab',
    ...over,
  } as Row
  return renderToStaticMarkup(
    <SessionRow
      session={session}
      isSelected={false}
      isActive={false}
      hasNewActivity={false}
      onOpen={() => {}}
    />,
  )
}

// The one write on disk when the item was triaged: `20261128_091117_ivc296`,
// platform `browser`, written by PATCH /api/sessions/{id}/metadata.
const BROWSER_SESSION = '20261128_091117_ivc296'
const PAGE_TITLE = '(218) Startups Are Side Projects Now'
const PAGE_URL = 'https://www.youtube.com/watch?v=DhUtuBb41Ug'

describe('SessionRow page label (#4688)', () => {
  it('shows the page the side-panel session was about, under the session label', () => {
    const html = rowMarkup({
      id: BROWSER_SESSION,
      title: 'Youtube video on side projects',
      browser_metadata: { url: PAGE_URL, title: PAGE_TITLE },
    })

    // Both labels, and the page sits under the name rather than replacing it.
    expect(html).toContain('data-browser-page')
    expect(html).toContain(PAGE_TITLE)
    expect(html).toContain('Youtube video on side projects')
    expect(html.indexOf('Youtube video on side projects')).toBeLessThan(html.indexOf(PAGE_TITLE))
    // The url is not shown beside a title: one label, the recognisable one.
    expect(html).not.toContain('youtube.com')
    // Existing row content is untouched by the new element.
    expect(html).toContain('hey can you look at this tab')
    expect(html).toContain('5m ago')
  })

  it('falls back to the url while the panel is still waiting for the title', () => {
    const html = rowMarkup({
      id: BROWSER_SESSION,
      title: '',
      browser_metadata: { url: PAGE_URL, title: '' },
    })
    expect(html).toContain('data-browser-page')
    expect(html).toContain(PAGE_URL)
  })

  it('makes an orphaned browser session findable even before it is titled', () => {
    // The claim service-worker.ts makes about this write: a refused kickoff
    // leaves a session with no title and no preview, and the page label is
    // what identifies it in the list. Before this round the field was written
    // and rendered nowhere, so the orphan was findable only by its platform.
    const html = rowMarkup({
      id: BROWSER_SESSION,
      title: '',
      preview: '',
      browser_metadata: { url: PAGE_URL, title: PAGE_TITLE },
    })
    expect(html).toContain(BROWSER_SESSION)
    expect(html).toContain(PAGE_TITLE)
  })

  it('renders no page-label element when the row has no browser_metadata', () => {
    const html = rowMarkup({ id: '20260916_135908_abc123', title: 'Setting up TTS' })
    expect(html).not.toContain('data-browser-page')
    // ...and the label it had before is the label it still has.
    expect(html).toContain('Setting up TTS')
  })

  it('renders byte-identically for an empty browser_metadata and for none at all', () => {
    const without = rowMarkup({ id: BROWSER_SESSION, title: 'Setting up TTS' })
    const empty = rowMarkup({ id: BROWSER_SESSION, title: 'Setting up TTS', browser_metadata: {} })
    const whitespace = rowMarkup({
      id: BROWSER_SESSION,
      title: 'Setting up TTS',
      browser_metadata: { title: '   ', url: '' },
    })
    const nulled = rowMarkup({
      id: BROWSER_SESSION,
      title: 'Setting up TTS',
      browser_metadata: { title: null, url: null },
    })
    expect(empty).toBe(without)
    expect(whitespace).toBe(without)
    expect(nulled).toBe(without)
  })
})
