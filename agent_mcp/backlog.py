#!/usr/bin/env python3
"""
Lloyd MCP Server: Backlog — Kanban board and task management.

Data: ~/obsidian/backlog/ (markdown files with YAML frontmatter)

Tools: backlog_boards, backlog_tasks, backlog_get_task, backlog_write_task
"""

import asyncio
import copy
import json
import logging
import re
import threading
from datetime import datetime

from mcp.types import Tool

from agent_mcp._shared import parse_frontmatter_text, text_result
from agent_mcp import backlog_similar as SIM
from app import backlog_write as BW
from app.backlog_evidence import blocker_quote_refusal
from app.atomic_io import commit_lock
from app.backlog_boards import BOARDS, UnknownBoard, check_board
from app.backlog_move import now_stamp
from app.backlog_status import PIPELINE_STATUSES, canonical_status, resolve_status
from app.backlog_tags import SPAWN_TAG_PREFIX, new_task_tags, normalize_tags
from app import frontmatter as FM
from app.data_root import vault_root

logger = logging.getLogger(__name__)

#: Why a save failed is information the caller can act on, and the two reasons
#: `save_task` returns False for are not distinguishable from its return value alone: the
#: item file's front matter stopped being readable, or the store's commit lock did not
#: come free within the wait. Both leave the file exactly as it was (#3036).
SAVE_FAILED = ("Failed to save task: the item file was left unchanged — its front "
               "matter no longer parses, or the write lock could not be taken")

BACKLOG_DIR = vault_root() / "backlog"
# The four words under this module's own name. Since #4525 the *rule* is
# `app.backlog_status.resolve_status`, which every writer here calls: a new check
# written as a bare `in VALID_STATUSES` would skip the `open`/`todo`/`backlog`
# coercion and reintroduce the refused call the coercion exists to remove.
VALID_STATUSES = frozenset(PIPELINE_STATUSES)


def parse_frontmatter(content: str) -> tuple:
    """Split one backlog file into (front matter, body).

    The block is bounded by `app.frontmatter.split_frontmatter`: the first line
    that is *exactly* `---` after the opening one, not the first `---` anywhere
    in the text. The retired reader here found the end of the block by splitting
    the file on the bare fence substring with a limit of two — the call shape
    `tests/test_backlog_unattended.py::test_no_board_reader_keeps_a_private_unanchored_fence_split`
    keeps out of this module, so it is described rather than quoted. That cut an
    item whose own text quotes the expression it was split on: an activity-log
    entry carrying `text.split('---\\n',2)` is a YAML scalar with a fence-looking
    substring, and the split truncated it mid-scalar. The parse failed, the record
    came back marked `_yaml_broken`, and `save_task` and `_handle_write` refused to
    write it ("fix the file by hand") for YAML that `yaml.safe_load` reads fine.
    #1146, #1221.
    """
    block = FM.split_frontmatter(content)
    if block is None:
        return {}, content
    frontmatter = parse_frontmatter_text(
        block[0],
        fallback_fields=("board", "status", "priority", "tags", "blocked", "assigned"),
        log_label="backlog",
    )
    return frontmatter, block[1].strip()


def load_task(task_id: int) -> dict | None:
    """Parse the one item file for `task_id`, or None when there is no such item.

    This is the resolver `backlog_write_task` reads through — `save_task` writes back
    to the `filename` this function sets — so before #3701 it was the lane the
    incident actually used, and it had its own copy of the first-glob-match loop that
    `app.routers.backlog` had. Both copies are gone: this now asks
    `BW.resolve_backlog_id_file`, the same check the board routes ask, so a second
    `<id>-*.md` raises `BW.AmbiguousBacklogId` naming every path instead of returning
    whichever file won the glob (#3701 clause 3). Raising rather than returning None
    is deliberate: None means "no such item", and a caller that heard that for a
    collision would answer *that* and go on to create a third file for the id.
    """
    filepath = BW.resolve_backlog_id_file(BACKLOG_DIR, task_id)
    if filepath is None:
        return None
    match = BW.BACKLOG_ID_PATTERN.match(filepath.name)
    content = filepath.read_text()
    frontmatter, body = parse_frontmatter(content)
    frontmatter["id"] = int(match.group(1)) if match else int(task_id)
    frontmatter["filename"] = filepath.name
    frontmatter["body"] = body
    return frontmatter


def save_task(task: dict, before: dict | None = None) -> bool:
    """Commit one task dict to its file, under the store's cross-process lock.

    The parse that produced `task` was taken in `load_task`, and on the
    `backlog_write_task` path everything between that read and this write — the
    dedupe scoring, the `similar`/`merged` decision, the OKF stamping — runs
    outside any lock. `app/backlog_write.write_item` therefore re-reads the file
    *inside* the critical section and keeps any `activity_log` row another lane
    appended in the meantime, which is the half of a lost update that a dict
    rebuilt from a stale parse cannot fix on its own (#3036). A key this dict
    does not carry is still written as absent — that is what deleting a key
    means here — and the value of every key it does carry is this lane's, as it
    always was.
    """
    if "filename" not in task:
        return False
    if task.get("_yaml_broken"):
        # `parse_frontmatter_text` recovered this record by regex over a short
        # list of fields. Dumping it back would write `_yaml_broken: true` into
        # the file and drop every key the fallback could not read — activity_log
        # and the timestamps among them. A degraded record is fine to *show*;
        # it is not fine to round-trip.
        return False
    filepath = BACKLOG_DIR / task["filename"]

    def render(task: dict) -> tuple[dict, str]:
        fm = {}
        for key, value in task.items():
            if key in ("id", "filename", "body") or value is None:
                continue
            if isinstance(value, datetime):
                value = value.isoformat()
            fm[key] = value
        # `body` is stripped by `parse_frontmatter`, so the blank line after the
        # closing fence is added back here: the bytes this writer has always emitted
        # are `---\n<dump>---\n\n<body>`, and `item_text` inserts `body` verbatim.
        return fm, f"\n{task.get('body', '')}"
    try:
        with commit_lock(filepath) as lock:
            if before is not None:
                task = _rebase_on_disk(filepath, task, before)
            fm, body = render(task)
            if BW.write_item(filepath, fm, body, lock=lock):
                return True
        # Refused by the primitive: the file's front matter stopped being
        # readable between `load_task` and here. Leaving it alone is the whole
        # point, and it is the same answer `_yaml_broken` gives above.
        logger.warning("save_task refused on %s: its front matter will not parse; "
                       "the file was left unchanged", filepath)
        return False
    except TimeoutError as exc:
        # A lock this lane could not take within the wait means another writer is
        # wedged on the item. Failing is the only honest answer: the caller gets
        # `success: false`, and the file is exactly what it was.
        logger.warning("save_task could not lock %s: %s; the file was left unchanged",
                       filepath, exc)
        return False


