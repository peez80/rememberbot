/**
 * In-chat search component: pre-search across session history, safe DOM text highlighting,
 * on-demand batch rendering, and wrap-around keyboard/button navigation.
 */

import { state } from '../state.js';
import { getChatContainer, renderMessagesUpTo, setOnMessagesPrepended } from './chat_view.js';
import { normalizeMarkdownLinks } from '../utils/formatters.js';

const SEARCH_DEBOUNCE_MS = 120;
const EXCLUDED_HIGHLIGHT_SELECTOR = 'details.ai-reasoning, .download-links-container, script, style';
let activeSearchCleanup = null;

/**
 * Extract searchable text from raw message content, aligned with visible rendered output.
 * Masks fenced and inline code spans before stripping closed thought blocks (AI messages only)
 * and common Markdown syntax, matching formatThoughtBlocks masking semantics.
 */
export const extractSearchableText = (rawText, isUser = false) => {
    if (!rawText || typeof rawText !== 'string') return "";

    const codePlaceholders = [];
    const maskCode = (text) => {
        let masked = text.replace(/```[\s\S]*?```/g, (match) => {
            const placeholder = `___CODE_BLOCK_${codePlaceholders.length}___`;
            codePlaceholders.push({ placeholder, original: match });
            return placeholder;
        });
        masked = masked.replace(/`[^`\n]+`/g, (match) => {
            const placeholder = `___INLINE_CODE_${codePlaceholders.length}___`;
            codePlaceholders.push({ placeholder, original: match });
            return placeholder;
        });
        return masked;
    };

    const unmaskCode = (text) => {
        let unmasked = text;
        for (let i = codePlaceholders.length - 1; i >= 0; i--) {
            const { placeholder, original } = codePlaceholders[i];
            unmasked = unmasked.replace(placeholder, () => original);
        }
        return unmasked;
    };

    let processed = normalizeMarkdownLinks(maskCode(rawText));

    if (!isUser) {
        processed = processed.replace(
            /<\s*(thought|thinking|gedanken)\s*>([\s\S]*?)<\s*\/\s*\1\s*>/gi,
            ' '
        );
    }

    // Strip common Markdown syntax outside masked code blocks
    processed = processed
        .replace(/!\[([^\]]*)\]\(([^)]+)\)/g, '$1')
        .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '$1')
        .replace(/^\s{0,3}#{1,6}\s+/gm, '')
        .replace(/^\s{0,3}>\s?/gm, '')
        .replace(/\*\*([^*\n]+)\*\*/g, '$1')
        .replace(/__([^_\n]+)__/g, '$1')
        .replace(/~~([^~\n]+)~~/g, '$1')
        .replace(/(^|[^\w*])\*([^*\n]+)\*(?=[^\w*]|$)/g, '$1$2')
        .replace(/(^|[^\w_])_([^_\n]+)_(?=[^\w_]|$)/g, '$1$2');

    return unmaskCode(processed);
};

/**
 * Case-insensitive literal substring scan (no RegExp).
 * Returns [] for empty or whitespace-only queries.
 */
export const findSubstringRanges = (text, queryLower) => {
    if (typeof text !== 'string' || typeof queryLower !== 'string') return [];
    if (!queryLower.trim()) return [];

    const needle = queryLower.toLowerCase();
    const haystack = text.toLowerCase();
    const ranges = [];
    let pos = 0;

    while (pos <= haystack.length - needle.length) {
        const idx = haystack.indexOf(needle, pos);
        if (idx === -1) break;
        ranges.push({ start: idx, end: idx + needle.length });
        pos = idx + needle.length;
    }

    return ranges;
};

/**
 * Unwrap all mark.search-highlight elements within root and normalize affected parent nodes.
 */
export const clearHighlightsInContainer = (container) => {
    if (!container) return;
    const marks = Array.from(container.querySelectorAll('mark.search-highlight'));
    if (marks.length === 0) return;

    const parents = new Set();
    for (let i = marks.length - 1; i >= 0; i--) {
        const mark = marks[i];
        const parent = mark.parentNode;
        if (!parent) continue;
        parents.add(parent);
        while (mark.firstChild) {
            parent.insertBefore(mark.firstChild, mark);
        }
        parent.removeChild(mark);
    }

    for (const parent of parents) {
        parent.normalize();
    }
};

/**
 * Highlight all literal matches of query within a rendered message element.
 * Skips .message.streaming; excludes reasoning blocks, download containers, script, and style.
 */
export const highlightMatchesInMessage = (msgEl, query) => {
    if (!msgEl || msgEl.classList.contains('streaming')) return [];

    clearHighlightsInContainer(msgEl);

    if (typeof query !== 'string' || !query.trim()) return [];
    const queryLower = query.toLowerCase();
    const createdMarks = [];
    const markdownBodies = msgEl.querySelectorAll('.message-bubble .markdown-body');

    for (const body of markdownBodies) {
        const walker = document.createTreeWalker(
            body,
            NodeFilter.SHOW_TEXT,
            {
                acceptNode(node) {
                    if (!node.nodeValue) return NodeFilter.FILTER_REJECT;
                    const parentEl = node.parentElement;
                    if (!parentEl || parentEl.closest(EXCLUDED_HIGHLIGHT_SELECTOR)) {
                        return NodeFilter.FILTER_REJECT;
                    }
                    return NodeFilter.FILTER_ACCEPT;
                }
            }
        );

        const textNodes = [];
        let currentNode;
        while ((currentNode = walker.nextNode())) {
            textNodes.push(currentNode);
        }

        for (const textNode of textNodes) {
            const text = textNode.nodeValue;
            const ranges = findSubstringRanges(text, queryLower);
            if (ranges.length === 0) continue;

            const fragment = document.createDocumentFragment();
            let cursor = 0;

            for (const { start, end } of ranges) {
                if (start > cursor) {
                    fragment.appendChild(document.createTextNode(text.slice(cursor, start)));
                }
                const mark = document.createElement('mark');
                mark.className = 'search-highlight';
                mark.textContent = text.slice(start, end);
                fragment.appendChild(mark);
                createdMarks.push(mark);
                cursor = end;
            }

            if (cursor < text.length) {
                fragment.appendChild(document.createTextNode(text.slice(cursor)));
            }

            if (textNode.parentNode) {
                textNode.parentNode.replaceChild(fragment, textNode);
            }
        }
    }

    return createdMarks;
};

/**
 * Initialize the in-chat search bar UI, keyboard navigation, and match synchronization engine.
 */
export const initChatSearch = ({ onRemoveQueued } = {}) => {
    if (activeSearchCleanup) {
        activeSearchCleanup();
        activeSearchCleanup = null;
    }

    const listenerAbort = new AbortController();
    const { signal } = listenerAbort;

    const toggleBtn = document.getElementById('chat-search-toggle-btn');
    const searchBar = document.getElementById('chat-search-bar');
    const input = document.getElementById('chat-search-input');
    const countEl = document.getElementById('chat-search-count');
    const prevBtn = document.getElementById('chat-search-prev-btn');
    const nextBtn = document.getElementById('chat-search-next-btn');
    const closeBtn = document.getElementById('chat-search-close-btn');

    let isBarOpen = false;
    let currentQuery = '';
    let matches = [];
    let activeIdx = -1;
    let activeMarkEl = null;
    let debounceTimer = null;
    let pendingAnchor = null;
    let isJumping = false;
    const marksByHistoryIndex = new Map();

    const clearDebounce = () => {
        if (debounceTimer !== null) {
            clearTimeout(debounceTimer);
            debounceTimer = null;
        }
    };

    const updateUI = () => {
        const total = matches.length;
        if (countEl) {
            countEl.textContent = total > 0 && activeIdx >= 0 ? `${activeIdx + 1} / ${total}` : '0 / 0';
        }
        const navDisabled = total === 0;
        if (prevBtn) prevBtn.disabled = navDisabled;
        if (nextBtn) nextBtn.disabled = navDisabled;
    };

    const setActiveMark = (markEl) => {
        if (activeMarkEl && activeMarkEl !== markEl) {
            activeMarkEl.classList.remove('active');
        }
        activeMarkEl = markEl || null;
        if (activeMarkEl) {
            activeMarkEl.classList.add('active');
        }
    };

    const getMarksForHistoryIndex = (historyIndex) => {
        const cached = marksByHistoryIndex.get(historyIndex);
        if (cached && cached.length > 0 && cached[0].isConnected) {
            return cached;
        }
        const container = getChatContainer();
        if (!container) return [];
        const msgEl = container.querySelector(`.message[data-history-index="${historyIndex}"]`);
        if (!msgEl || msgEl.classList.contains('streaming')) return [];
        const marks = Array.from(msgEl.querySelectorAll('mark.search-highlight'));
        marksByHistoryIndex.set(historyIndex, marks);
        return marks;
    };

    const findAnchorIndex = (anchor) => {
        if (matches.length === 0) return -1;
        if (!anchor) return matches.length - 1;

        const exactIdx = matches.findIndex(
            (m) => m.historyIndex === anchor.historyIndex && m.occurrence === anchor.occurrence
        );
        if (exactIdx !== -1) return exactIdx;

        let sameMsgLastIdx = -1;
        let nextMsgIdx = -1;
        for (let i = 0; i < matches.length; i++) {
            if (matches[i].historyIndex === anchor.historyIndex) {
                sameMsgLastIdx = i;
            } else if (nextMsgIdx === -1 && matches[i].historyIndex > anchor.historyIndex) {
                nextMsgIdx = i;
            }
        }
        if (sameMsgLastIdx !== -1) return sameMsgLastIdx;
        if (nextMsgIdx !== -1) return nextMsgIdx;
        return matches.length - 1;
    };

    const applyActiveMark = ({ scroll = true } = {}) => {
        if (activeIdx < 0 || activeIdx >= matches.length) {
            setActiveMark(null);
            return;
        }
        const target = matches[activeIdx];
        const marks = getMarksForHistoryIndex(target.historyIndex);
        const markEl = marks[target.occurrence] || marks[marks.length - 1] || null;
        setActiveMark(markEl);
        if (scroll && markEl && typeof markEl.scrollIntoView === 'function') {
            markEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
    };

    const reconcileRenderedElements = (elements, anchor) => {
        if (!Array.isArray(elements) || elements.length === 0) return;

        const newMarksByIndex = new Map();
        for (const el of elements) {
            if (!el || el.classList.contains('streaming')) continue;
            const idx = Number.parseInt(el.dataset.historyIndex, 10);
            if (Number.isNaN(idx)) continue;
            const marks = highlightMatchesInMessage(el, currentQuery);
            marksByHistoryIndex.set(idx, marks);
            newMarksByIndex.set(idx, marks);
        }

        if (newMarksByIndex.size === 0) return;

        const oldCounts = new Map();
        for (const m of matches) {
            oldCounts.set(m.historyIndex, (oldCounts.get(m.historyIndex) || 0) + 1);
        }

        const allIndices = new Set(oldCounts.keys());
        for (const idx of newMarksByIndex.keys()) {
            allIndices.add(idx);
        }

        const sortedIndices = Array.from(allIndices).sort((a, b) => a - b);
        const reconciled = [];
        for (const idx of sortedIndices) {
            const count = newMarksByIndex.has(idx)
                ? newMarksByIndex.get(idx).length
                : oldCounts.get(idx);
            for (let occ = 0; occ < count; occ++) {
                reconciled.push({ historyIndex: idx, occurrence: occ });
            }
        }

        matches = reconciled;
        activeIdx = findAnchorIndex(anchor);
    };

    const jumpToMatch = (index, { scroll = true } = {}) => {
        if (matches.length === 0) {
            activeIdx = -1;
            setActiveMark(null);
            updateUI();
            return;
        }

        const total = matches.length;
        activeIdx = ((index % total) + total) % total;
        const target = matches[activeIdx];

        if (target.historyIndex < state.currentRenderStartIndex) {
            pendingAnchor = target;
            isJumping = true;
            try {
                const prepended = renderMessagesUpTo(target.historyIndex, onRemoveQueued);
                if (Array.isArray(prepended) && prepended.length > 0 && !marksByHistoryIndex.has(target.historyIndex)) {
                    reconcileRenderedElements(prepended, target);
                }
            } finally {
                isJumping = false;
                pendingAnchor = null;
            }
        }

        if (matches.length === 0) {
            activeIdx = -1;
            setActiveMark(null);
            updateUI();
            return;
        }

        applyActiveMark({ scroll });
        updateUI();
    };

    const runSearch = (query, { preserveAnchor = null, scroll = true } = {}) => {
        clearDebounce();
        const container = getChatContainer();
        currentQuery = typeof query === 'string' ? query : '';
        setActiveMark(null);
        marksByHistoryIndex.clear();

        if (container) {
            clearHighlightsInContainer(container);
        }

        if (!currentQuery.trim()) {
            matches = [];
            activeIdx = -1;
            updateUI();
            return;
        }

        const renderedByIndex = new Map();
        const streamingIndices = new Set();
        if (container) {
            container.querySelectorAll('.message[data-history-index]').forEach((el) => {
                const idx = Number.parseInt(el.dataset.historyIndex, 10);
                if (Number.isNaN(idx)) return;
                if (el.classList.contains('streaming')) {
                    streamingIndices.add(idx);
                    return;
                }
                renderedByIndex.set(idx, el);
            });
        }

        const history = Array.isArray(state.currentSessionHistory) ? state.currentSessionHistory : [];
        const queryLower = currentQuery.toLowerCase();
        const builtMatches = [];

        for (let i = 0; i < history.length; i++) {
            if (streamingIndices.has(i)) continue;

            if (renderedByIndex.has(i)) {
                const marks = highlightMatchesInMessage(renderedByIndex.get(i), currentQuery);
                marksByHistoryIndex.set(i, marks);
                for (let occ = 0; occ < marks.length; occ++) {
                    builtMatches.push({ historyIndex: i, occurrence: occ });
                }
            } else if (i < state.currentRenderStartIndex) {
                const msg = history[i];
                const searchable = extractSearchableText(msg?.text || '', Boolean(msg?.is_user));
                const ranges = findSubstringRanges(searchable, queryLower);
                for (let occ = 0; occ < ranges.length; occ++) {
                    builtMatches.push({ historyIndex: i, occurrence: occ });
                }
            }
        }

        matches = builtMatches;
        if (matches.length === 0) {
            activeIdx = -1;
            updateUI();
            return;
        }

        const targetIdx = preserveAnchor ? findAnchorIndex(preserveAnchor) : matches.length - 1;
        jumpToMatch(targetIdx, { scroll });
    };

    const flushAndNavigate = (direction) => {
        const inputValue = input ? input.value : currentQuery;
        if (debounceTimer !== null || inputValue !== currentQuery) {
            runSearch(inputValue, { scroll: true });
            return;
        }
        if (matches.length === 0) return;
        jumpToMatch(activeIdx + direction, { scroll: true });
    };

    const open = () => {
        if (toggleBtn && toggleBtn.disabled) return;
        isBarOpen = true;
        if (searchBar) {
            searchBar.classList.add('open');
            searchBar.style.display = 'flex';
        }
        if (toggleBtn) {
            toggleBtn.classList.add('active');
            toggleBtn.setAttribute('aria-expanded', 'true');
        }
        if (input) {
            input.focus();
            input.select();
        }
        updateUI();
    };

    const close = () => {
        clearDebounce();
        isBarOpen = false;
        currentQuery = '';
        matches = [];
        activeIdx = -1;
        pendingAnchor = null;
        isJumping = false;
        setActiveMark(null);
        marksByHistoryIndex.clear();

        if (input) {
            input.value = '';
        }

        const container = getChatContainer();
        if (container) {
            clearHighlightsInContainer(container);
        }

        if (searchBar) {
            searchBar.classList.remove('open');
            searchBar.style.display = 'none';
        }
        if (toggleBtn) {
            toggleBtn.classList.remove('active');
            toggleBtn.setAttribute('aria-expanded', 'false');
        }
        updateUI();
    };

    const toggle = () => {
        if (isBarOpen) {
            close();
        } else {
            open();
        }
    };

    const reset = () => {
        close();
    };

    const setEnabled = (enabled) => {
        const isEnabled = Boolean(enabled);
        if (toggleBtn) {
            toggleBtn.disabled = !isEnabled;
        }
        if (!isEnabled && isBarOpen) {
            close();
        }
    };

    const isOpen = () => isBarOpen;

    const reconcileAfterHistoryMutation = ({ removedIndex } = {}) => {
        if (!isBarOpen) return;
        let anchor = activeIdx >= 0 ? matches[activeIdx] : null;
        if (anchor && Number.isInteger(removedIndex) && anchor.historyIndex > removedIndex) {
            anchor = {
                historyIndex: anchor.historyIndex - 1,
                occurrence: anchor.occurrence
            };
        }
        const inputValue = input ? input.value : currentQuery;
        runSearch(inputValue, { preserveAnchor: anchor, scroll: false });
    };

    setOnMessagesPrepended((prependedElements) => {
        if (!isBarOpen || !currentQuery.trim() || !Array.isArray(prependedElements) || prependedElements.length === 0) {
            return;
        }
        const anchor = pendingAnchor || (activeIdx >= 0 ? matches[activeIdx] : null);
        reconcileRenderedElements(prependedElements, anchor);
        if (!isJumping) {
            applyActiveMark({ scroll: false });
            updateUI();
        }
    });

    if (toggleBtn) {
        toggleBtn.addEventListener('click', toggle, { signal });
    }

    if (closeBtn) {
        closeBtn.addEventListener('click', close, { signal });
    }

    if (prevBtn) {
        prevBtn.addEventListener('click', () => flushAndNavigate(-1), { signal });
    }

    if (nextBtn) {
        nextBtn.addEventListener('click', () => flushAndNavigate(1), { signal });
    }

    if (input) {
        input.addEventListener('input', () => {
            clearDebounce();
            const value = input.value;
            debounceTimer = setTimeout(() => {
                debounceTimer = null;
                runSearch(value, { scroll: true });
            }, SEARCH_DEBOUNCE_MS);
        }, { signal });

        input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                flushAndNavigate(e.shiftKey ? -1 : 1);
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                flushAndNavigate(-1);
            } else if (e.key === 'ArrowDown') {
                e.preventDefault();
                flushAndNavigate(1);
            } else if (e.key === 'Escape') {
                e.preventDefault();
                close();
            }
        }, { signal });
    }

    if (searchBar) {
        searchBar.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                e.preventDefault();
                close();
            }
        }, { signal });
    }

    activeSearchCleanup = () => {
        clearDebounce();
        listenerAbort.abort();
        setOnMessagesPrepended(null);
    };

    updateUI();

    return {
        open,
        close,
        toggle,
        reset,
        setEnabled,
        isOpen,
        reconcileAfterHistoryMutation
    };
};
