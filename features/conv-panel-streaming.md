# Conversation Panel: Bottom Anchor, Live Tail, Chat-Only Default Filter

**Created:** 2026-12-01
**Status:** proposed
**Last updated:** 2026-12-01

---

## Problem

The `/conversations` panel (the transcript lane) has three gaps, all in
`src/ui/templates/jinja/pages/conversations.html`:

1. **It opens at the oldest message, not the newest.** `paint()` ends with
   `scroll.scrollTop = scroll.scrollHeight` — but `scroll` is `.conv-scroll`,
   which has no `overflow` of its own. The real scrolling container is
   `.conv-panel-body` (dashboard.css:2677, and the CSS comment at :3823 says so
   explicitly). The assignment is a no-op, so a conversation opened from the top
   and the operator must scroll to the end manually.

2. **A live conversation never updates.** The transcript is fetched once per row
   click (`loadConversation`). While an agent is running inside a conversation
   the operator is watching, new turns appear only after re-clicking the row —
   the live in-flight table above refreshes every 2 s, but the transcript below
   is frozen.

3. **Tool-call scaffolding dominates the default view.** The filter row
   defaults to "All", which in a real agent conversation is mostly collapsed
   tool groups and tool-call chips. The chat — what was said — is what the
   operator is usually reading.

## Changes

### 1. Bottom anchor (bug fix)

`paint()` sets the scroll position on the **real scroller**:
`var scroller = scroll.closest('.conv-panel-body') || scroll;` (the same
resolution `appendGrouped` already uses for the fade), then
`scroller.scrollTop = scroller.scrollHeight`.

- Initial load: anchored at the newest message.
- "Show older" pagination grows the list **upward**: instead of jumping, keep
  the operator's viewport stable — capture `scroller.scrollHeight` before the
  repaint and restore `scrollTop = newScrollHeight - prevScrollHeight + prevTop`
  after, so the messages being read stay under the cursor.

### 2. Live tail with scroll pinning

While a conversation is open in the panel, poll for new messages with a
self-scheduling loop (same pattern as `ipPoll`; next poll booked from the end
of the previous one, so a slow or down gateway cannot hot-loop it).

- **Cheap poll:** add an `after` param to `GET /api/conversations/messages`
  (`cid` + `after=<seq>`, `limit` default 50, newest-first) returning only rows
  with `seq > after`. Additive change in `conv_store.messages_view` /
  `read_messages`; no schema change. Without `after`, behaviour is unchanged.
  The first fetch still uses the existing full call; subsequent polls send
  `after=<max seq rendered>`.
- **Merge, don't repaint:** new rows are appended via the existing
  `appendGrouped` path (boundary recomputed only if the live window moved).
  Tool runs that continue across a poll boundary are merged into the last open
  tool group where the previous row was also a tool row.
- **Scroll pinning rules:**
  - If the scroller is at (within ~24 px of) the bottom **before** the append,
    it stays pinned at the bottom after the append.
  - If the operator has scrolled above the bottom, the viewport does not move.
    A pill appears at the bottom of the scroll: "**N new messages** — jump to
    latest" (click = scroll to bottom, pill clears). The pill also clears when
    the operator scrolls back to the bottom on their own. Counted in the
    operator's active filter (tool-only rows do not count in chat view).
- The audit summary line's message count is refreshed with the poll so the
  header stays honest.
- Poll interval: 3 s while the panel shows a conversation, paused when the
  panel is cleared (Clear / mobile close).

### 3. "Chat" filter, enabled by default

A new filter button **Chat** is inserted at the front of the filter row and is
the default on every load:

- `matched()` for `filter === 'chat'` returns rows where
  `role === 'user' || role === 'assistant'`, and for assistant rows the
  `tool_calls` chip list is suppressed (prose only — an assistant turn that
  only calls tools renders nothing and is dropped, which is the point of the
  filter).
- The existing All / User / Assistant / Tools buttons remain unchanged; the
  boundary ("Live window") and diff rendering behave as before.
- The count label reads "N chat messages". "Show older" applies to the filtered
  set as today.
- Default is **not persisted** — every load starts in Chat view (stated
  default), switching to another filter is per-visit.

## Files touched

| File | Change |
|---|---|
| `src/ui/templates/jinja/pages/conversations.html` | scroller fix, grow-upward anchor, tail polling + pill, Chat filter |
| `src/ui/templates/jinja/static/dashboard.css` | new-message pill styling (no amber chip — per operator UI rules) |
| `src/api/conv_store.py` | `after`/`limit` tail support in `messages_view` (additive) |
| `src/server/endpoints.py` | pass the new query params through |
| `tests/` | unit test for the `after` param (tail slicing, `truncated` flag); page smoke test untouched |

## Verification

- Staging (8735, `plugins-wt`): open the longest conversation → panel opens at
  the newest message, not the oldest.
- With the panel open on that conversation, run a live agent request against
  LCP → new turns appear at the bottom within one poll without a re-click;
  pinned when at bottom, pill when scrolled up.
- Default view shows only user/assistant prose; All still shows tool groups.
- Full test suite on the branch before cutover (known baseline: 11
  pre-existing failures on `main@89a115d`, none new).

## Rollback

Single revert of the branch commit(s). Server-rendered page, additive API
param, no migration, no schema change.
