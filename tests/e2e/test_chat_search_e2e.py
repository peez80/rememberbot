import json
import pytest
import threading
import time
import uvicorn
from app.main import app
from playwright.async_api import async_playwright, expect

SERVER_PORT = 8062


@pytest.fixture(scope="module", autouse=True)
def run_test_server():
    config = uvicorn.Config(app, host="127.0.0.1", port=SERVER_PORT, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run)
    thread.daemon = True
    thread.start()
    time.sleep(1)  # wait for server to start
    yield
    server.should_exit = True


def _build_history(count: int):
    messages = []
    for i in range(count):
        hour = i % 24
        minute = i % 60
        messages.append({
            "text": f"Search test message {i:02d} with extra text for realistic bubble height.",
            "is_user": (i % 2 == 0),
            "image_urls": [],
            "timestamp": f"2026-01-01T{hour:02d}:{minute:02d}:00Z",
        })
    return messages


async def _setup_session_page(page, session_id: str, history_data: list):
    await page.route("**/api/auth/status", lambda route: route.fulfill(
        status=200,
        content_type="application/json",
        body='{"authenticated": true, "username": "testuser"}',
    ))
    await page.route("**/api/sessions", lambda route: route.fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps([{"id": session_id, "title": "Search Test Chat", "created_at": "2026-01-01T00:00:00Z"}]),
    ))
    await page.route(f"**/api/sessions/{session_id}/settings", lambda route: route.fulfill(
        status=200,
        content_type="application/json",
        body='{"prompt": ""}',
    ))
    await page.route(f"**/api/sessions/{session_id}/history", lambda route: route.fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps(history_data),
    ))

    await page.goto(f"http://127.0.0.1:{SERVER_PORT}")
    await page.evaluate("""() => {
        const modal = document.getElementById('auth-modal');
        if (modal) modal.remove();
    }""")
    await expect(page.locator("#chat-container")).to_be_visible()
    await page.wait_for_selector(".message")


@pytest.mark.asyncio
async def test_search_ui_hidden_by_default_and_toggle_exists_e2e():
    """Verify header search toggle is enabled, search bar is hidden, and initial 20 messages carry data-history-index 5..24."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        await _setup_session_page(page, "sess-search-1", _build_history(25))

        toggle_btn = page.locator("#chat-search-toggle-btn")
        search_bar = page.locator("#chat-search-bar")

        await expect(toggle_btn).to_be_visible()
        await expect(toggle_btn).to_be_enabled()
        await expect(search_bar).to_be_hidden()

        # Verify search bar controls exist inside #chat-search-bar
        await expect(page.locator("#chat-search-input")).to_be_attached()
        await expect(page.locator("#chat-search-count")).to_be_attached()
        await expect(page.locator("#chat-search-prev-btn")).to_be_attached()
        await expect(page.locator("#chat-search-next-btn")).to_be_attached()
        await expect(page.locator("#chat-search-close-btn")).to_be_attached()

        indices = await page.evaluate("""() => {
            return Array.from(document.querySelectorAll('#chat-container .message'))
                .map(el => el.dataset.historyIndex);
        }""")
        assert len(indices) == 20, f"Expected 20 rendered messages initially, got {len(indices)}"
        assert indices == [str(i) for i in range(5, 25)], f"Unexpected data-history-index values: {indices}"

        await browser.close()


@pytest.mark.asyncio
async def test_render_messages_up_to_prepends_older_messages_e2e():
    """Verify renderMessagesUpTo prepends older messages with data-history-index and invokes the prepended callback."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        await _setup_session_page(page, "sess-search-2", _build_history(25))

        initial_count = await page.evaluate("() => document.querySelectorAll('#chat-container .message').length")
        assert initial_count == 20

        result = await page.evaluate("""async () => {
            const chatView = await import('/static/js/components/chat_view.js');
            const { state } = await import('/static/js/state.js');

            let callbackIndices = null;
            chatView.setOnMessagesPrepended((elements) => {
                callbackIndices = elements.map(el => el.dataset.historyIndex);
            });

            const container = document.getElementById('chat-container');
            const beforeScrollHeight = container.scrollHeight;
            const beforeScrollTop = container.scrollTop;

            const prepended = chatView.renderMessagesUpTo(2);
            const afterScrollHeight = container.scrollHeight;
            const afterScrollTop = container.scrollTop;

            const alreadyRendered = chatView.renderMessagesUpTo(10);
            chatView.setOnMessagesPrepended(null);

            const allIndices = Array.from(document.querySelectorAll('#chat-container .message'))
                .map(el => el.dataset.historyIndex);

            return {
                prependedIndices: prepended.map(el => el.dataset.historyIndex),
                callbackIndices,
                alreadyRenderedLen: alreadyRendered.length,
                allIndices,
                startIndex: state.currentRenderStartIndex,
                hasIndex2: Boolean(document.querySelector('#chat-container .message[data-history-index="2"]')),
                scrollDeltaMatch: Math.abs((afterScrollTop - beforeScrollTop) - (afterScrollHeight - beforeScrollHeight)) <= 2,
            };
        }""")

        assert len(result["allIndices"]) == 23
        assert result["allIndices"] == [str(i) for i in range(2, 25)]
        assert result["prependedIndices"] == ["2", "3", "4"]
        assert result["callbackIndices"] == ["2", "3", "4"]
        assert result["alreadyRenderedLen"] == 0
        assert result["hasIndex2"] is True
        assert result["startIndex"] == 2
        assert result["scrollDeltaMatch"] is True

        await browser.close()


