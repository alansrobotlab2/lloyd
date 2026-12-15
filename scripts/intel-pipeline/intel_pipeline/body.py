"""The one place an upstream body becomes the text a vault entry carries (#1225).

It was GitHub-only until #1561, which is exactly how the YouTube branch slipped past
it: a channel's own description reached `knowledge/…/youtube-digest.md` verbatim, its
promotional footer and all, cut wherever the byte count fell. Every shape the
pipeline now publishes goes through here — release, commit, issue/PR and video — and
`git grep "\\[:500\\]" scripts/intel-pipeline/` is empty because of it.

Two defects on the same field, `FeedItem.summary`, and one contract between the
scanner and the writer that fixes both:

- **The scanners clipped at a byte count** (`[:500]`, three times over, and the
  YouTube scanner's a fourth time until #1561): notes ended inside a word, and
  `knowledge/tools/isaaclab/releases.md` carried `> [!NO` — a callout marker cut in
  half, which Obsidian renders as literal text. `clip_body` cuts at the last
  whitespace before the limit, drops a block-marker line the limit fell inside, and
  says it cut with an ellipsis.
- **The writer pasted whatever came back**, so a PR whose author filled in nothing
  published the whole unfilled template — 42 copies of "Thank you for your interest
  in sending a pull request" in `isaaclab/prs.md` by 2026-09-24. `clean_body`
  decides whether a body says anything; one that does not is replaced by `None`
  and a reason, the skill's own convention for an empty section.

HTML comments go first in both, because they are never content: upstream templates
put their instructions inside `<!-- -->`, and a comment left in would spend the
clip budget on text no reader of the rendered note ever sees. `strip_link_footer`
and `ends_a_sentence` are the same argument made about a channel's links.
"""

import re
from typing import Optional, Tuple

# What the scanner keeps of a release body, commit message or issue/PR body.
SUMMARY_LIMIT = 500

# A body with less than this much content once scaffolding is removed says nothing
# a title does not. `fix typo` is 8; a one-sentence PR description is ~60+.
BODY_FLOOR = 40

ELLIPSIS = "…"

# An unclosed `<!--` (the body was cut, upstream or by an older clip) runs to the end.
_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)

# Lines that open a block whose marker must never be emitted half-written: a quote
# or callout, a heading, a task-list checkbox.
_BLOCK_MARKER_RE = re.compile(r"^\s*(?:>|#|[-*+]\s*\[)")

# Scaffolding: headings and checkbox lines carry no description of their own.
_SCAFFOLD_LINE_RE = re.compile(r"^\s*(?:#{1,6}\s|#{1,6}$|[-*+]\s*\[[ xX]?\])")

#: The heading half of that class on its own (#1925). `clean_body` discounted a heading
#: line before testing a body against `BODY_FLOOR` and then returned the text still
#: holding it, so a filled PR opening `# Description` cleared the floor and published the
#: heading one or two levels inside the digest's own `## 2026-MM-DD` section — flattening
#: the dated structure every corpus-shape count reads, by the upstream author's headings
#: and not by Lloyd's.
#:
#: #1925 stripped only this half from the returned value and kept checkbox lines, for
#: the sake of a filled release body that writes real content on them
#: (`- [ ] Added Newton visualizer support`). #2012 reversed that: a line the floor
#: does not count is not published either, so the returned body is now built from the
#: same lines the floor measured, and this pattern is kept for callers and tests that
#: ask about headings alone. The price, owned here: content written on a checkbox line
#: is no longer published.
#:
#: The one cost of a line-based strip, stated here rather than discovered at review: a
#: `# comment` shell line inside a fenced code block is a heading marker to this pattern
#: and goes with them. It is the same line the floor measurement has always ignored, so
#: the measurement and the publication agree — but it is a real, small content loss.
_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}(?:\s|$)")

#: The checkbox half of `_SCAFFOLD_LINE_RE` on its own: the line a wrapped task-list
#: item starts on.
_CHECKBOX_LINE_RE = re.compile(r"^\s*[-*+]\s*\[[ xX]?\]")

#: A line that opens a block of its own, so it cannot be the wrapped tail of the
#: checkbox line above it: another list item, a heading, a quote, a fence, a table row.
_BLOCK_OPENER_RE = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|#|>|```|~~~|\|)")

#: An issue-number trailer the author never filled in: a closing keyword, a `#`, and a
#: parenthesised placeholder holding no digit — `Fixes # (issue)`. Recognised by shape,
#: not by phrase (#2012): `TEMPLATE_PHRASES` is four sentences from one upstream and
#: cannot enumerate every template, while "a reference to an issue with no number in
#: it" is the same in all of them. `Fixes #8219` has its number and is content.
_UNFILLED_ISSUE_TRAILER_RE = re.compile(
    r"^\s*(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\s*:?\s*#\s*\([^)\d]*\)\s*\.?\s*$",
    re.IGNORECASE)

#: A rule alone on its line: `______` or `======`. Anchored to the whole line on
#: purpose — markdown turns a `______` sitting under a heading into a setext H2, and
#: a run of underscores inside text (`snake__case`, a table row) is not a rule.
# `[_=]{5,}` was the whole of it until #2509: a channel that sets its footer
# off with a SPACED dash run — `— — — — — — — — —` — has no rule this sees, and
# every rule that hangs off a rule (the tail walk's anchor, `_ruleless`,
# `_cta_lead`'s "a real rule below") abstains on that body entirely. One
# pattern now names both spellings, so widening it widens all three consumers
# at once — including the "a rule above but not below means the block is
# structural" guard, which now also fires on a dash run. A markdown `---` is
# three dashes and stays below the four this needs; `- item` is not a run
# because `item` is not a dash.
_RULE_LINE_RE = re.compile(r"^\s*(?:[_=]{5,}|(?:[−–—-]\s*){4,}\d?)\s*$")

#: A line that is NOTHING but a short label closed by a colon: `Full post:`, `Links:`,
#: `Podcast:`. No word may sit after the colon, so a real sentence cannot match it, and the
#: 40-character ceiling is what keeps the first line of a wrapped paragraph out. It is the
#: fourth shape a channel's link block is built from that `_URL_RE` and `_FOOTER_LABEL_RE`
#: do not already cover: `My Links 🔗` is a label, the destination is a URL, and only the
#: words pointing at them are neither (#1861).
_RUN_LABEL_RE = re.compile(r"^\W*?[^:\n]{1,40}:\s*$")

#: The arrows a pointer line starts with: `👉🏻 Nate's Library MCP: https://…`,
#: `➡️ Twitter: https://…`. Compared as a prefix, not a pattern, so the skin-tone modifier
#: on `👉🏻` and the variation selector on `➡️` both fall inside the match. Such a line
#: normally carries its URL too and is already a link line; it earns its own test at the
#: clip boundary, where `clip_body` has cut the URL off and left the pointer behind, which
#: is exactly how #1861's stored row ends.
_ARROW_PREFIX = ("👉", "➡", "→", "📌")

#: The channel-intro anchors (#1900). TheAIGRID opens EVERY description with the same
#: paragraph — `Welcome to TheAIGRID — the place to learn AI for free. … Subscribe to
#: start learning AI for free…` — and because it sits at offset 0 and is the WHOLE
#: description, the two footer anchors cannot reach it: both scan a TAIL. This is the
#: same closed-list discipline as `_FOOTER_LABEL_RE`, and the same reason it is a list:
#: a promo classifier's mis-fire eats the description's opening paragraph, which is
#: #856's failure mode. Three phrases, each one observed in the stored corpus
#: (1 row in 1078 youtube rows), and `_greeting_is_whole_body` requires the whole
#: description to be nothing else.
_GREETING_ANCHOR_RE = re.compile(
    r"^\W*?(?:welcome\s+to\b|this\s+channel\b|subscribe\s+to\b)\b", re.IGNORECASE)

#: The same three phrases anywhere inside a LINE (#1900), each a named kind. Two uses,
#: both of them abstentions-by-narrowing: every non-blank line of the description must
#: contain one of them (`_greeting_is_whole_body`), and at least two DIFFERENT kinds must
#: occur in the text. The second is what refuses the shape the first cannot: a line of
#: real news that merely opens with `Welcome to my deep dive today, which covers …` uses
#: one kind and is the video's subject, while a channel's standing intro repeats itself
#: across all three.
_GREETING_PHRASE_RE = re.compile(
    r"(?P<welcome>welcome\s+to\b)|(?P<channel>this\s+channel\b)"
    r"|(?P<subscribe>subscribe\s+to\b)", re.IGNORECASE)


def _greeting_kinds(text: str) -> set:
    """Which of the three intro phrases occur in `text`, as a set of kind names."""
    return {m.lastgroup for m in _GREETING_PHRASE_RE.finditer(text) if m.lastgroup}

#: The verbs a signup line opens with: `👉 Join the free GPT-6 Astra Crash Course here:
#: https://…`, `➡️ Sign up for the waitlist: https://…`. `_link_run_bounds` needs TWO
#: such lines to call them a run (`body.py`, the floor of two), and one arrow line is
#: how a channel signs off, so the run rule cannot remove it — that is the shape #1900
#: found published. A verb list, not a sentence model: `👉 My repo: https://…` and
#: `➡️ Twitter: https://…` are pointers to the video's subject and are NOT signup asks,
#: so they stay, and they are the two cases the tests below pin as abstentions.
_SIGNUP_CTA_RE = re.compile(
    r"^(?:join|sign\s?up|register|enroll|claim|apply)\b", re.IGNORECASE)

#: What to skip between an arrow and the word after it (`👉🏻 Join`, `➡️  Sign up`),
#: including the skin-tone modifier and the variation selector.
_LEADING_NON_WORDS_RE = re.compile(r"^[^\w]+")

