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
        availablePrompts: [],
        selectedPromptId: null,
        defaultPromptId: null,
        promptMenuOpen: false,
        promptSwitchGeneration: 0,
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

    function getThreadDisplayNumber(threadId, threadObj) {
        const direct = Number.parseInt(threadObj?.thread_number, 10);
        if (Number.isInteger(direct) && direct > 0) return direct;
        const cached = Number.parseInt(state.threadsById.get(threadId)?.thread_number, 10);
        if (Number.isInteger(cached) && cached > 0) return cached;
        const container = document.getElementById('chat-messages-container');
        const el = container?.querySelector(`.scratchpad-thread[data-thread-id="${threadId}"]`);
        const domNum = Number.parseInt(el?.dataset?.threadNumber, 10);
        if (Number.isInteger(domNum) && domNum > 0) return domNum;
        return threadId;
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
            if (typeof updatePreviewsPosition === 'function') updatePreviewsPosition();
            return;
        }

        const cached = state.threadsById.get(state.activeThreadId);
        const snippet = overridePreview !== undefined && overridePreview !== null
            ? extractPlainPreview(overridePreview)
            : (cached?.preview || cached?.title_preview || '');

        if (badge) {
            badge.textContent = t('chat_ui.scratchpad.replying_to', {
                id: getThreadDisplayNumber(state.activeThreadId, cached),
            });
        }
        if (preview) {
            preview.textContent = snippet;
        }
        bar.hidden = false;
        bar.classList.toggle('confirm-detach', state.detachConfirmPending);
        if (hint) hint.hidden = !state.detachConfirmPending;
        setComposerPlaceholder();
        updateActiveThreadHighlights();
        if (typeof updatePreviewsPosition === 'function') updatePreviewsPosition();
    }

    function getPromptMeta(promptId) {
        if (promptId === null || promptId === undefined) return null;
        const num = Number.parseInt(promptId, 10);
        if (!Number.isInteger(num) || num <= 0) return null;
        return state.availablePrompts.find((p) => Number(p.id) === num) || null;
    }

    function updatePromptTriggerUI(fallbackName) {
        const labelEl = document.getElementById('scratchpad-prompt-current');
        const trigger = document.getElementById('scratchpad-prompt-trigger');
        if (!labelEl) return;
        const meta = getPromptMeta(state.selectedPromptId);
        const name = state.selectedPromptId === null
            ? t('chat_ui.scratchpad.no_prompt')
            : (meta?.name || fallbackName || `#${state.selectedPromptId}`);
        labelEl.textContent = name;
        if (trigger) {
            trigger.title = `${t('chat_ui.scratchpad.select_prompt')}: ${name}`;
            trigger.classList.toggle('has-prompt', state.selectedPromptId !== null);
        }
        if (state.promptMenuOpen) {
            const searchInput = document.getElementById('scratchpad-prompt-search');
            renderPromptMenuOptions(searchInput ? searchInput.value : '');
        }
    }

    function closePromptMenu() {
        const menu = document.getElementById('scratchpad-prompt-menu');
        const trigger = document.getElementById('scratchpad-prompt-trigger');
        const searchInput = document.getElementById('scratchpad-prompt-search');
        state.promptMenuOpen = false;
        if (menu) menu.hidden = true;
        if (trigger) {
            trigger.setAttribute('aria-expanded', 'false');
            trigger.classList.remove('open');
        }
        if (searchInput) searchInput.value = '';
    }

    function openPromptMenu() {
        if (!state.active) return;
        const menu = document.getElementById('scratchpad-prompt-menu');
        const trigger = document.getElementById('scratchpad-prompt-trigger');
        const searchInput = document.getElementById('scratchpad-prompt-search');
        if (!menu || !trigger) return;
        window.modelSelector?.closeDropdown?.();
        state.promptMenuOpen = true;
        renderPromptMenuOptions('');
        menu.hidden = false;
        trigger.setAttribute('aria-expanded', 'true');
        trigger.classList.add('open');
        if (searchInput) {
            searchInput.value = '';
            setTimeout(() => searchInput.focus(), 0);
        }
    }

    function createPromptOptionButton(promptId, displayName, isSelected) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'scratchpad-prompt-option' + (isSelected ? ' is-selected' : '');
        btn.setAttribute('role', 'option');
        btn.setAttribute('aria-selected', isSelected ? 'true' : 'false');
        btn.dataset.promptId = promptId === null ? '' : String(promptId);

        const textSpan = document.createElement('span');
        textSpan.className = 'scratchpad-prompt-option-name';
        textSpan.textContent = displayName;
        btn.appendChild(textSpan);

        if (isSelected) {
            const check = document.createElement('i');
            check.className = 'fas fa-check scratchpad-prompt-option-check';
            check.setAttribute('aria-hidden', 'true');
            btn.appendChild(check);
        }

        btn.addEventListener('click', (e) => {
            e.preventDefault();
            e.stopPropagation();
            closePromptMenu();
            void selectPrompt(promptId, {
                updateDefault: state.activeThreadId === null,
                silent: false,
            });
        });
        return btn;
    }

    function renderPromptMenuOptions(filterText) {
        const content = document.getElementById('scratchpad-prompt-menu-content');
        if (!content) return;
        content.innerHTML = '';

        const query = String(filterText || '').trim().toLowerCase();
        const noPromptLabel = t('chat_ui.scratchpad.no_prompt');
        if (!query || noPromptLabel.toLowerCase().includes(query)) {
            content.appendChild(
                createPromptOptionButton(null, noPromptLabel, state.selectedPromptId === null)
            );
        }

        const filtered = state.availablePrompts.filter((p) =>
            !query || String(p.name || '').toLowerCase().includes(query)
        );

        const appendGroup = (labelKey, items, starPrefix = false) => {
            if (!items.length) return;
            const header = document.createElement('div');
            header.className = 'scratchpad-prompt-group-label';
            header.textContent = starPrefix ? `\u2605 ${t(labelKey)}` : t(labelKey);
            content.appendChild(header);
            items.forEach((p) => {
                const isSel = state.selectedPromptId !== null && Number(state.selectedPromptId) === Number(p.id);
                content.appendChild(createPromptOptionButton(Number(p.id), p.name, isSel));
            });
        };

        const favorites = filtered.filter((p) => p.is_favorite);
        const mine = filtered.filter((p) => p.is_mine && !p.is_favorite);
        const rest = filtered.filter((p) => !p.is_favorite && !p.is_mine);

        appendGroup('chat_ui.prompts.favorites', favorites, true);
        appendGroup('chat_ui.prompts.mine', mine, false);
        appendGroup('chat_ui.prompts.all', rest, false);

        if (content.children.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'scratchpad-prompt-empty';
            empty.textContent = t('chat_ui.search.empty');
            content.appendChild(empty);
        }
    }

    function applyScratchpadConversationCapabilities(conv) {
        if (!conv) return;
        if (window.modelSelector) {
            window.modelSelector.applyRestrictions(
                conv.forced_llm_id || null,
                Boolean(conv.hide_llm_name),
                conv.allowed_llms || null
            );
            if (typeof window.modelSelector.applyCommittedModel === 'function' && conv.llm_id) {
                window.modelSelector.applyCommittedModel(
                    conv.llm_id,
                    conv.llm_model || '',
                    conv.id || state.conversationId,
                    state.viewGeneration,
                    conv.provider_health || null
                );
            } else {
                window.modelSelector.updateCurrentModel(conv.llm_model, conv.llm_id);
            }
        }
        if (typeof setCurrentModelAvailability === 'function') {
            setCurrentModelAvailability(conv.llm_enabled !== false, conv.llm_id);
        }
        if (typeof setCurrentProviderHealth === 'function') {
            setCurrentProviderHealth(conv.provider_health || null);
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
    }

    async function selectPrompt(promptId, options = {}) {
        if (!state.active) return false;
        const { updateDefault = (state.activeThreadId === null), silent = false } = options;
        const normalizedId = promptId === null || promptId === undefined || promptId === ''
            ? null
            : Number.parseInt(promptId, 10);
        if (normalizedId !== null && (!Number.isInteger(normalizedId) || normalizedId <= 0)) {
            return false;
        }
        if (document.getElementById('send-button')?.dataset.streaming === 'true') {
            if (!silent && window.NotificationModal) {
                NotificationModal.warning(
                    () => t('chat.message_progress_title'),
                    () => t('chat.message_progress')
                );
            }
            return false;
        }
        if (normalizedId === state.selectedPromptId) {
            if (updateDefault) state.defaultPromptId = normalizedId;
            return true;
        }

        const expectedGen = state.viewGeneration;
        const switchGen = ++state.promptSwitchGeneration;

        // Optimistic label update while the serialized mutation is in flight.
        state.selectedPromptId = normalizedId;
        updatePromptTriggerUI(getPromptMeta(normalizedId)?.name || null);

        const task = async () => {
            const fetchFn = typeof secureFetch === 'function' ? secureFetch : fetch;
            const response = await fetchFn('/api/scratchpad/prompt', {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ prompt_id: normalizedId }),
            });
            if (!response) {
                throw new Error(t('chat_ui.scratchpad.prompt_switch_failed'));
            }
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                throw Object.assign(
                    new Error(data.error || data.detail || t('chat_ui.scratchpad.prompt_switch_failed')),
                    { uiMessage: data.error || data.detail }
                );
            }
            return data;
        };

        const run = typeof window.enqueueConversationModelMutation === 'function'
            ? window.enqueueConversationModelMutation(task)
            : task().then(
                (value) => ({ value, error: null, isLatest: true }),
                (error) => ({ value: null, error, isLatest: true })
            );

        const { value: conv, error } = await run;
        if (!isCurrentScratchpadView(expectedGen)) {
            return false;
        }
        if (!error && conv) {
            state.conversationData = { ...(state.conversationData || {}), ...conv };
        }
        if (switchGen !== state.promptSwitchGeneration) {
            return false;
        }
        if (error || !conv) {
            const committedPromptId = state.conversationData?.prompt_id !== undefined &&
                state.conversationData?.prompt_id !== null
                ? Number(state.conversationData.prompt_id)
                : null;
            state.selectedPromptId = committedPromptId;
            updatePromptTriggerUI(state.conversationData?.prompt_name || null);
            if (state.conversationData) {
                applyScratchpadConversationCapabilities(state.conversationData);
            }
            if (!silent && window.NotificationModal) {
                NotificationModal.error(
                    () => t('chat_ui.scratchpad.select_prompt'),
                    String(error?.uiMessage || error?.message || t('chat_ui.scratchpad.prompt_switch_failed'))
                );
            }
            return false;
        }

        state.selectedPromptId = conv.prompt_id !== undefined && conv.prompt_id !== null
            ? Number(conv.prompt_id)
            : null;
        if (updateDefault) {
            state.defaultPromptId = state.selectedPromptId;
        }
        updatePromptTriggerUI(conv.prompt_name);
        applyScratchpadConversationCapabilities(conv);
        return true;
    }

    function anchorThread(threadId, options = {}) {
        const numericId = Number.parseInt(threadId, 10);
        if (!Number.isInteger(numericId) || numericId <= 0) return;
        if (window.AurvekAnnotations?.hasPending?.()) {
            const pendingTid = window.AurvekAnnotations.getPendingThreadId?.();
            if (pendingTid !== null && pendingTid !== undefined && pendingTid !== numericId) {
                window.AurvekAnnotations.notifyScratchpadThreadBlocked?.();
                return;
            }
        }
        state.activeThreadId = numericId;
        state.detachConfirmPending = false;
        const existing = state.threadsById.get(numericId);
        if (options.previewText) {
            const entry = existing || { id: numericId };
            entry.preview = extractPlainPreview(options.previewText);
            state.threadsById.set(numericId, entry);
        }
        if (existing && Object.prototype.hasOwnProperty.call(existing, 'prompt_id')) {
            const threadPromptId = existing.prompt_id !== null && existing.prompt_id !== undefined
                ? Number(existing.prompt_id)
                : null;
            const canUsePrompt = threadPromptId === null || Boolean(getPromptMeta(threadPromptId));
            if (canUsePrompt && threadPromptId !== state.selectedPromptId) {
                void selectPrompt(threadPromptId, { updateDefault: false, silent: true });
            }
        }
        updateReplyBarUI(options.previewText);
        if (options.focusComposer) {
            const input = document.getElementById('message-text');
            if (input && !input.disabled) input.focus();
        }
    }

    function detachThread(options = {}) {
        if (window.AurvekAnnotations?.hasPending?.()) {
            window.AurvekAnnotations.clearPending();
        }
        state.activeThreadId = null;
        state.detachConfirmPending = false;
        if (state.active && state.selectedPromptId !== state.defaultPromptId) {
            void selectPrompt(state.defaultPromptId, { updateDefault: false, silent: true });
        }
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

    function buildThreadHeader(threadId, timestampStr, threadNumber, promptName) {
        const header = document.createElement('div');
        header.className = 'scratchpad-thread-header';

        const meta = document.createElement('div');
        meta.className = 'scratchpad-thread-meta';

        const badge = document.createElement('span');
        badge.className = 'scratchpad-thread-id-badge';
        badge.textContent = `#${getThreadDisplayNumber(threadId, { thread_number: threadNumber })}`;
        meta.appendChild(badge);

        if (promptName) {
            const promptBadge = document.createElement('span');
            promptBadge.className = 'scratchpad-thread-prompt-badge';
            promptBadge.textContent = promptName;
            promptBadge.title = promptName;
            meta.appendChild(promptBadge);
        }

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
        const displayNumber = getThreadDisplayNumber(thread.id, thread);
        const article = document.createElement('article');
        article.className = 'scratchpad-thread';
        article.dataset.threadId = String(thread.id);
        article.dataset.threadNumber = String(displayNumber);
        if (state.activeThreadId === thread.id) {
            article.classList.add('scratchpad-thread-active');
        }

        const headerTs = state.sort === SORT_CHRONO ? thread.created_at : thread.last_activity;
        const promptName = thread.prompt_name || getPromptMeta(thread.prompt_id)?.name || null;
        article.appendChild(buildThreadHeader(thread.id, headerTs, displayNumber, promptName));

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
            } else if (window.AurvekAnnotations?.getPendingThreadId?.() === threadId) {
                window.AurvekAnnotations.clearPending();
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
                } else if (window.AurvekAnnotations?.getPendingThreadId?.() === threadId) {
                    window.AurvekAnnotations.clearPending();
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
        window.AurvekAnnotations?.clearPending?.();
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

            window.AurvekAnnotations?.clearPending?.();
            state.active = true;
            state.conversationId = conv.id;
            state.conversationData = conv;
            state.availablePrompts = Array.isArray(conv.available_prompts) ? conv.available_prompts : [];
            state.selectedPromptId = conv.prompt_id !== undefined && conv.prompt_id !== null
                ? Number(conv.prompt_id)
                : null;
            state.defaultPromptId = state.selectedPromptId;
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

            // Clear previous conversation DOM immediately so stale messages cannot be annotated while loading.
            const scratchpadMessagesEl = document.getElementById('chat-messages-container');
            if (scratchpadMessagesEl) scratchpadMessagesEl.innerHTML = '';

            // Container mode classes.
            document.getElementById('chat-window')?.classList.add('scratchpad-mode');
            scratchpadMessagesEl?.classList.add('scratchpad-mode');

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
            if (!window.modelSelector) {
                const chatModel = document.getElementById('chat-model');
                const modelData = (window.availableModels || []).find(
                    (m) => Number(m.id) === Number(conv.llm_id)
                );
                const modelDisplay = conv.hide_llm_name
                    ? t('chat.ai')
                    : (modelData?.display_name || conv.llm_model || '');
                if (chatModel) chatModel.textContent = modelDisplay;
            }

            const promptSelectorEl = document.getElementById('scratchpad-prompt-selector');
            if (promptSelectorEl) promptSelectorEl.hidden = false;
            closePromptMenu();
            updatePromptTriggerUI(conv.prompt_name);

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
            applyScratchpadConversationCapabilities(conv);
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
        window.AurvekAnnotations?.clearPending?.();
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
        closePromptMenu();
        const promptSelectorEl = document.getElementById('scratchpad-prompt-selector');
        if (promptSelectorEl) promptSelectorEl.hidden = true;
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
                    promptId: state.selectedPromptId,
                    threadEl: existingEl,
                    container: repliesBox,
                    isNewThread: false,
                };
            }
            // Anchored thread not currently in DOM (e.g. after jump): append at bottom cleanly.
            return {
                threadId: state.activeThreadId,
                promptId: state.selectedPromptId,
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
            promptId: state.selectedPromptId,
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
        const cached = state.threadsById.get(resolvedId) || { id: resolvedId };
        const displayNumber = getThreadDisplayNumber(resolvedId, {
            thread_number: threadMeta.thread_number ?? cached.thread_number,
        });
        const resolvedPromptId = Object.prototype.hasOwnProperty.call(threadMeta, 'prompt_id')
            ? (threadMeta.prompt_id !== null && threadMeta.prompt_id !== undefined ? Number(threadMeta.prompt_id) : null)
            : (turnCtx.promptId !== undefined ? turnCtx.promptId : (cached.prompt_id ?? null));
        const resolvedPromptName = resolvedPromptId === null
            ? null
            : (threadMeta.prompt_name || getPromptMeta(resolvedPromptId)?.name || cached.prompt_name || null);

        if (turnCtx.isNewThread && turnCtx.threadEl && turnCtx.threadEl.isConnected) {
            turnCtx.threadEl.classList.remove('scratchpad-thread-pending');
            turnCtx.threadEl.dataset.threadId = String(resolvedId);
            turnCtx.threadEl.dataset.threadNumber = String(displayNumber);
            const headerTs = state.sort === SORT_CHRONO
                ? (threadMeta.created_at || nowIso)
                : (threadMeta.last_activity || nowIso);
            const header = buildThreadHeader(resolvedId, headerTs, displayNumber, resolvedPromptName);
            turnCtx.threadEl.insertBefore(header, turnCtx.threadEl.firstChild);
        } else if (turnCtx.threadEl && turnCtx.threadEl.isConnected) {
            if (state.sort === SORT_RECENT) {
                const timeEl = turnCtx.threadEl.querySelector('.scratchpad-thread-time');
                const info = formatUtcDate(threadMeta.last_activity || nowIso);
                if (timeEl && info.short) {
                    timeEl.textContent = info.short;
                    timeEl.title = info.full;
                }
            }
            const metaEl = turnCtx.threadEl.querySelector('.scratchpad-thread-meta');
            if (metaEl) {
                let promptBadge = metaEl.querySelector('.scratchpad-thread-prompt-badge');
                if (resolvedPromptName) {
                    if (!promptBadge) {
                        promptBadge = document.createElement('span');
                        promptBadge.className = 'scratchpad-thread-prompt-badge';
                        const timeEl = metaEl.querySelector('.scratchpad-thread-time');
                        metaEl.insertBefore(promptBadge, timeEl || null);
                    }
                    promptBadge.textContent = resolvedPromptName;
                    promptBadge.title = resolvedPromptName;
                } else if (promptBadge) {
                    promptBadge.remove();
                }
            }
        }

        cached.thread_number = displayNumber;
        cached.prompt_id = resolvedPromptId;
        cached.prompt_name = resolvedPromptName;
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

        const promptTrigger = document.getElementById('scratchpad-prompt-trigger');
        if (promptTrigger) {
            promptTrigger.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                if (state.promptMenuOpen) {
                    closePromptMenu();
                } else {
                    openPromptMenu();
                }
            });
        }

        const promptSearch = document.getElementById('scratchpad-prompt-search');
        if (promptSearch) {
            promptSearch.addEventListener('input', () => {
                renderPromptMenuOptions(promptSearch.value);
            });
            promptSearch.addEventListener('keydown', (e) => {
                if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    closePromptMenu();
                    promptTrigger?.focus();
                }
            });
        }

        document.addEventListener('click', (e) => {
            if (!state.promptMenuOpen) return;
            const selector = document.getElementById('scratchpad-prompt-selector');
            if (selector && !selector.contains(e.target)) {
                closePromptMenu();
            }
        });

        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && state.promptMenuOpen) {
                closePromptMenu();
            }
        });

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
        getSelectedPromptId: () => (state.active ? state.selectedPromptId : null),
        isPaidPrompt: () => Boolean(state.active && state.conversationData?.is_paid),
        getSort: () => state.sort,
        open,
        exitMode,
        closePromptMenu,
        selectPrompt,
        cancelPendingRequest,
        anchorThread,
        detachThread,
        reloadFeed,
        prepareOutgoingTurn,
        onTurnCompleted,
        onTurnFailed,
    };
})();
