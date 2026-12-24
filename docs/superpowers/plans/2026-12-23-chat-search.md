# Chat-Suche (In-Chat Search) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a collapsible in-chat search bar to RememberBot (opened via a small magnifying glass button in the header) that searches the entire active session history, highlights visible matches inline, lazily renders older messages on demand when jumping to older hits, and navigates results with up/down buttons and arrow keys.

**Architecture:** Client-side search built in a dedicated ES6 component (`app/static/js/components/search_bar.js`) that pre-scans `state.currentSessionHistory` (excluding `<thought>/<thinking>/<gedanken>` blocks) so long chats stay fast without eagerly rendering all messages. `chat_view.js` tags rendered messages with `data-history-index` and exposes `renderMessagesUpTo(targetIndex)` plus a prepend callback; `main.js` wires the search lifecycle to session selection, message appending, queued-message removal, and logout.

**Tech Stack:** Vanilla ES6 JavaScript, HTML, CSS (Phosphor Icons, Marked, DOMPurify), pytest + Playwright E2E inside Docker (`apps-web:latest`).

**Spec:** `docs/superpowers/specs/2026-12-23-chat-search-design.md`

## Global Constraints

- Vanilla ES6 frontend in `/apps/app/static/` — no new dependencies, no build step, no backend endpoints.
- Hidden by default; opened/closed **only** via the header magnifying glass button (`#chat-search-toggle-btn`), close button (`#chat-search-close-btn`), or `Escape`. **Never** intercept `Ctrl+F` / `Cmd+F`.
- Collapsed AI reasoning blocks (`<details class="ai-reasoning">` / `<thought>`, `<thinking>`, `<gedanken>`) are excluded from search results and highlights.
- Must work cleanly on desktop and mobile viewports without squeezing the header chat title.
- **Strict Git rule (`AGENTS.md`):** NEVER run `git commit` unless explicitly requested by the user.
- **Test runner:** Run pytest via Docker:
  `docker run --rm -v /apps/app:/app/app -v /apps/tests:/app/tests -v /apps/pytest.ini:/app/pytest.ini apps-web:latest pytest <target> -v`

## Review Focus

1. **Regex metacharacters in search queries** (`C++`, `(test)`, `10.50€`, `[1]`): must match literally without throwing syntax errors or treating characters as wildcards. -> Pinned in Task 2.
2. **Multiple occurrences inside a single message (rendered and unrendered)**: a message with 3 occurrences must yield 3 navigable hits and accurate `current / total` counts. -> Pinned in Task 2 & Task 3.
3. **DOM integrity after highlighting and closing**: links (`href`), download buttons (`.download-links-container`), and Markdown structure must remain intact and text nodes normalized after `<mark>` removal. -> Pinned in Task 2.
4. **Queued message removal shifts `state.currentSessionHistory` indices**: removing a queued message must re-sync `data-history-index` on rendered messages so search jumps still land on the right element. -> Pinned in Task 3.
5. **Whitespace-only queries & active `.message.streaming`**: whitespace-only queries must yield `0 / 0` with no highlights (no empty-match loop), and actively streaming messages must not be mutated during live SSE updates. -> Pinned in Task 2 & Task 3.

---

### Task 1: Header Toggle, Search Bar Markup/Styles & On-Demand Prepend Hooks

**Files:**
- Modify: `/apps/app/static/index.html:43-98`
- Modify: `/apps/app/static/styles.css:51-126` and append search styles at end of file
- Modify: `/apps/app/static/js/components/chat_view.js:45-95,266-281`
- Test: `/apps/tests/e2e/test_chat_search_e2e.py` (create, `SERVER_PORT = 8062`)