#: The labels a creator writes above the links they sell: `My Links 🔗`, `Follow me`,
#: `Business inquiries`, `Check out my Patreon`. Matched as a leading phrase after
#: any emoji or bullet (`\W*?` skips both), because the label line usually carries no
#: URL and a links-only rule would keep it. Deliberately a closed list of labels and
#: not a general "is this promo" classifier: a classifier that mis-fires eats the
#: description's opening paragraph, which is #856's failure mode on the other side.
_FOOTER_LABEL_RE = re.compile(
    # `sponsor(?:ship|ed)?` is #2509's addition: `Sponsored by Granola, the AI
    # notepad for your meetings.` is the line #2453 left sitting above the ASTRA
    # entry's real description, and it carried no URL, no colon and no rule, so
    # nothing in the earlier lists could see it.
    r"^\W*?(?:my\s+links?|follow\s+(?:me|us)|subscribe|support\s+(?:the\s+)?(?:channel|us)"
    r"|sponsor(?:ship|ed)?|business\s+inquiries?|inquiries?|contact\s+(?:us|me)?|check\s+out|resources?"
    r"|timestamps?|chapters?)\b", re.IGNORECASE)

_URL_RE = re.compile(r"(?:https?://|www\.)\S", re.IGNORECASE)

#: A contact address on a line of its own channel's copy: `collabs@nouralabs.com`.
#: `_URL_RE` cannot see it — an address is not a `http://` or `www.` — and the
#: rule-free footer of #1819 is made of exactly these.
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

# ── #2509: the residue a footer leaves once its URL is gone ──────────────────
# Every rule above is anchored on something that is *still there*: a rule line,
# a footer label over a link, a URL inside a block. #2453 deleted the 16 lines
# `_LINK_PRESENT_RE` matches from the published digests and the prose around
# them stayed — a `____` with `My Links 🔗` under it, a channel greeting where
# the links were, a hashtag run, and the `   / @aidotengineer` that dropping a
# trailing URL leaves a slash-run in place of. Those shapes are also what the
# 2026-10 feed traffic now publishes *live*, because a description that carries
# no URL gives every anchor above nothing to find: `strip_link_footer` returned
# the DGX, TheAIGRID and AI Engineer NYC rows of 2026-10-08/10 byte-for-byte.
#
# One classifier names them (`footer_residue_shape`), and three readers ask it:
# the write path's tail walk (`_drop_footer_residue`), the instrument
# (`footer_residue_lines`, which `corpus_shape.py` counts per digest), and the
# tests. That is #2011's rule — the check and the repair read one measurement —
# so a phrase is spelled exactly once, here, and no caller re-spells it.
#: Labels that carry neither a colon nor a URL: `📱LET'S CONNECT ON SOCIAL
#: MEDIA`, `Want to work with me?`. A closed list of whole-line labels, the
#: same discipline as `_FOOTER_LABEL_RE` above — every entry is how a promo
#: line begins and none is how a sentence begins, which is what makes a
#: leading-phrase match safe on a line with no colon to close it.
#: `Want to work with me?` is the label #2453 left sitting over the rule it
#: could not reach; `Let's Connect` is the DGX channel's own spelling, which is
#: outside `_FOOTER_LABEL_RE` because that list is keyed on the colon form.
_FOOTER_PHRASE_RE = re.compile(
    # The apostrophe class covers the typographic `’` the DGX channel's own line
    # uses (`📱LET’S CONNECT ON SOCIAL MEDIA`); `'?` alone missed it and the whole
    # footer under that rule stayed.
    r"^\W*?(?:let['\u2019]?\s?s\s+connect|connect\s+(?:on|with)\b"
    r"|want\s+to\s+work\s+with\s+(?:me|us)"
    r"|get\s+in\s+touch|help\s+support)\b", re.IGNORECASE)

#: A promo section heading that says nothing but its own name: `Links From
#: Today's Video:`, `MY RELATED VIDEOS:`, `SOURCES:`. The colon AT THE END is
#: the whole discriminator — `Source: Figure (@Figure_robot)` and
#: `All rights w/ authors: ` carry content or belong to a human credit, and
#: `Key points:`/`Event:`/`Venue:` are a description's own headings. Only the
#: promo words are listed, so the colon alone never flags.
_FOOTER_SECTION_LABEL_RE = re.compile(
    r"^\W*?(?:\w+\s+)?(?:links?|links?\s+from|related\s+videos|sources?)"
    r"[^:\n]{0,30}:\s*$", re.IGNORECASE)

#: A hashtag run — `#dgxspark #nvidia #llm`, `#Shorts #VoiceAI #AI #PolyAI`.
#: TWO tags or more and every whitespace-separated token is one, so a line
#: that merely contains a tag (`…the #1 reason`) is prose and stays.
_HASHTAG_RUN_RE = re.compile(r"^\s*(?:#[^\W_][\w-]*\s+){1,}#[^\W_][\w-]*\s*$")

#: Emoji and its marks: variation selectors, ZWJ, the combining enclosing/keycap
#: marks, the flag tag chars, the dingbat/misc/arrows blocks and the pictographic
#: planes. Nothing here is `\w`, and none of it is a letter of a tag.
_DECORATION_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U000E0020-\U000E007F\u2000-\u2BFF"
    "\u2E00-\u2E7F\u3297\u3299\u3030\u303D\uFE0E\uFE0F]+")

#: A `#` with no word character behind it. Once the marks are gone a keycap
#: (`#️⃣` = `#` + U+FE0F + U+20E3) leaves exactly this: a hash that is decoration,
#: not a tag, and `_HASHTAG_RUN_RE` would choke on it the same way.
_BARE_HASH_RE = re.compile(r"#+(?![^\W_])")


def tag_decoration_free(line: str) -> str:
    r"""`line` with a channel's emoji taken out, so its TAG tokens can be read.

    #3399. `#️⃣ #softwaredevelopment #khadas #llm` is a hashtag run by any reading,
    but the first token is three characters of which not one is `\w`, so
    `_HASHTAG_RUN_RE`'s `[^\W_]` rejected it — and because that pattern is anchored
    over the WHOLE line, rejecting one token rejected the line, `footer_residue_shape`
    answered None, and `_drop_footer_residue`'s backwards walk broke on the first
    line it ever asked about: three `— — — — — — — — —` rules and the run itself
    were published under a 62-character summary (`test_no_shipped_digest_body_carries_a_tag_run_line`
    was red on exactly those lines). Same blind spot as #3121's
    `🛒 Gear Links 🛒`, one token earlier, and the same reason no read-side skip
    covers it: a keycap is not `#{1,6}` followed by a space, so
    `digest_structural_line` says False for it too.

    Decoration is removed BEFORE the tokens are read rather than matched around
    them, which is what keeps #2737's guard exact: `#1 reason the tiny PC loses`
    still has word-bearing non-tag tokens and still reads as prose, and a body with
    no decoration is handed to `_HASHTAG_RUN_RE` character for character unchanged.
    """
    return _BARE_HASH_RE.sub("", _DECORATION_RE.sub("", line))

#: The remnant of the shape ` … / https://x / @handle` leaves when the URL is
#: taken out: `   / @aidotengineer`. `_EMAIL_RE` cannot see it, because #1791's
#: email rule needs a dot after the `@` and a channel handle has none.
_ORPHAN_HANDLE_RE = re.compile(r"^\s*/{1,2}\s*@[\w][\w.\-]{1,39}$")

#: A line that is nothing but @-mentions and #-tags: `@granola_so #ad`. No
#: prose on the line to lose, and no sentence begins this way.
_TAG_MENTION_LINE_RE = re.compile(r"^\s*(?:[@#][^\W_][\w.\-]*\s*)+$")

#: A colon-LESS promo heading flanked by emoji, which is what a channel's
#: `🛒 Gear Links 🛒` / `🎥 Related Videos 🎥` section becomes once every URL
#: under it has been taken out (#3121). The two shapes in the list above that
#: could reach this line both need a colon: `_FOOTER_SECTION_LABEL_RE` demands
#: `…:` and `_FOOTER_LABEL_RE` demands wording (`my links`, `resources`) this
#: heading does not carry, so the instrument called both lines clean and the
#: published digest counted a residue-only body as content. Narrow by
#: construction, per #2509: decoration plus one of two phrases and nothing else
#: on the line, so `My gear links are here` and `Watch the full walkthrough`
#: are prose. The name stays second-to-last in the list rather than first
#: because `Related Videos:` must keep the shape that already owned it.
_PROMO_HEADING_RE = re.compile(
    r"^\W*(?:gear\s*links?|related\s*videos?)\W*$", re.IGNORECASE)

#: Ordered so a line reporting more than one shape reports the most specific:
#: a run of `#tag`s is a hashtag tail before it is a mention line, an orphan
#: handle is also a mention line, a rule is the weakest evidence of the set and
#: is tried last. Everything here is URL-FREE by construction —
#: `footer_residue_shape` refuses any line carrying a URL first, because a
#: footer that still has its links is the block the anchors above already
#: own, and the instrument must not double-report it as the residue class.
_FOOTER_RESIDUE_SHAPES: tuple = (
    ("orphan-handle", _ORPHAN_HANDLE_RE),
    ("hashtag-run", _HASHTAG_RUN_RE),
    ("tag-mention-line", _TAG_MENTION_LINE_RE),
    ("footer-label", _FOOTER_LABEL_RE),
    ("footer-section-label", _FOOTER_SECTION_LABEL_RE),
    ("footer-phrase", _FOOTER_PHRASE_RE),
    ("channel-greeting", _GREETING_ANCHOR_RE),
    ("email", _EMAIL_RE),
    ("promo-heading", _PROMO_HEADING_RE),
    ("rule", _RULE_LINE_RE),
)

#: Shapes that are residue only as part of a block. A rule line alone at the
#: end of a description is a channel that rules its own sections — #1561's
#: abstention says that prose, not a footer — so it goes only when something
#: that cannot be prose (a hashtag run, a label, a handle, a greeting) came
#: with it. Deliberately only this one shape: every other shape in the table
#: is a line no description's CONTENT ends on, which is why they can open a
#: block on their own.
_FOOTER_RESIDUE_WEAK = frozenset({"rule"})

#: Shapes whose whole content IS the shape: no whitespace-separated word sits
#: beside the tag, handle or slash. Such a line cannot be the wrapped tail of
#: a sentence, so it needs no blank above it to prove it is a line of its own
#: — which is what the AI Engineer NYC row turns on, where the channel put the
#: orphan `   / @aidotengineer` directly under its `Subscribe …:` line.
#: Everything else (a label, a greeting, a rule) is only ever residue when it
#: is set off, exactly as `_set_off` decides for the anchors above.
_FOOTER_RESIDUE_SELF_CONTAINED = frozenset(
    {"orphan-handle", "tag-mention-line", "hashtag-run"})