def add_activity(task: dict, message: str) -> dict:
    # One `now` feeds both the `**…**` line and `updated:`, so both come from the
    # store's single clock (#1517). This is the path `backlog_write_task` takes —
    # the busiest writer on the board — and until here it stamped the machine's
    # local zone while every status move on the same file stamped UTC, seven hours
    # apart, so the two entries in one `activity_log` disagreed about their order.
    now = now_stamp()
    activity = task.get("activity_log", [])
    if isinstance(activity, str):
        activity = [activity]
    activity.append(f"**{now}** — {message}")
    task["activity_log"] = activity
    task["updated"] = now
    return task


def _serialize_datetime(val):
    if isinstance(val, datetime):
        return val.isoformat()
    return val


async def list_tools():
    return [
        Tool(name="backlog_boards", description="List the kanban boards in the backlog with a task count for each. Use this to find a board name before filtering tasks with backlog_tasks.", inputSchema={
            "type": "object", "properties": {},
        }),
        # Its old last sentence named the five properties the schema below declares;
        # dropping it is what pays for the `status` enum #4525 adds, inside this
        # module, without moving `INTERNAL_CATALOG_TOKEN_CEILING`.
        Tool(name="backlog_tasks", description="Use to find backlog items by status, board or tag; to open one in full use backlog_get_task", inputSchema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": list(PIPELINE_STATUSES),
                           "description": "Filter by status"},
                "board": {"type": "string", "description": "Filter by board name"},
                "tag": {"type": "string", "description": "Filter by tag"},
                "blocked": {"type": "boolean", "description": "Filter by blocked state"},
                "assigned": {"type": "boolean", "description": "Filter by assigned state"},
            },
        }),
        # Its second sentence ("Get one backlog task in full: its frontmatter fields,
        # tags, board, blocked/assigned state, and its markdown body") repeated the
        # first, so it is the rest of what pays for #4525's `status` enum.
        Tool(name="backlog_get_task", description="Use to read one backlog item in full once you have its id; to change it use backlog_write_task", inputSchema={
            "type": "object",
            "properties": {"task_id": {"type": "integer", "description": "Task ID to retrieve"}},
            "required": ["task_id"],
        }),
        Tool(name="backlog_write_task", description=(
            "Use to file a new backlog item or change one; to read an item use "
            "backlog_get_task. Omit task_id to create (name, description and board "
            "required); pass it to update, where omitted fields stay unchanged and a "
            "description is APPENDED unless description_mode says replace or prepend. "
            "Every create returns `similar`, the existing items that look like it. A "
            "create tagged `spawned-by-*` that an open item already covers is merged "
            "into that item instead, and the result's `merged_into` is the id to cite "
            "as filed; one that a CLOSED item covers is refused, and `closed_match` "
            "says which item and why it closed. force=true creates regardless."
        ), inputSchema={
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "Task ID to update (omit for new task)"},
                "name": {"type": "string", "description": "Task name/title (required for new tasks)"},
                "description": {"type": "string", "description": "Task description. On create, becomes the body. On update, combined with existing body per description_mode."},
                "description_mode": {"type": "string", "enum": ["append", "replace", "prepend"], "description": "How description is applied on update. Default: 'append'. Use 'replace' to overwrite the body (title heading is preserved)."},
                "status": {"type": "string", "enum": list(PIPELINE_STATUSES),
                           "description": "Task status"},
                "priority": {"type": "string", "enum": ["high", "medium", "low"],
                             "description": "Task priority. Default low; the unattended loop takes high before medium before low in every pool, so set it only when the item really should jump the queue"},
                "board": {"type": "string", "enum": list(BOARDS),
                          "description": "Board name (required for new tasks); lloyd is Lloyd's own code and operation"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Replaces the task's tag list wholesale"},
                "blocked": {"type": "boolean", "description": "Mark the task as blocked on something external"},
                "assigned": {"type": "boolean", "description": "Mark the task as claimed by an agent or person"},
                "activity": {"type": "string", "description": "Activity log message"},
                "force": {"type": "boolean", "description": "Create even when an open item looks like a duplicate (skips the merge) or a closed one covers it (skips the refusal); `similar` is still returned"},
            },
            # NOT unconditionally required: these three are needed only when
            # CREATING (no task_id), which _handle_write enforces with a clear
            # error. Declaring them required here made every UPDATE fail schema
            # validation before reaching the handler — "'board' is a required
            # property" — which is what broke autonomy task #35's daily triage
            # (a 904s run that promoted nothing and reported nothing).
        }),
    ]


async def call_tool(name: str, arguments: dict):
    # The board walks and the write run in a worker thread, never on the
    # aggregator's event loop, which answers every other tool call: a create costs
    # a lexical dedupe pass over every item file (~1.7 s at 5,300 files), and a
    # status write a ledger read (finding 12 of the 2026-12-23 triage review).
    # `to_thread` copies the context, so `current_session_id` still reaches
    # `_session_class`. Writes are serialised (`_WRITE_LOCK`), as the loop used to
    # serialise them, so the in-process spawn-cap count cannot race.
    if name == "backlog_boards":
        return text_result(_handle_boards(arguments))
    elif name == "backlog_tasks":
        return text_result(await asyncio.to_thread(_handle_tasks, arguments))
    elif name == "backlog_get_task":
        return text_result(_handle_get(arguments))
    elif name == "backlog_write_task":
        return text_result(await asyncio.to_thread(_serialised_write, arguments))
    return text_result(json.dumps({"error": f"Unknown tool: {name}"}))


_WRITE_LOCK = threading.Lock()


def _serialised_write(arguments: dict) -> str:
    with _WRITE_LOCK:
        return _handle_write(arguments)


def _handle_boards(args: dict) -> str:
    if not BACKLOG_DIR.exists():
        return json.dumps({"success": False, "error": "Backlog directory not found"})
    boards = {}
    pattern = re.compile(r"^(\d+)[-_].*\.md$")
    for f in BACKLOG_DIR.glob("*.md"):
        if not pattern.match(f.name):
            continue
        try:
            content = f.read_text()
            frontmatter, _ = parse_frontmatter(content)
            board = frontmatter.get("board", "default")
            boards[board] = boards.get(board, 0) + 1
        except Exception:
            continue
    return json.dumps({"success": True, "boards": [{"name": k, "task_count": v} for k, v in boards.items()]})