**Interfaces:**
- Consumes: `state.currentSessionHistory`, `state.currentRenderStartIndex`, `state.MESSAGE_BATCH_SIZE`, `state.isPrependingMessages` from `/apps/app/static/js/state.js`.
- Produces:
  - HTML elements in `index.html`:
    - `#chat-search-toggle-btn` (`button.icon-button`, disabled initially, `title="Im Chat suchen"`, `aria-label="Im Chat suchen"`, icon `ph-bold ph-magnifying-glass`) inside `.app-header` directly before `#system-prompt-btn`.
    - `#chat-search-bar` (`div.chat-search-bar`, `style="display: none;"`, `role="search"`, `aria-label="Im Chat suchen"`) directly after `</header>` containing `#chat-search-input`, `#chat-search-count`, `#chat-search-prev-btn` (`ph-bold ph-caret-up`), `#chat-search-next-btn` (`ph-bold ph-caret-down`), `#chat-search-close-btn` (`ph-bold ph-x`).
  - CSS classes in `styles.css`: `.chat-search-bar`, `.chat-search-bar.open`, `#chat-search-toggle-btn.active`, `mark.search-highlight`, `mark.search-highlight.active` (high contrast on both `.ai-message` and `.user-message` bubbles + responsive mobile layout).
  - Exports in `chat_view.js`:
    - `createMessageElement(..., historyIndex = null)` sets `msgDiv.dataset.historyIndex = String(historyIndex)` when `historyIndex !== null && historyIndex !== undefined`.
    - `appendMessage(..., historyIndex = null)` forwards `historyIndex` to `createMessageElement`.
    - `setOnMessagesPrepended(callback)` registers an optional `(prependedElements: HTMLElement[]) => void` hook called whenever older messages are prepended.
    - `renderMessagesUpTo(targetIndex, onRemoveQueued = null): HTMLElement[]` — if `targetIndex >= 0 && targetIndex < state.currentRenderStartIndex`, prepends `state.currentSessionHistory[targetIndex .. state.currentRenderStartIndex - 1]` with `data-history-index` in one `DocumentFragment`, preserves `scrollTop` offset, updates `state.currentRenderStartIndex = targetIndex`, invokes the prepended callback, and returns the newly prepended elements (or `[]` if already rendered).

- [ ] **Step 1: Write the failing E2E tests in `/apps/tests/e2e/test_chat_search_e2e.py`**

Create `/apps/tests/e2e/test_chat_search_e2e.py` on `SERVER_PORT = 8062` (following `tests/e2e/test_lazy_loading_e2e.py` server fixture pattern) with:
- `test_search_ui_hidden_by_default_and_toggle_exists_e2e`: loads a session with 25 messages, asserts `#chat-search-toggle-btn` is visible and enabled, `#chat-search-bar` is hidden, and only the last 20 messages are rendered initially, each carrying `data-history-index` matching `5..24`.
- `test_render_messages_up_to_prepends_older_messages_e2e`: imports `renderMessagesUpTo` via `page.evaluate(async () => ...)` from `/static/js/components/chat_view.js`, calls `renderMessagesUpTo(2)`, and asserts `.message` count grows from 20 to 23 with `data-history-index="2"` present in DOM and `state.currentRenderStartIndex === 2`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `docker run --rm -v /apps/app:/app/app -v /apps/tests:/app/tests -v /apps/pytest.ini:/app/pytest.ini apps-web:latest pytest tests/e2e/test_chat_search_e2e.py -v`
Expected: FAIL (missing `#chat-search-toggle-btn`, `#chat-search-bar`, `data-history-index`, `renderMessagesUpTo`).

- [ ] **Step 3: Add search button & search bar markup to `/apps/app/static/index.html` and styles to `/apps/app/static/styles.css`**

Add `#chat-search-toggle-btn` in `.app-header` before `#system-prompt-btn` and `#chat-search-bar` directly below `</header>`. Style `.chat-search-bar` to match the Slate/Emerald dark theme (`--surface-color`, `--border-color`, `--primary-color`) with full-width flex layout on mobile (`max-width: 768px`), and style `mark.search-highlight` / `mark.search-highlight.active` with clear contrast on both dark `.ai-message` and green `.user-message` bubbles.

- [ ] **Step 4: Add `historyIndex`, `setOnMessagesPrepended`, and `renderMessagesUpTo` to `/apps/app/static/js/components/chat_view.js` (and pass `historyIndex` in `main.js:469-486` + enable `#chat-search-toggle-btn` in `selectSession`)**

Update `createMessageElement`, `appendMessage`, and `handleChatScroll` in `chat_view.js` to set `data-history-index` and call the prepended callback. Export `renderMessagesUpTo(targetIndex, onRemoveQueued = null)` and `setOnMessagesPrepended(callback)`. In `main.js`, pass `state.currentRenderStartIndex + idx` when rendering `initialBatch` and enable `#chat-search-toggle-btn` in `selectSession`.