# ── what is STRUCTURE around a digest body, shipped for the instrument ────────
#  `corpus_shape.py`'s per-digest count has to skip the lines the writer itself
#  puts around an entry, or it reports the entry's own skeleton as residue. It
#  cannot be allowed to GUESS at that skeleton: a bare `"#"` in a skip list reads
#  `#ai #ainews #aitools` as a markdown heading, which is how the promo count came
#  back 0 over a vault that held tag runs (#2737, over a corpus whose false green
#  is what `fcaed066` left behind). So the skip set is shipped here, beside the
#  writer that emits those lines, and the heading test is a real one.

#: An ATX markdown heading as CommonMark defines it: up to three spaces of
#: indentation, 1-6 `#`, then a space or nothing. `# Heading` is a heading; `#ai`
#: and `#shipit` are a TAG, because a tag has no space after its first `#`. That
#: space is the whole difference, and a prefix test on `"#"` cannot express it —
#: which is how `#ai #ainews #aitools` came to be skipped as a heading for as long
#: as this instrument existed (#2737). Four spaces would be an indented code block,
#: not a heading, so three is the ceiling.
_MD_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t].*)?$")

#: The lines `write_item_to_vault` builds AROUND an entry body: the source/relevance
#: line, the item's link, and the `---` entry separator. Shipped, not re-spelled
#: (#2011), so the instrument skips exactly what this module's writer emits.
DIGEST_STRUCTURAL_PREFIXES: tuple[str, ...] = ("**Source:**", "[Link]", "---")

#: What `digest_structural_line` accepts, in words, for a report that has to name
#: its denominator's exclusions without importing a regular expression.
DIGEST_STRUCTURAL_SKIPS: tuple[str, ...] = (
    *DIGEST_STRUCTURAL_PREFIXES, "markdown heading", "separator rule")


def digest_structural_line(line: str) -> bool:
    """Is this digest line STRUCTURE the writer emits around a body (#2737)?

    Blanks, the entry separator, the source/relevance line, the item's link, a real
    markdown heading, and a WEAK residue shape — a separator rule alone on its line
    (#4402). A tag or mention run is NOT structure — that is the point of shipping
    this: `footer_residue_shape` calls such a line residue, and until now the read
    side had a skip list wide enough to swallow it, so the instrument certified as
    clean the exact shape the write path leaks.

    The weak-shape arm cannot widen that blind spot, because it is drawn from
    `_FOOTER_RESIDUE_WEAK` and not from `_RULE_LINE_RE`: a weak shape is by that
    set's own definition the one shape the WRITE path refuses to drop on its own.
    #1561's abstention holds it in the tail walk (`_drop_trailing_residue` takes a
    rule only when a shape that cannot be prose came with it) and #2737 clause 2 holds
    it at the front, where only `_FOOTER_RESIDUE_SELF_CONTAINED` shapes may open a body
    — a node in this very suite calls the leading case "section furniture, not a
    residue drop". So a rule a description carries mid-paragraph is published BY
    DESIGN, and the instrument was reporting it as the writer's failure: a 46-underscore
    divider welded between two sentences of one 2026-11-20 description sat at
    `knowledge/ai-llms/youtube-digest.md`, the `### Google's Neon is wild...` entry under
    the `## 2026-11-20` day section, and every reading of the count — the
    sweep and both shipped-digest nodes — called the published corpus dirty over a line
    no write path is permitted to remove. Asking the shipped weak set instead of a
    pattern is what keeps the two sides on one measurement: a shape joins the skip only
    by joining the set that already instructs the writer to keep it, and the non-weak
    shapes stay exactly as visible as #2737 left them.
    """
    text = line.strip()
    if not text or text.startswith(DIGEST_STRUCTURAL_PREFIXES):
        return True
    if _MD_HEADING_RE.match(text):
        return True
    return footer_residue_shape(text) in _FOOTER_RESIDUE_WEAK


def footer_residue_shape(line: str) -> "str | None":
    """Which channel-footer residue this line is, or None (#2509).

    The one place the phrases live. A line carrying a URL is NOT residue by
    this predicate — it is a link block, which the #1561/#1819/#1861/#2143
    anchors own, and `strip_link_footer` already removes it. What this names
    is what survives a URL strip: the label, the rule, the tags, the handle.
    """
    if _URL_RE.search(line):
        return None
    for name, pat in _FOOTER_RESIDUE_SHAPES:
        # Two shapes need the line adjusted before it is matched, and only them:
        # `email` is found anywhere in a line, and `hashtag-run` cannot see its own
        # tags through a channel's emoji (#3399, `tag_decoration_free`). Every other
        # shape is matched against `line` exactly as it arrived.
        if name == "email":
            hit = pat.search(line)
        elif name == "hashtag-run":
            hit = pat.match(tag_decoration_free(line))
        else:
            hit = pat.match(line)
        if hit:
            return name
    return None


def footer_residue_lines(text: str) -> "list[tuple[int, str]]":
    """Every residue line in `text` as `(1-based line, shape name)` (#2509).

    Detection for a body that is already body-only text — the read side, for
    `corpus_shape.py`'s per-digest count. It asks the same classifier the
    write side drops by, so a digest the instrument calls clean is a digest
    the write path had nothing left to drop, and one shape added here is
    counted by the instrument and dropped by the writer in the same edit.
    """
    return [(i, shape) for i, ln in enumerate(text.splitlines(), 1)
            if (shape := footer_residue_shape(ln)) is not None]


#: Shapes that cannot make a whole body footer-only on their own: see
#: `footer_only` for the two rulings they carry (#1900's greeting, #1561's rule).
_FOOTER_ONLY_INSUFFICIENT = frozenset({"channel-greeting", "rule"})


def footer_only(text: str) -> bool:
    """True when `text` has no non-blank line that is NOT footer residue (#3121).

    The whole-body half of the same closed list. The stripper cannot express
    this itself: `strip_link_footer` deliberately abstains rather than empty a
    body (#1900, `if not any(...): return lines`), so a text that is nothing but
    footer survives the strip unchanged and comes back looking like content.
    That is the state `🛒 Gear Links 🛒\\n\\n🎥 Related Videos 🎥` reached the
    writer in — 34 characters, published as a digest entry because the writer's
    `stripped == summary` short-circuit read it as "no footer to remove".

    Asking the closed-list classifier instead of the strip means the writer and
    the instrument answer from one predicate: the count `corpus_shape.py` keeps
    over a published digest and the decision to skip an item cannot disagree.

    Two shapes are excluded from carrying it on their own, and both exclusions
    are rules this module already owns rather than new guesses. `channel-greeting`
    is one because `_greeting_is_whole_body` (#1900) exists precisely to tell a
    greeting and nothing else apart from a greeting with its paragraph after it —
    a line-by-line classifier cannot make that distinction, and `Welcome to the
    channel. Today we walk through the new tokenizer…` is a single line the
    greeting anchor reports while its content is the rest of the line. `rule` is
    the other because #1561 abstains from reading a bare rule as a footer ("a
    channel that rules its own sections"). A body therefore needs at least one
    line that could not be prose — a heading, a label, a handle, a hashtag run —
    before it counts as footer-only.

    A trailing chapter trailer is not content either (#4558), and this asks
    `_step_over_chapter_trailer` — the SAME function `_drop_footer_residue` steps with,
    so the two cannot disagree about where a footer's table of contents ends. Without it
    the shipped `🎥 Related Videos 🎥` body read as content: six `00:00 …` rows report
    `footer_residue_shape -> None` under #1561's ruling, `all(shapes)` failed on them,
    and the writer published a body that held no sentence. #1561's ruling is not
    reversed here: a body that IS only a chapter list keeps it, because stepping over
    the trailer leaves nothing to name and the empty case below answers False.

    Empty text is not footer-only, because there is no residue to name; callers
    that treat "no body" uniformly already have their own empty check.
    """
    raw = (text or "").splitlines()
    lines = [ln for ln in raw[:_step_over_chapter_trailer(raw, len(raw))] if ln.strip()]
    if not lines:
        return False
    shapes = [footer_residue_shape(ln) for ln in lines]
    return (all(shapes)
            and any(shape not in _FOOTER_ONLY_INSUFFICIENT for shape in shapes))


def _residue_welded_above(lines: list, idx: int) -> bool:
    """Does the line directly above `idx` name itself as residue (#4200)?

    `_set_off` asks for a blank because a blank is what tells a promo block's first line
    from the wrapped tail of the paragraph over it. It cannot express the one other case
    in which the line above is certainly NOT prose: a channel's `______` rule welded to
    its `My Links 🔗` with no blank between them. That is the shape that published three
    residue lines into the ai-llms digest's `## 2026-11-17` section, under the entry
    heading `Gemini 4 Swarm is out of control...` — the classifier named the label, the
    rule and the `RELATED VIDEOS:` above them the whole time, and the walk died on its
    very first line because a rule is a line, not a blank. Same class as #3982's chapter
    trailer and #3399's keycap: the predicate was right and a guard around it was wrong.

    This re-judges nothing: `footer_residue_shape` is the one place these phrases live,
    and the call only asks it about a second line. And it moves no ruling, because a
    wrapped paragraph cannot END on a line the closed shape list calls residue — that is
    what the list is closed for — so a label sitting under a rule has no prose above it
    to be the tail of, which is the only thing `_set_off` was ever protecting. The setext
    ruling is untouched as well: the weak-shape guard is tested BEFORE this one, so a
    rule still opens nothing and `####Heading` over `______` keeps its underline.
    """
    return idx > 0 and footer_residue_shape(lines[idx - 1]) is not None