@pytest.mark.asyncio
async def test_mobile_header_title_room_and_no_overflow_e2e():
    """Verify 375x667 mobile header keeps adequate width for #header-chat-title without squishing icon or overflowing."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 375, "height": 667})

        await page.route("**/api/auth/status", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"authenticated": true, "username": "testuser"}',
        ))
        await page.route("**/api/sessions", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps([{
                "id": "sess-search-mobile",
                "title": "A Very Long Chat Title That Should Truncate Gracefully On Mobile",
                "created_at": "2026-01-01T00:00:00Z",
            }]),
        ))
        await page.route("**/api/sessions/sess-search-mobile/settings", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"prompt": ""}',
        ))
        await page.route("**/api/sessions/sess-search-mobile/history", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_build_history(2)),
        ))

        await page.goto(f"http://127.0.0.1:{SERVER_PORT}")
        await page.evaluate("""() => {
            const modal = document.getElementById('auth-modal');
            if (modal) modal.remove();
        }""")
        await expect(page.locator("#chat-search-toggle-btn")).to_be_visible()
        await page.wait_for_selector(".message")

        metrics = await page.evaluate("""() => {
            const icon = document.getElementById('header-chat-icon');
            const defaultIcon = document.getElementById('header-default-icon');
            if (icon) {
                icon.src = "data:image/svg+xml;charset=utf-8,<svg xmlns='http://www.w3.org/2000/svg' width='32' height='32'><rect width='32' height='32' fill='%2310b981'/></svg>";
                icon.style.display = 'block';
            }
            if (defaultIcon) defaultIcon.style.display = 'none';
            const badge = document.getElementById('user-badge');
            if (badge) {
                badge.textContent = 'T';
                badge.style.display = 'flex';
            }

            const header = document.querySelector('.app-header');
            const title = document.getElementById('header-chat-title');
            const searchBtn = document.getElementById('chat-search-toggle-btn');
            const settingsBtn = document.getElementById('system-prompt-btn');
            const logoutBtn = document.getElementById('logout-btn');
            const headerRect = header.getBoundingClientRect();
            const titleRect = title.getBoundingClientRect();
            const iconRect = icon.getBoundingClientRect();
            const maxControlRight = Math.max(
                searchBtn.getBoundingClientRect().right,
                settingsBtn.getBoundingClientRect().right,
                logoutBtn.getBoundingClientRect().right,
            );
            return {
                headerScrollWidth: header.scrollWidth,
                headerClientWidth: header.clientWidth,
                headerRight: headerRect.right,
                maxControlRight,
                titleWidth: titleRect.width,
                iconWidth: iconRect.width,
                iconHeight: iconRect.height,
            };
        }""")

        assert metrics["headerScrollWidth"] <= metrics["headerClientWidth"], f"Header overflowed: {metrics}"
        assert metrics["maxControlRight"] <= metrics["headerRight"] + 1, f"Controls overflowed header: {metrics}"
        assert metrics["titleWidth"] >= 120, f"Title too narrow on 375px mobile: {metrics}"
        assert metrics["iconWidth"] >= 27 and metrics["iconHeight"] >= 27, f"Chat title icon squished: {metrics}"

        await browser.close()


@pytest.mark.asyncio
async def test_search_helpers_literal_metacharacters_and_reasoning_exclusion_e2e():
    """Verify extractSearchableText strips thought blocks (preserving code) and findSubstringRanges handles literal metacharacters."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        await _setup_session_page(page, "sess-search-helpers", _build_history(2))

        result = await page.evaluate("""async () => {
            const { extractSearchableText, findSubstringRanges } = await import('/static/js/components/search_bar.js');

            const aiInput = [
                '<thought>hidden thought</thought>',
                '<thinking >hidden thinking</thinking >',
                '<gedanken>geheimer gedanke</gedanken>',
                '## Visible Heading with **bold** and *italic* and _under_ and ~~strike~~',
                'Check [Apfel Link](https://example.com/secret-url) now.',
                '```js',
                '<thought>keep in fenced code</thought>',
                '```',
                'Inline `<thinking>keep in inline code</thinking>` stays.'
            ].join('\\n');

            const userInput = '<thought>literal user tag</thought> Hello world';

            return {
                aiExtracted: extractSearchableText(aiInput, false),
                userExtracted: extractSearchableText(userInput, true),
                emptyExtracted: extractSearchableText('', false),
                nullExtracted: extractSearchableText(null, false),
                cppRanges: findSubstringRanges('Learn C++ and c++ today', 'c++'),
                parenRanges: findSubstringRanges('Run (test) then (TEST)!', '(test)'),
                euroRanges: findSubstringRanges('Price: 10.50€ vs 10X50€', '10.50€'),
                bracketRanges: findSubstringRanges('Citation [1] and [12] and [1]', '[1]'),
                caseMultiRanges: findSubstringRanges('Apfel, APFEL, apfel', 'apfel'),
                emptyQueryRanges: findSubstringRanges('Some text', ''),
                whitespaceQueryRanges: findSubstringRanges('Some text', '   \\t '),
            };
        }""")

        ai_text = result["aiExtracted"]
        assert "hidden thought" not in ai_text
        assert "hidden thinking" not in ai_text
        assert "geheimer gedanke" not in ai_text
        assert "Visible Heading" in ai_text
        assert "bold" in ai_text and "**" not in ai_text
        assert "italic" in ai_text
        assert "under" in ai_text
        assert "strike" in ai_text and "~~" not in ai_text
        assert "Apfel Link" in ai_text
        assert "secret-url" not in ai_text
        assert "keep in fenced code" in ai_text
        assert "keep in inline code" in ai_text

        assert "<thought>literal user tag</thought>" in result["userExtracted"]
        assert result["emptyExtracted"] == ""
        assert result["nullExtracted"] == ""

        assert result["cppRanges"] == [{"start": 6, "end": 9}, {"start": 14, "end": 17}]
        assert result["parenRanges"] == [{"start": 4, "end": 10}, {"start": 16, "end": 22}]
        assert result["euroRanges"] == [{"start": 7, "end": 13}]
        assert result["bracketRanges"] == [{"start": 9, "end": 12}, {"start": 26, "end": 29}]
        assert result["caseMultiRanges"] == [
            {"start": 0, "end": 5},
            {"start": 7, "end": 12},
            {"start": 14, "end": 19},
        ]
        assert result["emptyQueryRanges"] == []
        assert result["whitespaceQueryRanges"] == []

        await browser.close()