- [ ] **Step 5: Run tests to verify Task 1 passes**

Run: `docker run --rm -v /apps/app:/app/app -v /apps/tests:/app/tests -v /apps/pytest.ini:/app/pytest.ini apps-web:latest pytest tests/e2e/test_chat_search_e2e.py tests/e2e/test_scroll_e2e.py -v`
Expected: All tests PASS.

---

### Task 2: Chat Search Component (`search_bar.js`) — Pre-Search, DOM Highlighting & Navigation Engine

**Files:**
- Create: `/apps/app/static/js/components/search_bar.js`
- Test: `/apps/tests/e2e/test_chat_search_e2e.py` (append unit-style browser module tests via `page.evaluate`)

**Interfaces:**
- Consumes:
  - `state` from `/apps/app/static/js/state.js` (`state.currentSessionHistory`, `state.currentRenderStartIndex`)
  - `getChatContainer`, `renderMessagesUpTo`, `setOnMessagesPrepended` from `/apps/app/static/js/components/chat_view.js`
- Produces (exports from `/apps/app/static/js/components/search_bar.js`):
  - `extractSearchableText(rawText: string, isUser: boolean): string` — for AI messages strips closed `<thought|thinking|gedanken>...</\1>` blocks (masking fenced/inline code blocks first, matching `formatThoughtBlocks` rules), then strips common Markdown syntax (`[label](url)` -> `label`, inline emphasis/heading markers) so in-memory pre-search aligns with visible rendered text.
  - `findSubstringRanges(text: string, queryLower: string): Array<{ start: number, end: number }>` — case-insensitive literal substring scan (no RegExp; returns `[]` for empty/whitespace-only query).
  - `highlightMatchesInMessage(msgEl: HTMLElement, query: string): HTMLElement[]` — unwraps any existing `mark.search-highlight` in `msgEl` and normalizes parents; skips `.message.streaming`; walks text nodes inside `.message-bubble .markdown-body` (excluding `details.ai-reasoning`, `.download-links-container`, `script`, `style`); wraps every literal match in `<mark class="search-highlight">` and returns the `<mark>` elements in DOM order.
  - `clearHighlightsInContainer(container: HTMLElement): void` — unwraps all `mark.search-highlight` in `container` and calls `.normalize()` on affected parent nodes.
  - `initChatSearch({ onRemoveQueued }?: { onRemoveQueued?: Function }): ChatSearchController` — binds DOM elements (`#chat-search-toggle-btn`, `#chat-search-bar`, `#chat-search-input`, `#chat-search-count`, `#chat-search-prev-btn`, `#chat-search-next-btn`, `#chat-search-close-btn`), registers `setOnMessagesPrepended`, and exposes controller methods:
    - `open()` (shows bar, sets active button state, focuses & selects input)
    - `close()` (hides bar, clears query/matches/highlights, removes active button state)
    - `toggle()`
    - `reset()` (closes bar and clears all state/caches; safe to call on session switch/logout)
    - `setEnabled(enabled: boolean)` (enables/disables `#chat-search-toggle-btn`; closes if disabled)
    - `isOpen(): boolean`
    - `reconcileAfterHistoryMutation()` (refreshes match state if search is currently open without stealing focus)

**Algorithm note for Option 1 match synchronization:**
- Maintain a per-session match list built chronologically (`historyIndex` `0 .. N-1`):
  - For any message already rendered in DOM (`[data-history-index="<i >"]` and not `.streaming`), run `highlightMatchesInMessage(msgEl, query)` and record `{ historyIndex: i, occurrence: 0..k-1 }` from the actual `<mark>` count `k`.
  - For unrendered messages (`i < state.currentRenderStartIndex`), count literal matches in `extractSearchableText(msg.text, msg.is_user)` and record `{ historyIndex: i, occurrence: 0..k-1 }`.
- Starting active match when query changes: last match in chronological order (newest hit).
- Navigation:
  - Prev / Up (`▲`, `ArrowUp`, `Shift+Enter`): `(activeIdx - 1 + total) % total` (moves to older hit, wraps to newest).
  - Next / Down (`▼`, `ArrowDown`, `Enter`): `(activeIdx + 1) % total` (moves to newer hit, wraps to oldest).