def _step_over_chapter_trailer(lines: list, i: int) -> int:
    """Index above the timestamped chapter trailer ending at `i`, or `i` (#3982, #4558).

    The rows go first, and the one heading that rules them goes only when rows followed
    it — so a chapter heading over prose stays prose's own heading. Blanks between rows
    are stepped over; a text whose tail is not a chapter row is returned at `i`
    untouched, trailing blanks included, because the caller's own walk skips those.

    #3982 shipped this as a prologue to `_drop_footer_residue` and nowhere else, which
    is the half-ruling #4558 found published: the walk consumed the trailing
    `#macstudio #dgxspark #m5ultra` run, met `19:25 Power and Thermals` one line later,
    and stopped — because a chapter row is not residue (`footer_residue_shape` answers
    None: #1561's ruling is that timestamps with no promo above them are content). The
    classifier named `🎥 Related Videos 🎥`, both `— — — — — — — — —` rules and
    `⏱️ Chapters` the whole time; only the walk's reach was wrong, and
    `footer_only` had the same blind spot from the other side, since a body of nothing
    but a footer and its chapter list is a body with no content in it.

    So both readers ask this one function, and it moves no ruling: it consumes
    indices, it deletes nothing, and a caller that finds no strong shape around it
    still hands back the same list object.
    """
    j = i
    while j > 0 and not lines[j - 1].strip():
        j -= 1
    if not (j > 0 and _CHAPTER_LINE_RE.match(lines[j - 1].strip())):
        return i
    while j > 0 and _CHAPTER_LINE_RE.match(lines[j - 1].strip()):
        j -= 1
        while j > 0 and not lines[j - 1].strip():
            j -= 1
    if j > 0 and _CHAPTERS_HEADING_RE.match(lines[j - 1].strip()):
        j -= 1
    return j


def _drop_footer_residue(lines: list) -> list:
    """`lines` with a URL-less footer residue tail taken off, or `lines` itself.

    Walks the tail backwards over blanks and residue lines and stops at the
    first line the classifier refuses, which is the shape of the guarantee:
    everything below the stop is footer, the stop itself is prose, and prose
    can only ever be above the cut. Three guards, each one an abstention:

    * a residue line must be set off (`_set_off`) — a hashtag inside a wrapped
      paragraph is the paragraph's own text;
    * a weak shape (a rule) opens nothing, so a description ending on its own
      section divider keeps it;
    * the kept part must still hold a non-blank line — the strip never empties
      a body, which is the same reason `strip_link_footer` returns "" only for
      a body that WAS nothing but the footer (#1900).

    Trailing blanks go with the block, so `prose\\n\\n#tag\\n` returns
    `prose`, and a text with no residue tail is returned as the SAME list
    object so the caller can tell "nothing changed" from "changed to the same
    characters" (#2143's whitespace property).

    #5217: the cut is the FIRST line this walk dropped, not the index the walk ends on.
    Those two were the same line until a channel put a tag run BELOW its own table of
    contents — `…chapters…\\n\\n#ai #aitools #agi #singularity #gpt #ainews`, the
    `knowledge/ai-llms/youtube-digest.md` row of 2026-12-15 — because the walk then
    dropped the run, met a timestamp row one line later, stepped OVER that trailer, and
    the old `lines[:i]` cut fell above the whole chapter list. The deletion went two
    objects wide: the run the classifier named, and fifteen timestamp rows it has ruled
    content since #1561. Nothing about that ruling moved here — a trailer is still not
    residue, `footer_residue_shape` still names no trailer (a shape for one would make
    #3601 clause 2's `footer_only` refuse a body that IS a chapter list, and
    `test_no_shipped_digest_is_footer_only` would be right to call that wrong) — only
    where the cut may fall. A trailer the walk stepped over now stays in the kept part,
    so the strip removes the residue and nothing else, and a description that is a
    chapter list with no residue under it is still returned as the SAME list object.
    """
    # #3982: step over a trailing CHAPTER TRAILER — the timestamped rows and, above
    # them, the one heading that rules them — BEFORE judging the tail. A chapter row is
    # not residue (#1561's ruling: timestamps with no promo above them are content) and
    # no shape names one, so the walk used to stop on its very FIRST line whenever a
    # channel put its footer ABOVE its own table of contents: prose, a rule, a promo
    # label, two section labels, eight timestamp rows. That is the shape that turned the
    # three shipped-digest nodes red on 2026-11-09, and the classifier named every one
    # of those five residue lines the whole time — only the walk's start point was wrong.
    # The guarantee does not move: this consumes trailing indices, it does not delete
    # them, and when the walk below finds no strong shape `strong` stays False and the
    # SAME list object comes back, so the common shape — a chapter list with prose over
    # it — is returned untouched, exactly as before. The heading goes only when rows
    # followed it, so a chapter heading over prose stays prose's own heading.
    # (`_CHAPTER_LINE_RE` and `_CHAPTERS_HEADING_RE` are bound below this function and
    # read here at call time.)
    #
    # #4558: the step-over is asked AGAIN inside the walk, not only here. A prologue
    # can only reach a trailer that IS the tail, and the row this costs had a hashtag
    # run below its own table of contents — the run went, the walk met a timestamp row
    # one line later, and stopped over four residue lines it could name.
    i = _step_over_chapter_trailer(lines, len(lines))
    strong = False
    cut = None
    while i > 0:
        line = lines[i - 1]
        if not line.strip():
            i -= 1
            continue
        stepped = _step_over_chapter_trailer(lines, i)
        if stepped != i:
            i = stepped
            continue
        shape = footer_residue_shape(line)
        if shape is None or shape in _FOOTER_RESIDUE_WEAK and not strong:
            break
        if (shape not in _FOOTER_RESIDUE_SELF_CONTAINED
                and not (_set_off(lines, i - 1)
                         or _residue_welded_above(lines, i - 1))):
            break
        strong = True
        # #5217: THIS index is the cut. The old code cut at wherever the walk ended, and
        # the two differ exactly when the walk keeps going after a drop because
        # `_step_over_chapter_trailer` answered with a smaller index — a tag run under a
        # chapter trailer, the 2026-12-15 row. Recording the drop here is what keeps the
        # stepped-over trailer in the kept part.
        cut = i - 1
        i -= 1
    if not strong or cut is None:
        return lines
    # `cut` is the first line of the dropped block: everything from there down is residue
    # or blank, and none of it is a stepped-over trailer (#5217). The blank trim below
    # reads it from one line above the first dropped line, which is the "#1900 never
    # empties a body" guard's premise: `cut == 0` needs line 0 itself to be a
    # self-contained shape or set off from nothing, so that guard only ever fires on a
    # description with no chapter trailer over its tail, which is what it is written for.
    # Asking it one line lower would let the walk empty a body.
    kept = lines[:cut]
    while kept and not kept[-1].strip():
        kept.pop()
    if not any(ln.strip() for ln in kept):
        return lines
    return kept


def _drop_leading_residue(lines: list) -> list:
    """`lines` with a tag/mention run at the FRONT taken off, or `lines` ITSELF.

    `_drop_footer_residue` is a backwards tail walk, so the identical shape at the
    HEAD of a description survives it: the row this exists for
    (`_pipeline/vault-derived/memory/feeds/raw/2026-10-11.jsonl`, video
    `X0_GDOkLKzQ`) opens with `#ai #ainews #aitools #aivideo #agi #singularity`,
    which `footer_residue_shape` itself reports as `hashtag-run`. The predicate
    names the shape and only its POSITION saved it, and a line whose every token is
    a tag cannot be prose whichever end it sits on. The counter-case is the
    robotics row `e1mRQLsi47A` in `raw/2026-10-10.jsonl`, where the same shape ends
    the description and the shipped tail walk does drop it.

    Narrower than the tail walk in exactly one way, and that is the whole risk
    control: only the shapes in `_FOOTER_RESIDUE_SELF_CONTAINED` (a hashtag run, a
    tag/mention line, an orphan handle) are ever dropped from the front. A label, a
    greeting or a thanks COULD open a channel's own prose — `Welcome back to the
    channel, today we…` is the first line of a description, not a footer — and the
    tail walk is allowed to drop those only because `_set_off` plus prose-below
    proves they are a block; at the front there is no block to be a part of. A
    `rule` is never dropped here either: #1561's abstention is that a rule alone is
    section furniture.

    A blank run AFTER a dropped line goes with it, the way the tail walk takes the
    trailing blanks with a dropped tail, so the body that comes back opens on its
    first real line rather than on the blank the run left behind — which is what
    makes the stored row's new first line `00:00 AI news intro` and not an empty
    line. A leading blank before anything is dropped is not itself a drop, and a
    blank at the very end of the text is never a drop on its own: both are why the
    function returns `lines` for text that carries no residue up front. Two
    guarantees are inherited from the tail walk: the kept part must still carry a
    non-blank line (#1900 — this must never empty a body into the scorer's `why`),
    and a text with nothing to drop comes back as THE SAME LIST OBJECT, which is how
    `unchanged` survives byte-for-byte on every abstention path (#2143 clause 3).
    """
    n = len(lines)
    i = 0
    while i < n and not lines[i].strip():
        i += 1                                   # leading blanks are not a drop
    start = i
    while i < n:
        if not lines[i].strip():
            i += 1
            continue
        if footer_residue_shape(lines[i]) not in _FOOTER_RESIDUE_SELF_CONTAINED:
            break
        i += 1
        while i < n and not lines[i].strip():     # the blank run goes with it
            i += 1
    if i <= start:
        return lines
    head = lines[i:]
    if not any(ln.strip() for ln in head):
        return lines                              # never empty the body (#1900)
    return head

#: The last labels this treats as a real top-level domain in a scheme-less host. Both
#: halves of the constraint that keeps the host test from being a dotted-word test:
#: `md`, `sh`, `rs` and `ph` are country codes AND the extensions a tech description is
#: written with, so they stay out — clause 4 (#2224) is that `See README.md for the flags`
#: keeps its block, and one extension in this list is one paragraph eaten.
_BARE_DOMAIN_TLDS = (
    "com|org|net|edu|gov|mil|int|info|biz|pro|app|dev|io|ai|co|me|to|ly|gl|gg|be|so"
    "|tv|fm|xyz|click|link|site|online|space|website|cloud|live|news|shop|store|tech"
    "|page|run|video|media|studio|life|world|club|team|group|network|systems|software"
    "|solutions|digital|agency|eu|uk|us|ca|au|de|fr|jp|cn|br|nl|se|no|fi|dk|pl|ru"
    "|za|nz|ch|at|ie|it|es|pt|sg|hk|kr|tw|mx|ar")