@pytest.mark.asyncio
async def test_dom_highlighting_multiple_matches_and_clean_unwrap_e2e():
    """Verify DOM highlighting excludes reasoning and download links, preserves hrefs, and cleanly unwraps/normalizes."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        ai_text = (
            "<thought>Apfel intern</thought>\n\n"
            "Erster Apfel, [Apfel Link](https://example.com), "
            "Datei: /app/data/u1/s1/data/Apfel_report.pdf"
        )
        history = [{"text": ai_text, "is_user": False, "image_urls": [], "timestamp": "2026-01-01T10:00:00Z"}]
        await _setup_session_page(page, "sess-search-highlight", history)

        result = await page.evaluate("""async () => {
            const { highlightMatchesInMessage, clearHighlightsInContainer } = await import('/static/js/components/search_bar.js');

            const container = document.getElementById('chat-container');
            const msgEl = container.querySelector('.message[data-history-index="0"]');
            const reasoningEl = msgEl.querySelector('details.ai-reasoning');
            const downloadEl = msgEl.querySelector('.download-links-container');
            const mdLink = msgEl.querySelector('.markdown-body a[href="https://example.com"]');

            // Highlight once and then a second time to verify idempotent unwrapping before re-highlighting
            const firstMarks = highlightMatchesInMessage(msgEl, 'apfel');
            const secondMarks = highlightMatchesInMessage(msgEl, 'apfel');

            const firstPassCount = firstMarks.length;
            const secondPassCount = secondMarks.length;
            const markTexts = secondMarks.map(m => m.textContent);
            const marksInReasoning = reasoningEl ? reasoningEl.querySelectorAll('mark.search-highlight').length : -1;
            const marksInDownload = downloadEl ? downloadEl.querySelectorAll('mark.search-highlight').length : -1;
            const hrefWhileHighlighted = mdLink ? mdLink.getAttribute('href') : null;
            const linkTextWhileHighlighted = mdLink ? mdLink.textContent : null;

            // Verify nested .download-links-container, <script>, and <style> inside .markdown-body are skipped too
            const mdBody = msgEl.querySelector('.markdown-body');
            const nestedDl = document.createElement('div');
            nestedDl.className = 'download-links-container';
            nestedDl.textContent = 'Apfel nested download';
            mdBody.appendChild(nestedDl);
            const scriptEl = document.createElement('script');
            scriptEl.textContent = 'const x = "Apfel script";';
            mdBody.appendChild(scriptEl);
            const styleEl = document.createElement('style');
            styleEl.textContent = '/* Apfel style */';
            mdBody.appendChild(styleEl);

            const thirdMarks = highlightMatchesInMessage(msgEl, 'apfel');
            const marksInNestedDl = nestedDl.querySelectorAll('mark.search-highlight').length;
            const marksInScript = scriptEl.querySelectorAll('mark.search-highlight').length;
            const marksInStyle = styleEl.querySelectorAll('mark.search-highlight').length;

            // Also verify .message.streaming is skipped
            const streamingMsg = document.createElement('div');
            streamingMsg.className = 'message ai-message streaming';
            streamingMsg.innerHTML = '<div class="message-bubble"><div class="markdown-body"><p>Apfel streaming</p></div></div>';
            container.appendChild(streamingMsg);
            const streamingMarks = highlightMatchesInMessage(streamingMsg, 'apfel');

            // Clear all highlights in container
            clearHighlightsInContainer(container);
            const remainingMarks = container.querySelectorAll('mark.search-highlight').length;
            const hrefAfterClear = mdLink ? mdLink.getAttribute('href') : null;
            const linkTextAfterClear = mdLink ? mdLink.textContent : null;
            const linkChildNodesAfterClear = mdLink ? mdLink.childNodes.length : -1;
            const firstParagraph = msgEl.querySelector('.markdown-body p');
            const consecutiveTextNodes = (() => {
                if (!firstParagraph) return -1;
                let count = 0;
                for (let i = 1; i < firstParagraph.childNodes.length; i++) {
                    if (
                        firstParagraph.childNodes[i].nodeType === Node.TEXT_NODE &&
                        firstParagraph.childNodes[i - 1].nodeType === Node.TEXT_NODE
                    ) {
                        count++;
                    }
                }
                return count;
            })();

            return {
                hasReasoning: Boolean(reasoningEl),
                hasDownload: Boolean(downloadEl),
                firstPassCount,
                secondPassCount,
                thirdPassCount: thirdMarks.length,
                markTexts,
                marksInReasoning,
                marksInDownload,
                marksInNestedDl,
                marksInScript,
                marksInStyle,
                streamingMarksCount: streamingMarks.length,
                hrefWhileHighlighted,
                linkTextWhileHighlighted,
                remainingMarks,
                hrefAfterClear,
                linkTextAfterClear,
                linkChildNodesAfterClear,
                consecutiveTextNodes,
            };
        }""")

        assert result["hasReasoning"] is True
        assert result["hasDownload"] is True
        assert result["firstPassCount"] == 3
        assert result["secondPassCount"] == 3
        assert result["thirdPassCount"] == 3
        assert result["markTexts"] == ["Apfel", "Apfel", "Apfel"]
        assert result["marksInReasoning"] == 0
        assert result["marksInDownload"] == 0
        assert result["marksInNestedDl"] == 0
        assert result["marksInScript"] == 0
        assert result["marksInStyle"] == 0
        assert result["streamingMarksCount"] == 0
        assert result["hrefWhileHighlighted"] == "https://example.com"
        assert result["linkTextWhileHighlighted"] == "Apfel Link"
        assert result["remainingMarks"] == 0
        assert result["hrefAfterClear"] == "https://example.com"
        assert result["linkTextAfterClear"] == "Apfel Link"
        assert result["linkChildNodesAfterClear"] == 1
        assert result["consecutiveTextNodes"] == 0

        await browser.close()


@pytest.mark.asyncio
async def test_chat_search_controller_navigation_reconciliation_and_lifecycle_e2e():
    """Verify initChatSearch handles open/close/toggle/reset/setEnabled, keyboard nav, wrap-around, renderMessagesUpTo, reconciliation, prepend, streaming skip, and Ctrl+F passthrough."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        history = _build_history(25)
        history[0]["text"] = "Orchid at index zero."
        # Unrendered message with <thought> block and Markdown link URL excluded by both extractSearchableText and DOM
        # (raw text contains "orchid" 6 times; both searchable text and rendered DOM yield 4 matches):
        history[2] = {
            "text": "<thought>Orchid secret</thought>\n\nOrchid one and https://orchid.example/orchid and [Orchid label](https://orchid.example/hidden)",
            "is_user": False,
            "image_urls": [],
            "timestamp": "2026-01-01T00:02:00Z",
        }
        history[3] = {
            "text": "Orchid older hit",
            "is_user": True,
            "image_urls": [],
            "timestamp": "2026-01-01T00:03:00Z",
        }
        history[22] = {
            "text": "Orchid recent hit",
            "is_user": True,
            "image_urls": [],
            "timestamp": "2026-01-01T00:22:00Z",
        }
        history[24] = {
            "text": "Orchid newest hit",
            "is_user": False,
            "image_urls": [],
            "timestamp": "2026-01-01T00:24:00Z",
        }

        await _setup_session_page(page, "sess-search-ctrl", history)

        result = await page.evaluate("""async () => {
            const { initChatSearch } = await import('/static/js/components/search_bar.js');
            const chatView = await import('/static/js/components/chat_view.js');
            const { state } = await import('/static/js/state.js');

            const controller = initChatSearch();
            const toggleBtn = document.getElementById('chat-search-toggle-btn');
            const searchBar = document.getElementById('chat-search-bar');
            const input = document.getElementById('chat-search-input');
            const countEl = document.getElementById('chat-search-count');
            const prevBtn = document.getElementById('chat-search-prev-btn');
            const nextBtn = document.getElementById('chat-search-next-btn');

            const getActiveInfo = () => {
                const active = document.querySelector('#chat-container mark.search-highlight.active');
                if (!active) return null;
                const msg = active.closest('.message');
                const marksInMsg = Array.from(msg.querySelectorAll('mark.search-highlight'));
                return {
                    historyIndex: msg.dataset.historyIndex,
                    occurrence: marksInMsg.indexOf(active),
                    text: active.textContent,
                    totalActive: document.querySelectorAll('#chat-container mark.search-highlight.active').length,
                };
            };

            // Open via toggle button
            toggleBtn.click();
            const openedViaToggle = controller.isOpen() && searchBar.style.display !== 'none' && searchBar.classList.contains('open') && toggleBtn.classList.contains('active') && document.activeElement === input;

            // Ctrl+F must NOT be intercepted
            const ctrlFEvent = new KeyboardEvent('keydown', { key: 'f', ctrlKey: true, cancelable: true, bubbles: true });
            document.dispatchEvent(ctrlFEvent);
            const ctrlFDefaultPrevented = ctrlFEvent.defaultPrevented;

            // Add a streaming message containing 'Orchid' to verify it is skipped
            const streamMsg = document.createElement('div');
            streamMsg.className = 'message ai-message streaming';
            streamMsg.dataset.historyIndex = '25';
            streamMsg.innerHTML = '<div class="message-bubble"><div class="markdown-body"><p>Orchid streaming</p></div></div>';
            document.getElementById('chat-container').appendChild(streamMsg);

            // Set query and press Enter to flush debounce immediately
            input.value = 'orchid';
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, bubbles: true }));

            const initialCountText = countEl.textContent;
            const initialActive = getActiveInfo();
            const streamingMarksAfterSearch = streamMsg.querySelectorAll('mark.search-highlight').length;

            // Next (Enter / ArrowDown) wraps from newest to oldest (index 0)
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', cancelable: true, bubbles: true }));
            const wrappedToOldest = {
                count: countEl.textContent,
                active: getActiveInfo(),
                startIndex: state.currentRenderStartIndex,
            };

            // Next moves forward to index 2 (first occurrence)
            nextBtn.click();
            const atIndex2First = {
                count: countEl.textContent,
                active: getActiveInfo(),
            };

            // Verify reconcileAfterHistoryMutation preserves active match and focus
            const prevFocused = document.activeElement;
            controller.reconcileAfterHistoryMutation();
            const activeAfterReconcile = getActiveInfo();
            const focusUnchangedAfterReconcile = document.activeElement === prevFocused;

            // Test Escape closes bar and clears highlights
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true, bubbles: true }));
            const closedViaEsc = !controller.isOpen() && searchBar.style.display === 'none' && !searchBar.classList.contains('open') && !toggleBtn.classList.contains('active') && document.querySelectorAll('#chat-container mark.search-highlight').length === 0 && input.value === '';

            // Test setEnabled(false) closes bar and disables toggle button
            controller.open();
            controller.setEnabled(false);
            const disabledClosed = !controller.isOpen() && toggleBtn.disabled === true;
            controller.setEnabled(true);
            const reEnabled = toggleBtn.disabled === false;

            // Test reset()
            controller.open();
            input.value = 'orchid';
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, bubbles: true }));
            prevBtn.click();
            const beforeResetActive = getActiveInfo();
            controller.reset();
            const afterReset = {
                isOpen: controller.isOpen(),
                marks: document.querySelectorAll('#chat-container mark.search-highlight').length,
                inputValue: input.value,
                countText: countEl.textContent,
            };

            return {
                openedViaToggle,
                ctrlFDefaultPrevented,
                initialCountText,
                initialActive,
                streamingMarksAfterSearch,
                wrappedToOldest,
                atIndex2First,
                activeAfterReconcile,
                focusUnchangedAfterReconcile,
                closedViaEsc,
                disabledClosed,
                reEnabled,
                beforeResetActive,
                afterReset,
            };
        }""")

        assert result["openedViaToggle"] is True
        assert result["ctrlFDefaultPrevented"] is False
        assert result["streamingMarksAfterSearch"] == 0
        assert result["initialActive"]["historyIndex"] == "24"
        assert result["initialActive"]["totalActive"] == 1
        assert result["wrappedToOldest"]["active"]["historyIndex"] == "0"
        assert result["wrappedToOldest"]["startIndex"] == 0
        assert result["atIndex2First"]["active"]["historyIndex"] == "2"
        assert result["atIndex2First"]["active"]["occurrence"] == 0
        # After index 2 is rendered into DOM, count must match exact total DOM marks (no drift!)
        # Index 0: 1 ("Orchid")
        # Index 2: 4 ("Orchid one", "orchid" in URL domain, "orchid" in URL path, "Orchid label" — note hidden URL in markdown link is NOT in DOM!)
        # Index 3: 1 ("Orchid")
        # Index 22: 1 ("Orchid")
        # Index 24: 1 ("Orchid")
        # Total = 8
        assert result["atIndex2First"]["count"] == "2 / 8"
        assert result["activeAfterReconcile"]["historyIndex"] == "2"
        assert result["focusUnchangedAfterReconcile"] is True
        assert result["closedViaEsc"] is True
        assert result["disabledClosed"] is True
        assert result["reEnabled"] is True
        assert result["beforeResetActive"]["historyIndex"] == "22"
        assert result["afterReset"] == {"isOpen": False, "marks": 0, "inputValue": "", "countText": "0 / 0"}

        await browser.close()