def _handle_tasks(args: dict) -> str:
    if not BACKLOG_DIR.exists():
        return json.dumps({"success": False, "error": "Backlog directory not found"})
    status = args.get("status")
    board = args.get("board")
    tag = args.get("tag")
    blocked = args.get("blocked")
    assigned = args.get("assigned")
    tasks = []
    pattern = re.compile(r"^(\d+)[-_].*\.md$")
    for f in BACKLOG_DIR.glob("*.md"):
        match = pattern.match(f.name)
        if not match:
            continue
        try:
            content = f.read_text()
            frontmatter, body = parse_frontmatter(content)
            tid = int(match.group(1))
            # Both sides of this comparison read the canonical word. The `enum`
            # #4525 puts on this argument declares four values, and a filter naming
            # one of them has to answer for every row the same call renders —
            # comparing raw front matter here while the row below showed
            # `canonical_status`'s reading is how an item stranded on an
            # off-vocabulary word could appear as `draft` in the list and then go
            # missing for a caller who asked for `draft`.
            if status and canonical_status(frontmatter.get("status")) != status:
                continue
            if board and frontmatter.get("board") != board:
                continue
            if blocked is not None and frontmatter.get("blocked") != blocked:
                continue
            if assigned is not None and frontmatter.get("assigned") != assigned:
                continue
            if tag and tag not in normalize_tags(frontmatter.get("tags")):
                continue
            title = f"Task {tid}"
            heading_match = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
            if heading_match:
                title = heading_match.group(1).strip()
            tasks.append({
                "id": tid, "title": title,
                # The shared vocabulary, not a fifth word: `"todo"` was this
                # reader's own invention for a missing status, was refused by every
                # writer here, and is one of the three words the run records show
                # callers guessing — so the read side was handing out the very word
                # the write side rejects. `canonical_status`'s empty-status rule is
                # the default everywhere else (`load_item`, the dashboard).
                "status": canonical_status(frontmatter.get("status")),
                "board": frontmatter.get("board", "default"),
                "priority": frontmatter.get("priority", DEFAULT_PRIORITY),
                "tags": normalize_tags(frontmatter.get("tags")),
                "blocked": frontmatter.get("blocked", False),
                "assigned": frontmatter.get("assigned", False),
            })
        except Exception:
            continue
    return json.dumps({"success": True, "tasks": tasks, "count": len(tasks)})


def _handle_get(args: dict) -> str:
    task_id = args.get("task_id")
    if not task_id:
        return json.dumps({"success": False, "error": "task_id required"})
    try:
        task = load_task(task_id)
    except BW.AmbiguousBacklogId as exc:
        # Reading is refused for the same reason writing is: `backlog_get_task`
        # answering with one of the pair is how a phantom body gets quoted back as
        # the item, and then written back as it (#3701).
        return json.dumps({"success": False, "error": str(exc)})
    if not task:
        return json.dumps({"success": False, "error": f"Task {task_id} not found"})
    return json.dumps({"success": True, "task": {
        "id": task.get("id"),
        "board": task.get("board"),
        "status": task.get("status"),
        "priority": task.get("priority"),
        "tags": normalize_tags(task.get("tags")),
        "blocked": task.get("blocked", False),
        "assigned": task.get("assigned", False),
        "created": _serialize_datetime(task.get("created")),
        "updated": _serialize_datetime(task.get("updated")),
        "completed": _serialize_datetime(task.get("completed")),
        "title": task.get("body", "").split("\n")[0].replace("# ", "") if task.get("body") else f"Task {task_id}",
        "description": task.get("body", ""),
        "activity_log": task.get("activity_log", []),
    }})