#: What makes a LINE carry a link for the block rule in `_drop_url_blocks` (#2224): a URL
#: as #2143 spelled it, a bare email, or a scheme-less host. One predicate so the block
#: rule asks one question — "is a link in here" — instead of consulting three lists.
#:
#: The third alternative is what #2143 could not see: `_URL_RE` needs the `https://` or
#: `www.` prefix, and a channel that writes `Portals: tinyurl.com/38pdkzuc` omits it, which
#: is how that string reached `knowledge/ai-llms/youtube-digest.md` as the FIRST line of an
#: entry body on 2026-10-04, one day after #2143 landed. `_EMAIL_RE` existed but was
#: consulted only by `_is_footer_tail_line`, so `wesroth@smoothmedia.co` reached the digest
#: the same day.
#:
#: A bare dotted word is not a link, so the host branch is constrained twice: the final
#: label must be in `_BARE_DOMAIN_TLDS`, and the host must be followed by a path (`/…`) or
#: be the line's trailing token. A domain named mid-sentence is therefore NOT matched — the
#: conservative direction, since a block is removed whole and a prose paragraph that
#: mentions a domain in passing is the description's own content. `re.MULTILINE` is on
#: because the trailing-token branch anchors at end of line; `_drop_url_blocks` searches
#: line by line, where the anchor is the line end regardless, and MULTILINE keeps the
#: answer identical if a whole description is ever searched.
_LINK_PRESENT_RE = re.compile(
    r"(?:https?://|www\.)\S"                          # `_URL_RE`, byte-identical
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"                  # `_EMAIL_RE`, byte-identical
    r"|(?<![\w./-])(?:[\w-]+\.)+(?:" + _BARE_DOMAIN_TLDS + r")(?![\w-])/"
    r"|(?<![\w./-])(?:[\w-]+\.)+(?:" + _BARE_DOMAIN_TLDS + r")(?![\w/-])"
    r"[\s.,;:!?)\]}\"'–—-]*$",
    re.IGNORECASE | re.MULTILINE)

#: `0:00 — Intro`, `0:41 — How Weco's AIDE²…`, `1:02:03`. A timestamp opening a line is
#: a chapter marker, and a chapter list is the second half of the #1819 footer.
_CHAPTER_LINE_RE = re.compile(r"^\s*\d{1,2}:\d{2}(?::\d{2})?\b")

#: The second anchor class (#1819): the labels a channel writes over the block it puts
#: at the end of a description when it writes NO rule line above it. AI Revolution ends
#: with `📩 Brand Deals & Partnerships: …`, `✉️ General Inquiries: …` and a
#: `What You'll See:` chapter list under a blank line, and `_RULE_LINE_RE` has nothing
#: to find, so #1561's strip never fires and the whole description is published. Same
#: discipline as `_FOOTER_LABEL_RE`: a CLOSED list of labels, not a "is this promo"
#: classifier, because a classifier's mis-fire eats the description's opening paragraph
#: (#856) and clause 4 (#1819) pins footer-less channel copy passing through untouched.
#: `\W*?` skips the leading emoji, which is why `_FOOTER_LABEL_RE`'s `inquiries?\b` never
#: matched `✉️ General Inquiries:` — `General` sits between the skipped characters and
#: the label.
_RULELESS_FOOTER_ANCHOR_RE = re.compile(
    r"^\W*?(?:brand\s+deals?|general\s+inquiries?|business\s+inquiries?|collabs?\b"
    r"|what\s+you.?ll\s+(?:see|cover|learn)|chapters?\b|timestamps?\b)\b", re.IGNORECASE)

#: The anchor inside that block whose whole tail IS its list: a channel writing
#: `What You'll See:` is announcing a chapter list, and the list runs to the end of the
#: description. Below one of these the lines are not individually classified — the
#: 2026-09-27 row's list is `How a suspected Gemini 4 Pro checkpoint is hiding in
#: Arena`, prose to any line-matching rule — so this heading, and not a guessed shape,
#: is what licenses removing the text under it.
_CHAPTERS_HEADING_RE = re.compile(
    r"^\W*?(?:what\s+you.?ll\s+(?:see|cover|learn)|chapters?\b|timestamps?\b)\b",
    re.IGNORECASE)

#: Ends a sentence: terminal punctuation, any closing quote or bracket after it. `…`
#: counts, because `clip_body` ends a cut body with exactly that and a body that ran
#: out of budget is still a body (#1561).
_SENTENCE_FINAL_RE = re.compile(r"[.!?…]\s*[\"')\]”’]*\s*$")

# Upstream template instructions, matched case-insensitively. A line holding one is
# boilerplate wherever it sits, inside a comment or pasted bare.
TEMPLATE_PHRASES = (
    "thank you for your interest in sending a pull request",
    "please include a summary",
    "please make sure to check the contribution guidelines",
    "please try to keep prs small and focused",
)


def strip_comments(text: str) -> str:
    return _COMMENT_RE.sub("", text or "")


def _collapse_blank_runs(text: str) -> str:
    return re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n\n", text).strip()


def clip_body(text: Optional[str], limit: int = SUMMARY_LIMIT) -> str:
    """`text` without comments, cut on a word boundary at or under `limit`.

    A body that fits is returned whole (comments removed). One that does not is cut
    at the last whitespace before `limit`; when that leaves the last line a partial
    quote, callout, heading or checkbox, the line goes too; then `…` is appended.
    A run of `limit` characters with no whitespace at all is the one case that is
    cut mid-token, since there is no boundary to find.
    """
    text = _collapse_blank_runs(strip_comments(text or ""))
    if len(text) <= limit:
        return text

    cut_at = max(text.rfind(ws, 0, limit + 1) for ws in (" ", "\n", "\t"))
    if cut_at <= 0:
        return text[:limit].rstrip() + ELLIPSIS
    head = text[:cut_at]
    # The cut fell inside the last line unless it fell on the newline ending it.
    if text[cut_at] != "\n":
        line_start = head.rfind("\n") + 1
        if _BLOCK_MARKER_RE.match(head[line_start:]):
            head = head[:line_start]
    head = head.rstrip()
    if not head:
        # The only line is a straddling marker line; a word-boundary cut of it
        # still beats an ellipsis on its own.
        head = text[:cut_at].rstrip()
    return head + ELLIPSIS


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower().rstrip(ELLIPSIS).strip()


def clean_body(text: Optional[str], title: str = "") -> Tuple[Optional[str], Optional[str]]:
    """Decide what a vault entry carries for this body.

    Returns one of:
      (body, None)   paste `body`;
      (None, reason) the body says nothing — render `None — reason`;
      (None, None)   the body only restates the title — omit the body line.

    The `body` of the first form is built from exactly the lines `BODY_FLOOR` was
    measured on. Three kinds of line are counted by neither and returned by neither:
    a heading marker (#1925: returning it pasted the author's `# Description` into a
    section the floor had judged on its content), a task-list checkbox line together
    with its wrapped tail, and an issue trailer nobody filled in (`Fixes # (issue)`).
    The last two are #2012: an upstream PR checklist cleared the floor as prose and was
    published as knowledge. Everything else — prose, plain list items, URLs — is
    returned unchanged and in the order upstream wrote it. See `_HEADING_LINE_RE` for
    the fenced-code case this line-based strip costs.
    """
    # Looked for in the raw text: templates keep their instructions in a comment,
    # and the comment is exactly what says the body is a template.
    raw_low = (text or "").lower()
    saw_phrase = any(p in raw_low for p in TEMPLATE_PHRASES)
    saw_scaffold = False
    kept_lines = [line for line in strip_comments(text or "").splitlines()
                  if not any(p in line.lower() for p in TEMPLATE_PHRASES)]
    body = _collapse_blank_runs("\n".join(kept_lines))

    content = []
    in_checkbox = False
    for line in body.splitlines():
        if _SCAFFOLD_LINE_RE.match(line):
            saw_scaffold = True
            in_checkbox = bool(_CHECKBOX_LINE_RE.match(line))
            continue
        if in_checkbox and line.strip() and not _BLOCK_OPENER_RE.match(line):
            # The wrapped tail of the checkbox line above: one list item, hard-wrapped
            # upstream. Counted, it cleared the floor on its own (51 characters of
            # `active release branch after it merges into …`).
            continue
        in_checkbox = False
        if _UNFILLED_ISSUE_TRAILER_RE.match(line):
            continue
        content.append(line)
    content_text = " ".join(" ".join(content).split())
    # The value that gets pasted is the lines the floor above was measured on, and no
    # others (#1925 for headings, #2012 for checkbox lines and the unfilled trailer):
    # a line that does not count towards a body being worth publishing is not part of
    # what is published.
    published = _collapse_blank_runs("\n".join(content))

    if title:
        norm_title = _normalise(title)
        norm_body = _normalise(body)
        if norm_title and norm_body.startswith(norm_title):
            # A commit's title is its message's first line, so this is the normal
            # shape of a commit. Keep what the message says beyond it, if anything.
            rest = _collapse_blank_runs(body.split("\n", 1)[1]) if "\n" in body else ""
            if len(" ".join(rest.split())) < BODY_FLOOR:
                return None, None
            return clean_body(rest)

    if len(content_text) < BODY_FLOOR:
        if saw_phrase:
            return None, "the upstream body is an unfilled PR template"
        if saw_scaffold:
            return None, "the upstream body is template headings with nothing under them"
        if not content_text or content_text.lower() == "no description":
            return None, "no description upstream"
        return None, f"the upstream body is under {BODY_FLOOR} characters"
    return published, None


def _is_link_block_line(line: str) -> bool:
    """A line of a creator's link block: a handle/label, or a bare URL."""
    return bool(_URL_RE.search(line) or _FOOTER_LABEL_RE.match(line))