@pytest.mark.asyncio
async def test_chat_search_prepend_callback_preserves_active_mark_e2e():
    """Verify manual prepend (onMessagesPrepended) highlights newly prepended messages and keeps active mark anchored."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        history = _build_history(25)
        history[2] = {
            "text": "Kaffee im alten Verlauf und noch ein Kaffee.",
            "is_user": False,
            "image_urls": [],
            "timestamp": "2026-01-01T00:02:00Z",
        }
        history[23] = {
            "text": "Kaffee heute",
            "is_user": True,
            "image_urls": [],
            "timestamp": "2026-01-01T00:23:00Z",
        }

        await _setup_session_page(page, "sess-search-prepend", history)

        result = await page.evaluate("""async () => {
            const { initChatSearch } = await import('/static/js/components/search_bar.js');
            const chatView = await import('/static/js/components/chat_view.js');

            const controller = initChatSearch();
            controller.open();
            const input = document.getElementById('chat-search-input');
            const countEl = document.getElementById('chat-search-count');

            input.value = 'kaffee';
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, bubbles: true }));

            // Initially anchored on index 23 (newest match: 3 / 3)
            const beforeCount = countEl.textContent;
            const beforeActiveMsg = document.querySelector('#chat-container mark.search-highlight.active')?.closest('.message')?.dataset.historyIndex;

            // Simulate manual scroll-up prepend loading indices 0..4
            chatView.renderMessagesUpTo(0);

            const afterCount = countEl.textContent;
            const afterActiveMsg = document.querySelector('#chat-container mark.search-highlight.active')?.closest('.message')?.dataset.historyIndex;
            const index2Marks = document.querySelectorAll('#chat-container .message[data-history-index="2"] mark.search-highlight').length;

            controller.reset();
            return { beforeCount, beforeActiveMsg, afterCount, afterActiveMsg, index2Marks };
        }""")

        assert result["beforeCount"] == "3 / 3"
        assert result["beforeActiveMsg"] == "23"
        assert result["afterCount"] == "3 / 3"
        assert result["afterActiveMsg"] == "23"
        assert result["index2Marks"] == 2

        await browser.close()


@pytest.mark.asyncio
async def test_chat_search_reconciles_presearch_dom_count_drift_e2e():
    """Verify reconciliation overrides pre-search estimates when DOM <mark> counts genuinely diverge (e.g. **Or**chid split across <strong>)."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        # Pre-search via extractSearchableText strips ** markers -> "Orchid plain and Orchid split" (2 matches),
        # while marked.parse renders "Orchid plain and <strong>Or</strong>chid split" -> only 1 DOM <mark>.
        drift_text = "Orchid plain and **Or**chid split"

        # Part 1: manual prepend path (onMessagesPrepended) preserves active anchor on index 23 while dropping total 3 -> 2
        history = _build_history(25)
        history[2] = {
            "text": drift_text,
            "is_user": False,
            "image_urls": [],
            "timestamp": "2026-01-01T00:02:00Z",
        }
        history[23] = {
            "text": "Orchid newest",
            "is_user": True,
            "image_urls": [],
            "timestamp": "2026-01-01T00:23:00Z",
        }
        await _setup_session_page(page, "sess-search-drift-prepend", history)

        prepend_result = await page.evaluate("""async () => {
            const { initChatSearch } = await import('/static/js/components/search_bar.js');
            const chatView = await import('/static/js/components/chat_view.js');

            const controller = initChatSearch();
            controller.open();
            const input = document.getElementById('chat-search-input');
            const countEl = document.getElementById('chat-search-count');

            input.value = 'orchid';
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, bubbles: true }));

            const beforeCount = countEl.textContent;
            const beforeActiveMsg = document.querySelector('#chat-container mark.search-highlight.active')?.closest('.message')?.dataset.historyIndex;

            chatView.renderMessagesUpTo(0);

            const afterCount = countEl.textContent;
            const activeMarks = document.querySelectorAll('#chat-container mark.search-highlight.active');
            const afterActiveMsg = activeMarks[0]?.closest('.message')?.dataset.historyIndex;
            const index2Marks = document.querySelectorAll('#chat-container .message[data-history-index="2"] mark.search-highlight').length;

            controller.reset();
            return { beforeCount, beforeActiveMsg, afterCount, afterActiveMsg, activeMarkCount: activeMarks.length, index2Marks };
        }""")

        assert prepend_result["beforeCount"] == "3 / 3"
        assert prepend_result["beforeActiveMsg"] == "23"
        assert prepend_result["index2Marks"] == 1
        assert prepend_result["afterCount"] == "2 / 2"
        assert prepend_result["afterActiveMsg"] == "23"
        assert prepend_result["activeMarkCount"] == 1

        # Part 2: jump-triggered render path (jumping to estimated occ=1 of unrendered index 2 clamps to DOM occ=0)
        page2 = await browser.new_page()
        await _setup_session_page(page2, "sess-search-drift-jump", history)

        jump_result = await page2.evaluate("""async () => {
            const { initChatSearch } = await import('/static/js/components/search_bar.js');

            const controller = initChatSearch();
            controller.open();
            const input = document.getElementById('chat-search-input');
            const countEl = document.getElementById('chat-search-count');

            input.value = 'orchid';
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, bubbles: true }));

            const beforeCount = countEl.textContent;

            // ArrowUp steps from index 23 (3 / 3) to estimated index 2 occurrence 1 (2 / 3),
            // which renders index 2, reveals only 1 DOM mark, drops total 3 -> 2, and clamps anchor to occ 0 (1 / 2).
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', cancelable: true, bubbles: true }));

            const activeMarks = document.querySelectorAll('#chat-container mark.search-highlight.active');
            const msg = activeMarks[0]?.closest('.message');
            const marksInMsg = msg ? Array.from(msg.querySelectorAll('mark.search-highlight')) : [];

            const res = {
                beforeCount,
                afterCount: countEl.textContent,
                activeMarkCount: activeMarks.length,
                activeHistoryIndex: msg?.dataset.historyIndex,
                activeOccurrence: marksInMsg.indexOf(activeMarks[0]),
                index2Marks: marksInMsg.length,
            };
            controller.reset();
            return res;
        }""")

        assert jump_result["beforeCount"] == "3 / 3"
        assert jump_result["index2Marks"] == 1
        assert jump_result["afterCount"] == "1 / 2"
        assert jump_result["activeMarkCount"] == 1
        assert jump_result["activeHistoryIndex"] == "2"
        assert jump_result["activeOccurrence"] == 0

        await browser.close()