def _handle_write(args: dict) -> str:
    task_id = args.get("task_id")
    # The one clock, for both `created` on a create and `updated` on any
    # write (#1517); `add_activity` below stamps from the same helper.
    now = now_stamp()
    creating = task_id is None
    similar: list[dict] = []

    # Validate required fields for new tasks
    if task_id is None:
        missing = []
        if not args.get("name"): missing.append("name")
        if not args.get("description"): missing.append("description")
        if not args.get("board"): missing.append("board")
        if missing:
            return json.dumps({"success": False, "error": f"Missing required fields for new task: {', '.join(missing)}"})

    # Nothing validates `args` against the inputSchema's enum, so the list is
    # enforced here, for a move as well as a create (app/backlog_boards.py).
    if args.get("board"):
        try:
            args = {**args, "board": check_board(args["board"])}
        except UnknownBoard as e:
            return json.dumps({"success": False, "error": str(e)})

    # `task_id` is reassigned below on the create path, so "is this a create?"
    # has to be answered here — the tags default further down is create-only and
    # must not fire on an update of a legacy file (#1804).
    creating = task_id is None

    if task_id is not None:
        try:
            task = load_task(task_id)
        except BW.AmbiguousBacklogId as exc:
            # A duplicate id answers with the pair and nothing is written — not the
            # phantom, not the real item. This is the lane that did the damage on
            # 2026-11-01: one call appended to the phantom, the next overwrote the
            # real body, because the resolver picked a winner (#3701 clause 3).
            logger.warning("backlog_write_task refused on id %s: %s", task_id, exc)
            return json.dumps({"success": False, "error": str(exc)})
        if not task:
            return json.dumps({"success": False, "error": f"Task {task_id} not found"})
        # `segment: backlog` is the store's own invariant for every file in this
        # directory, so an update may restore it where a legacy file lacks it
        # (#1167) — the 128 pre-#518 files were edited for weeks without healing.
        # `type` is still not invented: which OKF type a legacy file is stays a
        # migration decision (#585).
        # The parse this write starts from. Everything until `save_task` runs outside
        # the lock (a status write asks `promotion_ruling`, which reads the ledger for
        # seconds), so the save applies only this call's DELTA to the file as it then
        # stands (`_rebase_on_disk`), and an append another lane made meanwhile survives.
        # Taken before the `segment` heal below, which is part of this call's delta.
        before = copy.deepcopy(task)
        if not task.get("_yaml_broken"):
            task.setdefault("segment", "backlog")
    else:
        # A blocker is taken before the rest of the implement pool once triage
        # confirms it, so its quoted gate evidence is the one claim on this path
        # that used to go unmeasured: `#3720` named a round's `gate.json`, quoted
        # seven lines "out of" it that appear nowhere in that file or its
        # `gate.log`, and reached `draft` at `priority: high` with nothing said.
        # Refused here — before the dedupe, so a forged quote cannot even be
        # merged into a real item — and nowhere else: a miss that is not evidence
        # (a swept round dir, an elided quote, no `blocker` tag) files as it did
        # before. `app/backlog_evidence.py` holds the judgement and its reasons.
        refused = blocker_quote_refusal(args.get("name"), args.get("description"),
                                        args.get("tags"))
        if refused:
            logger.warning("backlog_write_task refused a blocker: %.400s", refused)
            return json.dumps({"success": False, "error": refused})
        # Is this finding already on the board? Advisory for a human's write;
        # for the loop's own (`spawned-by-*`) writes a strong match is merged
        # into the existing item rather than filed beside it. Never blocks a
        # write: any failure in here costs the `similar` list and nothing else.
        similar, merged, overrode = _dedupe(args)
        if merged is not None:
            return merged
        # After the dedupe on purpose: a write folded into an open item, or
        # refused for a closed match, filed nothing and spends nothing.
        over_cap = _spawn_cap_refusal(args)
        if over_cap is not None:
            return over_cap
        max_id = 0
        pattern = re.compile(r"^(\d+)[-_].*\.md$")
        if BACKLOG_DIR.exists():
            for f in BACKLOG_DIR.glob("*.md"):
                match = pattern.match(f.name)
                if match:
                    max_id = max(max_id, int(match.group(1)))
        task_id = max_id + 1
        # Slugify name for filename (match server.py behavior)
        task_name = args.get("name", "new-task")
        slug = re.sub(r"[^a-z0-9]+", "-", task_name.lower()).strip("-")[:50] or "new-task"
        # `type`/`segment` are what make the file OKF-conformant on disk. Without
        # them every task written through this tool is a violation at birth and
        # the nightly OKF count can only climb (item #518). save_task round-trips
        # them verbatim; an update restores a missing `segment` (above) but
        # still does not backfill a type a legacy file never had.
        task = {"id": task_id, "filename": f"{task_id}-{slug}.md", "created": now,
                "status": "draft", "priority": DEFAULT_PRIORITY, "blocked": False,
                "assigned": False, "position": task_id * 1000,
                "type": "backlog", "segment": "backlog"}

    name = args.get("name")
    description = args.get("description")
    if name:
        current_body = task.get("body", "")
        if current_body:
            current_body = re.sub(r"^#\s+.+", f"# {name}", current_body, count=1, flags=re.MULTILINE)
        else:
            current_body = f"# {name}"
        task["body"] = current_body
    if description:
        mode = args.get("description_mode", "append")
        if mode not in ("append", "replace", "prepend"):
            return json.dumps({"success": False, "error": f"Invalid description_mode '{mode}'. Must be one of: append, replace, prepend"})
        current_body = task.get("body", "")
        # Existing title heading (first '# ...' line), used to preserve the title
        # when the caller replaces body content without supplying their own heading.
        existing_title_match = re.search(r"^#\s+(.+)$", current_body, re.MULTILINE) if current_body else None
        existing_title = existing_title_match.group(1).strip() if existing_title_match else None

        if mode == "replace":
            new_body = description
            # If caller's description doesn't open with its own heading, preserve the
            # existing title (or fall back to the `name` arg, or a synthetic title).
            if not re.match(r"^#\s+", new_body, re.MULTILINE):
                title = name or existing_title or f"Task {task.get('id', 'unknown')}"
                new_body = f"# {title}\n\n{new_body}"
            task["body"] = new_body
        elif mode == "prepend":
            if not current_body:
                task["body"] = description
            else:
                # Keep existing title at the top if we have one; splice the new text below it.
                if existing_title_match:
                    title_line = existing_title_match.group(0)
                    rest = current_body[existing_title_match.end():].lstrip("\n")
                    task["body"] = f"{title_line}\n\n{description}\n\n{rest}" if rest else f"{title_line}\n\n{description}"
                else:
                    task["body"] = f"{description}\n\n{current_body}"
        else:  # append (default, backwards-compat)
            if current_body and not re.match(r"^#\s+", current_body, re.MULTILINE):
                title = name if name else f"Task {task.get('id', 'unknown')}"
                current_body = f"# {title}\n\n{current_body}"
            task["body"] = (current_body + "\n\n" + description) if current_body else description

    promotion: dict | None = None
    coerced: dict | None = None
    if args.get("status"):
        # One rule with `app/routers/backlog.py`, in `app.backlog_status`: a word
        # a guessing caller reaches for (`open`, `todo`, `backlog` — the three in
        # the run records) is written as `draft` when that cannot move a live item
        # backwards, and every other unknown word still costs the same refusal.
        # `resolve_status` raises the identical message, which is what a caller
        # recovering from this error reads to get the four legal words.
        try:
            status, coerced = resolve_status(args["status"], task.get("status"))
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})
        args = {**args, "status": status}
        promotion = _promotion(task_id, task, args, creating)
        if promotion is None:
            task["status"] = status
    args, clamped = _priority_clamp(args, task, creating)
    for key in ("priority", "board"):
        if args.get(key):
            task[key] = args[key]
    if clamped:
        task = add_activity(task, clamped)
    # A created task always carries a non-empty `tags` list (#1804): an absent
    # key and `tags: []` are the same hole in `scripts/vault/segment_scan.py`'s
    # new tags half, and 12 files on the board are that hole already. The caller's
    # tags win when it named any — the loop's `spawned-by-*` mints included — and
    # the fallback is the shared `DEFAULT_NEW_TASK_TAGS`, so this route and
    # `POST /api/backlog/task-create` cannot drift (#518's lesson: fixing one of
    # the two writers left the other emitting non-conformant files). An *update*
    # is untouched: `tags: []` there still clears the field, exactly as before.
    if creating:
        task["tags"] = new_task_tags(args.get("tags"))
    elif args.get("tags") is not None:
        task["tags"] = normalize_tags(args["tags"])
    if args.get("blocked") is not None:
        task["blocked"] = args["blocked"]
    if args.get("assigned") is not None:
        task["assigned"] = args["assigned"]

    activity = args.get("activity")
    if activity:
        task = add_activity(task, activity)
    elif any(args.get(k) for k in ("name", "description", "status", "priority", "board")):
        changes = []
        if name: changes.append("name")
        if description: changes.append("description")
        if args.get("status") and promotion is None: changes.append(f"status to {args['status']}")
        if args.get("priority"): changes.append(f"priority to {args['priority']}")
        if args.get("board"): changes.append(f"board to {args['board']}")
        if changes:
            task = add_activity(task, f"Updated: {', '.join(changes)}")

    if promotion is not None:
        task = add_activity(task, f"status not moved to up_next: {promotion['message']}")
    task["updated"] = now
    if task.get("_yaml_broken"):
        return json.dumps({"success": False, "error":
            f"Task {task_id} ({task.get('filename')}) has malformed YAML "
            "frontmatter and was only read by fallback parse; fix the file by "
            "hand before writing to it (a rewrite would drop the fields the "
            "fallback could not read)."})
    if creating:
        # The id above came from an unlocked scan, taken before the dedupe ran.
        # Allocate for real here, scan and create in one critical section shared
        # with the other two creators (`app/backlog_write.id_allocation_lock`).
        try:
            with BW.id_allocation_lock(BACKLOG_DIR):
                task_id = BW.next_backlog_id(BACKLOG_DIR)
                task.update({"id": task_id, "position": task_id * 1000,
                             "filename": f"{task_id}-{task['filename'].split('-', 1)[1]}"})
                saved = save_task(task)
        except TimeoutError:
            saved = False
        if not saved:
            return json.dumps({"success": False, "error": SAVE_FAILED})
    elif not save_task(task, before=before):
        return json.dumps({"success": False, "error": SAVE_FAILED})
    if promotion is not None:
        _apply_promotion(task_id, promotion, activity or "")
    if creating:
        _spawn_cap_count(args)
        out = {"success": True, "task_id": task_id, "created": True,
               "similar": similar, "message": "Task created"}
        if promotion is not None:
            out["status"] = task.get("status")
            out["promotion"] = promotion["outcome"]
            out["message"] = f"Task created; {promotion['message']}"
        if overrode:
            out["overrode_closed"] = overrode
            out["message"] = (f"Task created; force: true overrode closed #{overrode['id']} "
                              f"({overrode['verdict']})")
        if clamped:
            out["priority_clamped"] = clamped
        if coerced:
            # The word is not accepted silently: the caller that guessed is told
            # what was written and why, in the same result, so it does not spend a
            # second call discovering the vocabulary.
            out["status"] = task.get("status")
            out["status_coerced"] = coerced
        return json.dumps(out)
    if promotion is not None:
        return json.dumps({"success": True, "task_id": task_id, "created": False,
                           "status": task.get("status"), "promotion": promotion["outcome"],
                           "message": "Task updated; status NOT moved to up_next — "
                                      + promotion["message"]})
    out = {"success": True, "task_id": task_id, "created": False, "message": "Task updated"}
    if clamped:
        out["priority_clamped"] = clamped
    if coerced:
        out["status"] = task.get("status")
        out["status_coerced"] = coerced
    return json.dumps(out)