def _set_off(lines: list, idx: int) -> bool:
    """Was this line set off by a blank — or does it open the text at all?

    The only thing that tells a channel's promo rule from a markdown setext underline:
    `####Heading` or a paragraph immediately followed by `______` is ONE heading to a
    renderer, while a promo block is set off from the prose above it by a blank line.
    Same characters, so the blank above is the discriminator, and dropping the underline
    of a real setext heading would change how the surviving line renders. A description's
    first line has nothing above it to be welded to, so it counts as set off.
    """
    return idx == 0 or not lines[idx - 1].strip()


def _is_footer_tail_line(line: str) -> bool:
    """A line of a rule-free footer: a promo label, a contact address, a URL, or a
    timestamped chapter line. Narrow on purpose — inside an already-anchored block these
    are the shapes a channel's closing block is made of, and anything else is prose the
    strip must leave alone."""
    return bool(_URL_RE.search(line) or _EMAIL_RE.search(line)
                or _CHAPTER_LINE_RE.match(line)
                or _RULELESS_FOOTER_ANCHOR_RE.match(line)
                or _FOOTER_LABEL_RE.match(line))


def _is_link_run_line(line: str) -> bool:
    """A line that is a link, a pointer to one, or a heading over some — and is not a
    sentence.

    Stricter than `_is_link_block_line`, which classifies lines INSIDE a block #1561 has
    already anchored: there, the anchor carries the "this is promo" judgement and the tail
    test only has to exclude prose. A run found without any anchor carries no such
    evidence, so every shape in it has to be a link shape on its own: a URL, a label from
    the closed `_FOOTER_LABEL_RE` list, an arrow-prefixed pointer, or a line that is nothing
    but a short colon-terminated label (`Full post:`). Emails, `0:00 —` chapter lines and
    plain prose are deliberately NOT link-run lines, which is what keeps a contact block or
    a chapter list from being cut out of the middle of a description.
    """
    return bool(_URL_RE.search(line)
                or _FOOTER_LABEL_RE.match(line)
                or line.lstrip().startswith(_ARROW_PREFIX)
                or _RUN_LABEL_RE.match(line))


def _greeting_is_whole_body(lines: list) -> bool:
    """True when the description is NOTHING but a channel's standing self-intro (#1900).

    Three conditions, each one narrowing, all three asked of the text's non-blank LINES
    (a description is unwrapped in practice, so a line is a paragraph and a paragraph that
    continues on the next line is a line that is not the intro):

    1. The first non-blank line OPENS with a phrase from `_GREETING_ANCHOR_RE`.
    2. EVERY non-blank line contains one of the three phrases somewhere. This is what
       refuses news that continues under the greeting, whether below a blank line or on
       the very next line with no blank between — a sentence about Manus 2.0 or a model
       release carries none of `welcome to` / `this channel` / `subscribe to`.
    3. At least TWO DIFFERENT phrases occur (`_greeting_kinds`). This is what refuses the
       shape condition 2 alone lets through, because it is a whole single line: `Welcome
       to my deep dive today, which covers how Manus 2.0 gave Cue agents their own phone`
       opens with the anchor, is the only line, and is the video's subject — one kind, so
       not an intro. A channel's standing boilerplate always repeats itself across the
       three, as TheAIGRID's does (`Welcome to TheAIGRID …`, `this channel gives you`,
       `Subscribe to start learning AI for free`).

    The residual over-reach is worth naming rather than hiding: a description whose lines
    ALL happen to mention one of three phrases, and two of them different, is treated as
    the intro even if some of it is news, and a description hard-wrapped so that a middle
    line carries no phrase is NOT stripped. Both follow from a closed list of three
    phrases, the same trade `_FOOTER_LABEL_RE` makes; the alternative #1819's triage ruled
    out is a classifier that eats opening paragraphs, which is #856's failure mode.
    Under-reach costs one more day of an advert in the note; over-reach deletes news.

    Why this needs a rule at all when the footer anchors exist: they scan backwards from
    a rule line or a footer label, so a block at offset 0 is outside their reach by
    construction, and the writer's footer-only ruling is never reached either — with
    nothing stripped, `stripped == summary` returns the ad verbatim (`vault_writer.py:426`).
    TheAIGRID's greeting was 100 % of the published body for exactly that reason.
    Returning "" is what the caller already understands as "the body WAS the footer":
    `ends_a_sentence("")` is False, and the entry carries the scorer's `why` instead.
    """
    rows = [ln for ln in lines if ln.strip()]
    if not rows or not _GREETING_ANCHOR_RE.match(rows[0]):
        return False
    if any(not _GREETING_PHRASE_RE.search(ln) for ln in rows):
        return False
    return len(_greeting_kinds("\n".join(rows))) >= 2


def _is_signup_cta_line(line: str) -> bool:
    """A line that is ONLY an arrow-prefixed signup ask carrying a URL (#1900).

    Three things on the one line: it starts with an `_ARROW_PREFIX` arrow, the first
    word after that arrow is a verb from the closed `_SIGNUP_CTA_RE` list, and the line
    carries a URL. Drop any of the three and the line is something else — a pointer to
    the video's own subject (`👉 My repo: https://…`), or an ask with no destination —
    and it is left in.
    """
    stripped = line.strip()
    if not stripped.startswith(_ARROW_PREFIX):
        return False
    return bool(_SIGNUP_CTA_RE.match(_LEADING_NON_WORDS_RE.sub("", stripped))
                and _URL_RE.search(stripped))


def _drop_signup_cta_lines(lines: list) -> list:
    """The lines with every set-off signup line taken out, or `lines` itself (#1900).

    Set-off (`_set_off`) is what makes a LINE droppable rather than a sentence: an ask
    wrapped into the middle of a paragraph has no blank above it, and cutting a line out
    of a paragraph would edit prose the channel wrote. The blank that set the line off
    goes with it, so the prose around the removal keeps the spacing it had —
    `prose\\n\\nCTA\\n\\nmore prose` comes back as `prose\\n\\nmore prose`, not with a
    doubled gap — and every other line is returned byte-for-byte.
    """
    if not any(_set_off(lines, i) and _is_signup_cta_line(ln)
               for i, ln in enumerate(lines)):
        return lines
    out: list = []
    for i, line in enumerate(lines):
        if _set_off(lines, i) and _is_signup_cta_line(line):
            # Take the blank above only when the line ENDED its paragraph, because then
            # that blank was the paragraph's own separator. A signup line that HEADS a
            # link run has a link line below it, and its blank is the run's separator —
            # eating it would weld the run onto the prose above and take the run out of
            # `_link_run_bounds`' reach (its `_set_off` check needs that blank). Keeping
            # it leaves the run set off, which is the shape #1861 already handles.
            ends_paragraph = i == len(lines) - 1 or not lines[i + 1].strip()
            if ends_paragraph and out and not out[-1].strip():
                out.pop()
            continue
        out.append(line)
    return out


def _link_run_bounds(lines: list) -> Optional[tuple]:
    """The `(start, end)` line indices of a set-off run of link lines, or None (#1861).

    `end` is the first line AFTER the run, so `lines[start:end]` is the block and
    `lines[:start] + lines[end:]` is everything the channel wrote around it.

    A run is two or more non-blank link lines with at least one blank between them and the
    line above (`_set_off`) and the line below. The floor of two is what makes it a RUN: a
    lone `My Links 🔗` over a paragraph is how a description heads its own sections, and one
    heading line is not evidence of a promo block.

    Unlike the two footer anchors this does not require the rest of the text to be links.
    #1561 and #1819 strip a FOOTER, so they must prove the whole tail is links — and that is
    precisely why neither of them can see a link block sitting in the MIDDLE of a
    description with the video's own prose below it, the shape that was published into the
    digest on 2026-09-29. Every line after the run is returned unchanged.

    The abstention is the run's own prose, not its surroundings: one sentence among the link
    lines and there is no run to cut. That is the same protection `_ruleless_footer_start`
    applies to a footer's tail, moved from "is this the end" to "is this a block".
    """
    for i, line in enumerate(lines):
        if not line.strip() or not _is_link_run_line(line) or not _set_off(lines, i):
            continue
        j, non_blank, last = i + 1, 1, i
        while j < len(lines) and (not lines[j].strip() or _is_link_run_line(lines[j])):
            if lines[j].strip():
                non_blank += 1
                last = j
            j += 1
        closed_below = last + 1 >= len(lines) or not lines[last + 1].strip()
        if non_blank >= 2 and closed_below:
            return (i, j)
    return None


def _ruleless_footer_start(lines: list) -> Optional[int]:
    """Where a promotional footer with NO separator rule above it starts, or None (#1819).

    The candidate is the FIRST line that is a label from the closed anchor list and is set
    off from the line above it — the same blank-line discriminator `_set_off` applies to a
    rule, for the same reason: a channel's closing block sits under a blank, and prose
    welded to the line above it is not a footer. First, not last, because the block starts
    with its contact lines and a strip anchored on the `What You'll See:` heading below
    them would publish the addresses.

    Everything from there to the end has to be footer for anything to be removed: contact
    and label lines, emails, URLs, `0:00 —` chapter lines (`_is_footer_tail_line`), or
    chapter content once a `_CHAPTERS_HEADING_RE` heading has been reached — below such a
    heading the list is the tail, so those lines are not classified one by one. The first
    line that is none of those abandons this candidate, and the scan moves on to any later
    anchor; a description that merely contains a contact line above more prose keeps all
    of it.
    """
    for idx, line in enumerate(lines):
        if not _RULELESS_FOOTER_ANCHOR_RE.match(line) or not _set_off(lines, idx):
            continue
        chapters = bool(_CHAPTERS_HEADING_RE.match(line))
        for below in lines[idx + 1:]:
            if not chapters and _CHAPTERS_HEADING_RE.match(below):
                chapters = True
            if chapters or not below.strip() or _is_footer_tail_line(below):
                continue
            break
        else:
            return idx
    return None


