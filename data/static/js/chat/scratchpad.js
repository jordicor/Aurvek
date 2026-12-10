/* scratchpad.js — Modular Scratchpad Chat ("Cajon de sastre") frontend controller */

(function () {
    'use strict';

    const SORT_STORAGE_KEY = 'aurvek_scratchpad_sort';
    const SORT_RECENT = 'recent_activity';
    const SORT_CHRONO = 'chronological';
    const PAGE_SIZE = 15;

    const INCOMPATIBLE_PLUS_IDS = [
        'plus-voice-call',
        'plus-native-live',
        'plus-phone-call',
        'plus-multi-ai-section',
    ];

    const state = {
        active: false,
        conversationId: null,
        conversationData: null,
        sort: loadSavedSort(),
        activeThreadId: null,
        detachConfirmPending: false,
        nextCursor: null,
        hasMore: false,
        hasNewer: false,
        loading: false,
        openAbortController: null,
        abortController: null,
        viewGeneration: null,
        threadsById: new Map(),
        processedMessageIds: new Set(),
        savedPlusDisplays: new Map(),
    };

    function t(key, params) {
        if (window.AurvekI18n && typeof window.AurvekI18n.t === 'function') {
            return window.AurvekI18n.t(key, params);
        }
        return key;
    }

    function loadSavedSort() {
        try {
            const saved = localStorage.getItem(SORT_STORAGE_KEY);
            if (saved === SORT_CHRONO || saved === SORT_RECENT) {
                return saved;
            }
        } catch (err) {
            // Ignore storage errors in restricted contexts.
        }
        return SORT_RECENT;
    }

    function saveSort(sort) {
        try {
            localStorage.setItem(SORT_STORAGE_KEY, sort);
        } catch (err) {
            // Ignore storage errors.
        }
    }

    function formatUtcDate(dateStr) {
        if (!dateStr || typeof dateStr !== 'string') {
            return { short: '', full: '' };
        }
        const normalized = dateStr.replace(' ', 'T');
        const parsed = new Date(/[zZ]$|[+-]\d{2}:?\d{2}$/.test(normalized) ? normalized : normalized + 'Z');
        if (Number.isNaN(parsed.getTime())) {
            return { short: dateStr, full: dateStr };
        }
        const locale = window.AurvekI18n?.locale || undefined;
        const now = new Date();
        const sameDay =
            parsed.getFullYear() === now.getFullYear() &&
            parsed.getMonth() === now.getMonth() &&
            parsed.getDate() === now.getDate();
        const short = sameDay
            ? parsed.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit', hour12: false })
            : parsed.toLocaleDateString(locale, { month: 'short', day: 'numeric' }) +
              ' ' +
              parsed.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit', hour12: false });
        const full = parsed.toLocaleString(locale, {
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
        });
        return { short, full };
    }

    function extractPlainPreview(rawText) {
        if (!rawText) return '';
        if (typeof rawText !== 'string') return '';
        const trimmed = rawText.trim();
        if (trimmed.startsWith('[')) {
            try {
                const parsed = JSON.parse(trimmed);
                if (Array.isArray(parsed)) {
                    const textParts = parsed
                        .filter((part) => part && part.type === 'text' && typeof part.text === 'string')
                        .map((part) => part.text);
                    if (textParts.length) {
                        return textParts.join(' ').replace(/\s+/g, ' ').trim();
                    }
                }
            } catch (err) {
                // Fall back to plain string normalization.
            }
        }
        return trimmed.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
    }

    function computeThreadPreview(thread) {
        if (!thread) return '';
        if (Array.isArray(thread.messages) && thread.messages.length > 0) {
            for (let i = thread.messages.length - 1; i >= 0; i -= 1) {
                const candidate = extractPlainPreview(thread.messages[i]?.message);
                if (candidate) return candidate;
            }
        }
        return extractPlainPreview(thread.title_preview || '');
    }

    function setComposerPlaceholder() {
        const input = document.getElementById('message-text');
        if (!input || !state.active) return;
        const key = state.activeThreadId !== null
            ? 'chat_ui.scratchpad.reply_placeholder'
            : 'chat_ui.scratchpad.new_question_placeholder';
        if (window.AurvekI18n && typeof window.AurvekI18n.bindAttribute === 'function') {
            window.AurvekI18n.bindAttribute(input, 'placeholder', key);
        } else {
            input.placeholder = t(key);
        }
    }

    function updateSortButtonsUI() {
        const container = document.getElementById('scratchpad-sort-controls');
        if (!container) return;
        container.querySelectorAll('.scratchpad-sort-btn').forEach((btn) => {
            const isCurrent = btn.dataset.scratchpadSort === state.sort;
            btn.classList.toggle('is-active', isCurrent);
            btn.setAttribute('aria-pressed', isCurrent ? 'true' : 'false');
        });
    }

    function updateJumpLatestUI() {
        const wrap = document.getElementById('scratchpad-jump-latest-wrap');
        if (!wrap) return;
        wrap.hidden = !(state.active && state.hasNewer);
    }

    function clearDetachConfirm() {
        if (!state.detachConfirmPending) return;
        state.detachConfirmPending = false;
        const bar = document.getElementById('scratchpad-reply-bar');
        const hint = document.getElementById('scratchpad-detach-hint');
        if (bar) bar.classList.remove('confirm-detach');
        if (hint) hint.hidden = true;
    }

    function updateActiveThreadHighlights() {
        const container = document.getElementById('chat-messages-container');
        if (!container) return;
        container.querySelectorAll('.scratchpad-thread').forEach((el) => {
            const tid = Number.parseInt(el.dataset.threadId, 10);
            el.classList.toggle(
                'scratchpad-thread-active',
                state.activeThreadId !== null && tid === state.activeThreadId
            );
        });
    }

    function updateReplyBarUI(overridePreview) {
        const bar = document.getElementById('scratchpad-reply-bar');
        const badge = document.getElementById('scratchpad-reply-badge');
        const preview = document.getElementById('scratchpad-reply-preview');
        const hint = document.getElementById('scratchpad-detach-hint');
        if (!bar) return;

        if (!state.active || state.activeThreadId === null) {
            bar.hidden = true;
            bar.classList.remove('confirm-detach');
            if (hint) hint.hidden = true;
            setComposerPlaceholder();
            updateActiveThreadHighlights();
            return;
        }

        const cached = state.threadsById.get(state.activeThreadId);
        const snippet = overridePreview !== undefined && overridePreview !== null
            ? extractPlainPreview(overridePreview)
            : (cached?.preview || cached?.title_preview || '');

        if (badge) {
            badge.textContent = t('chat_ui.scratchpad.replying_to', { id: state.activeThreadId });
        }
        if (preview) {
            preview.textContent = snippet;
        }
        bar.hidden = false;
        bar.classList.toggle('confirm-detach', state.detachConfirmPending);
        if (hint) hint.hidden = !state.detachConfirmPending;
        setComposerPlaceholder();
        updateActiveThreadHighlights();
    }

    function anchorThread(threadId, options = {}) {
        const numericId = Number.parseInt(threadId, 10);
        if (!Number.isInteger(numericId) || numericId <= 0) return;
        state.activeThreadId = numericId;
        state.detachConfirmPending = false;
        if (options.previewText) {
            const existing = state.threadsById.get(numericId) || { id: numericId };
            existing.preview = extractPlainPreview(options.previewText);
            state.threadsById.set(numericId, existing);
        }
        updateReplyBarUI(options.previewText);
        if (options.focusComposer) {
            const input = document.getElementById('message-text');
            if (input && !input.disabled) input.focus();
        }
    }

    function detachThread(options = {}) {
        state.activeThreadId = null;
        state.detachConfirmPending = false;
        updateReplyBarUI();
        if (options.focusComposer) {
            const input = document.getElementById('message-text');
            if (input && !input.disabled) input.focus();
        }
    }

    function scrollToAnchoredThread() {
        if (!state.active || state.activeThreadId === null) return;
        const container = document.getElementById('chat-messages-container');
        if (!container) return;
        const el = container.querySelector(`.scratchpad-thread[data-thread-id="${state.activeThreadId}"]`);
        if (!el) return;
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        el.classList.remove('scratchpad-thread-pulse');
        // Force reflow so pulse animation replays on repeated clicks.
        void el.offsetWidth;
        el.classList.add('scratchpad-thread-pulse');
    }

    function hideIncompatibleControls() {
        if (window.multiAiManager && typeof window.multiAiManager.disable === 'function') {
            window.multiAiManager.disable();
        }
        const incognitoControls = document.getElementById('incognito-chat-controls');
        if (incognitoControls) incognitoControls.hidden = true;
        if (window.extensionSelector && typeof window.extensionSelector.hide === 'function') {
            window.extensionSelector.hide();
        }
        const extContainer = document.getElementById('extension-selector-container');
        if (extContainer) extContainer.style.display = 'none';

        INCOMPATIBLE_PLUS_IDS.forEach((id) => {
            const el = document.getElementById(id);
            if (!el) return;
            if (!state.savedPlusDisplays.has(id)) {
                state.savedPlusDisplays.set(id, el.style.display);
            }
            el.style.display = 'none';
        });
    }

    function restoreIncompatibleControls() {
        INCOMPATIBLE_PLUS_IDS.forEach((id) => {
            const el = document.getElementById(id);
            if (!el) return;
            if (state.savedPlusDisplays.has(id)) {
                el.style.display = state.savedPlusDisplays.get(id) || '';
            } else {
                el.style.display = '';
            }
        });
        state.savedPlusDisplays.clear();
    }

    function renderEmptyState(container) {
        container.innerHTML = '';
        const box = document.createElement('div');
        box.className = 'scratchpad-empty-state';
        box.id = 'scratchpad-empty-state';

        const icon = document.createElement('div');
        icon.className = 'scratchpad-empty-icon';
        icon.innerHTML = '<i class="fas fa-bolt-lightning" aria-hidden="true"></i>';

        const title = document.createElement('h5');
        title.className = 'scratchpad-empty-title';
        title.textContent = t('chat_ui.scratchpad.empty_title');

        const body = document.createElement('p');
        body.className = 'scratchpad-empty-body';
        body.textContent = t('chat_ui.scratchpad.empty_body');

        box.append(icon, title, body);
        container.appendChild(box);
    }

    function removeEmptyState() {
        const empty = document.getElementById('scratchpad-empty-state');
        if (empty) empty.remove();
    }

    function buildThreadHeader(threadId, timestampStr) {
        const header = document.createElement('div');
        header.className = 'scratchpad-thread-header';

        const meta = document.createElement('div');
        meta.className = 'scratchpad-thread-meta';

        const badge = document.createElement('span');
        badge.className = 'scratchpad-thread-id-badge';
        badge.textContent = `#${threadId}`;
        meta.appendChild(badge);

        const timeInfo = formatUtcDate(timestampStr);
        if (timeInfo.short) {
            const timeEl = document.createElement('span');
            timeEl.className = 'scratchpad-thread-time';
            timeEl.textContent = timeInfo.short;
            timeEl.title = timeInfo.full;
            meta.appendChild(timeEl);
        }

        const actions = document.createElement('div');
        actions.className = 'scratchpad-thread-actions';

        const replyBtn = document.createElement('button');
        replyBtn.type = 'button';
        replyBtn.className = 'scratchpad-action-btn';
        replyBtn.title = t('chat_ui.scratchpad.reply_thread');
        replyBtn.setAttribute('aria-label', t('chat_ui.scratchpad.reply_thread'));
        replyBtn.innerHTML = '<i class="fas fa-reply" aria-hidden="true"></i>';
        const replyLabel = document.createElement('span');
        replyLabel.textContent = t('chat_ui.scratchpad.reply_thread');
        replyBtn.appendChild(replyLabel);
        replyBtn.addEventListener('click', () => {
            anchorThread(threadId, { focusComposer: true });
        });

        const extractBtn = document.createElement('button');
        extractBtn.type = 'button';
        extractBtn.className = 'scratchpad-action-btn';
        extractBtn.title = t('chat_ui.scratchpad.extract_thread');
        extractBtn.setAttribute('aria-label', t('chat_ui.scratchpad.extract_thread'));
        extractBtn.innerHTML = '<i class="fas fa-arrow-up-right-from-square" aria-hidden="true"></i>';
        const extractLabel = document.createElement('span');
        extractLabel.textContent = t('chat_ui.scratchpad.extract_thread');
        extractBtn.appendChild(extractLabel);
        extractBtn.addEventListener('click', () => {
            extractThread(threadId, extractBtn);
        });

        const deleteBtn = document.createElement('button');
        deleteBtn.type = 'button';
        deleteBtn.className = 'scratchpad-action-btn scratchpad-action-btn-danger';
        deleteBtn.title = t('chat_ui.scratchpad.delete_thread');
        deleteBtn.setAttribute('aria-label', t('chat_ui.scratchpad.delete_thread'));
        deleteBtn.innerHTML = '<i class="fas fa-trash-can" aria-hidden="true"></i>';
        deleteBtn.addEventListener('click', () => {
            deleteThread(threadId, false);
        });

        actions.append(replyBtn, extractBtn, deleteBtn);
        header.append(meta, actions);
        return header;
    }

    function buildExtractedMarkerElement(thread) {
        const wrapper = document.createElement('div');
        wrapper.className = 'scratchpad-thread-extracted';
        wrapper.dataset.threadId = String(thread.id);
        const deleted = Boolean(thread.extracted_target_deleted || !thread.extracted_to_conversation_id);
        if (deleted) {
            wrapper.classList.add('scratchpad-extracted-deleted');
        }

        const main = document.createElement('div');
        main.className = 'scratchpad-extracted-main';

        const icon = document.createElement('i');
        icon.className = deleted
            ? 'fas fa-link-slash scratchpad-extracted-icon'
            : 'fas fa-arrow-up-right-from-square scratchpad-extracted-icon';
        icon.setAttribute('aria-hidden', 'true');
        main.appendChild(icon);

        const displayName = thread.extracted_chat_name || thread.title_preview || t('chat.new_chat');
        if (!deleted) {
            const linkBtn = document.createElement('button');
            linkBtn.type = 'button';
            linkBtn.className = 'scratchpad-extracted-link';
            linkBtn.title = t('chat_ui.scratchpad.open_extracted');
            linkBtn.textContent = t('chat_ui.scratchpad.extracted_to', { name: displayName });
            linkBtn.addEventListener('click', () => {
                if (typeof continueConversation === 'function') {
                    continueConversation(thread.extracted_to_conversation_id, displayName);
                }
            });
            main.appendChild(linkBtn);
        } else {
            const muted = document.createElement('span');
            muted.className = 'scratchpad-extracted-text-muted';
            muted.textContent = t('chat_ui.scratchpad.extracted_deleted', { name: displayName });
            main.appendChild(muted);
        }

        const dismissBtn = document.createElement('button');
        dismissBtn.type = 'button';
        dismissBtn.className = 'scratchpad-extracted-dismiss';
        dismissBtn.title = t('chat_ui.scratchpad.delete_marker');
        dismissBtn.setAttribute('aria-label', t('chat_ui.scratchpad.delete_marker'));
        dismissBtn.innerHTML = '<i class="fas fa-times" aria-hidden="true"></i>';
        dismissBtn.addEventListener('click', () => {
            deleteThread(thread.id, true);
        });

        wrapper.append(main, dismissBtn);
        return wrapper;
    }

    function buildActiveThreadElement(thread) {
        const article = document.createElement('article');
        article.className = 'scratchpad-thread';
        article.dataset.threadId = String(thread.id);
        if (state.activeThreadId === thread.id) {
            article.classList.add('scratchpad-thread-active');
        }

        const headerTs = state.sort === SORT_CHRONO ? thread.created_at : thread.last_activity;
        article.appendChild(buildThreadHeader(thread.id, headerTs));

        const rootBox = document.createElement('div');
        rootBox.className = 'scratchpad-thread-root';

        const repliesBox = document.createElement('div');
        repliesBox.className = 'scratchpad-thread-replies';

        const messages = Array.isArray(thread.messages) ? thread.messages : [];
        let rootEndIndex = 0;
        if (messages.length > 0) {
            rootEndIndex = 1;
            if (messages.length > 1 && messages[0].type === 'user' && messages[1].type === 'bot') {
                rootEndIndex = 2;
            }
        }

        messages.forEach((msg, index) => {
            const target = index < rootEndIndex ? rootBox : repliesBox;
            if (typeof processMessage === 'function') {
                processMessage(msg, target, false, state.processedMessageIds);
            }
        });

        article.append(rootBox, repliesBox);
        return article;
    }

    function buildThreadNode(thread) {
        const cached = {
            ...thread,
            preview: computeThreadPreview(thread),
        };
        state.threadsById.set(thread.id, cached);
        return thread.extracted
            ? buildExtractedMarkerElement(thread)
            : buildActiveThreadElement(thread);
    }

    function insertExtractedConversationCard(conv) {
        if (!conv || !conv.id) return;
        const normalized = {
            ...conv,
            chat_name: conv.chat_name || conv.name || t('chat.chat_id', { id: conv.id }),
        };

        // Avoid duplicating an existing card.
        const existing = document.querySelector(`#sidebar [data-conversation-id="${normalized.id}"]`);
        if (existing) existing.remove();

        if (Number(normalized.folder_id) > 0 && typeof updateSingleConversation === 'function') {
            const dynamicContainer = document.getElementById('dynamic-chats-container');
            const externalContainer = document.getElementById('external-chats-container');
            const element = document.createElement('a');
            updateSingleConversation(element, normalized, externalContainer, dynamicContainer);
            return;
        }

        if (typeof addConversationElement === 'function') {
            addConversationElement(normalized, normalized.chat_name, null, true);
        }
    }

    async function extractThread(threadId, triggerBtn) {
        if (!state.active || !threadId) return;
        if (triggerBtn) triggerBtn.disabled = true;

        try {
            const fetchFn = typeof secureFetch === 'function' ? secureFetch : fetch;
            const response = await fetchFn(`/api/scratchpad/threads/${threadId}/extract`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
            });
            if (!response) return;
            const data = await response.json().catch(() => ({}));

            if (response.status === 409 && data.error_code === 'scratchpad_thread_extracted') {
                if (state.activeThreadId === threadId) detachThread();
                await reloadFeed();
                return;
            }
            if (!response.ok) {
                const msg = data.error || data.detail || t('chat_ui.scratchpad.extract_failed');
                if (window.NotificationModal) {
                    NotificationModal.error(() => t('chat_ui.scratchpad.extract_thread'), String(msg));
                }
                return;
            }

            if (state.activeThreadId === threadId) {
                detachThread();
            }
            if (data.conversation) {
                insertExtractedConversationCard(data.conversation);
            }

            const container = document.getElementById('chat-messages-container');
            const existingEl = container?.querySelector(`[data-thread-id="${threadId}"]`);
            if (existingEl && data.thread) {
                const markerEl = buildThreadNode(data.thread);
                existingEl.replaceWith(markerEl);
            } else {
                await reloadFeed();
            }

            const extractedName = data.conversation?.name || data.thread?.extracted_chat_name || t('chat.new_chat');
            if (window.NotificationModal && typeof NotificationModal.toast === 'function') {
                NotificationModal.toast(
                    t('chat_ui.scratchpad.extracted_toast', { name: extractedName }),
                    'success',
                    3500
                );
            }
        } catch (err) {
            console.error('Scratchpad extract error:', err);
            if (window.NotificationModal) {
                NotificationModal.error(
                    () => t('chat_ui.scratchpad.extract_thread'),
                    () => t('chat_ui.scratchpad.extract_failed')
                );
            }
        } finally {
            if (triggerBtn && triggerBtn.isConnected) {
                triggerBtn.disabled = false;
            }
        }
    }

    function deleteThread(threadId, isMarker) {
        if (!state.active || !threadId) return;
        const titleKey = isMarker
            ? 'chat_ui.scratchpad.delete_marker_confirm_title'
            : 'chat_ui.scratchpad.delete_confirm_title';
        const bodyKey = isMarker
            ? 'chat_ui.scratchpad.delete_marker_confirm_body'
            : 'chat_ui.scratchpad.delete_confirm_body';

        const performDelete = async () => {
            try {
                const fetchFn = typeof secureFetch === 'function' ? secureFetch : fetch;
                const response = await fetchFn(`/api/scratchpad/threads/${threadId}`, {
                    method: 'DELETE',
                });
                if (!response) return;
                if (!response.ok) {
                    const data = await response.json().catch(() => ({}));
                    const msg = data.error || data.detail || t('chat_ui.scratchpad.delete_failed');
                    if (window.NotificationModal) {
                        NotificationModal.error(() => t('chat_ui.scratchpad.delete_thread'), String(msg));
                    }
                    return;
                }

                state.threadsById.delete(threadId);
                if (state.activeThreadId === threadId) {
                    detachThread();
                }
                const container = document.getElementById('chat-messages-container');
                const el = container?.querySelector(`[data-thread-id="${threadId}"]`);
                if (el) el.remove();
                if (container && !container.querySelector('.scratchpad-thread, .scratchpad-thread-extracted')) {
                    renderEmptyState(container);
                }
            } catch (err) {
                console.error('Scratchpad delete error:', err);
                if (window.NotificationModal) {
                    NotificationModal.error(
                        () => t('chat_ui.scratchpad.delete_thread'),
                        () => t('chat_ui.scratchpad.delete_failed')
                    );
                }
            }
        };

        if (window.NotificationModal && typeof NotificationModal.confirm === 'function') {
            NotificationModal.confirm(
                () => t(titleKey),
                () => t(bodyKey),
                performDelete
            );
        } else {
            void performDelete();
        }
    }

    function getSharedViewGeneration() {
        if (typeof getConversationViewGeneration === 'function') {
            return getConversationViewGeneration();
        }
        if (typeof conversationViewGeneration !== 'undefined') {
            return conversationViewGeneration;
        }
        return null;
    }

    function isCurrentSharedViewGeneration(generation) {
        if (typeof isCurrentConversationViewGeneration === 'function') {
            return isCurrentConversationViewGeneration(generation);
        }
        if (typeof conversationViewGeneration !== 'undefined') {
            return conversationViewGeneration === generation;
        }
        return true;
    }

    function isCurrentScratchpadView(viewGeneration) {
        return (
            state.active &&
            state.viewGeneration === viewGeneration &&
            isCurrentSharedViewGeneration(viewGeneration)
        );
    }

    function isCurrentOpenTransition(viewGeneration, openController) {
        return (
            !openController.signal.aborted &&
            state.openAbortController === openController &&
            state.viewGeneration === viewGeneration &&
            isCurrentSharedViewGeneration(viewGeneration)
        );
    }

    function cancelPendingRequest() {
        if (state.openAbortController) {
            state.openAbortController.abort();
            state.openAbortController = null;
        }
        if (state.abortController) {
            state.abortController.abort();
            state.abortController = null;
        }
        state.loading = false;
        state.viewGeneration = null;
    }

    async function loadThreadsPage(options = {}) {
        if (!state.active || state.loading) return null;
        const {
            prepend = false,
            aroundMessageId = null,
            threadId = null,
            viewGeneration = state.viewGeneration,
        } = options;

        if (prepend && (!state.hasMore || !state.nextCursor)) {
            return null;
        }

        if (state.abortController) {
            state.abortController.abort();
        }
        const controller = new AbortController();
        state.abortController = controller;
        state.loading = true;

        const chatWindow = document.getElementById('chat-window');
        const container = document.getElementById('chat-messages-container');

        const params = new URLSearchParams({
            sort: state.sort,
            limit: String(PAGE_SIZE),
        });
        if (prepend && state.nextCursor) {
            params.set('before_sort_ts', String(state.nextCursor.before_sort_ts));
            params.set('before_thread_id', String(state.nextCursor.before_thread_id));
        } else if (aroundMessageId) {
            params.set('around_message_id', String(aroundMessageId));
        } else if (threadId) {
            params.set('thread_id', String(threadId));
        }

        try {
            const fetchFn = typeof secureFetch === 'function' ? secureFetch : fetch;
            const response = await fetchFn(`/api/scratchpad/threads?${params.toString()}`, {
                signal: controller.signal,
            });
            if (!response || controller.signal.aborted || !isCurrentScratchpadView(viewGeneration)) {
                return null;
            }
            if (!response.ok) {
                throw new Error(`Scratchpad threads fetch failed: ${response.status}`);
            }

            const data = await response.json();
            if (controller.signal.aborted || !isCurrentScratchpadView(viewGeneration)) {
                return null;
            }

            state.hasMore = Boolean(data.has_more);
            state.nextCursor = data.next_cursor || null;
            if (!prepend) {
                state.hasNewer = Boolean(data.has_newer);
            }
            updateJumpLatestUI();

            const threads = Array.isArray(data.threads) ? data.threads : [];

            if (!prepend) {
                state.threadsById.clear();
                state.processedMessageIds.clear();
                container.innerHTML = '';
                if (threads.length === 0) {
                    renderEmptyState(container);
                } else {
                    const frag = document.createDocumentFragment();
                    threads.forEach((thread) => frag.appendChild(buildThreadNode(thread)));
                    container.appendChild(frag);
                    if (aroundMessageId) {
                        setTimeout(() => {
                            if (isCurrentScratchpadView(viewGeneration) && typeof highlightAndScrollToMessage === 'function') {
                                highlightAndScrollToMessage(aroundMessageId);
                            }
                        }, 60);
                    } else if (chatWindow) {
                        chatWindow.scrollTop = chatWindow.scrollHeight;
                    }
                }
            } else if (threads.length > 0) {
                const anchor = container.firstElementChild;
                const anchorTop = anchor ? anchor.getBoundingClientRect().top : 0;
                const frag = document.createDocumentFragment();
                threads.forEach((thread) => frag.appendChild(buildThreadNode(thread)));
                container.insertBefore(frag, container.firstChild);
                if (anchor && chatWindow) {
                    const newAnchorTop = anchor.getBoundingClientRect().top;
                    chatWindow.scrollTop += newAnchorTop - anchorTop;
                }
            }

            return data;
        } catch (err) {
            if (err?.name !== 'AbortError' && !controller.signal.aborted && isCurrentScratchpadView(viewGeneration)) {
                console.error('Scratchpad thread load error:', err);
                if (window.NotificationModal && typeof NotificationModal.toast === 'function') {
                    NotificationModal.toast(t('chat_ui.scratchpad.load_error'), 'error');
                }
            }
            return null;
        } finally {
            if (state.abortController === controller) {
                state.loading = false;
                state.abortController = null;
            }
        }
    }

    function setupScratchpadScroll() {
        const chatWindow = document.getElementById('chat-window');
        if (!chatWindow) return;
        const expectedGen = state.viewGeneration;
        chatWindow.onscroll = function () {
            if (!isCurrentScratchpadView(expectedGen)) return;
            if (chatWindow.scrollTop <= 1 && !state.loading && state.hasMore && state.nextCursor) {
                void loadThreadsPage({ prepend: true, viewGeneration: expectedGen });
            }
            if (typeof isNearBottom === 'function') {
                isUserScrolledUp = !isNearBottom(chatWindow);
            }
            if (typeof updateScrollBottomBtn === 'function') {
                updateScrollBottomBtn();
            }
        };
    }

    async function reloadFeed(options = {}) {
        if (!state.active) return;
        detachThread();
        state.nextCursor = null;
        state.hasMore = false;
        state.hasNewer = false;
        updateJumpLatestUI();
        await loadThreadsPage({
            prepend: false,
            aroundMessageId: options.aroundMessageId || null,
            threadId: options.threadId || null,
            viewGeneration: state.viewGeneration,
        });
    }

    async function open(options = {}) {
        if (window.AurvekEmbed || (typeof admin_view !== 'undefined' && admin_view)) {
            return;
        }
        const initialGeneration = getSharedViewGeneration();
        if (typeof window.confirmLeaveCurrentIncognito === 'function') {
            const canLeave = await window.confirmLeaveCurrentIncognito();
            if (!canLeave) return;
            if (initialGeneration !== null && !isCurrentSharedViewGeneration(initialGeneration)) {
                return;
            }
        }

        if (typeof ws !== 'undefined' && ws && ws.readyState === WebSocket.OPEN && typeof stopAudioAndCloseWebSocket === 'function') {
            stopAudioAndCloseWebSocket();
        }
        if (typeof removeOverlay === 'function') {
            removeOverlay();
        }

        const viewGeneration = typeof beginConversationViewTransition === 'function'
            ? beginConversationViewTransition()
            : Date.now();
        if (state.openAbortController) {
            state.openAbortController.abort();
        }
        const openController = new AbortController();
        state.openAbortController = openController;
        state.viewGeneration = viewGeneration;

        try {
            const fetchFn = typeof secureFetch === 'function' ? secureFetch : fetch;
            const response = await fetchFn('/api/scratchpad', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
                signal: openController.signal,
            });
            if (!isCurrentOpenTransition(viewGeneration, openController)) {
                return;
            }
            if (!response || !response.ok) {
                throw new Error(`Scratchpad open failed: ${response ? response.status : 'no response'}`);
            }
            const conv = await response.json();
            if (!isCurrentOpenTransition(viewGeneration, openController)) {
                return;
            }
            if (state.openAbortController === openController) {
                state.openAbortController = null;
            }

            state.active = true;
            state.conversationId = conv.id;
            state.conversationData = conv;
            state.activeThreadId = null;
            state.detachConfirmPending = false;
            state.nextCursor = null;
            state.hasMore = false;
            state.hasNewer = false;

            // Sync shared chat.js globals cleanly.
            currentConversationId = conv.id;
            window.selectedChat = null;
            if (typeof isCurrentConversationEmpty !== 'undefined') {
                isCurrentConversationEmpty = false;
            }
            if (typeof currentChatView !== 'undefined') {
                currentChatView = 'scratchpad';
            }
            if (typeof currentConversationIncognito !== 'undefined') {
                currentConversationIncognito = false;
            }
            if (typeof isCurrentConversationLocked !== 'undefined') {
                isCurrentConversationLocked = false;
            }
            window.applicationConversation = null;
            try {
                localStorage.setItem('activeConversationId', String(conv.id));
            } catch (err) {
                // Ignore storage errors.
            }

            if (window.ChatWarmup && typeof window.ChatWarmup.resetForConversation === 'function') {
                window.ChatWarmup.resetForConversation(null);
            }

            // Sidebar highlight.
            document.querySelectorAll('.list-group-item-action').forEach((item) => {
                item.classList.remove('active-chat', 'previously-active-chat', 'active-bookmarks', 'active-scratchpad');
            });
            const sidebarBtn = document.getElementById('scratchpad-sidebar-btn');
            if (sidebarBtn) sidebarBtn.classList.add('active-scratchpad');

            // Container mode classes.
            document.getElementById('chat-window')?.classList.add('scratchpad-mode');
            document.getElementById('chat-messages-container')?.classList.add('scratchpad-mode');

            // Header setup.
            const chatTitle = document.getElementById('chat-title');
            if (chatTitle) {
                chatTitle.textContent = t('chat_ui.scratchpad.title');
                chatTitle.title = t('chat_ui.scratchpad.sidebar_help');
            }
            const chatTitleAvatar = document.getElementById('chat-title-avatar');
            if (chatTitleAvatar) {
                chatTitleAvatar.innerHTML = '<span class="scratchpad-header-avatar"><i class="fas fa-bolt-lightning" aria-hidden="true"></i></span>';
                chatTitleAvatar.style.display = 'inline-flex';
                chatTitleAvatar.disabled = true;
            }
            const modelSelectorContainer = document.querySelector('.model-selector-container');
            if (modelSelectorContainer) modelSelectorContainer.style.display = '';
            const chatModel = document.getElementById('chat-model');
            const modelData = (window.availableModels || []).find(
                (m) => Number(m.id) === Number(conv.llm_id)
            );
            const modelDisplay = modelData?.display_name || conv.llm_model || '';
            if (chatModel) chatModel.textContent = modelDisplay;
            if (window.modelSelector) {
                window.modelSelector.applyRestrictions(null, false, null);
                window.modelSelector.updateCurrentModel(conv.llm_model, conv.llm_id);
            }
            if (typeof setCurrentModelAvailability === 'function') {
                setCurrentModelAvailability(conv.llm_enabled !== false, conv.llm_id);
            }
            if (typeof setCurrentProviderHealth === 'function') {
                setCurrentProviderHealth(conv.provider_health || null);
            }

            const sortControls = document.getElementById('scratchpad-sort-controls');
            if (sortControls) sortControls.hidden = false;
            updateSortButtonsUI();
            hideIncompatibleControls();

            // Composer & banners.
            const lockedBanner = document.getElementById('locked-conversation-banner');
            if (lockedBanner) lockedBanner.style.display = 'none';
            const messageInputContainer = document.getElementById('message-input-container');
            if (messageInputContainer) {
                messageInputContainer.style.display = 'flex';
                messageInputContainer.style.justifyContent = 'center';
            }
            const formMessage = document.getElementById('form-message');
            if (formMessage) {
                formMessage.style.display = 'flex';
                formMessage.style.justifyContent = 'center';
                formMessage.style.width = '100%';
                formMessage.style.maxWidth = '48rem';
            }
            if (typeof enableInputControls === 'function') {
                enableInputControls();
            }
            if (typeof window.updateConversationBalanceAvailability === 'function') {
                window.updateConversationBalanceAvailability(Boolean(conv.is_paid));
            }
            if (typeof window.updateWebSearchControl === 'function') {
                window.updateWebSearchControl(
                    conv.web_search_allowed !== false,
                    Boolean(conv.web_search_forced)
                );
            }
            if (typeof window.closeSidebar === 'function') {
                window.closeSidebar();
            }

            updateReplyBarUI();
            setupScratchpadScroll();

            await loadThreadsPage({
                prepend: false,
                aroundMessageId: options.aroundMessageId || null,
                threadId: options.threadId || null,
                viewGeneration,
            });
            if (!isCurrentScratchpadView(viewGeneration)) {
                return;
            }

            const input = document.getElementById('message-text');
            if (input && !input.disabled && !options.aroundMessageId) {
                input.focus();
            }
        } catch (err) {
            if (
                err?.name === 'AbortError' ||
                openController.signal.aborted ||
                state.viewGeneration !== viewGeneration ||
                !isCurrentSharedViewGeneration(viewGeneration)
            ) {
                return;
            }
            console.error('Failed to open scratchpad:', err);
            if (window.NotificationModal) {
                NotificationModal.error(
                    () => t('chat_ui.scratchpad.title'),
                    () => t('chat_ui.scratchpad.load_error')
                );
            }
        } finally {
            if (state.openAbortController === openController) {
                state.openAbortController = null;
            }
        }
    }

    function exitMode() {
        cancelPendingRequest();
        if (!state.active) return;
        state.active = false;
        state.activeThreadId = null;
        state.detachConfirmPending = false;
        state.nextCursor = null;
        state.hasMore = false;
        state.hasNewer = false;

        document.getElementById('scratchpad-sidebar-btn')?.classList.remove('active-scratchpad');
        document.getElementById('chat-window')?.classList.remove('scratchpad-mode');
        document.getElementById('chat-messages-container')?.classList.remove('scratchpad-mode');

        const sortControls = document.getElementById('scratchpad-sort-controls');
        if (sortControls) sortControls.hidden = true;
        const replyBar = document.getElementById('scratchpad-reply-bar');
        if (replyBar) {
            replyBar.hidden = true;
            replyBar.classList.remove('confirm-detach');
        }
        const hint = document.getElementById('scratchpad-detach-hint');
        if (hint) hint.hidden = true;
        const jumpWrap = document.getElementById('scratchpad-jump-latest-wrap');
        if (jumpWrap) jumpWrap.hidden = true;

        restoreIncompatibleControls();

        const input = document.getElementById('message-text');
        if (input) {
            if (window.AurvekI18n && typeof window.AurvekI18n.bindAttribute === 'function') {
                window.AurvekI18n.bindAttribute(input, 'placeholder', 'chat_ui.composer.placeholder');
            } else {
                input.placeholder = t('chat_ui.composer.placeholder');
            }
        }
    }

    function prepareOutgoingTurn() {
        if (!state.active) return null;
        clearDetachConfirm();
        removeEmptyState();

        const feedContainer = document.getElementById('chat-messages-container');
        if (!feedContainer) return null;

        if (state.activeThreadId !== null) {
            const existingEl = feedContainer.querySelector(
                `.scratchpad-thread[data-thread-id="${state.activeThreadId}"]`
            );
            if (existingEl) {
                if (state.sort === SORT_RECENT) {
                    feedContainer.appendChild(existingEl);
                }
                let repliesBox = existingEl.querySelector('.scratchpad-thread-replies');
                if (!repliesBox) {
                    repliesBox = document.createElement('div');
                    repliesBox.className = 'scratchpad-thread-replies';
                    existingEl.appendChild(repliesBox);
                }
                return {
                    threadId: state.activeThreadId,
                    threadEl: existingEl,
                    container: repliesBox,
                    isNewThread: false,
                };
            }
            // Anchored thread not currently in DOM (e.g. after jump): append at bottom cleanly.
            return {
                threadId: state.activeThreadId,
                threadEl: null,
                container: feedContainer,
                isNewThread: false,
            };
        }

        // Brand-new thread: create pending container at bottom of feed.
        const article = document.createElement('article');
        article.className = 'scratchpad-thread scratchpad-thread-pending';
        const rootBox = document.createElement('div');
        rootBox.className = 'scratchpad-thread-root';
        const repliesBox = document.createElement('div');
        repliesBox.className = 'scratchpad-thread-replies';
        article.append(rootBox, repliesBox);
        feedContainer.appendChild(article);

        return {
            threadId: null,
            threadEl: article,
            container: rootBox,
            isNewThread: true,
        };
    }

    function onTurnCompleted(turnCtx, details = {}) {
        if (!state.active || !turnCtx) return;
        const resolvedId = Number.parseInt(details.threadId || details.thread?.id || turnCtx.threadId, 10);
        if (!Number.isInteger(resolvedId) || resolvedId <= 0) return;

        const threadMeta = details.thread || {};
        const nowIso = new Date().toISOString();
        const preview = extractPlainPreview(details.botText || threadMeta.title_preview || details.userText || '');

        if (turnCtx.isNewThread && turnCtx.threadEl && turnCtx.threadEl.isConnected) {
            turnCtx.threadEl.classList.remove('scratchpad-thread-pending');
            turnCtx.threadEl.dataset.threadId = String(resolvedId);
            const headerTs = state.sort === SORT_CHRONO
                ? (threadMeta.created_at || nowIso)
                : (threadMeta.last_activity || nowIso);
            const header = buildThreadHeader(resolvedId, headerTs);
            turnCtx.threadEl.insertBefore(header, turnCtx.threadEl.firstChild);
        } else if (turnCtx.threadEl && turnCtx.threadEl.isConnected && state.sort === SORT_RECENT) {
            const timeEl = turnCtx.threadEl.querySelector('.scratchpad-thread-time');
            const info = formatUtcDate(threadMeta.last_activity || nowIso);
            if (timeEl && info.short) {
                timeEl.textContent = info.short;
                timeEl.title = info.full;
            }
        }

        const cached = state.threadsById.get(resolvedId) || { id: resolvedId };
        cached.title_preview = threadMeta.title_preview || cached.title_preview || extractPlainPreview(details.userText || '');
        cached.created_at = threadMeta.created_at || cached.created_at || nowIso;
        cached.last_activity = threadMeta.last_activity || nowIso;
        cached.preview = preview || cached.title_preview || '';
        state.threadsById.set(resolvedId, cached);

        if (!turnCtx.isNewThread && !turnCtx.threadEl) {
            void reloadFeed({ threadId: resolvedId }).then(() => {
                anchorThread(resolvedId, { focusComposer: false, previewText: cached.preview });
            });
            return;
        }

        anchorThread(resolvedId, { focusComposer: false, previewText: cached.preview });

        if (state.sort === SORT_CHRONO && turnCtx.threadEl && details.botMessageElement) {
            details.botMessageElement.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
    }

    function onTurnFailed(turnCtx, errorCode) {
        if (!state.active) return;
        if (turnCtx && turnCtx.isNewThread && turnCtx.threadEl && turnCtx.threadEl.isConnected) {
            const hasRemainingMessages = turnCtx.threadEl.querySelector('.message');
            if (!hasRemainingMessages) {
                turnCtx.threadEl.remove();
            }
        }
        if (errorCode === 'scratchpad_thread_extracted') {
            detachThread({ focusComposer: true });
            void reloadFeed();
        }
        const container = document.getElementById('chat-messages-container');
        if (container && !container.querySelector('.scratchpad-thread, .scratchpad-thread-extracted')) {
            renderEmptyState(container);
        }
    }

    function bindEvents() {
        const sidebarBtn = document.getElementById('scratchpad-sidebar-btn');
        if (sidebarBtn) {
            sidebarBtn.addEventListener('click', (e) => {
                e.preventDefault();
                void open();
            });
        }

        const sortControls = document.getElementById('scratchpad-sort-controls');
        if (sortControls) {
            sortControls.addEventListener('click', (e) => {
                const btn = e.target.closest('.scratchpad-sort-btn');
                if (!btn || !state.active) return;
                const nextSort = btn.dataset.scratchpadSort;
                if (nextSort !== SORT_RECENT && nextSort !== SORT_CHRONO) return;
                if (nextSort === state.sort) return;
                state.sort = nextSort;
                saveSort(nextSort);
                updateSortButtonsUI();
                void reloadFeed();
            });
        }

        const replyPreviewBtn = document.getElementById('scratchpad-reply-preview-btn');
        if (replyPreviewBtn) {
            replyPreviewBtn.addEventListener('click', () => {
                scrollToAnchoredThread();
            });
        }

        const replyCloseBtn = document.getElementById('scratchpad-reply-close');
        if (replyCloseBtn) {
            replyCloseBtn.addEventListener('click', () => {
                detachThread({ focusComposer: true });
            });
        }

        const jumpLatestBtn = document.getElementById('scratchpad-jump-latest-btn');
        if (jumpLatestBtn) {
            jumpLatestBtn.addEventListener('click', () => {
                void reloadFeed();
            });
        }

        const textarea = document.getElementById('message-text');
        if (textarea) {
            textarea.addEventListener('keydown', (e) => {
                if (e.isComposing || e.keyCode === 229) return;
                if (!state.active || state.activeThreadId === null) return;
                if (e.key === 'Escape' && state.detachConfirmPending) {
                    clearDetachConfirm();
                    return;
                }
                if (e.key === 'Backspace') {
                    if (e.repeat) return;
                    if (textarea.value.length > 0) {
                        clearDetachConfirm();
                        return;
                    }
                    e.preventDefault();
                    if (!state.detachConfirmPending) {
                        state.detachConfirmPending = true;
                        updateReplyBarUI();
                    } else {
                        detachThread({ focusComposer: true });
                    }
                }
            });

            textarea.addEventListener('input', () => {
                if (state.detachConfirmPending && textarea.value.length > 0) {
                    clearDetachConfirm();
                }
            });
        }
    }

    document.addEventListener('DOMContentLoaded', bindEvents);

    window.AurvekScratchpad = {
        isActive: () => state.active,
        getConversationId: () => (state.active ? state.conversationId : null),
        getActiveThreadId: () => (state.active ? state.activeThreadId : null),
        getSort: () => state.sort,
        open,
        exitMode,
        cancelPendingRequest,
        anchorThread,
        detachThread,
        reloadFeed,
        prepareOutgoingTurn,
        onTurnCompleted,
        onTurnFailed,
    };
})();
