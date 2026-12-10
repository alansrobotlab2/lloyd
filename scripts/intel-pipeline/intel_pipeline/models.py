"""Data models for the intelligence pipeline."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
import json


# ── which outcome produced a ScoredItem's relevance (backlog #1380) ──────────
#
# `relevance` alone cannot say this, and the vault writer had to be able to ask.
# No topic in `interests.md` sets `**Weight:**`, so the loader's 1.0 default makes
# `scoring._keyword_fallback` a constant 10: measured on 2026-09-22, 218 of the 258
# stage-1 survivors were never asked because the 40-call stage-2 budget was spent,
# every one of them carried relevance 10, and 101 were written to the vault — while
# `vault_writer.RELEVANCE_FLOOR = 4` held 19 items, all of them model-graded. The
# floor is arithmetically inert on an ungraded item (it scores 10 or 1, never
# anything between), so what the writer needs is the cause of the number, not a
# different number.
GRADE_MODEL = "model"                       # stage 2 returned a usable grade
GRADE_NO_USABLE_GRADE = "no_usable_grade"   # asked, and nothing usable came back
GRADE_CALL_CAP = "call_cap"                 # eligible, but LLM_MAX_CALLS came first
GRADE_KEYWORD = "keyword"                   # never eligible: engine off, or no match


# ── an item with no body text at all (#5042) ─────────────────────────────────
#
# One definition, because two surfaces have to agree about it and they are separate
# processes joined by `intel-<date>.jsonl`: stage 2 drops such a row before it reads the
# grade store and before it calls the model, so the row never enters that file — and the
# file is the ONLY artifact the writer reads, which is what makes a dropped row
# unpublishable by a later `--write`. The writer's own `None — {NO_ITEM_DESCRIPTION}` line
# is left as it is: this item rules it correct behaviour for an empty section, and #1155's
# promise that an empty summary with a real scorer `why` publishes the `why`, together with
# the two contracts that assert the placeholder is still written, need it reachable. The
# defect is upstream, in asking a grader to rate nothing.
# Emptiness is necessary but not the whole drop condition — see `stage2_score` for the
# second term, which is what leaves #2092's tag-probing class on its existing path.
# If the two surfaces disagreed,
# which is the shape of every bug in this file's history — an artifact and a run saying
# different things about one item.
#
# The reason is a grade that cannot be a grade. `scoring._score_prompt` shows the model
# the STRIPPED `item.summary` (#3144 owed 1), so an empty summary means the prompt holds
# a title and nothing else; on 2026-12-09 that prompt was answered 9/10 — the day's
# highest relevance — and `vault_writer._entry_body` fell through to
# `f"None — {NO_ITEM_DESCRIPTION}"`, publishing a clickbait title as a knowledge-tree
# entry (`knowledge/robotics/youtube-digest.md`, `Testing if humanoid robots can
# actually clean #tech #innovation`). 8 of that day's 43 YouTube rows were this shape and
# 4 body-less rows cleared the floor in the 14 scored days before it, all model-graded.
#
# Emptiness of the STORED summary is the whole condition, on purpose:
#  * not the source — the shape arrives two ways (a Shorts upload whose feed carries no
#    `media:description`, and a description that was only a subscribe link block, which
#    `youtube_scanner` empties by design at `clip_body(strip_link_footer(...))`), and
#    neither is visible from `source` or a tag;
#  * not `gate_description` — the pre-strip text exists so stage 1 can still MATCH such a
#    row (#2241), and it stays stage 1's alone (#2463). Stage 1's gate is untouched here:
#    a body-less row is kept by the gate on any title token, and dropped by stage 2 for
#    having nothing to grade;
#  * whitespace counts as empty, because `.strip()` is what `_entry_body`'s callers read
#    and a body of spaces renders nothing a reader could read.
def stores_no_body(item) -> bool:
    """True when `item` holds no body text for a grader to grade or a writer to publish.

    Judged on `summary` alone and never on `source`, `source_tags`, or `gate_description`
    — see the block above for why those three are the wrong three.
    """
    return not (getattr(item, "summary", "") or "").strip()


@dataclass
class FeedItem:
    """Base item from any feed source."""
    id: str
    source: str
    title: str
    url: str
    summary: str
    discovered_at: str  # ISO-8601 format
    authors: list = field(default_factory=list)
    source_tags: list = field(default_factory=list)
    # When the SOURCE says the thing was published, as distinct from when we found
    # it. YouTube's Atom feed carries `atom:published` on every entry and the
    # scanner parsed it into a local (backlog #1379) with nowhere to put it, so the
    # vault writer could not tell a video from this morning from one from 453 days
    # ago and appended both under today's heading. Empty means the source served no
    # date — which is a real state (the GitHub scanner has no such field), not a
    # failure, and the age gate must treat it as inside the window.
    published: str = ""
    # The channel's description as the feed served it, BEFORE `strip_link_footer` and
    # `clip_body` touch it (backlog #2241). `summary` is what the vault gets, and a
    # description that is nothing but a promotional link block strips to `""` by
    # design — a link farm is not knowledge prose, and `strip_link_footer`'s own
    # docstring hands the caller that decision. The YouTube scanner took the writer's
    # side of it and left the stage-1 gate reading `f"{title} {summary}"`, so such a
    # video was judged on its title alone and the profile keyword sitting in the
    # channel's own label was never in front of the gate. This field exists for that
    # gate and nothing else: `vault_writer` must not read it, and stage 2's three other
    # readers of `item.summary` (`_score_prompt`, `_keyword_fallback`,
    # `match_projects`) were left reading the stored summary on purpose — widening
    # them is an open question on #2241, not a change made here.
    #
    # Empty means the scanner carries no such text: every GitHub row, and every YouTube
    # row written before this field existed, which is what `stage1_text` reads as
    # "gate on the stored summary" — the behaviour those rows have today.
    gate_description: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> "FeedItem":
        """Create from dictionary."""
        return cls(
            id=data["id"],
            source=data["source"],
            title=data["title"],
            url=data["url"],
            summary=data.get("summary", ""),
            discovered_at=data["discovered_at"],
            authors=data.get("authors", []),
            source_tags=data.get("source_tags", []),
            # A row written before this field existed has no key at all, and
            # absence must read as "the source gave no date" — never as today, and
            # never as a KeyError in a re-run of an old day.
            published=data.get("published", ""),
            # Same rule for the same reason (#2241): the day files already on disk
            # predate this key, and a `--score --date` replay of one of them has to
            # gate on title + summary rather than die on a missing key.
            gate_description=data.get("gate_description", "")
        )

    def stage1_text(self) -> str:
        """The text `stage1_filter` scores: the title, plus the widest copy we have.

        `gate_description` where a scanner carries one, otherwise the stored summary,
        so a row that predates the field — or a feed whose scanner never had pre-strip
        text to keep — is gated exactly as it is today. This is the gate's method and
        not the writer's: what reaches `knowledge/` stays `summary`, stripped, because
        the strip that emptied it is a decision about publishing, not about matching.
        """
        return f"{self.title} {self.gate_description or self.summary}"

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "id": self.id,
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "discovered_at": self.discovered_at,
            "authors": self.authors,
            "source_tags": self.source_tags,
            "published": self.published,
            # Persisted because scanning and scoring are separate invocations joined by
            # `raw/<date>.jsonl` (`__main__.py:129` re-reads it): gate text that lived
            # only in the scan would be absent exactly where the gate runs.
            "gate_description": self.gate_description
        }

    @classmethod
    def from_json(cls, json_str: str) -> "FeedItem":
        """Create from JSON string."""
        return cls.from_dict(json.loads(json_str))
    
    def to_json(self) -> str:
        """Convert to JSON string."""
        return json.dumps(self.to_dict())


@dataclass
class ScoredItem(FeedItem):
    """FeedItem with scoring metadata."""
    relevance: int = 1  # 1-10
    urgency: str = "low"  # urgent|morning|weekly|low
    why: str = ""
    projects: list = field(default_factory=list)
    category: str = ""
    grade_source: str = GRADE_KEYWORD  # see the GRADE_* vocabulary above

    @classmethod
    def from_dict(cls, data: dict) -> "ScoredItem":
        """Create from dictionary."""
        return cls(
            id=data["id"],
            source=data["source"],
            title=data["title"],
            url=data["url"],
            summary=data.get("summary", ""),
            discovered_at=data["discovered_at"],
            authors=data.get("authors", []),
            source_tags=data.get("source_tags", []),
            relevance=data.get("relevance", 1),
            urgency=data.get("urgency", "low"),
            why=data.get("why", ""),
            projects=data.get("projects", []),
            category=data.get("category", ""),
            # The scoring stage and the write stage are separate processes joined by
            # `intel-<date>.jsonl`, so a date that survives the scanner but not this
            # rebuild is invisible exactly where the age gate has to act (#1379).
            published=data.get("published", ""),
            # A feed file written before #1380 carries no cause, and absence must
            # not read as "cap-refused": defaulting to GRADE_CALL_CAP would turn a
            # re-run of `--write` over an old `intel-<date>.jsonl` into a
            # zero-write day, which is the failure this change must never cause.
            grade_source=data.get("grade_source", GRADE_KEYWORD),
            # `to_dict` inherits this key from `FeedItem`, so `from_dict` has to read
            # it back or the round trip silently loses a field it just wrote. Nothing
            # downstream reads it: the writer's body comes from `summary` (#2241).
            gate_description=data.get("gate_description", "")
        )
    
    def to_dict(self) -> dict:
        """Convert to dictionary."""
        base = super().to_dict()
        base.update({
            "relevance": self.relevance,
            "urgency": self.urgency,
            "why": self.why,
            "projects": self.projects,
            "category": self.category,
            # Persisted because the writer is a separate invocation: it reads this
            # JSONL back in `load_scored_items`, so a cause that lives only in the
            # scoring process would be absent exactly where the refusal has to act.
            "grade_source": self.grade_source
        })
        return base
    
    @classmethod
    def from_json(cls, json_str: str) -> "ScoredItem":
        """Create from JSON string."""
        return cls.from_dict(json.loads(json_str))
    
    def to_json(self) -> str:
        """Convert to JSON string."""
        return json.dumps(self.to_dict())