@pytest.mark.asyncio
async def test_search_toggle_navigate_arrows_and_wraparound_e2e():
    """Verify full app wiring: toggle opens & focuses, 4 hits across 3 msgs start at 4/4, arrows/Enter/Shift+Enter wrap, Esc clears."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        history = [
            {
                "text": "Planung: Apfelsaft kaufen",
                "is_user": True,
                "image_urls": [],
                "timestamp": "2026-01-01T10:00:00Z",
            },
            {
                "text": "Bitte zweimal Apfelsaft und noch ein Apfelsaft holen",
                "is_user": False,
                "image_urls": [],
                "timestamp": "2026-01-01T10:01:00Z",
            },
            {
                "text": "Letzter Apfelsaft Eintrag",
                "is_user": True,
                "image_urls": [],
                "timestamp": "2026-01-01T10:02:00Z",
            },
        ]
        await _setup_session_page(page, "sess-search-nav", history)

        toggle_btn = page.locator("#chat-search-toggle-btn")
        search_bar = page.locator("#chat-search-bar")
        search_input = page.locator("#chat-search-input")
        count_el = page.locator("#chat-search-count")
        prev_btn = page.locator("#chat-search-prev-btn")

        await toggle_btn.click()
        await expect(search_bar).to_be_visible()
        await expect(search_input).to_be_focused()

        await search_input.fill("apfelsaft")
        await expect(count_el).to_have_text("4 / 4")

        async def active_info():
            return await page.evaluate("""() => {
                const active = document.querySelectorAll('#chat-container mark.search-highlight.active');
                if (active.length !== 1) return { count: active.length };
                const msg = active[0].closest('.message');
                const marksInMsg = Array.from(msg.querySelectorAll('mark.search-highlight'));
                return {
                    count: active.length,
                    historyIndex: msg.dataset.historyIndex,
                    occurrence: marksInMsg.indexOf(active[0]),
                    text: active[0].textContent,
                };
            }""")

        assert await active_info() == {"count": 1, "historyIndex": "2", "occurrence": 0, "text": "Apfelsaft"}

        await prev_btn.click()
        await expect(count_el).to_have_text("3 / 4")
        assert await active_info() == {"count": 1, "historyIndex": "1", "occurrence": 1, "text": "Apfelsaft"}

        await search_input.press("ArrowUp")
        await expect(count_el).to_have_text("2 / 4")
        assert await active_info() == {"count": 1, "historyIndex": "1", "occurrence": 0, "text": "Apfelsaft"}

        await search_input.press("Shift+Enter")
        await expect(count_el).to_have_text("1 / 4")
        assert await active_info() == {"count": 1, "historyIndex": "0", "occurrence": 0, "text": "Apfelsaft"}

        await search_input.press("ArrowUp")
        await expect(count_el).to_have_text("4 / 4")
        assert await active_info() == {"count": 1, "historyIndex": "2", "occurrence": 0, "text": "Apfelsaft"}

        await search_input.press("Enter")
        await expect(count_el).to_have_text("1 / 4")
        assert await active_info() == {"count": 1, "historyIndex": "0", "occurrence": 0, "text": "Apfelsaft"}

        await search_input.press("ArrowDown")
        await expect(count_el).to_have_text("2 / 4")
        assert await active_info() == {"count": 1, "historyIndex": "1", "occurrence": 0, "text": "Apfelsaft"}

        await search_input.press("Escape")
        await expect(search_bar).to_be_hidden()
        remaining_marks = await page.locator("#chat-container mark.search-highlight").count()
        assert remaining_marks == 0

        await browser.close()


@pytest.mark.asyncio
async def test_search_lazy_renders_older_messages_on_demand_e2e():
    """Verify Option 1: pre-search counts unrendered hits without rendering them until navigated to."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        history = _build_history(35)
        history[1]["text"] = "Unrendered Frühstück im älteren Verlauf."
        history[33]["text"] = "Rendered Frühstück heute Morgen."
        await _setup_session_page(page, "sess-search-lazy", history)

        assert await page.locator("#chat-container .message").count() == 20

        await page.locator("#chat-search-toggle-btn").click()
        search_input = page.locator("#chat-search-input")
        count_el = page.locator("#chat-search-count")

        await search_input.fill("frühstück")
        await expect(count_el).to_have_text("2 / 2")
        # Must NOT eagerly render older batches
        assert await page.locator("#chat-container .message").count() == 20
        assert await page.locator('#chat-container .message[data-history-index="1"]').count() == 0

        await page.locator("#chat-search-prev-btn").click()
        await expect(count_el).to_have_text("1 / 2")
        target_msg = page.locator('#chat-container .message[data-history-index="1"]')
        await expect(target_msg).to_be_attached()
        active_in_msg1 = target_msg.locator("mark.search-highlight.active")
        await expect(active_in_msg1).to_have_count(1)
        await expect(active_in_msg1).to_have_text("Frühstück")

        await browser.close()