- On jumping to `matches[activeIdx]`:
  1. If `target.historyIndex < state.currentRenderStartIndex`, call `renderMessagesUpTo(target.historyIndex, onRemoveQueued)`.
  2. Highlight newly rendered messages and reconcile match counts for any newly rendered message indices whose DOM `<mark>` count differed from the pre-search estimate, keeping `activeIdx` anchored on the target message & occurrence.
  3. Toggle `.active` on the target `<mark>` only, update `#chat-search-count` (`"${activeIdx + 1} / ${matches.length}"` or `"0 / 0"`), and call `activeMark.scrollIntoView({ behavior: 'smooth', block: 'center' })`.
- When `onMessagesPrepended` fires from manual scroll-up while search is active, highlight the newly prepended messages and reconcile counts while preserving the current active `<mark>`.

- [ ] **Step 1: Write failing tests for search logic & DOM highlighting in `/apps/tests/e2e/test_chat_search_e2e.py`**

Add tests importing `/static/js/components/search_bar.js` via `page.evaluate`:
- `test_search_helpers_literal_metacharacters_and_reasoning_exclusion_e2e`: verifies `extractSearchableText` strips `<thought>...</thought>` / `<thinking>...</thinking>` / `<gedanken>...</gedanken>` for AI messages while keeping visible text and code blocks; verifies `findSubstringRanges` handles regex metacharacters (`C++`, `(test)`, `10.50€`, `[1]`), case-insensitivity, multiple matches in one string, and returns `[]` for `""` and `"   "`.
- `test_dom_highlighting_multiple_matches_and_clean_unwrap_e2e`: loads a session with a message containing 3 occurrences of a word, a Markdown link `[Apfel Link](https://example.com)`, a `<thought>Apfel intern</thought>` block, and a download link; invokes `highlightMatchesInMessage` and asserts `<mark class="search-highlight">` count excludes the `<details class="ai-reasoning">` block and `.download-links-container`, preserves link `href`, and after `clearHighlightsInContainer` zero `<mark>` elements remain and `a.getAttribute('href')` is still `"https://example.com"`.

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `docker run --rm -v /apps/app:/app/app -v /apps/tests:/app/tests -v /apps/pytest.ini:/app/pytest.ini apps-web:latest pytest tests/e2e/test_chat_search_e2e.py -v`
Expected: FAIL (module `/static/js/components/search_bar.js` not found).

- [ ] **Step 3: Implement `/apps/app/static/js/components/search_bar.js`**

Implement all exported helpers and `initChatSearch` with debounced input handling (`120ms`, flushed immediately on `Enter`/`ArrowUp`/`ArrowDown`), click handlers for toggle/prev/next/close, `Escape` closing, wrap-around navigation, on-demand `renderMessagesUpTo`, `<mark>` highlighting/reconciliation, and safe skipping of `.message.streaming`.

- [ ] **Step 4: Run tests to verify Task 2 passes**

Run: `docker run --rm -v /apps/app:/app/app -v /apps/tests:/app/tests -v /apps/pytest.ini:/app/pytest.ini apps-web:latest pytest tests/e2e/test_chat_search_e2e.py -v`
Expected: All tests PASS.

---

### Task 3: Full Lifecycle Integration in `main.js` & End-to-End Verification

**Files:**
- Modify: `/apps/app/static/js/main.js:10-14,209-225,417-456,458-545,709-726,890-917,1026-1044,1099-1106`
- Test: `/apps/tests/e2e/test_chat_search_e2e.py` (append full UI E2E scenarios)

**Interfaces:**
- Consumes: `initChatSearch` controller from `/apps/app/static/js/components/search_bar.js` and `historyIndex` parameter on `chatView.appendMessage`.
- Produces: Complete user-facing chat search integrated with session switching, message sending/streaming, queued message deletion, and authentication lifecycle.

- [ ] **Step 1: Write failing end-to-end UI tests in `/apps/tests/e2e/test_chat_search_e2e.py`**