# A write of `status: up_next` is a request the ledger answers, not a status
# (`scripts/automod/backlog.py::promotion_ruling`, where the 77-of-168 measurement
# lives). The reconciler moved every promotion it disagreed with back within
# minutes, so the write is ruled on here, where the caller can still be told.
def _session_class() -> tuple[str, str]:
    try:
        from agent_mcp._task_registry import current_session_id
        from app.harness.denial_journal import session_class
        sid = current_session_id.get("") or ""
        return session_class(sid), sid
    except Exception:  # noqa: BLE001
        return "chat", ""


def _promotion(task_id, task: dict, args: dict, creating: bool) -> dict | None:
    """The ruling that holds this write's status where it is, or None when the
    status is written as asked. Fail-open: any failure in here is the old write."""
    if args.get("status") != "up_next" or task.get("status") == "up_next":
        return None
    try:
        from scripts.automod import backlog as B
        if creating:
            board = args.get("board")
            if B.DEFAULT_BOARDS is not None and board not in B.DEFAULT_BOARDS:
                return None
            # Nothing is released on a create: a new item has no verdict, triage
            # reads `draft`, and a live blocker is triaged first from there.
            return {"move": False, "outcome": "created_draft",
                    "message": "created as draft: `up_next` is the pool of items triage has "
                               "confirmed, and triage reads draft (a live blocker first)"}
        ruling = B.promotion_ruling(int(task_id), session_class=_session_class()[0])
        return None if ruling["move"] else ruling
    except Exception as exc:  # noqa: BLE001
        return _swallowed("promotion ruling", exc, None)


def _apply_promotion(task_id, promotion: dict, why: str) -> None:
    try:
        from scripts.automod import backlog as B
        cls, sid = _session_class()
        B.apply_promotion_ruling(int(task_id), promotion, why, session_class=cls, session_id=sid)
    except Exception as exc:  # noqa: BLE001 — the item write already succeeded
        _swallowed("apply promotion ruling", exc, None)


# Tags that mark a write as the loop's own. `backlog_write_task` puts one on
# every item triage or an implement round files; a human's write carries none
# and is only ever advised, never merged.
# The priority a writer stamps when the caller names none. `low` since
# 2026-09-16: the loop's pools sort on this field ahead of the sweep's rank
# (`scripts/automod/backlog.py::priority_key`), so a default that outranked a
# chosen value would hand the queue to whoever forgot to set it. The HTTP
# route (`app/routers/backlog.py`) and the loader agree.
DEFAULT_PRIORITY = "low"

# The one definition, in the module both processes can import: the MCP server
# that stamps and merges these tags here, and the triage/implement loop that
# expires and counts them in `scripts/automod/backlog.py`. It used to be a
# literal on each side, which is how the writer came to treat
# `spawned-by-data-pipeline` as loop output while expiry read the same item as a
# human's (#1160).
_SPAWN_TAG_PREFIX = SPAWN_TAG_PREFIX
# Loop writers that carry no `spawned-by-*` tag. The YouTube digest files its
# evaluations tagged `youtube-eval`, and since 2026-09-14 those are loop output
# (`scripts/automod/backlog.py::EVAL_SPAWN_TAGS`, which the aggregator does not
# import): a re-run of one video's eval merges like a re-run of a triage.
# Kill switch `workers.sources.youtube-digest.loop_spawned`.
_LOOP_WRITE_TAGS = frozenset({"youtube-eval"})