def _is_leading_prose_line(line: str) -> bool:
    """Would `line`, a block's own opening line, be lost content if the block went (#4558)?

    Two shipped predicates, no new pattern: the closed residue list must call the line
    clean, and the line must end a sentence. Together they say "this is the
    description's own prose", and nothing else in a link block can say it —
    `⌨️🏢 Cluster rack: ` and `Join this channel to get access to perks:` are clean to
    the residue list and open a link block too, but neither closes a sentence, and
    `❤️ SUBSCRIBE TO MY YOUTUBE CHANNEL 📺` is named residue.

    It is asked only of the lines ABOVE a block's first link-bearing line, which is the
    shape #4558 found published: `I gave four 128GB desktops the same 133,000-token
    prompt … locally.` welded to `🔹 Programming monitors from BenQ (RD Series):
    https://…` one block in, and the block went whole. The digest published no sentence
    at all — the whole entry was the channel's chapter list — and this is the only place
    in the strip where that sentence was ever removed. A glued URL still takes its own
    line and everything below it in the block, which is #2143's documented cost; what
    stopped being a cost is the prose sitting ABOVE it.
    """
    return (footer_residue_shape(line) is None
            and bool(_SENTENCE_FINAL_RE.search(line)))


def _drop_url_blocks(lines: list) -> list:
    """The lines with every set-off block that carries a link taken out (#2143, widened by
    #2224), or `lines` itself when none does.

    A block here is a maximal run of non-blank lines, and a run's own first line is always
    set off from the line above by a blank or by the start of the text — which is why no
    separate `_set_off` call is needed here: a run cannot begin anywhere else. So the rule
    is **a block containing a link goes, whole, whatever else it contains**, and the
    discriminator is that a link is present, not what the words around it say.

    That is a different question from the shape rules in `strip_link_footer` below, and it
    is here because of what those cannot do. Each recognises a promo block by its SHAPE — a
    rule line (`_RULE_LINE_RE`), a label from a closed list (`_FOOTER_LABEL_RE`,
    `_RULELESS_FOOTER_ANCHOR_RE`), a colon-closed label of at most 40 characters
    (`_RUN_LABEL_RE`), a signup verb (`_SIGNUP_CTA_RE`) — and the corpus is open-set, so each
    is a hand-maintained list the next channel walks through. The Nate's-Library UTM link
    under `### Should You Pay $100 A Month For OpenAI's Dots When Meta's Muse Has A Free
    Version?` in the digest's `## 2026-10-03` section walked through all four at once: its
    CTA label is 79 characters (measured with `len()` on the stored line), so
    `_RUN_LABEL_RE`'s cap declined the label and `_link_run_bounds`' floor of two link lines
    declined the single bare UTM URL under it. The CodeRabbit sponsor slot that OPENED the
    `### GEMINI 4 is nuts...` entry in the `## 2026-10-01` section is a different failure
    again: its ad is the FIRST block of the
    description, where no footer rule ever looks, and it carries no `utm_` at all, so a
    tracking-parameter rule would miss it too. Presence is not a list.

    Both lines are cited by section and heading, never by line number: the #2453 backfill
    (vault `f7d4bfaf`, 2026-10-08) deleted them, and the four-digit numbers that pointed at
    them had been dead in this docstring for the whole fortnight since, naming a blank line
    to anyone who followed the pointer.

    #2224 widened what "a link is present" means, because the presence rule shipped with a
    spelling hole. `_URL_RE` needs `https://` or `www.`, and the two rows that filed this
    item write their links with neither: `Portals: tinyurl.com/38pdkzuc` is the entire first
    block of one description, and `wesroth@smoothmedia.co` sits inside the middle block of
    another. Both were published in the `## 2026-10-04` section of `youtube-digest.md` — one
    day after #2143 landed — so what is open here is the rule, not only the pre-#2143 lines
    that section also carries. The predicate is now `_LINK_PRESENT_RE`: the same block
    granularity and the same whole-block cost, plus a bare email and a scheme-less host. The
    host half is shape-constrained (`_LINK_PRESENT_RE`'s comment), because a dotted word is
    not a link and clause 4 (#2224) is that `See README.md for the flags` keeps its block.

    Scope: this runs inside `strip_link_footer`, where channel-authored text is prepared.
    `_entry_body` reaches that call behind an `!= "github"` test (`vault_writer.py:428`), so a
    GitHub issue or PR body goes to `clean_body` and `clip_body` and never sees this rule;
    clause 4 (#2143) holds because of that guard, not because this function discriminates.
    The distinction matters at block granularity: an issue body that says `repro at
    https://…` keeps its link inside the paragraph that explains it, and deleting the
    paragraph that carries a link would take the sentence down with it.

    Two costs, measured over the stored youtube rows rather than argued:

    - **A link that IS the item's subject goes with the block.** Two rows point at
      `github.com/jaz-lang/jaz` and a Videocardz leak report, and those are the story. Every
      digest entry already carries the writer's own `[Link](https://www.youtube.com/watch?v=…)`,
      so an entry loses the pointer, not the source.
    - **A URL glued inside a line of prose takes that line's whole block.** 39 of the 55
      URL-carrying youtube rows in `feeds/raw/2026-*.jsonl` write links that way
      (`CPU: Ryzen 9800X3D https://amzn.to/40Nor9v`), and dropping a block rather than a
      character span is what keeps this rule line-granular like the shape rules beside it.
      12 of those 55 hold nothing but link blocks and end up publishing the scorer's `why`.

    What is not a cost: a text with no link in it comes back as the same list object, so no
    kept line is re-joined, re-wrapped or re-indented. Removing a block also takes the blank
    that separated it from the block before it, so `prose\\n\\nCTA\\n\\nmore prose` comes back
    as `prose\\n\\nmore prose` with no doubled gap — the spacing rule
    `_drop_signup_cta_lines` already applies to one line.
    """
    out: list = []
    i, n, cut = 0, len(lines), False
    while i < n:
        if not lines[i].strip():
            # A blank is kept only when something is already in `out` or nothing has been
            # cut yet: dropping the block at the HEAD of a description would otherwise
            # leave the result opening on a newline, an artifact none of the other strips
            # here produces. When no block is cut at all the caller gets `lines` itself, so
            # untouched text keeps whatever leading whitespace it had.
            if out or not cut:
                out.append(lines[i])
            i += 1
            continue
        j = i
        has_link = False
        first_link = None
        while j < n and lines[j].strip():
            # A line counts as carrying a link if the URL is glued to a label
            # (`tall version- https://amzn.to/4cvsfk3`) or sits alone; `_LINK_PRESENT_RE` is
            # not anchored, so both answers come from the same test, and since #2224 so do
            # `Portals: tinyurl.com/…` and a bare `name@channel.co`.
            if _LINK_PRESENT_RE.search(lines[j]):
                has_link = True
                if first_link is None:
                    first_link = j
            j += 1
        if has_link:
            cut = True
            # #4558: the block's opening prose survives its own trailer. The cut starts at
            # the first line that CARRIES a link, or at the first line the predicate will
            # not vouch for — so `🛒 Gear Links 🛒` over its affiliate run still goes whole
            # (that heading is named residue), while a channel's sentence welded to the
            # sponsor line under it keeps its sentence.
            keep = i
            while keep < first_link and _is_leading_prose_line(lines[keep]):
                out.append(lines[keep])
                keep += 1
            while out and not out[-1].strip():
                out.pop()
        else:
            out.extend(lines[i:j])
        i = j
    return out if cut else lines


def _url_free_or(lines: list, unchanged: str) -> str:
    """`lines` with #2143's block drop applied, or `unchanged` when it removes nothing.

    `unchanged` is the string the caller was about to return before #2143 existed, and it
    is not always the joined `lines`: the pre-existing abstentions return `text.rstrip()`,
    and re-joining a `text.splitlines()` list drops a trailing newline the original text
    had. Returning the caller's own value when no block carried a URL is what makes
    clause 3 (#2143) — a URL-free feed body comes back exactly as the pre-#2143 function
    returned it, with no whitespace moved — hold on every one of those abstention paths at
    once, rather than only on the one the new rule reaches.

    Called on EVERY return path of `strip_link_footer`, including the two early ones, and
    that is the difference between the property and the next anchor. `strip_link_footer` can
    leave a description with a URL in it by three routes — it abstains at the first rule
    because the text under it is prose, it abstains because its tail is prose, or it strips a
    footer and returns the rest — and only the last one reaches the end of the function. The
    GEMINI 4 row opening the `## 2026-10-01` section went out through the FIRST of those
    three, at 500 characters unchanged (measured against the base commit's own function), so
    a drop that ran only after the anchors would not have seen it.
    """
    kept = _drop_url_blocks(lines)
    dropped = kept is not lines
    # #2509: the URL-less residue walk, asked on the same lines this drop just
    # saw, on every one of `strip_link_footer`'s four return paths. A DGX
    # description reaches here through the ABSTENTION below — a rule with
    # prose under it is section furniture — and a residue pass that ran only
    # at the end of the function, like the one #2143 replaced, would never
    # have looked at it.
    residue = _drop_footer_residue(kept)
    # #2737: the same classifier, asked at the FRONT. The walk above is
    # backwards, so a tag run opening a description was never offered to it —
    # and this is the one place every `strip_link_footer` return path passes,
    # which is what makes the leading rule a property rather than another
    # anchor that has to be reached.
    head = _drop_leading_residue(residue)
    if head is not residue:
        return "\n".join(head).rstrip()
    if residue is kept:
        return unchanged if not dropped else "\n".join(kept).rstrip()
    return "\n".join(residue).rstrip()