@pytest.mark.asyncio
async def test_search_excludes_ai_reasoning_and_ignores_ctrl_f_e2e():
    """Verify thought blocks are excluded from search and Ctrl+F / Meta+F are never intercepted."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        history = [
            {
                "text": "<thought>Geheimwort</thought>\n\nSichtbare Antwort ohne dieses Wort.",
                "is_user": False,
                "image_urls": [],
                "timestamp": "2026-01-01T10:00:00Z",
            },
            {
                "text": "Hier steht Klartext sichtbar.",
                "is_user": True,
                "image_urls": [],
                "timestamp": "2026-01-01T10:01:00Z",
            },
        ]
        await _setup_session_page(page, "sess-search-reasoning", history)

        search_bar = page.locator("#chat-search-bar")
        search_input = page.locator("#chat-search-input")
        count_el = page.locator("#chat-search-count")

        # Ctrl+F and Meta+F must NOT open the bar or preventDefault
        prevented = await page.evaluate("""() => {
            const ctrlF = new KeyboardEvent('keydown', { key: 'f', ctrlKey: true, cancelable: true, bubbles: true });
            const metaF = new KeyboardEvent('keydown', { key: 'f', metaKey: true, cancelable: true, bubbles: true });
            document.dispatchEvent(ctrlF);
            document.dispatchEvent(metaF);
            return { ctrlF: ctrlF.defaultPrevented, metaF: metaF.defaultPrevented };
        }""")
        assert prevented == {"ctrlF": False, "metaF": False}
        await page.keyboard.press("Control+f")
        await expect(search_bar).to_be_hidden()
        await page.keyboard.press("Meta+f")
        await expect(search_bar).to_be_hidden()

        await page.locator("#chat-search-toggle-btn").click()
        await expect(search_bar).to_be_visible()

        await search_input.fill("Geheimwort")
        await expect(count_el).to_have_text("0 / 0")
        assert await page.locator("#chat-container mark.search-highlight").count() == 0

        await search_input.fill("Klartext")
        await expect(count_el).to_have_text("1 / 1")
        await expect(page.locator("#chat-container mark.search-highlight.active")).to_have_text("Klartext")

        await browser.close()


@pytest.mark.asyncio
async def test_search_resets_on_session_switch_and_handles_whitespace_e2e():
    """Verify whitespace query gives 0 / 0 with no marks, and switching sessions resets and closes search."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        sessions = [
            {"id": "sess-switch-1", "title": "Erster Chat", "created_at": "2026-01-01T00:00:00Z"},
            {"id": "sess-switch-2", "title": "Zweiter Chat", "created_at": "2026-01-01T00:01:00Z"},
        ]
        histories = {
            "sess-switch-1": [
                {"text": "Banane im ersten Chat", "is_user": True, "image_urls": [], "timestamp": "2026-01-01T10:00:00Z"},
            ],
            "sess-switch-2": [
                {"text": "Mango im zweiten Chat", "is_user": True, "image_urls": [], "timestamp": "2026-01-01T10:02:00Z"},
            ],
        }

        await page.route("**/api/auth/status", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"authenticated": true, "username": "testuser"}',
        ))
        await page.route("**/api/sessions", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(sessions),
        ))
        await page.route("**/api/sessions/*/settings", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"prompt": ""}',
        ))
        for sid, hist in histories.items():
            await page.route(f"**/api/sessions/{sid}/history", lambda route, _req, h=hist: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(h),
            ))

        await page.goto(f"http://127.0.0.1:{SERVER_PORT}")
        await page.evaluate("""() => {
            const modal = document.getElementById('auth-modal');
            if (modal) modal.remove();
        }""")
        await expect(page.locator("#chat-container .message")).to_contain_text(["Banane im ersten Chat"])

        search_bar = page.locator("#chat-search-bar")
        search_input = page.locator("#chat-search-input")
        count_el = page.locator("#chat-search-count")

        await page.locator("#chat-search-toggle-btn").click()
        await expect(search_bar).to_be_visible()

        await search_input.fill("   ")
        await expect(count_el).to_have_text("0 / 0")
        assert await page.locator("#chat-container mark.search-highlight").count() == 0

        await search_input.fill("Banane")
        await expect(count_el).to_have_text("1 / 1")
        assert await page.locator("#chat-container mark.search-highlight").count() == 1

        # Switch to second session in sidebar
        await page.locator(".session-item", has_text="Zweiter Chat").click()
        await expect(page.locator("#chat-container .message")).to_contain_text(["Mango im zweiten Chat"])

        await expect(search_bar).to_be_hidden()
        await expect(search_input).to_have_value("")
        assert await page.locator("#chat-container mark.search-highlight").count() == 0
        await expect(page.locator("#chat-search-toggle-btn")).to_be_enabled()

        await browser.close()