def _loop_write_tags() -> frozenset[str]:
    try:
        from app.config import CONFIG
        cfg = (((CONFIG or {}).get("workers") or {}).get("sources") or {}).get("youtube-digest") or {}
        return _LOOP_WRITE_TAGS if bool(cfg.get("loop_spawned", True)) else frozenset()
    except Exception:  # noqa: BLE001 — fail open to the ruling
        return _LOOP_WRITE_TAGS


# ── The spawn cap, enforced at the write ─────────────────────────────────
#
# Every worker prompt states a cap on the items one run may file ("at most
# {spawn_cap}"), and until 2026-11-22 that sentence was the whole mechanism: the
# sources counted what a run filed AFTER it ended and wrote `spawned_over_cap`
# to the ledger, a field nothing read. Here the cap is a refusal the model is
# told about while it can still act on it — append the finding to the item it
# came from — and one row in the denial journal, so the overflow is countable.
#
# Scope, each part deliberate:
#   * unattended sessions only. A chat session is a person's, and a person
#     decides what goes on their own board;
#   * creates carrying a `spawned-by-*` tag only. An untagged create from a
#     scheduled task (the weekly census, a nightly skill) is that task's own
#     product, bounded by its dedupe, and has no per-run cap to enforce;
#   * `umbrella` and `blocker` are exempt, as they are from the merge: an
#     umbrella consolidates items rather than adding one, and a live blocker is
#     the one item a round is always allowed to file.
#
# The count is per (session, tag), in this process. A restart of the aggregator
# forgets it, which can only ever allow one extra item to a session that was
# mid-turn across the restart.
_SPAWN_CAP_SOURCE = {"spawned-by-triage": "autotriage", "spawned-by-autocode": "autocode",
                     "spawned-by-review": "arch-review"}
_SPAWN_CAP_DEFAULT = 1
_SPAWN_CAP_SESSIONS = 512
_spawn_counts: "dict[tuple[str, str], int]" = {}


def _spawn_cap_for(tag: str) -> int:
    try:
        from app.config import CONFIG
        src = _SPAWN_CAP_SOURCE.get(tag)
        cfg = ((((CONFIG or {}).get("workers") or {}).get("sources") or {}).get(src) or {}
               if src else {})
        return max(0, int(cfg.get("spawn_cap", _SPAWN_CAP_DEFAULT)))
    except Exception:  # noqa: BLE001 — a config that cannot be read is the default cap
        return _SPAWN_CAP_DEFAULT


def _spawn_tag(args: dict) -> str | None:
    """The `spawned-by-*` tag a capped create carries, else None."""
    tags = normalize_tags(args.get("tags")) if args.get("tags") is not None else []
    if _NEVER_MERGE_TAGS & set(tags):
        return None
    return next((str(t) for t in tags if str(t).startswith(_SPAWN_TAG_PREFIX)), None)


def _spawn_cap_refusal(args: dict) -> str | None:
    """The JSON refusal for a create past its session's cap, else None.
    Fail-open: a failure in here is the old, uncapped write."""
    try:
        tag = _spawn_tag(args)
        if tag is None:
            return None
        cls, sid = _session_class()
        if cls not in ("background", "subagent") or not sid:
            return None
        cap, filed = _spawn_cap_for(tag), _spawn_counts.get((sid, tag), 0)
        if filed < cap:
            return None
        reason = (f"this run has already filed {filed} `{tag}` item(s) and its cap is "
                  f"{cap}. Do not file another and do not retry under a different tag: "
                  f"append the finding to the item it came from (`backlog_write_task` "
                  f"with that `task_id`), or name it in your final answer.")
        try:
            from app.harness import denial_journal
            denial_journal.record(guard="spawn_cap", where="dispatch", session_id=sid,
                                  tool="backlog_write_task", reason=reason, label=tag,
                                  excerpt=str(args.get("name") or ""))
        except Exception:  # noqa: BLE001 — bookkeeping about a decision already made
            pass
        logger.warning("backlog_write_task refused over the spawn cap: %s %s", sid, tag)
        return json.dumps({"success": False, "error": f"Tool call denied: {reason}"})
    except Exception:  # noqa: BLE001
        return None


def _spawn_cap_count(args: dict) -> None:
    """One capped create was written. Never raises."""
    try:
        tag = _spawn_tag(args)
        cls, sid = _session_class()
        if tag is None or not sid or cls not in ("background", "subagent"):
            return
        if len(_spawn_counts) >= _SPAWN_CAP_SESSIONS * 2:
            for key in list(_spawn_counts)[:_SPAWN_CAP_SESSIONS]:
                _spawn_counts.pop(key, None)       # oldest first: dicts keep order
        _spawn_counts[(sid, tag)] = _spawn_counts.get((sid, tag), 0) + 1
    except Exception:  # noqa: BLE001
        pass


# Writes that must never be folded into an existing item however similar they
# read: an umbrella's description names the members it consolidates (so it
# matches every one of them), and a blocker is the one item an implement
# round is still allowed to file.
_NEVER_MERGE_TAGS = frozenset({"umbrella", "blocker"})


def _closed_ref(row: dict) -> dict:
    return {"id": int(row["id"]), "title": row.get("title"),
            "verdict": row.get("verdict") or SIM.NO_VERDICT,
            "closure_reason": row.get("closure_reason") or "closed, no recorded verdict"}