def strip_link_footer(text: str) -> str:
    """Remove a trailing promotional footer from channel-authored text (#1561, #1819).

    A YouTube description routinely ends with the channel's own promotional footer —
    a `______` rule, then `My Links 🔗`, then an arrow and a Twitter handle — and the
    scanner used to paste all of it into `knowledge/` as knowledge prose. The rule is
    the block's start and the block's whole tail is link lines: a label, or a URL.

    Two things have to hold before anything is removed, and the clause-1 test pins
    which side of each line a shape falls on:

    - The LAST rule line is the candidate, and every non-blank line under it must be
      part of a link block. A description that rules its own sections with `====` above
      a heading, or puts a `____` above a paragraph of prose, keeps everything, because
      the tail under its rule is prose and not links.
    - The rule must be set off from the line above it (`_set_off`). This is what tells a
      promo rule from a markdown setext underline — `####Heading` + `______` is one
      heading — and a strip that removed the underline would not be returning the text
      above the rule untouched, it would be re-rendering it.

    #1819 added the second anchor, tried only when the text contains no set-off rule at
    all: AI Revolution's footer is `📩 Brand Deals & Partnerships: …` over
    `✉️ General Inquiries: …` and a `What You'll See:` chapter list, under a blank line
    and with no rule anywhere, so an anchor that is only ever a rule cannot see the most
    common footer on the feed. `_ruleless_footer_start` anchors on a closed list of those
    labels instead, under the same set-off test, and removes the block only while its
    lines keep looking like footer. A rule with prose under it still abstains outright:
    the label scan runs after that `return`, never instead of it.

    What is kept is returned as it was: the strip removes the block and does not rewrap
    or re-case the prose it was attached to.

    #1900 added the two shapes that are not a tail, so no backwards anchor can see them:
    `_greeting_is_whole_body`, when a channel's standing self-intro is the ENTIRE
    description (TheAIGRID's greeting reached the digest as the whole body on
    2026-09-30), which returns "" so the writer renders `why`; and
    `_drop_signup_cta_lines`, which removes a single set-off `👉 Join … https://…` line
    that `_link_run_bounds` cannot call a run because its floor is two link lines. A
    greeting above real prose is returned byte-for-byte, as is any arrow line missing
    the signup verb or the URL — neither rule is a licence to prefer `why` over the
    channel's own copy, which is the caution #1819 clause 4 pins for the footer anchors.

    Returns "" for a body that WAS nothing but the footer; the caller decides what an
    empty body means (`ends_a_sentence` below is the writer's test for that).
    """
    if not text:
        return ""
    lines = text.splitlines()
    # The two shapes that are not a TAIL, so no backwards anchor can reach them (#1900):
    # a channel-intro greeting that is the whole description, and one set-off signup line.
    # Both are properties of this text as a whole, so they are asked before the scan; the
    # CTA drop rebinds `text` as well as `lines`, because the abstention below returns
    # `text.rstrip()` and it must return the text this function actually looked at.
    if _greeting_is_whole_body(lines):
        return ""
    kept = _drop_signup_cta_lines(lines)
    if kept is not lines:
        lines = kept
        text = "\n".join(lines)
    for idx in range(len(lines) - 1, -1, -1):
        if not _RULE_LINE_RE.match(lines[idx]) or not _set_off(lines, idx):
            continue
        tail = [ln for ln in lines[idx + 1:] if ln.strip()]
        if not tail or all(_is_link_block_line(ln) for ln in tail):
            kept = "\n".join(lines[:idx]).rstrip()
            return _url_free_or(lines[:idx], kept)
        # A rule with prose under it is section furniture, not a footer. Anything
        # above that rule is the description too, so there is nothing to take off —
        # and no second anchor is tried, which is what keeps #1561's abstention whole.
        # #2143's drop still runs over that anything: the CodeRabbit row reached the
        # digest through THIS return, because a description that rules its own sections
        # is not a footer and its sponsor block is not at the end.
        return _url_free_or(lines, text.rstrip())
    # No set-off rule anywhere in the text: the shape #1561's anchor cannot reach (#1819).
    #
    # A footer is not the only block that can sit where an anchor cannot reach it. The same
    # link block in the MIDDLE of a description, with the video's own prose below it, is
    # what this function shipped into the digest on 2026-09-29 (#1861): both anchors above
    # require the block to be the tail, and this one was not. Take the run out FIRST and let
    # the footer anchor work over what is left, because the two cut different parts of one
    # description and the recorded row needs both: the run at lines 2-9, the footer at its
    # `Chapters:` heading. Any order that asks the footer question first returns
    # `lines[:start]`, which still holds the block it never looked at.
    run = _link_run_bounds(lines)
    if run is not None:
        lines = lines[:run[0]] + lines[run[1]:]
    start = _ruleless_footer_start(lines)
    if start is not None:
        kept = "\n".join(lines[:start]).rstrip()
        return _url_free_or(lines[:start], kept)
    # `_drop_url_blocks` is asked here LAST, after both anchors and the run cut, and the
    # order matters in one direction only: a footer or run that those rules already removed
    # is a block of link lines, so the drop finds nothing new and the pre-#2143 answer
    # stands. What it does change, and why it is here at all, is the block none of them can
    # see — a label too long for `_RUN_LABEL_RE` over one URL too few for
    # `_link_run_bounds`, which is the shape that shipped (#2143).
    untouched = "\n".join(lines).rstrip() if run is not None else text.rstrip()
    return _url_free_or(lines, untouched)


#: What marks a scorer's `why` as a rating against the reader's interest profile and
#: not a description of the item (#2011). Stage 2 is asked "why does this match my
#: interests" and about one answer in ten says so in those words: `core to the user's
#: interest in AI-LLMs`, `aligns with the ai-llms interest, though it lacks specific
#: relevance to robotics`. Published as an entry's body, that tells a reader about the
#: rubric and nothing about the video. The patterns key on the sentence NAMING the
#: reader or the profile; a `why` that merely rates (`Scores 8/10: robotics`) or
#: describes is not matched and is still published as #1155 ruled.
#:
#: `intersect` joined the rating verbs on 2026-10-17 because the rubric says it: the
#: harvested sentence `Directly addresses AI applications in manufacturing and CAD,
#: which intersects with hardware and robotics interests.` — the entry the harvest
#: comment in `tests/test_intel_pipeline_body.py` marks 866 — names the profile with
#: that verb and no other. It is the one of the 27 in that file's
#: `PUBLISHED_PROFILE_SENTENCES` that dropping `intersect` loses at the shipped window,
#: and without the verb it needs a window of 87 (from `addresses`) where with it it
#: needs 28 — so it was being caught only by the bare-word pattern this change
#: removes. All 25 sentences this pattern catches are caught at a window of 40, so the
#: 80 below was never the binding constraint and widening it would have fixed nothing
#: while leaving the false positive armed. Every figure in this paragraph is recomputed
#: by
#: `tests/test_intel_pipeline_body.py::test_the_window_was_never_the_binding_constraint_naming_the_verb_was`.
#: (The digest itself is cited here by dated section and entry heading, never by
#: line number: `tests/test_automod_doc_claims.py::test_no_source_cites_the_youtube_digest_by_line_number`
#: exists because the vault's bytes are versioned in another repository, so a line
#: number written against a digest is a claim with an expiry no check here can see.)
#:
#: RETIRED: the fifth shipped pattern, `re.compile(r"\binterests\b")` — a match on
#: the bare English word, with nothing requiring a rating verb, a named reader or a
#: profile beside it, which is the one shape that contradicted this table's own rule
#: above. It was written for a scorer's `why`, a one-sentence string where any
#: mention of interests was near-certainly the rubric speaking; but
#: `scripts/maintenance/corpus_shape.py:interest_profile_sweep` asks the SAME
#: callable about every line of every published digest, and a digest's body is the
#: channel's own description — open-set prose about the world, in which
#: "interests" is a word people use. It duly fired on
#: `But is Europe ready for Elon Musk's autonomous transport revolution, or will
#: regulation and industrial interests hold it back?` — published 2026-10-17 into
#: `knowledge/robotics/youtube-digest.md`, inside its `## 2026-10-17` section as the
#: closing question of the entry `🚨 TESLA'S EUROPE TAKEOVER: FSD, CYBERCAB &
#: ROBOTRUCKS`, which is the channel's own description of its video and not a
#: scorer's `why` — and
#: because three test nodes re-count the live corpus with this guard
#: (`test_intel_pipeline_body.py`'s two #2039 corpus nodes and
#: `test_corpus_shape.py::test_the_run_finds_the_vault_and_the_data_root_from_the_environment`,
#: which copies that digest as its CLEAN corpus), one ordinary sentence turned the
#: whole suite red. No edit to the corpus could have kept that property: the check
#: would go red again the first time a channel described anything with interests in
#: it, which is what makes a bare-word pattern unsatisfiable over an open-set corpus
#: rather than merely strict. What the guard must still catch is unaffected: all 27
#: harvested rubric sentences stay flagged, pinned by
#: `test_every_published_interest_profile_sentence_is_classified_as_one` and, against
#: a future re-widening, by
#: `tests/test_intel_pipeline_body.py::test_no_interest_profile_pattern_fires_on_the_bare_word`.
#: retire_when: a real scorer `why` reaches a digest naming interests with no rating
#: verb, named reader or profile beside it — i.e. a false negative observed in the
#: published corpus, not a shape imagined. Then the fix is to name its verb, the way
#: `intersect` was named above, never the word.
_INTEREST_PROFILE_RES = (
    re.compile(r"\bthe user\b", re.IGNORECASE),
    re.compile(r"\binterest profile\b", re.IGNORECASE),
    re.compile(r"\b(?:align(?:s|ed|ing)?|match(?:es|ed|ing)?|relevan(?:t|ce)|related|"
               r"core|central|addresses|intersect(?:s|ing|ion)?)\b"
               r"[^.!?]{0,80}\binterests?\b", re.IGNORECASE),
    re.compile(r"\btangential(?:ly)?\b", re.IGNORECASE),
    re.compile(r"\blacks?\b[^.!?]{0,40}\b(?:relevance|focus)\b", re.IGNORECASE),
)

#: The named no-body reason an entry carries in place of such a `why`.
NO_ITEM_DESCRIPTION = "the feed carried no description of this item"


def is_interest_profile_prose(text: Optional[str]) -> bool:
    """True when `text` rates an item against the reader's interests instead of
    describing it. See `_INTEREST_PROFILE_RES`."""
    return any(p.search(text or "") for p in _INTEREST_PROFILE_RES)


def ends_a_sentence(text: str) -> bool:
    """True when at least one line of `text` ends in sentence-final punctuation.

    The YouTube branch's emptiness test (#1561). Once the footer is stripped, what is
    left either reads as prose — some line ends a sentence — or is the channel's link
    block wearing a body's clothes. #1509's `is_trailer_only` cannot do this job: it
    matches git trailers, and a `____` rule with `My Links 🔗` under it is not a
    trailer, which is why that run logged `skipped (no body): 0` while publishing
    nothing but a footer.
    """
    return any(_SENTENCE_FINAL_RE.search(line) for line in (text or "").splitlines())