@pytest.mark.asyncio
async def test_search_queued_removal_keeps_history_indices_and_streaming_safe_e2e():
    """Verify queued removal re-syncs data-history-index and streaming messages are skipped until finalized."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        session_id = "sess-search-queued-stream"
        history = [
            {
                "id": "m-0",
                "text": "Erster Eintrag mit Zielwort",
                "is_user": True,
                "image_urls": [],
                "timestamp": "2026-01-01T10:00:00Z",
            },
            {
                "id": "m-queued",
                "text": "Wartende Nachricht",
                "is_user": True,
                "status": "queued",
                "image_urls": [],
                "timestamp": "2026-01-01T10:01:00Z",
            },
            {
                "id": "m-2",
                "text": "Folgenachricht mit Zielwort",
                "is_user": False,
                "image_urls": [],
                "timestamp": "2026-01-01T10:02:00Z",
            },
            {
                "id": "m-3",
                "text": "Letzter Eintrag mit Zielwort",
                "is_user": True,
                "image_urls": [],
                "timestamp": "2026-01-01T10:03:00Z",
            },
        ]

        await page.add_init_script("""
            const __nativeFetch = window.fetch.bind(window);
            window.__releaseStream = null;
            window.fetch = (url, opts) => {
                if (typeof url === 'string' && url.includes('/chat')) {
                    const encoder = new TextEncoder();
                    const stream = new ReadableStream({
                        start(controller) {
                            controller.enqueue(encoder.encode('data: {"type":"delta","text":"Antwort Zielwort streaming"}\\n\\n'));
                            window.__releaseStream = () => {
                                controller.enqueue(encoder.encode('data: {"type":"done","reply":"Antwort Zielwort final","timestamp":"2026-01-01T10:05:00Z"}\\n\\n'));
                                controller.close();
                            };
                        }
                    });
                    return Promise.resolve(new Response(stream, {
                        status: 200,
                        headers: { 'content-type': 'text/event-stream' }
                    }));
                }
                return __nativeFetch(url, opts);
            };
        """)
        await page.route(f"**/api/sessions/{session_id}/status", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"is_processing": false, "has_icon": true, "is_generating_icon": false}',
        ))
        await _setup_session_page(page, session_id, history)
        await page.route(f"**/api/sessions/{session_id}/queue/m-queued", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"success": true}',
        ))

        search_input = page.locator("#chat-search-input")
        count_el = page.locator("#chat-search-count")

        await page.locator("#chat-search-toggle-btn").click()
        await search_input.fill("zielwort")
        await expect(count_el).to_have_text("3 / 3")

        # Navigate back so m-2 (index 2) is active while a later match m-3 (index 3) still exists
        await page.locator("#chat-search-prev-btn").click()
        await expect(count_el).to_have_text("2 / 3")
        await expect(page.locator('.message[data-message-id="m-2"] mark.search-highlight.active')).to_have_text("Zielwort")

        # Remove queued message at index 1 via real UI button
        await page.locator('.message[data-message-id="m-queued"] .remove-queued-btn').click()
        await expect(page.locator('.message[data-message-id="m-queued"]')).to_have_count(0)

        # Message m-2 must shift 2 -> 1, m-3 must shift 3 -> 2, and active highlight must stay on m-2 (not jump to m-3)
        shifted_msg = page.locator('.message[data-message-id="m-2"]')
        later_msg = page.locator('.message[data-message-id="m-3"]')
        await expect(shifted_msg).to_have_attribute("data-history-index", "1")
        await expect(later_msg).to_have_attribute("data-history-index", "2")
        await expect(count_el).to_have_text("2 / 3")
        await expect(shifted_msg.locator("mark.search-highlight.active")).to_have_text("Zielwort")
        await expect(later_msg.locator("mark.search-highlight.active")).to_have_count(0)

        # Verify navigating to previous hit selects index 0 cleanly
        await page.locator("#chat-search-prev-btn").click()
        await expect(count_el).to_have_text("1 / 3")
        await expect(page.locator('.message[data-message-id="m-0"] mark.search-highlight.active')).to_have_text("Zielwort")

        # Now send a message whose SSE stream pauses while .message.streaming contains "Zielwort"
        await page.route(f"**/api/sessions/{session_id}/status", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"is_processing": true}',
        ))

        await page.locator("#message-input").fill("Neue Frage mit Zielwort")
        await page.locator("#send-btn").click()

        streaming_msg = page.locator("#chat-container .message.streaming")
        await expect(streaming_msg).to_be_visible()
        await expect(streaming_msg).to_contain_text("Antwort Zielwort streaming")

        # Explicitly re-run search while streaming: streaming message must have 0 <mark> elements
        await search_input.fill("")
        await search_input.fill("zielwort")
        # 4 matches: index 0, index 1 (shifted m-2), index 2 (shifted m-3), index 3 (newly pushed user message)
        await expect(count_el).to_have_text("4 / 4")
        assert await streaming_msg.locator("mark.search-highlight").count() == 0

        # Finish stream: finalized AI message gets data-history-index="4" and is highlighted
        # Active anchor stays preserved on match 4 / 5 (user message at index 3) while total updates to 5
        await page.evaluate("() => window.__releaseStream()")
        await expect(page.locator("#chat-container .message.streaming")).to_have_count(0)
        ai_final = page.locator('#chat-container .message[data-history-index="4"]')
        await expect(ai_final).to_be_attached()
        await expect(ai_final).to_contain_text("Antwort Zielwort final")
        await expect(count_el).to_have_text("4 / 5")
        await expect(ai_final.locator("mark.search-highlight")).to_have_count(1)
        await search_input.press("ArrowDown")
        await expect(count_el).to_have_text("5 / 5")
        await expect(ai_final.locator("mark.search-highlight.active")).to_have_text("Zielwort")

        await browser.close()


@pytest.mark.asyncio
async def test_search_resets_on_new_chat_e2e():
    """Verify clicking #new-chat-btn resets and closes search even though setCurrentSessionId runs before loadSessions."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        sessions = [
            {"id": "sess-existing", "title": "Bestehender Chat", "created_at": "2026-01-01T00:00:00Z"},
        ]

        async def handle_sessions(route):
            if route.request.method == "POST":
                new_sess = {"id": "sess-new", "title": "Neuer Chat", "created_at": "2026-01-01T00:05:00Z"}
                sessions.insert(0, new_sess)
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(new_sess),
                )
            else:
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(sessions),
                )

        await page.route("**/api/auth/status", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"authenticated": true, "username": "testuser"}',
        ))
        await page.route("**/api/sessions", handle_sessions)
        await page.route("**/api/sessions/*/settings", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"prompt": ""}',
        ))
        await page.route("**/api/sessions/*/status", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"is_processing": false, "has_icon": true, "is_generating_icon": false}',
        ))
        await page.route("**/api/sessions/sess-existing/history", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps([
                {"text": "Kirsche im alten Chat", "is_user": True, "image_urls": [], "timestamp": "2026-01-01T10:00:00Z"},
            ]),
        ))
        await page.route("**/api/sessions/sess-new/history", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='[]',
        ))

        await page.goto(f"http://127.0.0.1:{SERVER_PORT}")
        await page.evaluate("""() => {
            const modal = document.getElementById('auth-modal');
            if (modal) modal.remove();
        }""")
        await expect(page.locator("#chat-container .message")).to_contain_text(["Kirsche im alten Chat"])

        search_bar = page.locator("#chat-search-bar")
        search_input = page.locator("#chat-search-input")
        count_el = page.locator("#chat-search-count")

        await page.locator("#chat-search-toggle-btn").click()
        await expect(search_bar).to_be_visible()
        await search_input.fill("Kirsche")
        await expect(count_el).to_have_text("1 / 1")

        # Click New Chat button while search is open
        await page.locator("#new-chat-btn").click()
        await expect(page.locator("#initial-greeting")).to_be_visible()

        await expect(search_bar).to_be_hidden()
        await expect(search_input).to_have_value("")
        await expect(count_el).to_have_text("0 / 0")
        assert await page.locator("#chat-container mark.search-highlight").count() == 0
        await expect(page.locator("#chat-search-toggle-btn")).to_be_enabled()

        await browser.close()