def _dedupe(args: dict) -> tuple[list[dict], str | None, dict | None]:
    """`(similar, early_result, overrode)` for a create. `early_result` is the
    JSON string to return instead of creating — the write was folded into an
    open item, or refused because its match is closed. `overrode` names the
    closed match a `force: true` create went past."""
    try:
        cfg = SIM.dedupe_config()
        if not cfg.get("enabled", True):
            return [], None, None
        tags = normalize_tags(args.get("tags")) if args.get("tags") is not None else []
        similar = SIM.similar_items(str(args.get("name") or ""),
                                    str(args.get("description") or ""),
                                    args.get("board"), backlog_dir=BACKLOG_DIR, cfg=cfg)
        spawn_write = (any(str(t).startswith(_SPAWN_TAG_PREFIX) for t in tags)
                       or bool(_loop_write_tags() & set(tags)))
        forced = bool(args.get("force"))
        judged = (spawn_write and cfg.get("merge", True)
                  and not (_NEVER_MERGE_TAGS & set(tags)))
        target = SIM.merge_target(similar, cfg=cfg) if judged and not forced else None
        _djev_shadow_dedupe(args, similar, target, cfg, judged=judged,
                            spawn_write=spawn_write, forced=forced, tags=tags)
        # Neither an append (the item reads as finished to every other reader)
        # nor a silent twin (it re-finds what the closed item already
        # settled): the filer is shown what closed it and decides (#1051).
        closed = (SIM.closed_match(similar, cfg=cfg)
                  if judged and target is None else None)
        if closed is not None and not forced:
            ref = _closed_ref(closed)
            SIM.log_decision({"action": "refused_closed", "match": ref["id"],
                              "rule": closed.get("rule"), "score": closed.get("score"),
                              "lexical": closed.get("lexical"), "verdict": ref["verdict"],
                              "name": str(args.get("name") or "")[:120], "top": similar[:3]})
            return similar, json.dumps({
                "success": False, "created": False, "refused": True,
                "closed_match": ref, "similar": similar,
                "message": (f"Not filed: closed item #{ref['id']} already covers this "
                            f"finding (closed as {ref['verdict']}: {ref['closure_reason']}). "
                            "If that closure was wrong or the finding is distinct, "
                            "force: true creates anyway.")}), None
        if target is None:
            SIM.log_decision({"action": "created" if similar or spawn_write else "created_quiet",
                              "name": str(args.get("name") or "")[:120],
                              "spawn_write": spawn_write, "forced": forced,
                              "overrode_closed": closed["id"] if closed else None,
                              "top": similar[:3]})
            return similar, None, _closed_ref(closed) if closed else None
        out = _merge_into(target, args, similar)
        return similar, out, None
    except Exception as exc:  # noqa: BLE001 — a dedupe failure never blocks a write
        return _swallowed("dedupe", exc, ([], None, None), journal=True)


def _djev_shadow_dedupe(args: dict, similar: list[dict], target: dict | None,
                        cfg: dict, *, judged: bool, spawn_write: bool,
                        forced: bool, tags: list[str]) -> None:
    """Record djev's "same finding?" beside the merge production just decided.

    THIS caller, not `merge_target`. `merge_target` is handed rows of
    `{id, title, status, score, lexical, shared, created, source}` and no
    body text at all, so the one thing a language model needs to answer the
    question is the one thing that function has never seen. Here the write's
    own `name` and `description` are in hand.

    The four keyword-only arguments are the eligibility the caller had already
    worked out, and they are required because `actual.merged_into` is null for
    three writes that mean different things: never eligible (`judged` false —
    no spawn tag, a `blocker`/`umbrella` tag, or observation mode), forced past
    a merge that was on offer (`forced` true), and eligible with nothing
    mergeable. Without them the row carries one null and a reader cannot say
    which, so the only class it can ever evidence is a merge that happened:
    `eval/cross_engine_disagreement_arm1/rubric.py::label_dedupe` returns `None`
    for every null and the seam has no negative class at all. `tags` is the
    NORMALIZED list `_dedupe` computed — the value `spawn_write` and `judged`
    were tested against, so a reader can tell a failure caused by a tag from one
    caused by a missing tag — while `forced` comes from the write's own `force`
    argument. A caller that does not know the answers has to say so explicitly,
    which is why these are keyword-only with no default.

    The candidate HEADS are a disk read per candidate, so they are read by the
    shadow worker through a callable and never on the write path — the whole
    reason the recorder takes callables.
    """
    try:
        from app import djev_shadow
        if not djev_shadow.enabled("dedupe"):
            return
        top = [r for r in similar[:3] if r.get("id")]
        if not top:
            return
        name = str(args.get("name") or "")
        description = str(args.get("description") or "")

        def _questions() -> dict:
            # One `choice` per candidate in a single canvas — three questions
            # is one ~45 ms read, and the sweep's economics say batching is
            # nearly free (≈33 ms fixed + 1.3 ms per extra decision).
            from eval.djev import schemas
            q = schemas.DEDUPE.spec["same_finding"]
            return {f"cand{r['id']}": {
                "type": q["type"],
                "instructions": q["instructions"] + f" (Item B is backlog #{r['id']}.)",
                # dict(...) rather than the frozen object: option ORDER is
                # part of the schema hash and must survive the copy.
                "criteria": dict(q["criteria"]),
            } for r in top}

        def _state() -> str:
            from eval.djev import schemas
            heads = []
            for r in top:
                body = ""
                for path in BACKLOG_DIR.glob(f"{int(r['id'])}-*.md"):
                    head = SIM._head(path, head_bytes=int(cfg["head_bytes"]),
                                     body_chars=int(cfg["body_chars"]))
                    body = (head or {}).get("text") or ""
                    break
                heads.append(schemas.pair_state(name, description,
                                                f"#{r['id']} {r.get('title') or ''}",
                                                body))
            return "\n\n---\n\n".join(heads)

        djev_shadow.shadow(
            seam="dedupe",
            state=_state,
            questions=_questions,
            actual={"merged_into": int(target["id"]) if target else None,
                    "rule": (target or {}).get("rule")},
            meta={"name": name[:200],
                  # Why `merged_into` may be null. Read them together: `judged`
                  # true with a null is "eligible and not merged", the negative
                  # class the seam could not produce before; `judged` false is
                  # "never eligible"; `forced` true is "the filer said create
                  # anyway". A row with NO `judged` key predates this writer and
                  # is neither class — never silently a negative.
                  "judged": judged, "spawn_write": spawn_write, "forced": forced,
                  "tags": list(tags),
                  "candidates": [{"id": int(r["id"]), "score": r.get("score"),
                                  "lexical": r.get("lexical"),
                                  "shared": r.get("shared"),
                                  "status": r.get("status")} for r in top]},
        )
    except Exception:  # noqa: BLE001 — a recorder never blocks a write
        pass