Add Playwright E2E tests covering all spec requirements and Review Focus items:
- `test_search_toggle_navigate_arrows_and_wraparound_e2e`:
  - Opens search via `#chat-search-toggle-btn`, verifies focus is in `#chat-search-input`.
  - Searches a term appearing 4 times across 3 messages (including 2 times in one message), asserts counter starts at `4 / 4` (newest hit active).
  - Clicks `#chat-search-prev-btn` and uses keyboard `ArrowUp` / `ArrowDown` / `Enter` / `Shift+Enter`, verifying counter steps `4/4 -> 3/4 -> 2/4 -> 1/4 -> 4/4` (wrap-around) and active `<mark class="search-highlight active">` moves accordingly.
  - Presses `Escape`, asserts `#chat-search-bar` hides and all `<mark>` elements are removed.
- `test_search_lazy_renders_older_messages_on_demand_e2e`:
  - Loads a 35-message session where `"Frühstück"` appears in message index `1` (unrendered) and message index `33` (rendered).
  - Opens search, types `"frühstück"` (case-insensitive), asserts counter shows `2 / 2` while DOM still has only **20** `.message` elements (proving Option 1 did NOT eagerly render older messages!).
  - Clicks `#chat-search-prev-btn` (`▲`), asserts older messages are rendered on demand (`data-history-index="1"` now in DOM), counter shows `1 / 2`, and the active `<mark>` inside message `1` is highlighted.
- `test_search_excludes_ai_reasoning_and_ignores_ctrl_f_e2e`:
  - Verifies `<thought>Geheimwort</thought>` yields `0 / 0` when searching `"Geheimwort"`, while visible text matches normally.
  - Presses `Control+f` and `Meta+f` on the page and asserts `#chat-search-bar` stays hidden.
- `test_search_resets_on_session_switch_and_handles_whitespace_e2e`:
  - Types `"   "` -> asserts counter shows `0 / 0` and zero `<mark>` elements.
  - Searches a matching term, switches to a second session in the sidebar, asserts `#chat-search-bar` closes, input clears, and zero `<mark>` elements exist.
- `test_search_queued_removal_keeps_history_indices_and_streaming_safe_e2e`:
  - Verifies queued message removal re-syncs `data-history-index` attributes so search matches remain accurate, and a `.message.streaming` element is not mutated when search is active.

- [ ] **Step 2: Run the new E2E tests to verify they fail**

Run: `docker run --rm -v /apps/app:/app/app -v /apps/tests:/app/tests -v /apps/pytest.ini:/app/pytest.ini apps-web:latest pytest tests/e2e/test_chat_search_e2e.py -v`
Expected: FAIL (search controller not yet initialized/wired in `main.js`).

- [ ] **Step 3: Wire `initChatSearch` and lifecycle hooks in `/apps/app/static/js/main.js`**

- Import `initChatSearch` from `./components/search_bar.js` and initialize `const chatSearch = initChatSearch({ onRemoveQueued: handleRemoveQueued });`.
- In `selectSession`: call `chatSearch.reset()` when switching sessions and `chatSearch.setEnabled(true)`.
- In `handleAuthError` and `deleteSessionPrompt` (when deleting current session): call `chatSearch.reset()` and `chatSearch.setEnabled(false)`.
- Pass `historyIndex` when appending user messages (`state.currentSessionHistory.length` before push), non-streaming AI messages, and after finalizing streaming messages (`controller.aiMsgDiv.dataset.historyIndex = String(aiIdx)`), then call `chatSearch.reconcileAfterHistoryMutation()`.
- In `handleRemoveQueued`: after splicing `state.currentSessionHistory`, re-number `data-history-index` on rendered `.message[data-history-index]` elements (`index > removedIdx` decremented by 1) and call `chatSearch.reconcileAfterHistoryMutation()`.

- [ ] **Step 4: Run the full E2E chat search suite and existing regression tests**

Run: `docker run --rm -v /apps/app:/app/app -v /apps/tests:/app/tests -v /apps/pytest.ini:/app/pytest.ini apps-web:latest pytest tests/e2e/test_chat_search_e2e.py tests/e2e/test_scroll_e2e.py tests/e2e/test_chat_lifecycle_e2e.py tests/e2e/test_markdown_rendering_and_security_e2e.py tests/unit/test_test_structure_integrity.py -v`
Expected: All tests PASS.