@pytest.mark.asyncio
async def test_search_failed_send_clears_history_index_no_collision_on_retry_e2e():
    """Verify HTTP 500 send rollback deletes data-history-index on the failed bubble so retry has no index collision."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        session_id = "sess-search-failed-send"
        history = [
            {
                "id": "m-0",
                "text": "Startnachricht ohne Treffer",
                "is_user": True,
                "image_urls": [],
                "timestamp": "2026-01-01T10:00:00Z",
            },
        ]

        chat_attempts = {"count": 0}

        async def handle_chat(route):
            chat_attempts["count"] += 1
            if chat_attempts["count"] == 1:
                await route.fulfill(
                    status=500,
                    content_type="application/json",
                    body='{"error": "Serverfehler beim ersten Versuch"}',
                )
            else:
                await route.fulfill(
                    status=200,
                    content_type="text/event-stream",
                    body='data: {"type":"done","reply":"OK erhalten","timestamp":"2026-01-01T10:05:00Z"}\n\n',
                )

        await page.route(f"**/api/sessions/{session_id}/status", lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"is_processing": false, "has_icon": true, "is_generating_icon": false}',
        ))
        await page.route(f"**/api/sessions/{session_id}/chat", handle_chat)
        await _setup_session_page(page, session_id, history)

        search_input = page.locator("#chat-search-input")
        count_el = page.locator("#chat-search-count")
        await page.locator("#chat-search-toggle-btn").click()
        await search_input.fill("Fehlerprobe")
        await expect(count_el).to_have_text("0 / 0")

        # First send fails with HTTP 500
        await page.locator("#message-input").fill("Fehlerprobe erster Versuch")
        await page.locator("#send-btn").click()
        await expect(page.locator("#chat-container")).to_contain_text("Serverfehler beim ersten Versuch")

        failed_msg = page.locator("#chat-container .message.user-message", has_text="Fehlerprobe erster Versuch")
        await expect(failed_msg).to_be_visible()
        assert await failed_msg.get_attribute("data-history-index") is None
        await expect(count_el).to_have_text("0 / 0")
        assert await failed_msg.locator("mark.search-highlight").count() == 0

        # Retry succeeds with the same search keyword
        await page.locator("#message-input").fill("Fehlerprobe zweiter Versuch")
        await page.locator("#send-btn").click()
        await expect(page.locator("#chat-container")).to_contain_text("OK erhalten")

        succeeded_msg = page.locator("#chat-container .message.user-message", has_text="Fehlerprobe zweiter Versuch")
        await expect(succeeded_msg).to_have_attribute("data-history-index", "1")
        assert await failed_msg.get_attribute("data-history-index") is None

        indexed_values = await page.evaluate("""() => {
            return Array.from(document.querySelectorAll('#chat-container .message[data-history-index]'))
                .map(el => el.dataset.historyIndex);
        }""")
        assert indexed_values == ["0", "1", "2"]

        # Re-run search and verify only the succeeded message matches (no collision with failed bubble)
        await search_input.fill("")
        await search_input.fill("Fehlerprobe")
        await expect(count_el).to_have_text("1 / 1")
        assert await page.locator("#chat-container mark.search-highlight").count() == 1
        assert await failed_msg.locator("mark.search-highlight").count() == 0
        await expect(succeeded_msg.locator("mark.search-highlight.active")).to_have_text("Fehlerprobe")

        await browser.close()