def _merge_into(target: dict, args: dict, similar: list[dict]) -> str | None:
    """Append the would-be item onto `target`. None when the target cannot be
    written (missing, or YAML the writer refuses to round-trip) — the caller
    then creates, because the finding must land somewhere."""
    try:
        task = load_task(int(target["id"]))
    except BW.AmbiguousBacklogId:
        # An ambiguous merge target is a target that cannot be written, which is the
        # documented `None` contract: the caller then creates a NEW id instead, and
        # neither file of the pair is touched. Refusing the whole call instead would
        # lose the finding, and creating against a *colliding* id is not what happens
        # — the create path allocates a fresh max id (#3701).
        return None
    if not task or task.get("_yaml_broken"):
        return None
    try:
        from agent_mcp._task_registry import current_session_id
        sid = current_session_id.get("") or ""
    except Exception:  # noqa: BLE001
        sid = ""
    name = str(args.get("name") or "").strip()
    description = str(args.get("description") or "").strip()
    who = f"session {sid}" if sid else "an automod session"
    # The merged-finding heading is a date on a board file too, so it is the
    # same day the store says it is (#1517) — the local/UTC variant of the
    # split showed up as a heading a day off near midnight.
    stamp = now_stamp()[:10]
    section = (f"\n\n## Merged finding — {stamp}\n\n"
               f"_Filed as \"{name}\" by {who}; merged here by write-time dedupe "
               f"(rule {target.get('rule')}, score {target.get('score')}, lexical "
               f"{target.get('lexical')}). Re-file with `force: true` if this is a distinct "
               f"finding._\n\n{description}")
    task["body"] = (task.get("body") or "").rstrip() + section
    task = add_activity(task, f"merged finding '{name[:80]}' from {who} (write-time dedupe)")
    if not save_task(task):
        return None
    SIM.log_decision({"action": "merged", "into": int(target["id"]), "rule": target.get("rule"),
                      "score": target.get("score"), "lexical": target.get("lexical"),
                      "name": name[:120], "session": sid, "top": similar[:3]})
    return json.dumps({"success": True, "task_id": int(target["id"]), "created": False,
                       "merged_into": int(target["id"]), "similar": similar,
                       "message": (f"Merged into existing task #{target['id']} — an open item "
                                   f"already covers this finding; cite that id as what you "
                                   f"filed (pass force: true to create a separate item)")})


def _swallowed(what: str, exc: BaseException, value, *, journal: bool = False):
    """Say that a fail-open step failed, and return what it returned before.

    `_dedupe`, `_promotion` and `_apply_promotion` are fail-open on purpose — a
    backlog write must never be blocked by its own bookkeeping — and until
    2026-11-22 each swallowed its exception without a word. For the dedupe that
    made a FAILED check indistinguishable from "no duplicate found": the write
    went through as a new item and nothing anywhere recorded that no check had
    run, so the failure rate of the write-time merge rule was unknowable. The
    behaviour is unchanged; the failure is now a WARNING carrying the exception
    type, and for the dedupe a `dedupe_failed` row in the same decision log the
    successful paths write (`SIM.log_decision`), so it is countable beside them.
    """
    logger.warning("backlog write: %s failed and was skipped (%s: %s)",
                   what, type(exc).__name__, str(exc)[:300])
    if journal:
        try:
            SIM.log_decision({"action": "dedupe_failed", "error_type": type(exc).__name__,
                              "error": str(exc)[:300]})
        except Exception:  # noqa: BLE001 — the warning above is the record of last resort
            pass
    return value


# ── `priority` is the human's field (finding 7 of the 2026-12-23 triage review) ──
#
# The pools sort on `priority` ahead of everything else, and a `high` item skips the
# sweep, the depth gate and the implement order. The field is documented as the
# human's, but nothing stopped an unattended session writing it: in the 30 d to
# 2026-12-24, 74 of 616 `spawned-by-*` items were created `high` and 113 `medium`
# (10 and 27 of triage's own 62). An unattended writer (`background`, `subagent`,
# `bench`, the spawn cap's classes) now creates at `DEFAULT_PRIORITY` and cannot
# change an existing item's priority; the write goes through with the field
# dropped and says so (`priority_clamped`, and an activity line). A `blocker` is
# exempt, as it is from the merge and the spawn cap. Kill switch
# `backlog.priority_clamp_unattended` (default true).

_UNATTENDED_CLASSES = ("background", "subagent", "bench")


def _priority_clamp_enabled() -> bool:
    try:
        from app.config import CONFIG
        return bool(((CONFIG or {}).get("backlog") or {}).get("priority_clamp_unattended", True))
    except Exception:  # noqa: BLE001 — an unreadable config keeps the rule
        return True


def _priority_clamp(args: dict, task: dict, creating: bool) -> tuple[dict, str]:
    """`(args, note)`: args with an unattended writer's `priority` dropped, and the
    line saying so ("" when nothing was dropped). Fail-open to the write as asked."""
    try:
        asked = str(args.get("priority") or "")
        if not asked or not _priority_clamp_enabled():
            return args, ""
        tags = normalize_tags(args.get("tags")) if args.get("tags") is not None \
            else list(task.get("tags") or [])
        if "blocker" in tags:
            return args, ""
        cls, _sid = _session_class()
        if cls not in _UNATTENDED_CLASSES:
            return args, ""
        current = DEFAULT_PRIORITY if creating else str(task.get("priority") or DEFAULT_PRIORITY)
        if asked == current:
            return args, ""
        note = (f"priority {asked} not written: `priority` is the human's field and this "
                f"was an unattended ({cls}) write; it stays {current}")
        return {k: v for k, v in args.items() if k != "priority"}, note
    except Exception as exc:  # noqa: BLE001
        return _swallowed("priority clamp", exc, (args, ""))


# ── A write applies its delta, not its stale parse (finding 11, 2026-12-23 review) ──

def _rebase_on_disk(filepath, task: dict, before: dict) -> dict:
    """`task` re-based on the file as it stands now: what this call changed since
    `before` (its own parse) overlays the on-disk record, and the rest is disk's.

    `write_item` used to be handed the caller's whole stale dict and merged back only
    `activity_log`, so a body append or a key another lane wrote between `load_task`
    and `save_task` was lost. Keys: a changed value is this call's, a key it removed
    stays removed, every other key is disk's. Body: unchanged by this call -> disk's;
    extended by this call (an append) -> disk's plus the same suffix; otherwise
    (replace, prepend, a new title) -> this call's, as before. Must run inside the
    item's `commit_lock`. An unreadable file returns `task` unchanged, and
    `write_item` then refuses it as it always did."""
    try:
        disk_fm, disk_body = parse_frontmatter(filepath.read_text())
    except Exception:  # noqa: BLE001 — the primitive's own read decides
        return task
    if disk_fm.get("_yaml_broken"):
        return task
    out = dict(disk_fm)
    for key, value in task.items():
        if key == "body":
            continue
        if key not in before or before[key] != value:
            out[key] = value
    for key in before:
        if key not in task and key != "body":
            out.pop(key, None)
    for key in ("id", "filename"):
        if key in task:
            out[key] = task[key]
    mine, theirs = str(task.get("body") or ""), str(before.get("body") or "")
    if mine == theirs:
        out["body"] = disk_body
    elif mine.startswith(theirs) and theirs:
        out["body"] = disk_body + mine[len(theirs):]
    else:
        out["body"] = mine
    return out
